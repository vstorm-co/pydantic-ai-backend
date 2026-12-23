"""sandboxd — an HTTP service that owns Docker and rents out sandboxes.

Run this next to the Docker socket and give agents its sessions as workspaces
with :class:`~pydantic_ai_backends.workspaces.SandboxdWorkspace`. The application never needs
Docker access, which is the whole point: a containerised app that mounted the
socket to start sandboxes would be handing itself host root.

Security model
--------------
A process that can talk to the Docker daemon can start a privileged container
that bind-mounts `/`, so it is root-equivalent on the host. This service is
therefore the most sensitive process in the deployment, and:

- **Clients choose nothing about the container.** Image, mounts, network mode
  and every resource ceiling come from :class:`SandboxdConfig`. A request
  carries at most a runtime *alias*, validated against the allowlist.
- **Session ids are pattern-checked** (:data:`~.wire.SESSION_ID_PATTERN`) before
  reaching a path or a container, so they cannot traverse directories.
- **Each session gets its own token**, so one tenant cannot reach another's
  sandbox. The service token is the only one that may open or enumerate
  sessions.
- Bind it to a private network. It has no TLS and no rate limiting of its own.

Example:
    ```python
    from pydantic_ai_backends.remote.server import SandboxdConfig, create_app

    app = create_app(
        SandboxdConfig(
            token="...",
            runtimes={"python": "python:3.12-slim"},
            mem_limit="1g",
            cpus=2.0,
        )
    )
    ```
"""

from __future__ import annotations

import asyncio
import base64
import functools
import inspect
import logging
import os
import re
import secrets
import shlex
import shutil
import stat
import time
import uuid
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Annotated, Any, TypeVar

import anyio
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response

from pydantic_ai_backends._limits import MAX_RUN_OUTPUT_BYTES
from pydantic_ai_backends.backends.docker._image import buildkit_available
from pydantic_ai_backends.backends.docker.runtimes import get_runtime
from pydantic_ai_backends.backends.docker.session import (
    ConfirmedStop,
    SessionLimitExceeded,
    SessionManager,
    alive_of,
    last_activity_of,
)
from pydantic_ai_backends.protocol import CommandRunner, SandboxUnavailableError
from pydantic_ai_backends.remote import _hostfs as hostfs
from pydantic_ai_backends.remote import wire
from pydantic_ai_backends.remote._filesystem import (
    MOUNT_PATH,
    STATE_DIRECTORY,
    FilesystemMountBroker,
    FilesystemMountError,
)
from pydantic_ai_backends.remote._previews import Previews
from pydantic_ai_backends.remote._storage_owner import StorageOwner
from pydantic_ai_backends.remote._workspace import (
    WorkspacePathError,
    list_workspace,
    read_workspace,
    read_workspace_bytes,
    relative_request_path,
    walk_workspace,
    workspace_root_for,
)
from pydantic_ai_backends.types import RuntimeConfig, SandboxUsage

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator


_logger = logging.getLogger(__name__)

_T = TypeVar("_T")

SandboxBuilder = Callable[[str, "SandboxRuntime"], Any]
"""Builds a sandbox for the service: `(session_id, runtime) -> sandbox`."""


@dataclass(frozen=True, slots=True)
class SandboxRuntime:
    """One entry in the service's runtime allowlist.

    A client names the *alias* this is registered under and nothing else, so
    everything here is the operator's decision. Give it either a ready-made
    `image`, or a `runtime` whose packages are built into an image on first use.

    The ceilings are per runtime, because they are not one number for a whole
    service: a notebook-style data runtime needs several gigabytes where a plain
    shell needs a few hundred megabytes, and forcing one value on both either
    starves the first or over-commits the host for the second. A ceiling left
    `None` takes the service-wide default from :class:`SandboxdConfig`, which is
    a *default* rather than a maximum — a runtime may name more.

    Attributes:
        image: Ready-made image, started as-is.
        runtime: `RuntimeConfig` (or the name of a built-in one) whose packages
            are installed into an image the first time this runtime is used.
            Later sessions hit the build cache.
        description: What this environment is for, shown in the dashboard.
        mem_limit: Memory ceiling in Docker syntax, e.g. `"2g"`.
        memswap_limit: Ceiling on memory and swap combined. `None` pins it to
            `mem_limit`, denying the sandbox swap. Only worth raising on a host
            whose swap is `zram`, where the pages stay in compressed RAM and the
            alternative to a little swapping is an OOM kill.
        cpus: Hard CPU ceiling in cores. A sandbox never exceeds it — and so
            cannot use cores that are idle.
        cpu_shares: Relative CPU weight, which applies only under contention. On
            a small host this is usually the better knob: one active sandbox may
            take the whole machine, and several are still divided fairly.
        pids_limit: Process ceiling.
        network_mode: Docker network mode. Naming anything but `"none"` here is
            how one runtime is allowed the network while others are not.
        oci_runtime: Low-level runtime the daemon starts this runtime's
            containers with — `"runsc"` for gVisor, `"kata"` for a microVM per
            container. Unlike the ceilings above this changes the *isolation
            boundary*, and it is per runtime for the same reason they are: the
            runtime that installs arbitrary packages off the network is the one
            worth paying gVisor's I/O overhead for, while a plain shell is not.
            Must be registered with the daemon; `None` takes its default.
        home_path: Operator-known home for a custom desktop image, required
            when enabling persistent desktop home for that image. Restricted
            to `/root` or a path below `/home`; never supplied by a client.
    """

    image: str | None = None
    runtime: RuntimeConfig | str | None = None
    description: str = ""
    mem_limit: str | None = None
    memswap_limit: str | None = None
    cpus: float | None = None
    cpu_shares: int | None = None
    pids_limit: int | None = None
    network_mode: str | None = None
    oci_runtime: str | None = None
    home_path: str | None = None

    def __post_init__(self) -> None:
        if self.home_path is not None:
            home = PurePosixPath(self.home_path)
            if (
                not home.is_absolute()
                or ".." in home.parts
                or not (
                    home == PurePosixPath("/root")
                    or (len(home.parts) >= 3 and home.parts[1] == "home")
                )
            ):
                raise ValueError("home_path must be /root or an absolute path below /home")
        if (self.image is None) == (self.runtime is None):
            raise ValueError("A SandboxRuntime needs exactly one of image or runtime")

    @property
    def builds(self) -> bool:
        """Whether first use builds an image rather than pulling a ready one."""
        return self.runtime is not None

    def resolved_runtime(self) -> RuntimeConfig | None:
        """The `RuntimeConfig` this entry builds, looked up when named."""
        if self.runtime is None:
            return None
        if isinstance(self.runtime, str):
            return get_runtime(self.runtime)
        return self.runtime

    def describes(self) -> str:
        """Human-readable summary of what will run, for the policy view."""
        if self.description:
            return self.description
        built = self.resolved_runtime()
        if built is not None:
            return built.description or f"built from {built.base_image or built.image}"
        return self.image or ""

    def image_label(self) -> str:
        """The image, or what it is built from when there is not one yet."""
        if self.image is not None:
            return self.image
        built = self.resolved_runtime()
        assert built is not None
        return built.image or f"{built.base_image} + {len(built.packages)} package(s)"


def _as_runtime(entry: str | SandboxRuntime) -> SandboxRuntime:
    """Accept a bare image string wherever a runtime entry is expected."""
    return SandboxRuntime(image=entry) if isinstance(entry, str) else entry


DEFAULT_RUNTIMES: dict[str, SandboxRuntime] = {
    "coding": SandboxRuntime(
        runtime="coding",
        # Needs the network for the reason it exists: an agent working on code
        # installs what the project declares.
        network_mode="bridge",
    ),
    "python": SandboxRuntime(
        image="python:3.12-slim",
        description="Python 3.12, standard library only",
    ),
    "node": SandboxRuntime(
        image="node:24-slim",
        description="Node.js 24, no extra packages",
    ),
}
"""What a service allows when its operator names nothing.

No ceilings of their own, because a default that raised them would size the host
on the operator's behalf. Richer catalogues are opt-in — see
:data:`SUGGESTED_RUNTIMES`.

`coding` is the exception to "nothing here builds an image", and it is the
default because a sandbox for an agent working on code without `git` is not one.
Measured at 99.7 MB and eleven seconds to build; `prewarm` — on by default —
does it as the service starts rather than inside somebody's first request. A
host that cannot reach a Debian mirror will fail to build it, which `prewarm`
logs and skips; `python` and `node` stay here as ready-made fallbacks for
exactly that case.
"""

SUGGESTED_RUNTIMES: dict[str, SandboxRuntime] = {
    "coding": SandboxRuntime(
        runtime="coding",
        mem_limit="1g",
        cpus=2.0,
        network_mode="bridge",
    ),
    "polyglot": SandboxRuntime(
        runtime="polyglot",
        # The generalist: an agent that writes a script, a page and a stylesheet,
        # fetches something and installs what it is missing. Needs the network for
        # exactly that, which is why it is the entry to read before enabling.
        mem_limit="1g",
        cpus=2.0,
        network_mode="bridge",
    ),
    "python": SandboxRuntime(
        image="python:3.12-slim",
        description="Python 3.12, standard library only",
        mem_limit="1g",
        cpus=1.0,
    ),
    "python-analytics": SandboxRuntime(
        runtime="python-analytics",
        # DuckDB and Polars stream rather than materialise, so the ceiling is
        # sized for the task. Measured: a groupby over a 188 MB CSV peaks at
        # 312 MB here where pandas needs over 570 MB for the same answer.
        mem_limit="1g",
        cpus=2.0,
    ),
    "python-datascience": SandboxRuntime(
        runtime="python-datascience",
        # Four gigabytes is pandas' appetite, not the task's: it materialises the
        # whole frame and copies freely, so the same CSV that analytics handles in
        # 312 MB is killed here under anything less than about 600 MB. Kept
        # because most model-written code reaches for pandas first.
        mem_limit="4g",
        cpus=2.0,
    ),
    "python-documents": SandboxRuntime(
        runtime="python-documents",
        mem_limit="2g",
    ),
    "python-scraping": SandboxRuntime(
        runtime="python-scraping",
        mem_limit="1g",
        network_mode="bridge",
    ),
    "node": SandboxRuntime(
        image="node:24-slim",
        description="Node.js 24, no extra packages",
        mem_limit="1g",
    ),
    "node-typescript": SandboxRuntime(
        runtime="node-typescript",
        mem_limit="2g",
    ),
    "go": SandboxRuntime(runtime="go", mem_limit="2g", cpus=2.0),
    "rust": SandboxRuntime(runtime="rust", mem_limit="4g", cpus=2.0),
}
"""A fuller catalogue an operator can adopt or copy from.

Not the default, because each entry is a commitment the operator makes on their
own host: `python-datascience` builds an image on first use and is given four
gigabytes, and `python-scraping` is the one runtime here allowed the network,
which is exactly the sort of decision that should be read before it is enabled.

```python
SandboxdConfig(token=..., runtimes=SUGGESTED_RUNTIMES, default_runtime="python")
```
"""

_UNAUTHORIZED = "Invalid or missing sandbox token"


def _token_matches(supplied: str, expected: str) -> bool:
    """Compare two tokens in constant time, whatever bytes the header carried.

    Header values reach a handler latin-1 decoded, so a client is free to send a
    byte over 127 — and `secrets.compare_digest` refuses a `str` that is not
    ASCII outright rather than returning `False`. Comparing the encoded forms
    keeps a malformed token a 401 instead of an unauthenticated 500.
    """
    return secrets.compare_digest(
        supplied.encode("utf-8", "surrogateescape"), expected.encode("utf-8")
    )


_CONTAINER_PREFIX = "sandboxd-"
"""Name prefix every persisted sandbox container carries, so a sweep can find
them without a record of its own — after a restart, Docker is the only source."""

_UI_FILE = Path(__file__).parent / "ui" / "index.html"
"""The bundled dashboard — one self-contained file, no build step, no CDN."""


@functools.cache
def _ui_html() -> str:
    """The dashboard's markup, read from disk once rather than per request."""
    return _UI_FILE.read_text(encoding="utf-8")


