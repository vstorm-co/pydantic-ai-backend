"""Per-session sandboxes for multi-user applications.

Each session id gets its own isolated sandbox — Docker by default, or whatever a
`sandbox_factory` returns — created on first use and reaped once idle.

Example with the default Docker backend:
    ```python
    from pydantic_ai_backends import SessionManager

    manager = SessionManager(default_runtime="python-datascience")
    sandbox = await manager.get_or_create("user-123")
    outcome = await sandbox.run_command(["python", "script.py"], run_id=uuid.uuid4().hex)
    await manager.release("user-123")
    ```

Example with a custom factory:
    ```python
    from pydantic_ai_backends import KubernetesPodSandbox, SessionManager

    manager = SessionManager(
        sandbox_factory=lambda sid: KubernetesPodSandbox(image="python:3.12-slim", sandbox_id=sid)
    )
    sandbox = await manager.get_or_create("user-123")
    ```
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from concurrent.futures import Executor

    from pydantic_ai_backends.types import RuntimeConfig

_logger = logging.getLogger(__name__)

SandboxFactory = Callable[[str], Any]
"""Receives a `session_id` and returns a sandbox instance."""

DEFAULT_CLEANUP_INTERVAL = 300

LEGACY_ACTIVITY_ATTR = "_last_activity"
LEGACY_IDLE_TIMEOUT_ATTR = "_idle_timeout"
"""Attributes read as a fallback: custom factory sandboxes were documented
against these before the sandboxes exposed `last_activity` and `touch`."""


@dataclass
class _SessionLock:
    """One session id's lock, plus how many tasks are holding or awaiting it."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class SessionLimitExceeded(RuntimeError):
    """Raised when a new session would exceed `max_sessions`.

    Signals backpressure rather than a bug: the caller should retry later or
    reject the request, having been told how many sessions are already open.

    Attributes:
        limit: The configured ceiling that was reached.
    """

    def __init__(self, limit: int):
        self.limit = limit
        super().__init__(
            f"Session limit of {limit} reached. Release an idle session before opening another."
        )


@runtime_checkable
class ConfirmedStop(Protocol):
    def stop_confirmed(self, *, purge: bool = False) -> None: ...