@dataclass(slots=True)
class SandboxdConfig:
    """Everything the service decides on a client's behalf.

    Attributes:
        token: Service token. Required to open, list or inspect any session.
        runtimes: Allowlist mapping a client-visible alias to what may run
            under it — a bare image string, or a :class:`SandboxRuntime` carrying
            its own ceilings and, if it needs them, packages to build in. A
            request naming anything else is rejected; this is what stops a client
            from running an image of its choosing.
        default_runtime: Alias used when a request names none. Empty — the
            default — takes the first entry in `runtimes`, so the shipped
            allowlist defaults to `coding` while an operator who supplies their
            own gets whichever they listed first. Naming a specific alias here
            still wins; what it no longer does is force every custom allowlist
            to contain a particular key.
        max_sessions: Ceiling on *resident sandboxes* across the service, or
            `None` for no ceiling. Together with the largest per-runtime memory
            ceiling this is what bounds the worst case an operator has to size
            the host for, so `None` is for hosts where something else does the
            bounding. It does not bound how many sessions may exist — see
            `max_open_sessions`.
        max_open_sessions: Ceiling on sessions that *exist*, resident or
            hibernated, or `None` for no ceiling. A hibernated session costs
            disk and a few kilobytes of bookkeeping rather than memory, so this
            number is properly much larger than `max_sessions` — that gap is the
            difference between the sessions a host can carry and the ones it can
            run at once. Only meaningful with `evict_idle_after`, which is what
            demotes a session to hibernated in the first place.
        evict_idle_after: Seconds of inactivity after which a session at the
            ceiling may be hibernated to make room for a new one, instead of the
            new one being refused with `429`. This is what turns `max_sessions`
            from a hard cap on how many sessions may *exist* into a working-set
            size: the hibernated session keeps its token, its event log and its
            files, and its next request wakes it where it left off. `None`
            refuses instead of evicting. Requires `workspace_root` — hibernating
            a session whose files live only in its container would discard them
            silently, which is not a trade a config should make quietly.
        max_sessions_per_tenant: Ceiling on simultaneous sessions carrying one
            `tenant` label. Without it, one tenant of the calling application can
            occupy the whole pool and every other tenant gets `429`.
        mem_limit: Default memory ceiling per sandbox, in Docker syntax. A
            runtime naming its own overrides this, upwards or downwards.
        memswap_limit: Default ceiling on memory and swap combined. `None` pins
            it to `mem_limit`, so a sandbox at its ceiling is killed rather than
            allowed to swap — which is right when swap is a disk, because one
            swapping sandbox slows every other one on the host.

            Raise it only where swap is `zram`. There the pages stay in RAM
            compressed at roughly 3:1, so a sandbox briefly over its ceiling
            costs CPU instead of the whole host's responsiveness, and on a small
            box that trade is what turns an OOM kill into a slow command.
        cpus: Default hard CPU ceiling per sandbox, in cores. `None` leaves
            sandboxes free to use whatever is idle, bounded only by `cpu_shares`.
        cpu_shares: Default relative CPU weight, applied only under contention.
            Preferable to a hard `cpus` on a small host, where capping each
            sandbox to one core leaves the others unused while a single agent
            waits.
        tmpfs_size: Size of an in-memory `/tmp` given to every sandbox, in Docker
            syntax. Scratch writes then never reach the container's write layer,
            which is both faster and the difference between a busy sandbox
            growing on disk and not. `None` leaves `/tmp` on the overlay.

            Sized against `mem_limit` rather than on top of it, because tmpfs
            pages are charged to the container's own memory cgroup — so this is
            memory taken away from the workload, and worth keeping small when
            many sessions are open at once.
        pids_limit: Default process ceiling per sandbox.
        network_mode: Default Docker network mode. `"none"` because a service
            handing sandboxes to untrusted code should not give them the network
            unless that is a deliberate choice, per runtime or service-wide.
        oci_runtime: Default low-level runtime for every sandbox, overridable per
            runtime. `None` takes the daemon's default — which is the right
            default for us to ship, because naming a runtime the host has not
            registered turns every session into a `502`. Set it to `"runsc"` once
            gVisor is installed to put every sandbox behind a userspace syscall
            layer; `crun` belongs in the daemon's own config instead, since it is
            a faster `runc` rather than a different isolation model.
        work_dir: Working directory inside every sandbox. Applied to built
            runtimes as well, overriding whatever their `RuntimeConfig` says, so
            that one directory is where the workspace volume is mounted, what
            the archive endpoints read, and what a client's paths resolve
            against. Three places disagreeing about it is how files go missing.
        workspace_root: Host directory backing each sandbox's work directory, as
            `{workspace_root}/{session_id}/workspace`. Without it a sandbox's
            files live only in the container's write layer, so idle reaping
            destroys them — which a session spanning several runs will notice.
            Session ids are pattern-checked before they reach here, so one
            cannot traverse out of this root.
        prewarm: Pull and build the whole allowlist in the background at
            startup. Without it the first session on a built runtime pays for the
            image build — a measured ten seconds and upwards — and pays it in the
            middle of somebody's request. Only applies to the default Docker
            builder, since nothing else knows how to warm a custom one.
        persist_containers: Give each sandbox a stable container name, so a
            reaped session keeps its filesystem and the next attach restarts the
            same container. `workspace_root` alone preserves only the work
            directory — packages installed with `pip` or `apt` live in the
            container's write layer, and an agent that reinstalls them after
            every idle timeout is not working in "the same" machine. The cost is
            that stopped containers accumulate until a session is closed with
            `purge`, so this is off by default.
        persist_desktop_home: Persist desktop application settings and user
            files outside the container write layer. Requires `workspace_root`;
            mounts a private sibling home directory, outside workspace archives.
            Built-in desktops infer their home; custom images name `home_path`.
        idle_timeout: Seconds of inactivity before a session is reaped.
        cleanup_interval: Seconds between reaping passes.
        workspace_ttl: Seconds an unused workspace directory is kept before it is
            swept, timed from when its session was last opened. `None` — the
            default — keeps a session's **files** for ever, which is usually what
            an agent's user expects: the notes and scripts are the work. Set it
            only where a retention policy says otherwise. Only meaningful with
            `workspace_root`.
        container_ttl: Seconds a *stopped* persisted container is kept before it
            is removed, timed from when it stopped. This reclaims what a session
            installed inside its container — the build, the wheels, the
            `node_modules` — while leaving its workspace untouched, so the files
            survive and only the rebuildable part goes. `None` keeps them.
            Only meaningful with `persist_containers`.
        sandbox_uid: Run every built runtime's sandbox as this unprivileged
            user instead of root, and give each session's workspace to it.
            `None` — the default — keeps the current behaviour, where a sandbox
            runs as root.

            Worth turning on. A container escape starts from whoever the
            container runs as, and every file an agent writes into its
            bind-mounted workspace is owned by that user on the host — as root,
            a `sandboxd` running unprivileged cannot clean up after its own
            sessions. The image is built around the uid: a real account, a home
            directory, and a virtualenv it owns first on `PATH`, without which
            an agent's `pip install` fails and `uv` — having no `--user` mode —
            fails with no way forward.

            Two things it asks of the deployment. The service must be able to
            `chown` each session's workspace to this uid, which means either
            running with the privilege or running *as* that uid so the
            directories are created owned by it; a service that can do neither
            is told so when the session opens rather than handing an agent a
            workspace it cannot write to. And ready-made runtimes are left as
            root, since an image nobody built for this has no such user and no
            virtualenv, so an agent inside one could install nothing.
        max_read_bytes: Largest single file a client may read out of a sandbox.
        execute_timeout: Hard ceiling applied to every command, so one client
            cannot occupy a worker indefinitely.
        max_workers: Threads dedicated to blocking sandbox calls. Sandbox
            commands are long, so this pool is kept separate from asyncio's
            shared default one.
        max_running_commands: Commands that may run at once across every
            session. Each running command holds a thread for as long as it runs,
            reading its output, and the thread pool behind them defaulted to 40:
            the forty-first command - an `ls`, in somebody else's session - waited
            for one of them to finish.
        native_files: Serve a session's file operations from its directory on
            the host instead of a command in its container, where the service
            keeps workspaces on disk. A read or a write is then a millisecond
            rather than one or more `docker exec`s. Writes are native only when
            the sandbox runs as this service's own user or as root, or the files
            the service created would not be the sandbox's to change.
        previews_enabled: Allow authenticated dev-server previews. Off by default.
        preview_runtimes: Eligible Docker runtime aliases. Defaults to workbench.
        preview_ports: Loopback ports a preview may register.
        ui_enabled: Serve the bundled dashboard at `/ui`. Off by default: the
            page asks a human for the service token, and that token can start
            containers on the host, so it belongs on localhost or a private
            network and never on a public listener. The HTTP API is unaffected
            either way.
    """

    token: str
    runtimes: Mapping[str, str | SandboxRuntime] = field(
        default_factory=lambda: dict(DEFAULT_RUNTIMES)
    )
    default_runtime: str = ""
    max_sessions: int | None = 20
    max_open_sessions: int | None = None
    max_sessions_per_tenant: int | None = None
    evict_idle_after: int | None = None
    mem_limit: str | None = "1g"
    memswap_limit: str | None = None
    cpus: float | None = 2.0
    cpu_shares: int | None = None
    pids_limit: int | None = 512
    tmpfs_size: str | None = "64m"
    network_mode: str | None = "none"
    oci_runtime: str | None = None
    work_dir: str = "/workspace"
    workspace_root: str | None = None
    persist_containers: bool = False
    persist_desktop_home: bool = False
    persist_browser_profiles: bool = False
    prewarm: bool = True
    idle_timeout: int = 1800
    interactive_idle_timeout: int = 900
    interactive_max_lifetime: int = 3600
    max_interactive_environments: int = 100
    cleanup_interval: int = 300
    workspace_ttl: int | None = None
    container_ttl: int | None = None
    sandbox_uid: int | None = None
    max_read_bytes: int = 8 * 1024 * 1024
    execute_timeout: int = 300
    max_workers: int = 32
    max_running_commands: int = 256
    native_files: bool = True
    ui_enabled: bool = False
    previews_enabled: bool = False
    preview_runtimes: tuple[str, ...] = ("workbench",)
    preview_ports: tuple[int, ...] = (3000, 5173, 8000)
    # Both operator-owned settings enable the optional additional /project mount.
    filesystem_gateway_url: str | None = None
    filesystem_export_image: str | None = None
    filesystem_ca_bundle: str | None = None
    policy_overrides: str | None = None
    """JSON file holding a `PolicyUpdate`, re-read while the service runs.

    The alternative to `PUT /policy` for a deployment that would rather not expose
    a write endpoint. Both go through the same validation and write the same live
    configuration, so neither can put the service in a state the other cannot
    describe. `None` disables it, which is the default.
    """

    def __post_init__(self) -> None:
        for name in (
            "interactive_idle_timeout",
            "interactive_max_lifetime",
            "max_interactive_environments",
        ):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self._validate_previews()
        self._validate_desktop_home()
        if self.persist_browser_profiles and self.workspace_root is None:
            raise ValueError("Persistent browser profiles require workspace_root")
        if bool(self.filesystem_gateway_url) != bool(self.filesystem_export_image):
            raise ValueError(
                "filesystem_gateway_url and filesystem_export_image must be configured together"
            )
        if self.filesystem_ca_bundle is not None and not self.filesystem_gateway_url:
            raise ValueError("filesystem_ca_bundle requires an enabled filesystem gateway")
        if self.filesystem_gateway_url and not self.persist_containers:
            raise ValueError(
                "Live filesystem mounts require persist_containers to preserve stopped sessions"
            )
        if self.filesystem_gateway_url and self.workspace_root is None:
            raise ValueError(
                "Live filesystem mounts require workspace_root for durable binding metadata"
            )
        if self.filesystem_gateway_url and (
            self.work_dir == MOUNT_PATH or self.work_dir.startswith(f"{MOUNT_PATH}/")
        ):
            raise ValueError("The agent work_dir must be outside the additional /project mount")
        if not self.token:
            raise ValueError("SandboxdConfig.token must not be empty")
        if not self.runtimes:
            raise ValueError("SandboxdConfig.runtimes must allow at least one image")
        if not self.default_runtime:
            self.default_runtime = next(iter(self.runtimes))

        if self.default_runtime not in self.runtimes:
            raise ValueError(
                f"default_runtime {self.default_runtime!r} is not in runtimes "
                f"({', '.join(sorted(self.runtimes))})"
            )
        if self.evict_idle_after is not None and self.workspace_root is None:
            raise ValueError(
                "evict_idle_after needs workspace_root: hibernating a session whose "
                "files live only in its container would discard them silently"
            )
        if (
            self.max_open_sessions is not None
            and self.max_sessions is not None
            and self.max_open_sessions < self.max_sessions
        ):
            raise ValueError(
                f"max_open_sessions ({self.max_open_sessions}) is below max_sessions "
                f"({self.max_sessions}): a session has to exist to be resident"
            )

    def _validate_previews(self) -> None:
        if not self.preview_ports or any(
            type(p) is not int or not 1 <= p <= 65535 for p in self.preview_ports
        ):
            raise ValueError("preview_ports must contain TCP ports from 1 to 65535")
        if self.previews_enabled:
            for alias in self.preview_runtimes:
                if alias in self.runtimes:
                    mode = self.limits_for(_as_runtime(self.runtimes[alias]))["network_mode"]
                    if mode == "host" or (mode and mode.startswith("container:")):
                        raise ValueError("Previews require a private network namespace")

    def _validate_desktop_home(self) -> None:
        if self.persist_desktop_home and self.workspace_root is None:
            raise ValueError("Persistent desktop home requires workspace_root")
        if self.persist_desktop_home and "desktop" in self.runtimes:
            desktop_entry = _as_runtime(self.runtimes["desktop"])
            if desktop_entry.resolved_runtime() is None and desktop_entry.home_path is None:
                raise ValueError("Custom desktop images require an explicit home_path")

    def resolve_runtime(self, alias: str | None) -> tuple[str, SandboxRuntime]:
        """Resolve a client-supplied alias to an allowed runtime.

        Args:
            alias: Runtime alias from the request, or `None` for the default.

        Returns:
            The `(alias, runtime)` pair to use.

        Raises:
            KeyError: If the alias is not on the allowlist.
        """
        chosen = alias or self.default_runtime
        return chosen, _as_runtime(self.runtimes[chosen])

    def limits_for(self, runtime: SandboxRuntime) -> dict[str, Any]:
        """The ceilings one runtime actually runs under.

        Its own values where it names them, the service defaults otherwise.
        """
        return {
            "mem_limit": runtime.mem_limit if runtime.mem_limit is not None else self.mem_limit,
            "memswap_limit": (
                runtime.memswap_limit if runtime.memswap_limit is not None else self.memswap_limit
            ),
            "cpus": runtime.cpus if runtime.cpus is not None else self.cpus,
            "cpu_shares": (
                runtime.cpu_shares if runtime.cpu_shares is not None else self.cpu_shares
            ),
            "pids_limit": (
                runtime.pids_limit if runtime.pids_limit is not None else self.pids_limit
            ),
            "network_mode": (
                runtime.network_mode if runtime.network_mode is not None else self.network_mode
            ),
            "oci_runtime": (
                runtime.oci_runtime if runtime.oci_runtime is not None else self.oci_runtime
            ),
        }


POLICY_SCALARS: tuple[str, ...] = (
    "max_sessions",
    "max_open_sessions",
    "max_sessions_per_tenant",
    "evict_idle_after",
    "idle_timeout",
    "execute_timeout",
    "max_read_bytes",
    "workspace_ttl",
    "container_ttl",
    "mem_limit",
    "memswap_limit",
    "cpus",
    "cpu_shares",
    "pids_limit",
    "tmpfs_size",
)
"""Service-wide fields `PolicyUpdate` may write, and the only ones.

Listed here rather than derived from the model's fields, so that adding a field
to `PolicyUpdate` is a deliberate act in two places. The model is a wire shape
somebody could widen without thinking about what it lets a caller reach; this is
the list that decides what actually gets written, and `test_policy_updates.py`
fails if the two drift.
"""


class PolicyUpdateError(ValueError):
    """A policy update named something that does not exist, or may not change.

    A `ValueError` because both the endpoint and the file watcher raise it, and
    only one of them has an HTTP response to put it in.
    """


def apply_policy_update(config: SandboxdConfig, update: wire.PolicyUpdate) -> list[str]:
    """Write an update onto the live configuration, and say what changed.

    **One function for both entrances.** The endpoint and the overrides file are
    two ways to ask for the same thing, and two code paths applying the same
    update would eventually disagree about what is in force. So there is one
    place that writes, one place that validates, and one definition of what may
    be written.

    Takes effect without a restart because the sandbox builder reads these fields
    when it builds a sandbox rather than capturing them at startup. Sandboxes
    *already resident* keep the ceilings they were created with — Docker sets them
    on the container, and this does not reach in and change one. Worth knowing
    rather than discovering: lowering a memory ceiling applies to the next
    sandbox, not to the one currently using too much.

    Args:
        config: The live configuration, mutated in place.
        update: What to change. Absent fields are left alone.

    Returns:
        The names of the fields that actually changed, for the caller to log.
        Empty when the update asked for nothing new, which is not an error.

    Raises:
        PolicyUpdateError: If `default_runtime` or a `runtimes` key names an alias
            the allowlist does not hold. Refused rather than created: an alias
            that does not exist has no image, and inventing one here is exactly
            the door this endpoint is not.
    """
    named = update.model_dump(exclude_unset=True)
    changed: list[str] = []

    if "default_runtime" in named:
        alias = update.default_runtime
        if alias not in config.runtimes:
            raise PolicyUpdateError(
                f"Unknown runtime '{alias}'. The default has to be one of: "
                f"{', '.join(sorted(config.runtimes)) or '(none allowed)'}"
            )
        if config.default_runtime != alias:
            config.default_runtime = alias or ""
            changed.append("default_runtime")

    for name in POLICY_SCALARS:
        if name not in named:
            continue
        value = getattr(update, name)
        if getattr(config, name) != value:
            setattr(config, name, value)
            changed.append(name)

    replaced: dict[str, str | SandboxRuntime] = {}
    for alias, limits in (update.runtimes or {}).items():
        if alias not in config.runtimes:
            raise PolicyUpdateError(
                f"Unknown runtime '{alias}'. Ceilings can be changed for an allowed "
                "runtime; a new one is a deployment change, because it names an image."
            )
        runtime = _as_runtime(config.runtimes[alias])
        wanted = {
            name: value
            for name, value in limits.model_dump(exclude_unset=True).items()
            if getattr(runtime, name) != value
        }
        if not wanted:
            continue
        # `replace`, because `SandboxRuntime` is frozen - which is the right shape
        # for a thing an allowlist holds.
        replaced[alias] = replace(runtime, **wanted)
        changed.extend(f"runtimes.{alias}.{name}" for name in wanted)

    if replaced:
        # A whole new mapping rather than writes into the old one. `runtimes` is
        # declared `Mapping` deliberately - an allowlist is not a thing to mutate -
        # and swapping it means a reader that already holds one sees a consistent
        # snapshot instead of a half-applied update. It is also what carries a
        # change to an alias stored as a bare image string, which `_as_runtime`
        # turned into a fresh object nothing else would ever have seen.
        config.runtimes = {**config.runtimes, **replaced}

    return changed


def load_policy_overrides(config: SandboxdConfig, path: Path) -> list[str]:
    """Apply the overrides file onto the live configuration, if it is there.

    The second way in, for a deployment that would rather not expose a write
    endpoint at all. It reaches `apply_policy_update` — the same validation, the
    same writable set, the same refusal for an alias that does not exist — so the
    two entrances cannot drift into disagreeing about what is in force.

    An absent file is not an error: it is the normal state, and the setting exists
    so an operator *can* drop one in later without restarting.

    Args:
        config: The live configuration, mutated in place.
        path: JSON file holding a :class:`wire.PolicyUpdate`.

    Returns:
        The names of the fields that changed. Empty when the file is absent, holds
        nothing new, or could not be read — the last of those is logged.

    Raises:
        Nothing. A malformed file must not be able to stop a running service or
        prevent one from starting: an operator who mistypes a ceiling should get a
        log line and the previous value, not a daemon that will not boot and takes
        every resident sandbox with it.
    """
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return []
    except OSError as exc:
        _logger.warning("Could not read the policy overrides at %s: %s", path, exc)
        return []

    try:
        update = wire.PolicyUpdate.model_validate_json(raw)
    except ValueError as exc:
        _logger.warning("Ignoring the policy overrides at %s: %s", path, exc)
        return []

    try:
        changed = apply_policy_update(config, update)
    except PolicyUpdateError as exc:
        _logger.warning("Ignoring the policy overrides at %s: %s", path, exc)
        return []

    if changed:
        _logger.info("Policy overrides from %s applied: %s", path, ", ".join(changed))
    return changed


class PolicyOverridesWatcher:
    """Re-reads the overrides file when its modification time moves.

    Polling its `stat` rather than watching the filesystem, deliberately: it is one
    `stat` per interval against a dependency-free implementation, and the
    alternatives (`inotify`, `watchdog`) buy sub-second latency for a file an
    operator edits by hand. The service already runs a cleanup loop on a timer, so
    there is a place for this to live and nothing new to shut down.

    A file that has been deleted since it was last read is left alone rather than
    reverted. Reverting would mean remembering the environment's values and putting
    them back, which is a second source of truth — and the honest reading of a
    deleted overrides file is "stop overriding from here", which is a restart.
    """

    def __init__(self, config: SandboxdConfig, path: Path) -> None:
        self._config = config
        self._path = path
        self._seen: float | None = None

    def poll(self) -> list[str]:
        """Apply the file if it has changed since the last look."""
        try:
            stamp = self._path.stat().st_mtime
        except OSError:
            return []
        if stamp == self._seen:
            return []
        self._seen = stamp
        return load_policy_overrides(self._config, self._path)


_EVENT_HISTORY = 200
"""Activity entries kept per session, so a long-running one cannot grow the
service's memory without limit."""

_TARGET_MAX_CHARS = 200
"""Commands and paths are recorded for context, not archived verbatim."""

USAGE_CACHE_SECONDS = 5.0
"""How long a resource sample is served before the daemon is asked again.

Docker's stats endpoint waits for a second sample to compute a CPU delta, so one
call costs **over a second** — measured at 1–2s. A dashboard polling every few
seconds cannot pay that per sandbox per poll, and a slightly stale number is
exactly what a dashboard wants anyway.
"""


@dataclass(slots=True)
class _Session:
    """Service-side bookkeeping for one session.

    Outlives the session's sandbox. A session evicted to make room keeps this
    record — its token, its runtime and its event log — while its container is
    stopped, so the caller comes back to the same session rather than being told
    it no longer exists.
    """

    runtime: str
    token: str
    created_at: float
    tenant: str | None = None
    events: deque[wire.SessionEvent] = field(default_factory=lambda: deque(maxlen=_EVENT_HISTORY))
    next_seq: int = 1
    hibernated_at: float | None = None
    """When the sandbox was stopped to free a slot, or `None` while resident."""


@dataclass(slots=True)
class _Pending:
    """An id claimed for a session, from the request that claimed it onwards.

    Outlives the open itself: `_new_sandbox` reads the runtime again every time a
    dead container is healed, so this lives as long as the session does. Which is
    what makes it usable as the reservation too — an id present here is either
    open or being opened, and either way it is taken.
    """

    runtime: SandboxRuntime
    tenant: str | None
    started: bool = False
    """Whether a sandbox has been built for the session, so the next one heals it."""


@dataclass(slots=True)
class _Outcome:
    """Mutable result slot filled in by an operation being observed."""

    ok: bool = False
    detail: str = ""


def _writes_as_service(user: str) -> bool:
    """Whether a container running as Docker's `user` can change what this service writes."""
    uid = user.partition(":")[0]
    if uid in ("", "root", "0"):
        return True
    return uid.isdigit() and int(uid) == os.geteuid()


def _session_runtime(config: SandboxdConfig, runtime: SandboxRuntime) -> RuntimeConfig | None:
    """The runtime a session of `runtime` builds and runs, after the service's overrides.

    One function for the session and for `prepare_runtimes`, because an image's
    tag hashes the whole configuration: preparing one that differs in any field
    - the sandbox user, say - builds an image no session asks for, and the first
    session builds its own anyway (AUD-1019-08).

    One work directory service-wide: it is where the workspace volume is mounted
    and what the archive endpoints read, so a runtime's own `work_dir` is
    overridden rather than allowed to disagree. A ready-made image was not built
    around the sandbox user and has no virtualenv it owns, so running it
    unprivileged would leave an agent unable to install anything; only built
    runtimes take the uid.
    """
    built = runtime.resolved_runtime()
    if built is None:
        return None
    overrides: dict[str, Any] = {"work_dir": config.work_dir}
    if config.sandbox_uid is not None:
        overrides["run_as_uid"] = config.sandbox_uid
    return built.model_copy(update=overrides)


def _default_builder(
    config: SandboxdConfig,
    *,
    reattach_only: bool = False,
    filesystem_volume: Callable[[str], str | None] | None = None,
) -> SandboxBuilder:
    """Build the Docker-backed sandbox factory described by `config`.

    With `reattach_only` the sandboxes it builds start the session's persisted
    container and never create one, to heal a session whose files live only there.
    """

    def build(session_id: str, runtime: SandboxRuntime) -> Any:
        from pydantic_ai_backends.backends.docker.sandbox import DockerSandbox

        volumes = _session_volumes(config, session_id)
        built_runtime = _session_runtime(config, runtime)
        desktop_runtime = built_runtime is not None and built_runtime.name == "desktop"
        if config.persist_desktop_home and (desktop_runtime or runtime.home_path is not None):
            session_dir = _session_dir(config, session_id)
            assert session_dir is not None
            home = session_dir / "home"
            if home.is_symlink():
                raise ValueError("Persistent desktop home must not be a symbolic link")
            home.mkdir(exist_ok=True, mode=0o700)
            home_uid = built_runtime.run_as_uid if built_runtime is not None else config.sandbox_uid
            if home_uid is not None:
                _hand_workspace_to(home, home_uid)
            home_path = runtime.home_path or ("/home/agent" if home_uid is not None else "/root")
            work = PurePosixPath(config.work_dir)
            home_target = PurePosixPath(home_path)
            if work == home_target or work in home_target.parents or home_target in work.parents:
                raise ValueError("Persistent home and workspace paths must not overlap")
            volumes = {**(volumes or {}), str(home.resolve()): home_path}
        if filesystem_volume is not None:
            volume = filesystem_volume(session_id)
            if volume is not None:
                volumes = {**(volumes or {}), volume: MOUNT_PATH}
        return DockerSandbox(
            runtime=built_runtime,
            image=runtime.image or "",
            session_id=session_id,
            work_dir=config.work_dir,
            volumes=volumes,
            container_name=_container_name(config, session_id),
            idle_timeout=config.idle_timeout,
            tmpfs={"/tmp": f"size={config.tmpfs_size}"} if config.tmpfs_size else None,
            reattach_only=reattach_only,
            **config.limits_for(runtime),
        )

    return build


def _container_name(config: SandboxdConfig, session_id: str) -> str | None:
    """Stable container name for a session, when containers are persisted.

    Session ids are already restricted to characters Docker accepts in a name,
    so the prefix is the only thing that has to be added.
    """
    if not config.persist_containers:
        return None
    return f"{_CONTAINER_PREFIX}{session_id}"


def _session_dir(config: SandboxdConfig, session_id: str) -> Path | None:
    """Host directory holding one session's workspace, when configured."""
    if config.workspace_root is None:
        return None
    return Path(config.workspace_root) / session_id


def _session_volumes(config: SandboxdConfig, session_id: str) -> dict[str, str] | None:
    """Host mount backing one session's work directory, when configured."""
    session_dir = _session_dir(config, session_id)
    if session_dir is None:
        return None
    workspace = workspace_root_for(session_dir.parent, session_id)
    workspace.mkdir(parents=True, exist_ok=True)
    if config.sandbox_uid is not None:
        _hand_workspace_to(workspace, config.sandbox_uid)
    # The sweep reads this mtime as "when the session was last opened", and
    # mkdir on an existing directory does not touch it.
    os.utime(session_dir)
    return {str(workspace.resolve()): config.work_dir}


def _hand_workspace_to(workspace: Path, uid: int) -> None:
    """Give one session's workspace to the user its sandbox will run as.

    A sandbox running unprivileged writes into this directory as `uid`, so the
    directory has to belong to `uid` — otherwise the agent's very first file
    write fails, which is a worse outcome than the privilege this is buying back.

    Raises:
        RuntimeError: When the service cannot change the ownership, naming what
            it would have to be able to do. Starting the sandbox anyway would
            hand an agent a workspace it cannot write to, and the cause would
            surface much later as an unexplained permission error inside a
            container.
    """
    try:
        # Owner only. The container writes as this uid, so the owner bits are
        # what decide; setting the group as well would additionally require the
        # service to be a member of a group it may well not have.
        os.chown(workspace, uid, -1)
    except OSError as exc:
        raise RuntimeError(
            f"Cannot give {workspace} to uid {uid} for an unprivileged sandbox: {exc}. "
            "Either run sandboxd with the privilege to chown, or run it as that uid "
            "so the directory is created owned by it, or unset sandbox_uid."
        ) from exc


def sweep_containers(config: SandboxdConfig, client: Any, now: float) -> list[str]:
    """Remove stopped sandbox containers older than `container_ttl`.

    What a session installed inside its container is rebuildable; what it wrote
    to its workspace is not. So this reclaims the first and never touches the
    second — the disk equivalent of throwing away a build directory and keeping
    the source.

    Args:
        config: Service configuration; a `container_ttl` of `None` sweeps nothing.
        client: Docker client used to list and remove containers.
        now: Current wall clock, against which each container's stop time is aged.

    Returns:
        The container names actually removed.
    """
    if config.container_ttl is None or not config.persist_containers:
        return []

    removed: list[str] = []
    try:
        containers = client.containers.list(all=True, filters={"name": _CONTAINER_PREFIX})
    except Exception:  # pragma: no cover - listing failure must not break the loop
        return removed

    for container in containers:
        state = (container.attrs or {}).get("State") or {}
        if state.get("Running"):
            continue
        stopped_at = _stopped_at(state)
        if stopped_at is None or now - stopped_at <= config.container_ttl:
            continue
        try:
            container.remove(force=True)
        except Exception:
            continue
        removed.append(container.name)

    if removed:
        _logger.info("Removed %d stopped sandbox container(s)", len(removed))
    return removed


def remove_persisted_container(
    config: SandboxdConfig, client_factory: Callable[[], Any], session_id: str
) -> bool:
    """Remove one session's persisted container by name, running or not.

    The route a purge takes when the session is hibernated and so has no sandbox
    object to ask. Failure is not raised: the container may already be gone, and
    a purge that could not find one has nothing left to do either way.

    Returns:
        Whether a container was removed.
    """
    name = _container_name(config, session_id)
    if name is None:
        return False
    try:
        client_factory().containers.get(name).remove(force=True)
    except Exception:
        return False
    return True


def _stopped_at(state: dict[str, Any]) -> float | None:
    """When a container stopped, from Docker's RFC 3339 `FinishedAt`.

    Docker writes a zero timestamp for a container that never ran, which must not
    read as "stopped in 0001 and therefore ancient".
    """
    finished = state.get("FinishedAt")
    if not isinstance(finished, str) or finished.startswith("0001-"):
        return None
    try:
        # Docker's nanosecond precision is finer than fromisoformat accepts.
        cleaned = re.sub(r"\.(\d{6})\d+", r".\1", finished.replace("Z", "+00:00"))
        return datetime.fromisoformat(cleaned).timestamp()
    except ValueError:  # pragma: no cover - defensive against a format change
        return None