class SessionManager:
    """Creates, reuses and reaps one sandbox per session id.

    Example:
        ```python
        from pydantic_ai_backends import SessionManager

        manager = SessionManager(default_runtime="python-datascience")
        sandbox = await manager.get_or_create("user-123")
        cleaned = await manager.cleanup_idle(max_idle=1800)
        ```
    """

    def __init__(
        self,
        sandbox_factory: SandboxFactory | None = None,
        default_runtime: RuntimeConfig | str | None = None,
        default_idle_timeout: int = 3600,
        workspace_root: str | Path | None = None,
        max_sessions: int | None = None,
        on_release: Callable[[str], None] | None = None,
        executor: Executor | None = None,
        in_use: Callable[[str], bool] | None = None,
        before_release: Callable[[str], Awaitable[None]] | None = None,
        confirm_stop: bool = False,
    ):
        """Initialize the manager.

        Args:
            sandbox_factory: Builds a sandbox for a session id. It must offer
                `start()`, `stop()` and `is_alive()`; `last_activity` (or a
                legacy `_last_activity`) enables idle cleanup, and sandboxes
                without one are never reaped. Defaults to `DockerSandbox`.
            default_runtime: Runtime for new Docker sandboxes. Only used on the
                default path.
            default_idle_timeout: Idle seconds before a session may be reaped,
                for sandboxes that do not carry their own timeout.
            workspace_root: Root for persistent session storage. Only used on
                the default path, where `{workspace_root}/{session_id}/workspace`
                is created and mounted into the container.
            max_sessions: Ceiling on simultaneously open sessions. Once reached,
                :meth:`get_or_create` raises :class:`SessionLimitExceeded` for
                new session ids rather than starting unbounded containers.
            on_release: Called with a session id just after its sandbox is
                stopped, by :meth:`release` and therefore by idle cleanup too.
                For a caller keeping its own per-session state, this is the only
                notice that a reaping happened — polling `sessions` would mean
                discovering it late, or never. It runs inside a cleanup pass, so
                anything it raises aborts the rest of that pass.
            executor: Thread pool the blocking `start()` and `stop()` calls run
                on. `None` uses asyncio's default pool, which is shared with
                every other `to_thread` caller in the process — a service
                handing out sandboxes wants its own. Assignable afterwards, for
                a caller whose pool outlives fewer things than its manager does.
            in_use: Whether a session has an operation under way, for a caller
                that tracks them. Idle cleanup never stops such a session: its
                last activity is when the operation began, and a command longer
                than the idle timeout is not idle.
            before_release: Optional async checkpoint hook, run under the
                session's lifecycle lock before stop/removal. Failure retains
                the resident sandbox for retry. It must not recursively open
                or release the same session.
        """
        self._sessions: dict[str, Any] = {}
        self._sandbox_factory = sandbox_factory
        self._default_runtime = default_runtime
        self._default_idle_timeout = default_idle_timeout
        self._cleanup_task: asyncio.Task[None] | None = None
        self._workspace_root = Path(workspace_root) if workspace_root else None
        self._max_sessions = max_sessions
        self._on_release = on_release
        self.before_release = before_release
        self._confirm_stop = confirm_stop
        self.executor = executor
        self._in_use = in_use
        # Per-session locks serialize every lifecycle change for one id —
        # `get_or_create` and `release` both — so two awaits cannot each create
        # and start a sandbox (one of which would be overwritten in the dict and
        # leaked), and a release cannot land in the middle of a creation.
        self._locks: dict[str, _SessionLock] = {}
        # Sessions being started, counted against `max_sessions` with the open
        # ones: a start suspends, and checking open ones alone let every start
        # under way see room for itself (AUD-1019-03).
        self._starting: set[str] = set()
        # Every `get_or_create` runs as one of these, shielded from its caller:
        # a start runs on a thread that cancelling the caller does not stop, so
        # the task finishes and registers what it started instead (AUD-1019-05).
        self._opening: set[asyncio.Task[Any]] = set()

    @property
    def sessions(self) -> dict[str, Any]:
        """Copy of the active sessions."""
        return dict(self._sessions)

    @property
    def session_count(self) -> int:
        """Number of active sessions."""
        return len(self._sessions)

    async def get_or_create(
        self,
        session_id: str,
        runtime: RuntimeConfig | str | None = None,
    ) -> Any:
        """Return the session's live sandbox, creating one when needed.

        Args:
            session_id: Unique identifier for the session.
            runtime: Runtime to use. Only applies on the default Docker path.

        Cancelling the caller does not cancel a start under way. A sandbox's
        `start` is a call on a worker thread that keeps going regardless, so a
        start abandoned half-way used to leave a running container no session
        named. The start finishes and the sandbox is registered like any other,
        for `release` or idle cleanup to stop; `shutdown` waits for it.

        Raises:
            SessionLimitExceeded: If `max_sessions` is reached and `session_id`
                is not an existing live session.
        """
        opening = asyncio.ensure_future(self._get_or_create(session_id, runtime))
        self._opening.add(opening)
        opening.add_done_callback(self._opened)
        return await asyncio.shield(opening)

    def _opened(self, task: asyncio.Task[Any]) -> None:
        self._opening.discard(task)
        # Retrieved here so an open whose caller went away, and which then
        # failed, is not reported as an exception nobody retrieved.
        if not task.cancelled() and task.exception() is not None:
            _logger.debug("Session open failed: %s", task.exception())

    async def _get_or_create(self, session_id: str, runtime: RuntimeConfig | str | None) -> Any:
        async with self._session_lock(session_id):
            existing = self._sessions.get(session_id)
            if existing is not None:
                if await alive_of(existing):
                    _record_activity(existing)
                    return existing
                # Dead, but very likely still holding client-side resources — an
                # SSH connection, an HTTP client with an open pool. Dropping the
                # reference alone leaks those until garbage collection, which for
                # an `httpx.Client` means a warning and an unclosed socket. It is
                # already dead, so a failing stop is expected and ignored.
                #
                # `pop`, not `del`: `release` holds the same lock now, but a
                # caller reaching into `_sessions` directly must not turn a
                # missing key into a KeyError out of a public coroutine.
                self._sessions.pop(session_id, None)
                with contextlib.suppress(Exception):
                    await self._lifecycle(existing.stop)

            # Checked and claimed with no await between them, so it is atomic.
            if (
                self._max_sessions is not None
                and len(self._sessions) + len(self._starting) >= self._max_sessions
            ):
                raise SessionLimitExceeded(self._max_sessions)
            self._starting.add(session_id)
            try:
                if self._sandbox_factory is not None:
                    sandbox = self._sandbox_factory(session_id)
                else:
                    sandbox = self._create_docker_sandbox(session_id, runtime)

                try:
                    await self._lifecycle(sandbox.start)
                except Exception:
                    # An unregistered sandbox is one nothing else will ever stop,
                    # so a partial start would leak whatever it did manage to create.
                    with contextlib.suppress(Exception):
                        await self._lifecycle(sandbox.stop)
                    raise

                self._sessions[session_id] = sandbox
                return sandbox
            finally:
                self._starting.discard(session_id)

    async def _lifecycle(self, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Invoke a sandbox's `start` or `stop`, whether it is sync or async.

        A blocking call goes to a thread: starting a sandbox pulls or builds an
        image and stopping one waits for the process inside to die, and on the
        loop either stalls every other session for the duration.

        A natively async sandbox is awaited directly instead. Handing its
        coroutine *function* to a thread would merely create a coroutine nobody
        awaits — so the sandbox would silently never start, never stop, and its
        `is_alive` would return a truthy coroutine object for ever.
        """
        if inspect.iscoroutinefunction(call):
            return await call(*args, **kwargs)
        bound = functools.partial(call, *args, **kwargs)
        if self.executor is None:
            return await asyncio.to_thread(bound)
        return await asyncio.get_running_loop().run_in_executor(self.executor, bound)

    def _create_docker_sandbox(
        self,
        session_id: str,
        runtime: RuntimeConfig | str | None = None,
    ) -> Any:
        """Build a `DockerSandbox`, the default when no factory is given."""
        from pydantic_ai_backends.backends.docker.sandbox import DockerSandbox

        volumes: dict[str, str] | None = None
        if self._workspace_root:
            workspace = self._workspace_root / session_id / "workspace"
            workspace.mkdir(parents=True, exist_ok=True)
            volumes = {str(workspace.resolve()): "/workspace"}

        return DockerSandbox(
            runtime=runtime or self._default_runtime,
            session_id=session_id,
            idle_timeout=self._default_idle_timeout,
            volumes=volumes,
        )

    @asynccontextmanager
    async def _session_lock(self, session_id: str) -> AsyncGenerator[None, None]:
        """Hold the lock serializing every lifecycle change for one session id.

        Interned rather than created per call, so `get_or_create` and `release`
        contend on the same object — and reference-counted while entered, so
        :meth:`_prune_locks` cannot drop one out from under a task. Counting
        rather than asking `Lock.locked()`: between a holder releasing and the
        woken waiter resuming, a lock reads as unlocked while a task is very much
        still queued on it, and interning a fresh one for the next caller is how
        two of them end up creating a sandbox for the same session at once.
        """
        entry = self._locks.setdefault(session_id, _SessionLock())
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1

    async def release(self, session_id: str) -> bool:
        """Stop a session's sandbox. Returns whether the session existed.

        Takes the session's lock, so a release cannot land in the middle of a
        `get_or_create` for the same id. Without it the two interleaved: the
        release removed the entry `get_or_create` was about to delete (a
        `KeyError` out of a public coroutine) and removed the lock it was
        holding, after which a third caller interned a new lock and created a
        second sandbox for one session — the leak the lock is meant to prevent.
        """
        async with self._session_lock(session_id):
            sandbox = self._sessions.get(session_id)
            if sandbox is None:
                return False
            if self.before_release is not None:
                await self.before_release(session_id)
            if not self._confirm_stop:
                self._sessions.pop(session_id)
            stop = (
                sandbox.stop_confirmed
                if self._confirm_stop and isinstance(sandbox, ConfirmedStop)
                else sandbox.stop
            )
            await self._lifecycle(stop)
            self._sessions.pop(session_id, None)

        self._prune_locks()
        # Outside the lock: `on_release` belongs to the caller, and one that
        # opens or releases a session from it would otherwise deadlock.
        if self._on_release is not None:
            self._on_release(session_id)
        return True

    async def cleanup_idle(self, max_idle: int | None = None) -> int:
        """Stop the sandboxes that have been idle too long.

        Args:
            max_idle: Idle ceiling in seconds applied to every session,
                overriding each sandbox's own. When omitted, a sandbox's
                `idle_timeout` wins, falling back to `default_idle_timeout`.

        Returns:
            Number of sessions cleaned up.
        """
        now = time.time()
        idle = [
            session_id
            for session_id, sandbox in self._sessions.items()
            if self._idle(session_id, sandbox, now, max_idle)
        ]

        released = 0
        for session_id in idle:
            released += await self._release_if_idle(session_id, max_idle)

        self._prune_locks()
        return released

    def _idle(self, session_id: str, sandbox: Any, now: float, max_idle: int | None) -> bool:
        if self._in_use is not None and self._in_use(session_id):
            return False
        # A custom factory may return a sandbox that never records activity.
        # Treating that as "just used" keeps it alive instead of raising and
        # taking the whole cleanup loop down with it.
        limit = max_idle if max_idle is not None else self._idle_limit_for(sandbox)
        return now - last_activity_of(sandbox, now) > limit

    async def _release_if_idle(self, session_id: str, max_idle: int | None) -> bool:
        """`release`, if the session is still idle once its lock is held.

        Checked again under the lock: between the scan and here, a request may
        have used the session or started an operation in it (AUD-1019-06).
        """
        async with self._session_lock(session_id):
            sandbox = self._sessions.get(session_id)
            if sandbox is None or not self._idle(session_id, sandbox, time.time(), max_idle):
                return False
            if self.before_release is not None:
                await self.before_release(session_id)
            if not self._confirm_stop:
                self._sessions.pop(session_id)
            stop = (
                sandbox.stop_confirmed
                if self._confirm_stop and isinstance(sandbox, ConfirmedStop)
                else sandbox.stop
            )
            await self._lifecycle(stop)
            self._sessions.pop(session_id, None)
        if self._on_release is not None:
            self._on_release(session_id)
        return True

    def _idle_limit_for(self, sandbox: Any) -> int:
        """Idle ceiling for one sandbox, preferring its own configured timeout.

        `DockerSandbox` accepts an `idle_timeout` and documents it as the idle
        cleanup window, so a per-sandbox value has to win over the manager-wide
        default for the parameter to mean anything.
        """
        for attr in ("idle_timeout", LEGACY_IDLE_TIMEOUT_ATTR):
            configured = getattr(sandbox, attr, None)
            if isinstance(configured, int):
                return configured
        return self._default_idle_timeout

    def _prune_locks(self) -> None:
        """Drop locks interned for session ids that no longer have a sandbox.

        `get_or_create` interns a lock before it knows whether the sandbox can
        be created, so every rejected or failed creation would otherwise leave
        an entry behind for good. A lock any task is inside — holding it, or
        queued for it — is left alone: that entry is what mutual exclusion for
        the id currently is, and replacing it means two tasks proceed at once.
        """
        stale = [
            session_id
            for session_id, entry in self._locks.items()
            if session_id not in self._sessions and entry.users == 0
        ]
        for session_id in stale:
            del self._locks[session_id]

    def start_cleanup_loop(self, interval: int = DEFAULT_CLEANUP_INTERVAL) -> None:
        """Reap idle sessions periodically in the background.

        The loop survives a failing pass: an unreachable daemon or one
        uncooperative sandbox is logged and retried on the next tick, because a
        loop that exits leaves every future container to accumulate unnoticed.

        Args:
            interval: Seconds between passes.
        """
        if self._cleanup_task is not None:
            return

        async def loop() -> None:
            while True:
                await asyncio.sleep(interval)
                try:
                    await self.cleanup_idle()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _logger.exception("Idle sandbox cleanup failed; retrying next interval")

        self._cleanup_task = asyncio.create_task(loop())

    def stop_cleanup_loop(self) -> None:
        """Stop the background cleanup loop."""
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
            self._cleanup_task = None

    async def shutdown(self) -> int:
        """Stop every session and the cleanup loop.

        Sessions are stopped concurrently, because stopping one is seconds of
        waiting for the process inside to die and they do not wait on each
        other: sequentially, a full pool turned a shutdown into minutes, and
        an orchestrator that loses patience kills the process mid-teardown.

        Returns:
            Number of sessions that were stopped.
        """
        self.stop_cleanup_loop()
        # A start under way registers its sandbox when it finishes; stopped
        # before then, that sandbox would outlive the shutdown.
        if self._opening:
            await asyncio.gather(*self._opening, return_exceptions=True)

        session_ids = list(self._sessions)
        # `return_exceptions`, so one uncooperative sandbox cannot leave the
        # rest of the pool running — a shutdown has no later attempt.
        outcomes = await asyncio.gather(
            *(self.release(session_id) for session_id in session_ids),
            return_exceptions=True,
        )
        for session_id, outcome in zip(session_ids, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                _logger.warning(
                    "Session %s did not stop cleanly during shutdown: %s", session_id, outcome
                )
        return len(session_ids)

    def __contains__(self, session_id: str) -> bool:
        return session_id in self._sessions

    def __len__(self) -> int:
        return len(self._sessions)


async def alive_of(sandbox: Any) -> bool:
    """Whether a sandbox reports itself alive, for a sync or async sandbox.

    An async sandbox's `is_alive()` returns a coroutine, and a coroutine object
    is truthy — so a caller that only checked the return value would treat a
    dead sandbox as alive for the rest of the process's life.

    A sync one is asked on a worker thread. `DockerSandbox.is_alive` reloads the
    container once its cached answer expires, a daemon round trip that held the
    event loop - and every other session on it - for as long as Docker took.
    """
    probe = sandbox.is_alive
    if inspect.iscoroutinefunction(probe):
        return bool(await probe())
    alive = await asyncio.to_thread(probe)
    if inspect.isawaitable(alive):
        alive = await alive
    return bool(alive)


def last_activity_of(sandbox: Any, default: float) -> float:
    """When the sandbox was last used, or `default` when it does not track it."""
    for attr in ("last_activity", LEGACY_ACTIVITY_ATTR):
        value = getattr(sandbox, attr, None)
        if isinstance(value, (int, float)):
            return float(value)
    return default


def _record_activity(sandbox: Any) -> None:
    """Mark the sandbox as just used, so idle cleanup skips it."""
    touch = getattr(sandbox, "touch", None)
    if callable(touch):
        touch()
    elif hasattr(sandbox, LEGACY_ACTIVITY_ATTR):
        setattr(sandbox, LEGACY_ACTIVITY_ATTR, time.time())