def _purge_session_directory(directory: Path) -> None:
    """Remove retained data before its immutable ownership marker, or fail visibly.

    Keeping scope until all payloads are gone prevents a partial purge from
    making another tenant's surviving HOME files look like an unclaimed name.
    """
    if directory.is_symlink():
        raise OSError("Retained session directory must not be a symbolic link")
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return
    ownership = {".scope.json", ".scope.lock"}
    for entry in entries:
        if entry.name in ownership:
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink(missing_ok=True)
    for name in ownership:
        (directory / name).unlink(missing_ok=True)
    directory.rmdir()


def sweep_workspaces(config: SandboxdConfig, keep: Iterable[str], now: float) -> list[str]:
    """Delete workspace directories nobody is using any more.

    Args:
        config: Service configuration; a `workspace_ttl` of `None` sweeps nothing.
        keep: Session ids with an open session, which are never swept whatever
            their age — an active session's directory may be older than the TTL
            simply because it has been open the whole time.
        now: Current wall clock, against which each directory's mtime is aged.

    Returns:
        The session ids whose workspaces were deleted.
    """
    root = Path(config.workspace_root) if config.workspace_root else None
    if root is None or config.workspace_ttl is None or not root.is_dir():
        return []

    live = set(keep)
    swept: list[str] = []
    for entry in sorted(root.iterdir()):
        if entry.name in live or entry.name == STATE_DIRECTORY:
            continue
        try:
            # One stat rather than `is_dir()` followed by `stat()`. The two leave
            # a window for a concurrent purge to delete the directory between
            # them — both run on the same worker pool — and the second call would
            # then raise and abort the whole pass over one vanished entry.
            info = entry.stat()
        except OSError:
            continue
        if not stat.S_ISDIR(info.st_mode) or now - info.st_mtime <= config.workspace_ttl:
            continue
        try:
            _purge_session_directory(entry)
        except OSError as error:
            _logger.warning("Workspace cleanup failed: %s (%s)", entry.name, type(error).__name__)
            continue
        swept.append(entry.name)
    return swept


def _remove_sandbox(sandbox: Any) -> None:
    """Stop a sandbox and discard its container, when it can do that.

    `DockerSandbox.stop` takes `remove`; the base sandbox surface does not, and a
    sandbox that never persisted anything has nothing to remove. Calling it here
    rather than through `SessionManager.release` keeps the manager's contract at
    plain `stop()`, and the second `stop()` release makes is a no-op.
    """
    if isinstance(sandbox, ConfirmedStop):
        sandbox.stop_confirmed(purge=True)
        return
    remover = getattr(sandbox, "stop", None)
    if remover is None:  # pragma: no cover - every sandbox has stop()
        return
    try:
        remover(remove=True)
    except TypeError:
        remover()


def prepare_runtimes(
    config: SandboxdConfig,
    *,
    attempts: int = 1,
    pause: float = 10.0,
    sleep: Callable[[float], None] | None = None,
) -> list[str]:
    """Pull and build every image on the allowlist, and say which never became ready.

    Sequential on purpose: several image builds at once would fight over the CPU
    and the disk of exactly the small host this is most worth doing on. A runtime
    that will not build is logged and skipped - one bad entry must not stop the
    others being ready.

    A failed build is tried again up to `attempts` times, `pause` seconds apart.
    Builds fail for reasons that are not the runtime's: the first build of a
    changed runtime on one production host died exporting a layer
    (`CreateDiff: mount callback failed`) and the next attempt succeeded.

    This is what the service runs in the background as it starts, and what
    `python -m pydantic_ai_backends.remote.prepare` runs before a deploy switches
    services, so a session never waits on a build either way.

    Args:
        config: The service configuration whose allowlist is prepared.
        attempts: How many times one runtime is tried before it is given up on.
        pause: Seconds between two attempts at the same runtime.
        sleep: How to wait between attempts; `time.sleep` unless a test
            passes something faster.

    Returns:
        The aliases that are still not ready, in allowlist order. Empty when
        every image is local.
    """
    from pydantic_ai_backends.backends.docker._client import docker_client
    from pydantic_ai_backends.backends.docker._image import pull_if_absent, resolve_image

    client = docker_client()
    failed: list[str] = []
    for alias in sorted(config.runtimes):
        runtime = _as_runtime(config.runtimes[alias])
        attempt = 0
        while True:
            attempt += 1
            started = time.monotonic()
            try:
                session_runtime = _session_runtime(config, runtime)
                if session_runtime is None:
                    assert runtime.image is not None
                    pulled = pull_if_absent(client, runtime.image)
                    action = "pulled" if pulled else "already local"
                else:
                    resolve_image(client, session_runtime, "")
                    action = "built"
            except Exception:
                if attempt < attempts:
                    _logger.warning(
                        "Preparing runtime %s failed (attempt %d of %d); trying again",
                        alias,
                        attempt,
                        attempts,
                        exc_info=True,
                    )
                    (sleep or time.sleep)(pause)
                    continue
                _logger.exception("Could not prepare runtime %s; it will be built on demand", alias)
                failed.append(alias)
                break
            _logger.info("Runtime %s %s in %.1fs", alias, action, time.monotonic() - started)
            break
    return failed


def _default_prewarm(config: SandboxdConfig) -> Callable[[], None]:
    """`prepare_runtimes` once, in the background, with one retry per runtime.

    One retry rather than several: the service is already serving, a session
    that asks for a runtime still being prepared waits for it, and a build that
    fails twice is worth a log line more than another few minutes of disk.
    """

    def warm() -> None:
        prepare_runtimes(config, attempts=2)

    return warm


def _default_docker_client() -> Any:
    """The Docker client the container sweep talks to, imported on demand."""
    from pydantic_ai_backends.backends.docker._client import docker_client

    return docker_client()


def _usage_of(sandbox: Any) -> wire.SessionUsage | None:
    """Sample a sandbox's usage synchronously, when it can report any."""
    sampler = getattr(sandbox, "resource_usage", None)
    if sampler is None:
        return None
    return _as_wire_usage(sampler())


def _as_wire_usage(sampled: Any) -> wire.SessionUsage | None:
    """Convert whatever a sandbox reported, or `None` when it reported nothing."""
    if not isinstance(sampled, SandboxUsage):
        return None
    return wire.SessionUsage(
        memory_bytes=sampled.memory_bytes,
        memory_limit_bytes=sampled.memory_limit_bytes,
        cpu_percent=sampled.cpu_percent,
        pids=sampled.pids,
    )


class _Service:
    """Service state and behaviour shared by the route handlers."""

    def __init__(
        self,
        config: SandboxdConfig,
        build_sandbox: SandboxBuilder,
        prewarm: Callable[[], None] | None = None,
        docker_client: Callable[[], Any] | None = None,
        reattach_sandbox: SandboxBuilder | None = None,
        filesystem_mounts: FilesystemMountBroker | None = None,
    ) -> None:
        self.filesystem_mounts = filesystem_mounts
        self.config = config
        self._build_sandbox = build_sandbox
        # Heals a session whose files live only in its persisted container: a
        # name alone does not prove the container is still there, and a
        # replacement built from scratch would be empty. `None` for an injected
        # builder, which knows nothing of containers.
        self._reattach_sandbox = reattach_sandbox
        self._prewarm = prewarm
        self._docker_client = docker_client
        self.previews = Previews(self)
        self._sessions: dict[str, _Session] = {}
        self._pending: dict[str, _Pending] = {}
        self._executor: ThreadPoolExecutor | None = None
        self._sweep_task: asyncio.Task[None] | None = None
        self.before_purge: Callable[[str], Awaitable[None]] | None = None
        self._prewarm_task: asyncio.Task[None] | None = None
        # `None` when no overrides file is configured, which is the default - so
        # the sweep loop skips even the `stat` for every deployment not using it.
        self._policy_watcher = (
            None
            if config.policy_overrides is None
            else PolicyOverridesWatcher(config, Path(config.policy_overrides))
        )
        self._usage_cache: dict[str, tuple[float, wire.SessionUsage | None]] = {}
        # The clock the usage cache ages against, as an attribute so a test can
        # advance it. Patching `time.monotonic` in this module instead reaches
        # the *global* function, which is also what the event loop schedules
        # against — freezing it stalls timers and makes anything running
        # concurrently racy, which is how the expiry test came to fail only under
        # the newer stack.
        self.now: Callable[[], float] = time.monotonic
        # Operations in flight per session. `last_activity` is stamped when a
        # command *starts*, so a long exec looks idle while it runs — evicting on
        # that alone would kill work mid-command.
        self._inflight: Counter[str] = Counter()
        # Ids whose sandbox is being stopped to free a slot rather than closed.
        # `on_release` cannot tell the two apart on its own, and forgetting a
        # hibernating session would throw away the token its caller still holds.
        self._hibernating: set[str] = set()
        self._closing: set[str] = set()
        # Failed/cancelled erasure keeps authority for a retry, without waking
        # a partially removed HOME or browser profile through ordinary reuse.
        self._purging: set[str] = set()
        self._storage_owner: StorageOwner | None = None
        self.manager = SessionManager(
            sandbox_factory=self._new_sandbox,
            max_sessions=config.max_sessions,
            default_idle_timeout=config.idle_timeout,
            on_release=self._forget,
            in_use=self._in_use,
            confirm_stop=True,
        )

    def _in_use(self, session_id: str) -> bool:
        """Whether a command or a file operation is under way in the session."""
        return (
            self._inflight[session_id] > 0
            or session_id in self._closing
            or session_id in self._purging
        )

    def preview_runtime(self, session_id: str) -> str:
        self._require_not_closing(session_id)
        return self._sessions[session_id].runtime

    def _forget(self, session_id: str) -> None:
        """Drop the bookkeeping for a session whose sandbox has been stopped.

        Reached by idle reaping as well as an explicit close, which is the point:
        without it a reaped session left its token and its whole event log behind
        for the life of the process, and `reuse` would attach to a record with no
        sandbox under it.

        Hibernation goes through the same release path and must not do any of
        that: the session is coming back, and the only thing that stops being
        true about it is its usage sample.
        """
        self.previews.retire(session_id, forget=session_id not in self._hibernating)
        self._usage_cache.pop(session_id, None)
        if (
            session_id in self._hibernating
            or session_id in self._closing
            or session_id in self._purging
        ):
            return
        self._sessions.pop(session_id, None)
        self._pending.pop(session_id, None)
        self._inflight.pop(session_id, None)

    def _new_sandbox(self, session_id: str) -> Any:
        pending = self._pending[session_id]
        if (
            pending.started
            and self._reattach_sandbox is not None
            and self.config.persist_containers
            and self.config.workspace_root is None
        ):
            return self._reattach_sandbox(session_id, pending.runtime)
        pending.started = True
        return self._build_sandbox(session_id, pending.runtime)

    def startup(self) -> None:
        """Acquire storage authority before starting any session lifecycle work."""
        if self._storage_owner is not None:
            raise RuntimeError("This storage supervisor is already started")
        if self.config.workspace_root is not None:
            owner = StorageOwner(
                Path(self.config.workspace_root),
                exclusive=self.config.persist_browser_profiles or self.config.persist_desktop_home,
            )
            owner.acquire()
            self._storage_owner = owner
        try:
            self._startup()
        except BaseException:
            self._release_storage_owner()
            raise

    def _release_storage_owner(self) -> None:
        if self._storage_owner is not None:
            self._storage_owner.close()
            self._storage_owner = None

    def _startup(self) -> None:
        """Create worker pools and maintenance after storage ownership is established."""
        # A running command holds a thread for as long as it runs, reading its
        # output. On anyio's default limiter of 40 the forty-first command on the
        # whole service waited; commands now have a pool of their own, and the
        # stops that end them another (AUD-1019-04).
        from pydantic_ai_backends.backends.docker import _exec

        _exec.set_command_capacity(self.config.max_running_commands)
        self._executor = ThreadPoolExecutor(
            max_workers=self.config.max_workers, thread_name_prefix="sandboxd"
        )
        # Starting and stopping a sandbox blocks for seconds; the manager runs
        # both on this pool rather than on the loop every request shares.
        self.manager.executor = self._executor
        # Read once before anything is served, so the first session is held to the
        # ceilings the file names rather than to the environment's for one interval.
        if self._policy_watcher is not None:
            self._policy_watcher.poll()
        self.manager.start_cleanup_loop(interval=self.config.cleanup_interval)
        # Always: the manager only reaps sessions it holds a sandbox for, so
        # ending the hibernated ones is this loop's job whatever the TTLs say.
        self._sweep_task = asyncio.create_task(self._sweep_loop())
        if self.config.prewarm and self._prewarm is not None:
            # Off the event loop and un-awaited: the service serves requests
            # while the images arrive, which is the whole point of doing it here
            # rather than leaving it to the first client.
            self._prewarm_task = asyncio.create_task(self._prewarm_images())

    async def _prewarm_images(self) -> None:
        """Prepare the allowlist on the worker pool, logging how it went."""
        assert self._prewarm is not None
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(self._executor, self._prewarm)
        except Exception:
            # `CancelledError` is a BaseException, so a cancelled shutdown passes
            # straight through here rather than being logged as a failure.
            _logger.exception("Prewarming the runtime allowlist failed")

    async def _sweep_loop(self) -> None:
        """End long-asleep sessions and reclaim what nobody is using.

        Separate from the manager's idle reaping because it outlives it: a
        workspace is swept long after the session that wrote it stopped
        existing, which is the whole point of keeping one — and a hibernated
        session has no sandbox for the manager to notice at all.
        """
        while True:
            await asyncio.sleep(self.config.cleanup_interval)
            try:
                # Before the sweep, so a ceiling raised in the overrides file is in
                # force for this pass rather than the next one. A `stat` when no
                # file is configured is skipped entirely.
                if self._policy_watcher is not None:
                    await self._in_thread(self._policy_watcher.poll)
                await self._reap_hibernated()
                await self._in_thread(self._sweep_once)
            except Exception:
                _logger.exception("Sweep failed; retrying next interval")

    async def _reap_hibernated(self) -> None:
        """End the sessions that have been asleep past `idle_timeout`.

        The manager reaps by sandbox, and a hibernated session has none — so
        without this an eviction meant to free a slot would instead keep the
        session's record and workspace for the life of the process.
        """
        now = time.time()
        # "Asleep for at least `idle_timeout`", so a timeout of zero means the
        # next sweep — rather than never, which a strict comparison against a
        # clock that has not visibly ticked would give.
        stale = [
            session_id
            for session_id, record in self._sessions.items()
            if record.hibernated_at is not None
            and now - record.hibernated_at >= self.config.idle_timeout
            and not self._in_use(session_id)
        ]
        closed = 0
        for session_id in stale:
            # Another candidate may have entered erasure while the previous
            # close yielded to its provider. Recheck before taking authority.
            if self._in_use(session_id):
                continue
            await self.close_session(session_id)
            closed += 1
        if closed:
            _logger.info("Closed %d session(s) asleep past the idle timeout", closed)

    def _sweep_once(self) -> None:
        """One reclaim pass, off the event loop.

        Both halves block — deleting a directory tree and asking the daemon to
        list and remove containers — and neither is urgent enough to hold the
        loop for.
        """
        now = time.time()
        # Hibernated sessions have no sandbox in the manager, and their
        # workspace is the only reason they are worth waking.
        keep = self._sessions.keys() | self.manager.sessions.keys() | self._pending.keys()
        swept = sweep_workspaces(self.config, keep, now)
        if swept:
            _logger.info("Swept %d unused workspace(s)", len(swept))
        if self._docker_client is not None:
            sweep_containers(self.config, self._docker_client(), now)
        if self.filesystem_mounts is not None:
            self.filesystem_mounts.sweep(set(keep))

    async def shutdown(self) -> None:
        """Stop every sandbox before releasing this process's storage authority."""
        try:
            await self._shutdown()
        finally:
            self._release_storage_owner()

    async def _shutdown(self) -> None:
        for task in (self._sweep_task, self._prewarm_task):
            if task is not None:
                task.cancel()
        self._sweep_task = None
        self._prewarm_task = None
        await self.manager.shutdown()
        if self.filesystem_mounts is not None:
            await self._in_thread(functools.partial(self.filesystem_mounts.sweep, set()))
        self._sessions.clear()
        self._pending.clear()
        self._usage_cache.clear()
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None

    def check_service_token(self, token: str | None) -> None:
        """Reject anything but the service token.

        Raises:
            HTTPException: 401 when the token is absent or wrong.
        """
        if token is None or not _token_matches(token, self.config.token):
            raise HTTPException(status_code=401, detail=_UNAUTHORIZED)

    def check_session_token(self, session_id: str, token: str | None) -> None:
        """Authorize a caller for one session.

        The service token works everywhere; a session token works only for the
        session it was issued for, so one tenant cannot reach another's sandbox.
        The token is checked before existence is revealed, so an unauthenticated
        caller cannot enumerate session ids by watching 401 turn into 404.

        Raises:
            HTTPException: 401 for a bad token, 404 for an unknown session.
        """
        if token is None:
            raise HTTPException(status_code=401, detail=_UNAUTHORIZED)
        record = self._sessions.get(session_id)
        candidates = [self.config.token] if record is None else [self.config.token, record.token]
        if not any(_token_matches(token, candidate) for candidate in candidates):
            raise HTTPException(status_code=401, detail=_UNAUTHORIZED)
        if record is None:
            raise HTTPException(status_code=404, detail=f"No such session: {session_id}")

    async def sandbox(self, session_id: str) -> Any:
        """Live sandbox for an already-authorized session, healing a dead one.

        Used by the operation endpoints: a client asking to run a command wants
        a working sandbox, so a container that died since the last call is
        replaced rather than reported — and a session hibernated to free a slot
        is woken here, which is the only place it can be, since waking is what
        the next request means.

        A dead sandbox is replaced only where its files outlive it: on a
        `workspace_root`, or in a persisted container started again. Otherwise
        the replacement would be empty, and a client continuing its work would
        carry on in a fresh directory as if its files were there. That includes
        a persisted container somebody removed: it is started again if it
        exists and never recreated.

        Raises:
            HTTPException: 404 when the session has since disappeared, 410 when
                its sandbox died and took its files with it — including a
                persisted container that was removed — and 429 when it is
                hibernated and every resident session is busy. The last is
                backpressure rather than an error: the work is still there, and
                the caller is being asked to come back.
        """
        self._require_not_closing(session_id)
        if self.filesystem_mounts is not None:
            try:
                await self._in_thread(functools.partial(self.filesystem_mounts.check, session_id))
            except FilesystemMountError as error:
                raise HTTPException(status_code=503, detail=str(error)) from None
        resident = self.manager.sessions.get(session_id)
        if (
            resident is not None
            and not self._files_outlive_sandbox()
            and not await alive_of(resident)
        ):
            raise HTTPException(
                status_code=410,
                detail=f"The sandbox of session {session_id} is gone, and its files with it",
            )
        try:
            if resident is None:
                # Waking claims a slot, so somebody idle may have to give one up.
                await self.make_room()
            self._require_not_closing(session_id)
            sandbox = await self.manager.get_or_create(session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"No such session: {session_id}") from exc
        except SandboxUnavailableError as exc:
            raise HTTPException(
                status_code=410,
                detail=f"The sandbox of session {session_id} is gone, and its files with it: {exc}",
            ) from exc
        except SessionLimitExceeded as exc:
            raise HTTPException(
                status_code=429,
                detail=f"Cannot wake session {session_id}: {exc}",
            ) from exc

        record = self._sessions.get(session_id)
        if record is not None:  # pragma: no branch - an authorized caller has one
            record.hibernated_at = None
        return sandbox

    def _files_outlive_sandbox(self) -> bool:
        """Whether a session's files survive its sandbox dying."""
        return self.config.workspace_root is not None or self.config.persist_containers

    def peek(self, session_id: str) -> Any:
        """Existing sandbox for a session, without creating anything.

        Inspection must not have side effects: routing `GET /sessions/{id}`
        through :meth:`sandbox` would silently replace a dead container and then
        report it as alive, which is precisely the state an operator is looking
        for — and would wake a hibernated session merely for being looked at.

        Returns:
            The sandbox, or `None` when the session is hibernated and so has
            none. A hibernated session is still a session, and describing it is
            most of the point of keeping the record.

        Raises:
            HTTPException: 404 when there is no such session at all.
        """
        if session_id not in self._sessions:
            raise HTTPException(status_code=404, detail=f"No such session: {session_id}")
        return self.manager.sessions.get(session_id)

    def describe(
        self,
        session_id: str,
        sandbox: Any,
        usage: wire.SessionUsage | None = None,
        *,
        alive: bool,
    ) -> wire.SessionInfo:
        """Build the observable view of one session.

        Takes an already-taken `usage` sample and an already-resolved `alive`
        rather than fetching either: sampling is slow enough that the caller has
        to decide when and how many at a time, and `is_alive` may be a coroutine
        that this method — which runs in a worker thread — could not await.

        Raises:
            HTTPException: 404 when the session was reaped while this view was
                being built. The record is looked up again rather than trusted
                from the authorization check, because a usage sample is a
                second-long await and the idle reaper runs on its own timer.
        """
        record = self._sessions.get(session_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"No such session: {session_id}")
        now = time.time()
        # A hibernated session has no sandbox to ask, and the moment it was put
        # to sleep is the last thing that happened to it.
        last_activity = (
            record.hibernated_at
            if record.hibernated_at is not None
            else getattr(sandbox, "last_activity", now)
        )
        return wire.SessionInfo(
            session_id=session_id,
            runtime=record.runtime,
            tenant=record.tenant,
            alive=alive,
            state="hibernated" if record.hibernated_at is not None else "running",
            created_at=record.created_at,
            last_activity=last_activity,
            idle_seconds=max(0.0, now - last_activity),
            usage=usage,
        )

    async def sampled_usage(self, session_id: str, sandbox: Any) -> wire.SessionUsage | None:
        """One sandbox's resource usage, cached for `USAGE_CACHE_SECONDS`.

        Taken on the worker pool, never on the event loop: a stats call is a
        second-long blocking round trip to the daemon, and holding the loop for
        it would stall every agent's command while a dashboard polls.
        """
        now = self.now()
        cached = self._usage_cache.get(session_id)
        if cached is not None and now - cached[0] < USAGE_CACHE_SECONDS:
            return cached[1]

        sampler = getattr(sandbox, "resource_usage", None)
        if inspect.iscoroutinefunction(sampler):
            # Awaited here rather than in a thread: a coroutine function handed to
            # the pool would return an un-awaited coroutine, which reports as no
            # usage at all and leaves a warning behind.
            sample = _as_wire_usage(await sampler())
        else:
            loop = asyncio.get_running_loop()
            sample = await loop.run_in_executor(self._executor, _usage_of, sandbox)
        self._usage_cache[session_id] = (now, sample)
        return sample

    async def described(self, session_id: str, sandbox: Any, usage: bool) -> wire.SessionInfo:
        """Describe one session, sampling its usage only when asked.

        `sandbox` is `None` for a hibernated session, which has nothing to
        sample and is not alive — both true without asking the daemon.
        """
        if sandbox is None:
            return self.describe(session_id, None, None, alive=False)
        sample = await self.sampled_usage(session_id, sandbox) if usage else None
        alive = await alive_of(sandbox)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor,
            functools.partial(self.describe, session_id, sandbox, sample, alive=alive),
        )

    def health(self) -> wire.ServiceHealth:
        """Liveness and capacity summary."""
        return wire.ServiceHealth(
            status="ok",
            sessions=self.manager.session_count,
            limit=self.config.max_sessions,
            open_sessions=len(self._sessions),
            open_limit=self.config.max_open_sessions,
            runtimes=sorted(self.config.runtimes),
        )

    @contextmanager
    def observe(self, session_id: str, op: str, target: str) -> Generator[_Outcome, None, None]:
        """Record one operation against a session's activity log.

        Wraps the call so the entry is written even when it raises, which is
        exactly the case an operator most wants to see. Nothing about the
        payload is stored — only what was addressed and how it went.

        Args:
            session_id: Session the operation belongs to.
            op: Operation name.
            target: Command or path, truncated on the way in.

        Yields:
            An :class:`_Outcome` for the caller to fill in.
        """
        outcome = _Outcome()
        started = time.perf_counter()
        self._inflight[session_id] += 1
        try:
            yield outcome
        finally:
            self._inflight[session_id] -= 1
            if self._inflight[session_id] <= 0:
                del self._inflight[session_id]
            record = self._sessions.get(session_id)
            if record is not None:
                trimmed = (
                    target
                    if len(target) <= _TARGET_MAX_CHARS
                    else (target[:_TARGET_MAX_CHARS] + "…")
                )
                record.events.append(
                    wire.SessionEvent(
                        seq=record.next_seq,
                        at=time.time(),
                        op=op,
                        target=trimmed,
                        ok=outcome.ok,
                        detail=outcome.detail,
                        duration_ms=round((time.perf_counter() - started) * 1000, 1),
                    )
                )
                record.next_seq += 1

    def events(self, session_id: str, after: int) -> wire.SessionEvents:
        """Activity entries newer than `after`, for incremental polling.

        Raises:
            HTTPException: 404 when the session was reaped between the
                authorization check and this call, matching :meth:`describe` —
                a subscript here turned that race into a 500.
        """
        record = self._sessions.get(session_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"No such session: {session_id}")
        return wire.SessionEvents(
            events=[event for event in record.events if event.seq > after],
            latest_seq=record.next_seq - 1,
        )

    def policy(self) -> wire.ServicePolicy:
        """The ceilings and allowlist currently in force."""
        config = self.config
        return wire.ServicePolicy(
            runtimes=[self._runtime_policy(alias) for alias in sorted(config.runtimes)],
            default_runtime=config.default_runtime,
            max_sessions=config.max_sessions,
            max_open_sessions=config.max_open_sessions,
            max_sessions_per_tenant=config.max_sessions_per_tenant,
            evict_idle_after=config.evict_idle_after,
            mem_limit=config.mem_limit,
            memswap_limit=config.memswap_limit,
            cpus=config.cpus,
            cpu_shares=config.cpu_shares,
            pids_limit=config.pids_limit,
            network_mode=config.network_mode,
            oci_runtime=config.oci_runtime,
            work_dir=config.work_dir,
            idle_timeout=config.idle_timeout,
            interactive_environments=True,
            interactive_idle_timeout=config.interactive_idle_timeout,
            interactive_max_lifetime=config.interactive_max_lifetime,
            max_interactive_environments=config.max_interactive_environments,
            execute_timeout=config.execute_timeout,
            max_read_bytes=config.max_read_bytes,
            persist_containers=config.persist_containers,
            persist_desktop_home=config.persist_desktop_home,
            persist_browser_profiles=config.persist_browser_profiles,
            sandbox_uid=config.sandbox_uid,
            workspace_ttl=config.workspace_ttl,
            container_ttl=config.container_ttl,
            tmpfs_size=config.tmpfs_size,
            prewarm=config.prewarm,
            buildkit=buildkit_available(),
            filesystem_mounts=self.filesystem_mounts is not None,
            filesystem_mount_path=MOUNT_PATH if self.filesystem_mounts is not None else None,
            filesystem_readiness=True,
            filesystem_additional_ca=self.filesystem_mounts is not None
            and self.filesystem_mounts.additional_ca,
            native_files=self.native_reads,
            native_writes=self.native_writes,
            native_realpath=self.native_reads,
        )

    def _runtime_policy(self, alias: str) -> wire.RuntimePolicy:
        """One allowlist entry as the dashboard and an operator read it."""
        runtime = _as_runtime(self.config.runtimes[alias])
        limits = self.config.limits_for(runtime)
        return wire.RuntimePolicy(
            alias=alias,
            image=runtime.image_label(),
            description=runtime.describes(),
            builds=runtime.builds,
            mem_limit=limits["mem_limit"],
            memswap_limit=limits["memswap_limit"],
            cpus=limits["cpus"],
            cpu_shares=limits["cpu_shares"],
            pids_limit=limits["pids_limit"],
            network_mode=limits["network_mode"],
            oci_runtime=limits["oci_runtime"],
        )

    async def listing(self, usage: bool) -> wire.SessionList:
        """Describe every open session.

        Sampling runs concurrently on the worker pool rather than one sandbox
        after another: sequential stats calls made this endpoint take a second
        per session, on the event loop, which stalled everything else the service
        was doing.
        """
        # Driven by the service's own records rather than the manager's, so a
        # hibernated session — which has no sandbox and is exactly the one an
        # operator is looking for when the pool is full — still appears.
        resident = self.manager.sessions
        rows = [(session_id, resident.get(session_id)) for session_id in self._sessions]
        described = await asyncio.gather(
            *(self._described_or_gone(session_id, sandbox, usage) for session_id, sandbox in rows)
        )
        return wire.SessionList(
            sessions=[row for row in described if row is not None],
            limit=self.config.max_sessions,
            open_limit=self.config.max_open_sessions,
            tenant_limit=self.config.max_sessions_per_tenant,
        )

    async def _described_or_gone(
        self, session_id: str, sandbox: Any, usage: bool
    ) -> wire.SessionInfo | None:
        """Describe one session for a listing, or `None` if it has just gone.

        A listing samples every sandbox, each sample is a daemon round trip, and
        the idle reaper runs while that happens — so one session disappearing
        mid-listing must drop a row rather than fail the operator's whole view.
        """
        try:
            return await self.described(session_id, sandbox, usage)
        except HTTPException:
            return None

    async def _bind_retained_scope(
        self, session_id: str, body: wire.CreateSessionRequest, alias: str
    ) -> None:
        open_already = self._sessions.get(session_id)
        if self.config.workspace_root is not None:
            from ._retained_sessions import (
                RetainedSessionConflict,
                RetainedSessionUnavailable,
                bind_retained_session,
            )

            try:
                await self._in_thread(
                    functools.partial(
                        bind_retained_session,
                        Path(self.config.workspace_root),
                        session_id,
                        body.tenant,
                        open_already.runtime
                        if open_already is not None and body.runtime is None
                        else alias,
                    )
                )
            except RetainedSessionConflict as error:
                raise HTTPException(409, "Retained session scope does not match") from error
            except RetainedSessionUnavailable as error:
                raise HTTPException(503, "Retained session scope could not be verified") from error

    async def open_session(self, body: wire.CreateSessionRequest) -> wire.SessionCreated:
        """Open a session and mint a token scoped to it.

        Raises:
            HTTPException: 400 for a runtime outside the allowlist, 409 when the
                id is already open or already being opened, 429 at capacity —
                the service's or the tenant's — and 502 when the sandbox won't
                start.
        """
        try:
            alias, runtime = self.config.resolve_runtime(body.runtime)
        except KeyError as exc:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unknown runtime {body.runtime!r}. "
                    f"Allowed: {', '.join(sorted(self.config.runtimes))}"
                ),
            ) from exc

        if body.attach and body.session_id is None:
            raise HTTPException(status_code=400, detail="attach needs the session_id to attach to")
        session_id = body.session_id or f"s-{uuid.uuid4().hex[:16]}"
        self._require_not_closing(session_id)
        if body.filesystem_binding is not None and body.session_id is None:
            raise HTTPException(
                status_code=400, detail="A filesystem binding requires a named session"
            )
        if body.filesystem_binding is not None and self.filesystem_mounts is None:
            raise HTTPException(status_code=400, detail="Live filesystem mounts are not enabled")
        open_already = self._sessions.get(session_id)
        # Attach is read-only when nothing remains: reserving durable scope here
        # would recreate a purged session directory and claim a missing name.
        if body.attach and open_already is None and not self._holds_workspace(session_id):
            raise HTTPException(status_code=404, detail=f"Nothing to attach to: {session_id}")
        await self._bind_retained_scope(session_id, body, alias)
        self._require_not_closing(session_id)
        if open_already is not None:
            if not (body.reuse or body.attach):
                raise HTTPException(status_code=409, detail=f"Session exists: {session_id}")
            await self._prepare_filesystem(body, session_id, existing=True)
            return await self._attach(session_id, open_already, body.runtime)
        if session_id in self._pending:
            raise HTTPException(status_code=409, detail=f"Session is opening: {session_id}")
        if body.attach and not self._holds_workspace(session_id):
            raise HTTPException(status_code=404, detail=f"Nothing to attach to: {session_id}")

        # Claimed before the first await. Starting a sandbox suspends, so without
        # this two requests naming one id both get past the check above, both are
        # handed the same sandbox, and the second overwrites the first's record —
        # which silently invalidates the token the first caller is holding.
        await self._make_open_room()
        self._pending[session_id] = _Pending(runtime=runtime, tenant=body.tenant)
        try:
            self._reject_tenant_at_capacity(body.tenant, session_id)
            await self.make_room()
            await self._prepare_filesystem(
                body, session_id, existing=self._holds_workspace(session_id)
            )
            sandbox = await self.manager.get_or_create(session_id)
        except HTTPException:
            self._pending.pop(session_id, None)
            raise
        except SessionLimitExceeded as exc:
            self._pending.pop(session_id, None)
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except Exception as exc:
            self._pending.pop(session_id, None)
            raise HTTPException(status_code=502, detail=f"Could not start sandbox: {exc}") from exc
        except BaseException:
            # Cancelled: the manager still finishes the start and holds the
            # sandbox for its reaper, but no session here will be handed out.
            self._pending.pop(session_id, None)
            raise

        self._sessions[session_id] = _Session(
            runtime=alias,
            token=secrets.token_urlsafe(32),
            created_at=time.time(),
            tenant=body.tenant,
        )
        return wire.SessionCreated(
            session=self.describe(session_id, sandbox, alive=await alive_of(sandbox)),
            token=self._sessions[session_id].token,
        )

    async def _prepare_filesystem(
        self, body: wire.CreateSessionRequest, session_id: str, *, existing: bool
    ) -> None:
        if self.filesystem_mounts is None:
            return
        uid = 0
        if body.filesystem_binding is not None:
            stored = self._sessions.get(session_id)
            alias = stored.runtime if stored is not None else body.runtime
            _, runtime = self.config.resolve_runtime(alias)
            effective = _session_runtime(self.config, runtime)
            if effective is not None:
                uid = effective.run_as_uid if effective.run_as_uid is not None else 0
            elif self.config.sandbox_uid is not None:
                uid = self.config.sandbox_uid
            else:
                raise HTTPException(
                    status_code=412,
                    detail="A ready-made image with live files requires sandbox_uid set "
                    "to its numeric runtime identity by the operator",
                )
        try:
            await self._in_thread(
                functools.partial(
                    self.filesystem_mounts.prepare,
                    session_id,
                    body.tenant,
                    body.filesystem_binding,
                    existing=existing,
                    uid=uid,
                )
            )
        except FilesystemMountError as error:
            # 409 is reserved for a concurrent open: named SDK clients retry it.
            raise HTTPException(status_code=412, detail=str(error)) from None

    def _holds_workspace(self, session_id: str) -> bool:
        """Whether files from a closed session `session_id` are still on disk.

        Only a configured `workspace_root` outlives a session. Without one a
        closed session left nothing a later attach could find, so there is
        nothing to attach to.
        """
        if self.config.workspace_root is None:
            return False
        return workspace_root_for(Path(self.config.workspace_root), session_id).is_dir()

    async def make_room(self) -> str | None:
        """Close the least recently used idle session when the pool is full.

        A session is a candidate only when nothing is in flight on it *and* it
        has been idle for at least `evict_idle_after`. The in-flight check is the
        load-bearing one: `last_activity` is stamped when a command begins, so a
        command still running after a minute looks a minute idle. The threshold
        adds a grace period on top, for the gap between an agent's turns.

        With every session working the caller still gets backpressure, which is
        the correct answer rather than a queue nobody bounded.

        Returns:
            The session id that was closed, or `None` when nothing could be.
        """
        ceiling = self.config.max_sessions
        threshold = self.config.evict_idle_after
        if ceiling is None or threshold is None:
            return None
        if self.manager.session_count < ceiling:
            return None

        now = time.time()
        candidates = [
            (now - last_activity_of(sandbox, now), session_id)
            for session_id, sandbox in self.manager.sessions.items()
            # A session with an operation in flight is working, whatever its
            # last-activity stamp says: that stamp is set when a command begins.
            if session_id in self._sessions and not self._in_use(session_id)
        ]
        candidates = [entry for entry in candidates if entry[0] >= threshold]
        if not candidates:
            return None

        _, victim = max(candidates)
        await self.hibernate(victim)
        _logger.info("Hibernated idle session %s to make room", victim)
        return victim

    async def _make_open_room(self) -> None:
        """Close the longest-asleep session when the open ceiling is full.

        Hibernated sessions cost disk rather than memory, which is what lets
        there be many more of them than resident ones — but not unboundedly
        many, since each keeps a workspace and possibly a stopped container. At
        the ceiling the one that has been asleep longest is the one least likely
        to be wanted again, and it is closed for good.

        Raises:
            HTTPException: 429 when every open session is resident, so nothing
                can be given up without killing work somebody is doing.
        """
        ceiling = self.config.max_open_sessions
        if ceiling is None or len(self._pending) < ceiling:
            return

        asleep = [
            (record.hibernated_at, session_id)
            for session_id, record in self._sessions.items()
            if record.hibernated_at is not None and not self._in_use(session_id)
        ]
        if not asleep:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"Service holds its ceiling of {ceiling} open sessions and all of "
                    "them are in use. Close one before opening another."
                ),
            )

        _, longest_asleep = min(asleep)
        await self.close_session(longest_asleep)
        _logger.info("Closed hibernated session %s to make room", longest_asleep)

    async def hibernate(self, session_id: str) -> None:
        """Stop a session's sandbox without ending the session.

        What goes is everything resident: the container, the process supervising
        it, and the memory both hold. What stays is the record — the token its
        caller is holding, the runtime it was opened on, and its event log — plus
        the workspace on disk. The next request wakes it, finds its files, and
        never learns it was away.

        This is why eviction is not a close. Closing frees the same memory, but
        it also invalidates a token that a client has no way of knowing is gone,
        and it makes the number of sessions a host can carry the number it can
        run at once. Those are different numbers, and on a small host they differ
        by an order of magnitude.
        """
        self._hibernating.add(session_id)
        try:
            await self.manager.release(session_id)
        finally:
            self._hibernating.discard(session_id)
        record = self._sessions.get(session_id)
        if record is not None:  # pragma: no branch - the caller picked a live session
            record.hibernated_at = time.time()

    def _reject_tenant_at_capacity(self, tenant: str | None, opening: str) -> None:
        """Refuse a new session once its tenant holds its share of the pool.

        Counted over the service's own reservations rather than the manager's
        sessions, which covers two ways a tenant would otherwise slip past: a
        session whose sandbox has died but has not been reaped yet still counts
        against it, and so does an open still in flight — without that, a burst
        of concurrent requests all pass a check none of them has registered
        against yet.

        Args:
            tenant: Label the new session is being opened for.
            opening: Id this call is opening, whose own reservation is already in
                place and so must not be counted against its own ceiling.

        Raises:
            HTTPException: 429 when the tenant is already at its ceiling.
        """
        ceiling = self.config.max_sessions_per_tenant
        if ceiling is None or tenant is None:
            return

        held = sum(
            1
            for session_id, pending in self._pending.items()
            if pending.tenant == tenant and session_id != opening
        )
        if held >= ceiling:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"Tenant {tenant!r} already holds {held} of {ceiling} sessions. "
                    "Release an idle session before opening another."
                ),
            )

    async def _attach(
        self, session_id: str, session: _Session, requested_runtime: str | None
    ) -> wire.SessionCreated:
        """Hand back an already-open session, with the token it was issued.

        The existing token is returned rather than a fresh one: only a caller
        holding the service token gets here, and that caller could open any
        session anyway — while re-minting would cut off whoever holds the token
        from the run that opened it.

        Raises:
            HTTPException: 409 if the caller asks for a different runtime than
                the session was opened with. Honouring it would mean replacing
                a live sandbox and discarding the files the caller came back for.
        """
        if requested_runtime is not None and requested_runtime != session.runtime:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Session {session_id} is open on runtime {session.runtime!r}, "
                    f"not {requested_runtime!r}. Close it before changing runtime."
                ),
            )
        sandbox = self.peek(session_id)
        if sandbox is None:
            # Hibernated. Re-opening a session is a caller saying it wants to
            # work again, which is exactly what wakes one.
            sandbox = await self.sandbox(session_id)
        return wire.SessionCreated(
            session=self.describe(session_id, sandbox, alive=await alive_of(sandbox)),
            token=session.token,
        )

    async def close_session(self, session_id: str, purge: bool = False) -> None:
        """Stop a session's sandbox and forget it.

        Args:
            session_id: Session to close.
            purge: Also discard everything the session accumulated — its
                container's write layer and its host workspace. Without it a
                persisted container stays stopped and a workspace stays on disk,
                which is what makes a later attach find the same files; with it,
                the session is gone for good.
        """
        self._require_not_closing(session_id, purge=purge)
        self._closing.add(session_id)
        if purge:
            self._purging.add(session_id)
        try:
            await self._close_session(session_id, purge)
        finally:
            self._closing.discard(session_id)

    def _require_not_closing(self, session_id: str, *, purge: bool = False) -> None:
        if session_id in self._closing:
            raise HTTPException(409, "Session is closing; retry after cleanup completes")
        if session_id in self._purging and not purge:
            raise HTTPException(409, "Session erasure is incomplete; retry deletion with purge")

    async def _close_session(self, session_id: str, purge: bool) -> None:
        original = self._sessions.get(session_id)
        original_pending = self._pending.get(session_id)
        if purge and self.before_purge is not None:
            await self.before_purge(session_id)
        sandbox = self.manager.sessions.get(session_id)
        if purge:
            if sandbox is not None:
                await self._discard(sandbox)
            elif self._docker_client is not None:
                # Hibernated: there is no sandbox object to stop, but a persisted
                # container is sitting stopped under the session's name and a
                # purge that left it there would not be one.
                await self._in_thread(
                    functools.partial(
                        remove_persisted_container, self.config, self._docker_client, session_id
                    )
                )

        await self.manager.release(session_id)
        if (
            self._sessions.get(session_id) is not original
            or self._pending.get(session_id) is not original_pending
        ) and self._sessions.get(session_id) is not None:
            raise HTTPException(
                409, "Session identity changed during cleanup; replacement retained"
            )

        try:
            if self.filesystem_mounts is not None:
                await self._retirement_io(
                    functools.partial(self.filesystem_mounts.suspend, session_id, purge=purge)
                )
            if purge:
                session_dir = _session_dir(self.config, session_id)
                if session_dir is not None:
                    await self._retirement_io(
                        functools.partial(_purge_session_directory, session_dir)
                    )
        except (OSError, FilesystemMountError) as error:
            raise HTTPException(
                503, "Retained session erasure could not be confirmed; retry cleanup"
            ) from error

        # Finalize authority only after every retirement obligation succeeds.
        # No await separates removing these fences from forgetting this identity.
        self._hibernating.discard(session_id)
        self._purging.discard(session_id)
        self._closing.discard(session_id)
        self._forget(session_id)

    async def _retirement_io(self, call: Callable[[], None]) -> None:
        """Keep erasure fenced until its worker stops, even if the caller cancels."""
        pending = asyncio.get_running_loop().run_in_executor(self._executor, call)
        cancelled = False
        with anyio.CancelScope(shield=True):
            try:
                while True:
                    try:
                        await asyncio.shield(pending)
                        return
                    except asyncio.CancelledError:
                        if pending.cancelled():
                            raise
                        cancelled = True
            finally:
                if cancelled:
                    raise asyncio.CancelledError

    async def _discard(self, sandbox: Any) -> None:
        """Stop a sandbox and throw its container away, sync or async.

        Discarding a container blocks, so a synchronous sandbox goes to the
        worker pool. An async one is awaited instead — in a thread its coroutine
        would never run, and the container would survive the purge.
        """
        remover = getattr(sandbox, "stop", None)
        if remover is None:  # pragma: no cover - every sandbox has stop()
            return
        if not inspect.iscoroutinefunction(remover):
            await self._in_thread(functools.partial(_remove_sandbox, sandbox))
            return
        try:
            pending = remover(remove=True)
        except TypeError:
            # The base sandbox surface takes no `remove`; it has nothing to
            # discard beyond stopping.
            pending = remover()
        await pending

    def workspace_of(self, session_id: str) -> Path:
        """The host directory holding a session's files.

        Raises:
            HTTPException: 409 when the service keeps no workspaces, so there is
                nothing to read without a running sandbox. 404 when this session
                never had one.
        """
        if self.config.workspace_root is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "This service keeps no workspaces on disk. "
                    "Set SandboxdConfig.workspace_root to read files without a sandbox."
                ),
            )
        workspace = workspace_root_for(Path(self.config.workspace_root), session_id)
        if not workspace.is_dir():
            raise HTTPException(status_code=404, detail=f"No workspace for session: {session_id}")
        return workspace

    async def archive_ls(self, session_id: str, path: str) -> list[wire.FileEntry]:
        """List a stored workspace directory without starting a sandbox.

        Raises:
            HTTPException: 400 for a path outside the workspace, 404 when it is
                not a directory.
        """
        workspace = self.workspace_of(session_id)
        relative = relative_request_path(path, self.config.work_dir)
        rows = await self._off_loop(list_workspace, workspace, relative)
        return [wire.FileEntry(**row) for row in rows]

    async def archive_tree(self, session_id: str, body: wire.TreeRequest) -> wire.TreeResponse:
        """List a stored workspace directory and what is under it, in one call.

        Raises:
            HTTPException: 400 for a path outside the workspace, 404 when it is
                not a directory.
        """
        workspace = self.workspace_of(session_id)
        relative = relative_request_path(body.path, self.config.work_dir)
        rows, truncated = await self._off_loop(
            functools.partial(
                walk_workspace,
                max_depth=body.max_depth,
                max_entries=body.max_entries,
            ),
            workspace,
            relative,
        )
        return wire.TreeResponse(
            entries=[wire.FileEntry(**row) for row in rows], truncated=truncated
        )

    async def archive_trees(self, body: wire.TreesRequest) -> wire.TreesResponse:
        """List several stored workspaces at once, each answered on its own.

        One workspace that is missing or refuses the path is that workspace's
        error, not the request's: the caller is a page drawing all of them.
        """
        one = wire.TreeRequest(
            path=body.path, max_depth=body.max_depth, max_entries=body.max_entries
        )

        async def tree_of(session_id: str) -> wire.TreeResult:
            try:
                tree = await self.archive_tree(session_id, one)
            except HTTPException as exc:
                return wire.TreeResult(
                    session_id=session_id, error=str(exc.detail), status_code=exc.status_code
                )
            return wire.TreeResult(session_id=session_id, tree=tree)

        results = await asyncio.gather(*(tree_of(session) for session in body.sessions))
        return wire.TreesResponse(results=list(results))

    async def archive_read(self, session_id: str, body: wire.ReadRequest) -> wire.ReadResponse:
        """Read a stored workspace file without starting a sandbox.

        Raises:
            HTTPException: 400 for a path outside the workspace or content that
                is not readable text, 404 when it is not a file.
        """
        workspace = self.workspace_of(session_id)
        relative = relative_request_path(body.path, self.config.work_dir)
        content = await self._off_loop(
            read_workspace,
            workspace,
            relative,
            body.offset,
            body.limit,
            self.config.max_read_bytes,
        )
        return wire.ReadResponse(content=content)

    async def archive_read_bytes(
        self, session_id: str, body: wire.ReadBytesRequest
    ) -> wire.ReadBytesResponse:
        """Read a stored workspace file as bytes, without starting a sandbox.

        The sibling of :meth:`archive_read`, for the files that are not text. A
        chart or a PDF read through `archive_read` comes back decoded and
        re-encoded, which is a corrupt file rather than an error - so a consumer
        serving downloads had to allowlist text suffixes and refuse everything
        an agent is most likely to have produced.

        Raises:
            HTTPException: 400 for a path outside the workspace or a file over
                the read ceiling, 404 when it is not a file.
        """
        workspace = self.workspace_of(session_id)
        relative = relative_request_path(body.path, self.config.work_dir)
        raw = await self._off_loop(
            read_workspace_bytes, workspace, relative, self.config.max_read_bytes
        )
        return wire.ReadBytesResponse(content_b64=base64.b64encode(raw).decode("ascii"))

    @property
    def native_reads(self) -> bool:
        """Whether a live session's file reads are served off its host directory."""
        return self.config.native_files and self.config.workspace_root is not None

    @property
    def native_writes(self) -> bool:
        """Whether writes are, too: only where the sandbox can change what is written.

        A file this service creates is owned by this service's user. A sandbox
        running as another, unprivileged user could read it and not write it, so
        writes stay in the sandbox unless it runs as this user or as root.
        """
        uid = self.config.sandbox_uid
        return self.native_reads and (uid is None or uid == os.geteuid())

    def writes_natively(self, session_id: str) -> bool:
        """Whether this session's writes are served here, as its sandbox's user would make them.

        `native_writes` judges the service-wide `sandbox_uid`. A runtime can set
        its own `run_as_uid`, and a ready-made image its own `USER`, so the
        session's own identity is checked too (AUD-1019-15): a file this service
        writes is this service's, and a sandbox running as somebody else could
        read it and not change it. Where the identity is unknown - a named user
        only the container can resolve - the write goes through the sandbox.
        """
        if not self.native_writes:
            return False
        record = self._sessions.get(session_id)
        entry = self.config.runtimes.get(record.runtime) if record is not None else None
        if entry is not None:
            session_runtime = _session_runtime(self.config, _as_runtime(entry))
            uid = session_runtime.run_as_uid if session_runtime is not None else None
            if uid is not None and uid != os.geteuid():
                return False
        reported = getattr(self.manager.sessions.get(session_id), "container_user", None)
        user = reported() if callable(reported) else None
        return not isinstance(user, str) or _writes_as_service(user)

    async def native_file(self, session_id: str, op: str, path: str, call: Callable[..., _T]) -> _T:
        """Run one native file operation for an authorized live session.

        `call` gets the session's host directory and the path's components below
        the work directory. The operation is recorded in the session's activity
        log like a command, and counts as activity, so a run that only edits
        files is not reaped as idle.

        Raises:
            HTTPException: `NOT_NATIVE_STATUS` for anything the sandbox has to
                resolve, 404 for a missing path and 400 for the other path
                errors the workspace protocol names, with the error's type.
        """
        if not self.native_reads:
            raise HTTPException(status_code=wire.NOT_NATIVE_STATUS, detail="native files are off")
        resident = self.manager.sessions.get(session_id)
        if resident is not None and hasattr(resident, "touch"):
            resident.touch()
        record = self._sessions.get(session_id)
        if resident is None and record is not None and record.hibernated_at is not None:
            # Asleep, and still being worked on: its files are served without
            # waking it, and the work counts as activity all the same, so it is
            # not ended as if nobody had touched it (AUD-1019-06).
            record.hibernated_at = time.time()
        workspace = workspace_root_for(Path(self.config.workspace_root or ""), session_id)
        with self.observe(session_id, op, path) as outcome:
            try:
                parts = hostfs.parts_of(path, self.config.work_dir)
                result = await asyncio.get_running_loop().run_in_executor(
                    self._executor, functools.partial(call, workspace, parts)
                )
            except (hostfs.NotNative, PermissionError) as exc:
                # A file this service may not open can still be the sandbox's to
                # read, so it is handed back rather than refused.
                outcome.detail = "via the sandbox"
                raise HTTPException(status_code=wire.NOT_NATIVE_STATUS, detail=str(exc)) from exc
            except FileNotFoundError as exc:
                outcome.detail = "not found"
                raise HTTPException(
                    status_code=404, detail={"error": "FileNotFoundError", "message": str(exc)}
                ) from exc
            except (
                IsADirectoryError,
                NotADirectoryError,
                FileExistsError,
                ValueError,
            ) as exc:
                outcome.detail = type(exc).__name__
                raise HTTPException(
                    status_code=400, detail={"error": type(exc).__name__, "message": str(exc)}
                ) from exc
            outcome.ok = True
            return result

    async def _in_thread(self, call: Callable[[], Any]) -> Any:
        """Run one blocking call on the service's worker pool."""
        return await asyncio.get_running_loop().run_in_executor(self._executor, call)

    async def _off_loop(self, fn: Callable[..., Any], *args: Any) -> Any:
        """Run a blocking filesystem call on the service's worker pool.

        Raises:
            HTTPException: 400 for a refused path or unreadable content, 404 for
                a missing one — mapped here so both archive routes agree.
        """
        try:
            return await self._in_thread(functools.partial(fn, *args))
        except WorkspacePathError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def run_timeout(self, requested: float | None) -> float:
        """Deadline for a `/run` command: the request's, within the service ceiling."""
        ceiling = float(self.config.execute_timeout)
        return ceiling if requested is None else min(requested, ceiling)

    def runner(self, sandbox: Any) -> CommandRunner:
        """The sandbox's workspace-contract command runner.

        Raises:
            HTTPException: 501 for a sandbox from a custom builder that does not
                implement `CommandRunner`.
        """
        if not isinstance(sandbox, CommandRunner):
            raise HTTPException(
                status_code=501,
                detail=f"{type(sandbox).__name__} cannot run commands for a workspace",
            )
        return sandbox


def _service_of(request: Request) -> _Service:
    """Pull the service off application state."""
    service: _Service = request.app.state.service
    return service


ServiceDep = Annotated[_Service, Depends(_service_of)]
TokenHeader = Annotated[str | None, Header(alias=wire.TOKEN_HEADER)]


def _require_service_token(service: ServiceDep, token: TokenHeader = None) -> None:
    """Dependency admitting only the service token."""
    service.check_service_token(token)


def _authorized_session(
    service: ServiceDep,
    session_id: Annotated[str, PathParam(pattern=wire.SESSION_ID_PATTERN)],
    token: TokenHeader = None,
) -> str:
    """Dependency authorizing a caller for one session, returning its id."""
    service.check_session_token(session_id, token)
    return session_id


ServiceAuth = Depends(_require_service_token)
AuthorizedSession = Annotated[str, Depends(_authorized_session)]


def _register_filesystem_routes(app: FastAPI, service: _Service) -> None:
    """Read-only filesystem transport diagnostics, separated from session admission."""

    @app.get(
        "/filesystem-readiness", response_model=wire.FilesystemReadiness, dependencies=[ServiceAuth]
    )
    async def get_filesystem_readiness() -> wire.FilesystemReadiness:
        """Check the configured gateway's verified transport without opening a sandbox.

        No binding token is sent and no project authority is issued. Mount
        admission still verifies the exact tenant, session and binding proof.
        """
        broker = service.filesystem_mounts
        if broker is None:
            return wire.FilesystemReadiness(configured=False, gateway_transport_ready=False)
        return wire.FilesystemReadiness(
            configured=True,
            gateway_transport_ready=await service._in_thread(broker.gateway_transport_ready),
            additional_ca=broker.additional_ca,
        )


def _register_session_routes(app: FastAPI, service: _Service) -> None:
    """Health, plus opening, listing, inspecting and closing sessions."""

    @app.get("/", response_model=wire.ServiceIndex)
    async def index() -> wire.ServiceIndex:
        """Say what this service is. Opening the base URL should not 404."""
        return wire.ServiceIndex(
            health=service.health(),
            ui_url="/ui" if service.config.ui_enabled else None,
            endpoints=sorted({getattr(route, "path", "") for route in app.routes} - {"", "/"}),
        )

    if service.config.ui_enabled:

        @app.get("/ui", response_class=HTMLResponse, include_in_schema=False)
        async def dashboard() -> HTMLResponse:
            """Serve the bundled single-file dashboard."""
            return HTMLResponse(_ui_html())

    @app.get("/healthz", response_model=wire.ServiceHealth)
    async def healthz() -> wire.ServiceHealth:
        """Liveness and capacity. Unauthenticated on purpose, for probes."""
        return service.health()

    @app.get("/policy", response_model=wire.ServicePolicy, dependencies=[ServiceAuth])
    async def get_policy() -> wire.ServicePolicy:
        """The ceilings and allowlist every sandbox is held to."""
        return service.policy()

    @app.put("/policy", response_model=wire.ServicePolicy, dependencies=[ServiceAuth])
    async def put_policy(body: wire.PolicyUpdate) -> wire.ServicePolicy:
        """Change the ceilings and lifetimes, without a restart.

        Ceilings and lifetimes *only* — see :class:`wire.PolicyUpdate` for what is
        deliberately absent and why. The short version: how much a sandbox may
        consume and how long it may live are an operator's to tune; what a runtime
        *is*, and whether it is isolated, stay in the environment where changing
        them is a deployment action.

        Answers with the whole policy rather than an acknowledgement, so a caller
        sees what is now in force including the fields it did not touch — which is
        also how it learns that a ceiling it set was already the value there.

        Restarting used to be the only way, and a restart drops every resident
        sandbox: an operator raising one memory ceiling ended every conversation
        on the host.
        """
        try:
            changed = apply_policy_update(service.config, body)
        except PolicyUpdateError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if changed:
            _logger.info("Policy updated: %s", ", ".join(changed))
        return service.policy()

    @app.post("/sessions", response_model=wire.SessionCreated, dependencies=[ServiceAuth])
    async def create_session(body: wire.CreateSessionRequest) -> wire.SessionCreated:
        """Open a sandbox session and mint a token scoped to it."""
        return await service.open_session(body)

    @app.get("/sessions", response_model=wire.SessionList, dependencies=[ServiceAuth])
    async def list_sessions(usage: Annotated[bool, Query()] = False) -> wire.SessionList:
        """Enumerate open sessions.

        Args:
            usage: Also sample resource usage. Off by default because each
                sample costs a daemon round trip per sandbox.
        """
        return await service.listing(usage)

    @app.get("/sessions/{session_id}", response_model=wire.SessionInfo)
    async def get_session(
        session_id: AuthorizedSession,
        usage: Annotated[bool, Query()] = False,
    ) -> wire.SessionInfo:
        """Inspect one session, without reviving a dead sandbox."""
        return await service.described(session_id, service.peek(session_id), usage)

    @app.get("/sessions/{session_id}/events", response_model=wire.SessionEvents)
    async def session_events(
        session_id: AuthorizedSession,
        after: Annotated[int, Query(ge=0)] = 0,
    ) -> wire.SessionEvents:
        """What has been done to this session, newest entries last.

        Args:
            after: Return only entries newer than this sequence number, so a
                watcher can poll without re-reading the whole log.
        """
        return service.events(session_id, after)

    @app.delete("/sessions/{session_id}", status_code=204)
    async def delete_session(
        session_id: AuthorizedSession,
        purge: Annotated[bool, Query()] = False,
    ) -> None:
        """Stop a session's sandbox and forget it.

        Args:
            purge: Also delete the session's container and host workspace, so
                nothing is left for a later attach to find. Use it when the thing
                the session belonged to — a conversation, a user — is gone.
        """
        try:
            await service.close_session(session_id, purge=purge)
        except SandboxUnavailableError as error:
            raise HTTPException(
                503, "Container retirement could not be confirmed; retry cleanup"
            ) from error


def _register_workspace_routes(app: FastAPI, service: _Service) -> None:
    """Reading a session's stored files, with no sandbox involved.

    Separate from the session operations on purpose: these serve the host volume
    directly, so they work for a session that was reaped long ago and cost no
    container start. They are read-only — a workspace is browsed here and written
    only by the sandbox that owns it.

    Service token only. A reaped session has no session token left to present,
    and the documented consumer is an application proxying file views to its own
    users after applying its own authorization.
    """

    @app.post(
        "/workspaces/{session_id}/ls",
        response_model=list[wire.FileEntry],
        dependencies=[ServiceAuth],
    )
    async def list_archived(
        session_id: Annotated[str, PathParam(pattern=wire.SESSION_ID_PATTERN)],
        body: wire.LsRequest,
    ) -> list[wire.FileEntry]:
        """List one directory of a stored workspace."""
        return await service.archive_ls(session_id, body.path)

    @app.post(
        "/workspaces/trees",
        response_model=wire.TreesResponse,
        dependencies=[ServiceAuth],
    )
    async def trees_archived(body: wire.TreesRequest) -> wire.TreesResponse:
        """List the same directory of several stored workspaces in one request."""
        return await service.archive_trees(body)

    @app.post(
        "/workspaces/{session_id}/tree",
        response_model=wire.TreeResponse,
        dependencies=[ServiceAuth],
    )
    async def tree_archived(
        session_id: Annotated[str, PathParam(pattern=wire.SESSION_ID_PATTERN)],
        body: wire.TreeRequest,
    ) -> wire.TreeResponse:
        """List a stored workspace directory and the directories under it."""
        return await service.archive_tree(session_id, body)

    @app.post(
        "/workspaces/{session_id}/read",
        response_model=wire.ReadResponse,
        dependencies=[ServiceAuth],
    )
    async def read_archived(
        session_id: Annotated[str, PathParam(pattern=wire.SESSION_ID_PATTERN)],
        body: wire.ReadRequest,
    ) -> wire.ReadResponse:
        """Read a slice of a stored workspace file."""
        return await service.archive_read(session_id, body)

    @app.post(
        "/workspaces/{session_id}/read_bytes",
        response_model=wire.ReadBytesResponse,
        dependencies=[ServiceAuth],
    )
    async def read_archived_bytes(
        session_id: Annotated[str, PathParam(pattern=wire.SESSION_ID_PATTERN)],
        body: wire.ReadBytesRequest,
    ) -> wire.ReadBytesResponse:
        """Read a whole stored workspace file as base64.

        Beside `read` rather than replacing it: text wants the slicing, the line
        numbers and the encoding detection that `read` does, and a PNG wants none
        of it.
        """
        return await service.archive_read_bytes(session_id, body)


async def _bounded_body(request: Request, limit: int) -> bytes:
    """A request body of at most `limit` bytes, counted as it arrives.

    The declared length refuses early; the count is the check, since a chunked
    body declares none and a client may send more than it declared.

    Raises:
        HTTPException: `NOT_NATIVE_STATUS` past `limit` - the sandbox writes it.
    """
    too_large = HTTPException(
        status_code=wire.NOT_NATIVE_STATUS, detail="larger than a native write"
    )
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise too_large
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise too_large
    return bytes(body)


def _register_run_routes(app: FastAPI, service: _Service) -> None:
    """Commands for a Pydantic AI workspace, under its failure contract."""

    @app.post("/sessions/{session_id}/files/read", response_class=Response)
    async def read_file(session_id: AuthorizedSession, body: wire.FilePathRequest) -> Response:
        """A file's bytes, read off the session's host directory (see `_hostfs`)."""
        data = await service.native_file(
            session_id,
            "read",
            body.path,
            functools.partial(hostfs.read, max_bytes=service.config.max_read_bytes),
        )
        return Response(content=data, media_type="application/octet-stream")

    @app.post("/sessions/{session_id}/files/write", status_code=204)
    async def write_file(
        session_id: AuthorizedSession, path: Annotated[str, Query()], request: Request
    ) -> None:
        """Write the request body to a file, creating its parents.

        Over `max_read_bytes`, or where writes are not native, it is the
        sandbox's to write, and the client writes it there.
        """
        if not service.writes_natively(session_id):
            raise HTTPException(status_code=wire.NOT_NATIVE_STATUS, detail="native writes are off")
        data = await _bounded_body(request, service.config.max_read_bytes)
        await service.native_file(
            session_id, "write", path, lambda root, parts: hostfs.write(root, parts, data)
        )

    @app.post("/sessions/{session_id}/files/stat", response_model=wire.FileEntry)
    async def stat_file(
        session_id: AuthorizedSession, body: wire.FilePathRequest
    ) -> wire.FileEntry:
        """What a path is, without following a link."""
        entry = await service.native_file(
            session_id,
            "stat",
            body.path,
            lambda root, parts: hostfs.stat(root, parts, body.path),
        )
        return wire.FileEntry(
            name=entry.name, path=entry.path, is_dir=entry.is_dir, size=entry.size
        )

    @app.post("/sessions/{session_id}/files/realpath", response_model=wire.RealpathResponse)
    async def realpath_of(
        session_id: AuthorizedSession, body: wire.FilePathRequest
    ) -> wire.RealpathResponse:
        """A path with no link in it, as its own real path; a link is the sandbox's."""
        resolved = await service.native_file(
            session_id,
            "realpath",
            body.path,
            lambda root, parts: hostfs.realpath(root, parts, service.config.work_dir),
        )
        return wire.RealpathResponse(path=resolved)

    @app.post("/sessions/{session_id}/files/list", response_model=list[wire.FileEntry])
    async def list_files(
        session_id: AuthorizedSession, body: wire.FilePathRequest
    ) -> list[wire.FileEntry]:
        """A directory's entries, not recursive."""
        entries = await service.native_file(
            session_id,
            "ls",
            body.path,
            lambda root, parts: hostfs.list_dir(root, parts, body.path),
        )
        return [
            wire.FileEntry(name=e.name, path=e.path, is_dir=e.is_dir, size=e.size) for e in entries
        ]

    @app.post("/sessions/{session_id}/files/mkdir", status_code=204)
    async def make_directory(session_id: AuthorizedSession, body: wire.FilePathRequest) -> None:
        """`mkdir -p`."""
        if not service.writes_natively(session_id):
            raise HTTPException(status_code=wire.NOT_NATIVE_STATUS, detail="native writes are off")
        await service.native_file(session_id, "mkdir", body.path, hostfs.make_dir)

    @app.post("/sessions/{session_id}/files/remove", status_code=204)
    async def remove_path(session_id: AuthorizedSession, body: wire.FilePathRequest) -> None:
        """Remove a file, a link itself, or a directory with what is in it."""
        if not service.writes_natively(session_id):
            raise HTTPException(status_code=wire.NOT_NATIVE_STATUS, detail="native writes are off")
        await service.native_file(session_id, "remove", body.path, hostfs.remove)

    @app.post("/sessions/{session_id}/run", response_model=wire.RunResponse)
    async def run_command(session_id: AuthorizedSession, body: wire.RunRequest) -> wire.RunResponse:
        """Run one program for a Pydantic AI workspace.

        A sandbox that has disappeared is a 410 rather than a command that
        failed, and the streams come back apart. The command is
        stopped at its deadline here, and `/runs/{run_id}/stop` stops it sooner
        for a client that gave up waiting.
        """
        runner = service.runner(await service.sandbox(session_id))
        with service.observe(session_id, "run", shlex.join(body.argv)) as outcome:
            try:
                result = await runner.run_command(
                    body.argv,
                    run_id=body.run_id,
                    env=body.env or None,
                    timeout=service.run_timeout(body.timeout_seconds),
                    output_limit=MAX_RUN_OUTPUT_BYTES,
                )
            except SandboxUnavailableError as exc:
                outcome.detail = "sandbox gone"
                raise HTTPException(status_code=410, detail=str(exc)) from exc
            outcome.ok = result.exit_code == 0
            outcome.detail = (
                "timed out"
                if result.timed_out
                else "output limit"
                if result.output_limited
                else f"exit {result.exit_code}"
            )
        return wire.RunResponse(
            stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.exit_code,
            timed_out=result.timed_out,
            output_limited=result.output_limited,
            output_limit=MAX_RUN_OUTPUT_BYTES if result.output_limited else None,
        )

    @app.post("/sessions/{session_id}/runs/{run_id}/stop", status_code=204)
    async def stop_run(
        session_id: AuthorizedSession,
        run_id: Annotated[str, PathParam(pattern=wire.RUN_ID_PATTERN)],
    ) -> None:
        """Stop a `/run` command and everything it started.

        A run that already finished, or a session with no sandbox right now, has
        nothing to stop; that is a success rather than an error, since a client
        stops a run exactly when it no longer knows how far it got.
        """
        sandbox = service.peek(session_id)
        if isinstance(sandbox, CommandRunner):
            await sandbox.stop_command(run_id)


def create_app(
    config: SandboxdConfig,
    *,
    sandbox_builder: SandboxBuilder | None = None,
) -> FastAPI:
    """Build the sandbox service.

    Args:
        config: Service policy. See :class:`SandboxdConfig`.
        sandbox_builder: Override for how a sandbox is constructed, receiving
            `(session_id, image)`. Defaults to :class:`DockerSandbox` configured
            from `config`. Supply one to embed a different sandbox type, or to
            test without a Docker daemon.

    Returns:
        A configured `FastAPI` application.
    """
    # Prewarming and the container sweep only make sense for the builder that
    # knows what an image is; an injected builder may have nothing to pull and no
    # daemon to ask.
    filesystem_mounts = None
    if config.filesystem_gateway_url is not None:
        if sandbox_builder is not None:
            raise ValueError("Live filesystem mounts require the default Docker builder")
        assert config.filesystem_export_image is not None and config.workspace_root is not None
        modes = [
            config.network_mode,
            *(_as_runtime(runtime).network_mode for runtime in config.runtimes.values()),
        ]
        if any(
            mode == "host"
            or (mode and (mode.startswith("container:") or mode.startswith("projectfs-")))
            for mode in modes
        ):
            raise ValueError("Live filesystem mounts refuse host and control-plane network sharing")
        filesystem_mounts = FilesystemMountBroker(
            gateway_url=config.filesystem_gateway_url,
            image=config.filesystem_export_image,
            ca_bundle=config.filesystem_ca_bundle,
            workspace_root=config.workspace_root,
            client=_default_docker_client,
        )
    volume = filesystem_mounts.volume_for if filesystem_mounts is not None else None
    service = _Service(
        config,
        sandbox_builder or _default_builder(config, filesystem_volume=volume),
        prewarm=None if sandbox_builder else _default_prewarm(config),
        docker_client=None if sandbox_builder else _default_docker_client,
        reattach_sandbox=None
        if sandbox_builder
        else _default_builder(config, reattach_only=True, filesystem_volume=volume),
        filesystem_mounts=filesystem_mounts,
    )

    from pydantic_ai_backends.remote._interactive import (
        maintain_interactive,
        register_interactive_routes,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
        service.startup()
        interactive_sweep = asyncio.create_task(maintain_interactive(interactive))
        try:
            yield
        finally:
            await service.previews.shutdown()
            interactive_sweep.cancel()
            with suppress(asyncio.CancelledError):
                await interactive_sweep
            try:
                await interactive.shutdown()
            finally:
                await service.shutdown()

    app = FastAPI(
        title="sandboxd",
        summary="Sandbox execution service for AI agents",
        lifespan=lifespan,
    )

    @app.exception_handler(RequestValidationError)
    async def binding_validation_error(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        if any("filesystem_binding" in item["loc"] for item in error.errors()):
            return JSONResponse(status_code=422, content={"detail": "Invalid filesystem binding"})
        return await request_validation_exception_handler(request, error)

    app.state.service = service
    service.previews.routes(app)
    _register_session_routes(app, service)
    _register_filesystem_routes(app, service)
    _register_workspace_routes(app, service)
    _register_run_routes(app, service)
    interactive = register_interactive_routes(app, service)
    app.state.interactive = interactive
    return app


def run() -> None:  # pragma: no cover - thin CLI wrapper around uvicorn
    """Serve the service described by the environment.

    Every field of :class:`SandboxdConfig` is `SANDBOXD_` plus its name in upper
    case; :mod:`pydantic_ai_backends.remote.env` documents the parsing and does
    all of it, so this is uvicorn and an exit code. A configuration problem is
    reported as one line rather than a traceback, because the reader is looking
    at container logs.

    ```bash
    SANDBOXD_TOKEN=... python -m pydantic_ai_backends.remote.server
    ```
    """
    import uvicorn

    from pydantic_ai_backends.remote.env import (
        SandboxdConfigError,
        bind_from_env,
        config_from_env,
    )

    try:
        config = config_from_env(os.environ)
        host, port = bind_from_env(os.environ)
    except SandboxdConfigError as e:
        raise SystemExit(str(e)) from e

    uvicorn.run(create_app(config), host=host, port=port)


__all__ = [
    "DEFAULT_RUNTIMES",
    "SUGGESTED_RUNTIMES",
    "SandboxBuilder",
    "SandboxRuntime",
    "SandboxdConfig",
    "create_app",
    "prepare_runtimes",
    "run",
]


if __name__ == "__main__":  # pragma: no cover - module entrypoint
    run()
