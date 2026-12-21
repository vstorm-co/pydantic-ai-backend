"""Tests for the sandboxd service: sessions, `/run`, policy, the archive, the sweeps.

The service is driven in-process through Starlette's `TestClient`, with a fake
sandbox builder injected, so nothing here needs a Docker daemon. The workspace
client is tested end to end against a running service in
`tests/test_workspace_sandboxd.py`.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import sys
import threading
import time
import types
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from pydantic_ai_backends.remote import wire
from pydantic_ai_backends.remote.server import (
    SandboxdConfig,
    SandboxRuntime,
    _session_volumes,
    create_app,
)
from pydantic_ai_backends.types import CommandOutcome, SandboxUsage

SERVICE_TOKEN = "service-secret"


class FakeSandbox:
    """Stand-in for a Docker sandbox: its lifecycle, and commands it only records."""

    def __init__(self, session_id: str, runtime: Any) -> None:
        self._id = session_id
        self.runtime_entry = runtime
        self.image = runtime.image_label()
        self._last_activity = 1_000.0
        self._idle_timeout = 60
        self.alive = False
        self.started = 0
        self.stopped = 0
        self.removed = False
        # False models the base sandbox surface, whose `stop()` takes no
        # arguments — `_remove_sandbox` has to fall back for those.
        self.accepts_remove = True
        self.commands: list[tuple[str, float | None]] = []
        self.stopped_runs: list[str] = []
        self.exit_code = 0
        self.run_error: Exception | None = None
        self.usage: SandboxUsage | None = None
        self.usage_calls = 0
        self.sample_delay = 0.0
        self.start_error: Exception | None = None
        # Lets a test hold an open inside `start()`, which is where a real one
        # spends its seconds pulling an image.
        self.start_gate: threading.Event | None = None
        # Seconds every operation blocks for, standing in for a slow command or
        # a grep over a large tree. Blocking rather than sleeping on the loop,
        # because that is what a real sandbox does to its worker thread.
        self.stall = 0.0

    def _work(self) -> None:
        if self.stall:
            time.sleep(self.stall)

    # lifecycle -----------------------------------------------------------
    @property
    def session_id(self) -> str:
        return self._id

    def start(self) -> None:
        if self.start_gate is not None:
            assert self.start_gate.wait(timeout=5), "start gate was never released"
        if self.start_error is not None:
            raise self.start_error
        self.started += 1
        self.alive = True

    def is_alive(self) -> bool:
        return self.alive

    def stop(self, remove: bool = False) -> None:
        if remove and not self.accepts_remove:
            raise TypeError("stop() got an unexpected keyword argument 'remove'")
        self.stopped += 1
        self.alive = False
        if remove:
            self.removed = True

    def resource_usage(self) -> SandboxUsage | None:
        self.usage_calls += 1
        if self.sample_delay:
            # Docker's stats endpoint waits for a second sample before it can
            # report a CPU rate, which is why a real one takes over a second.
            time.sleep(self.sample_delay)
        return self.usage

    # commands ------------------------------------------------------------
    async def run_command(
        self,
        argv: Sequence[str],
        *,
        run_id: str,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        output_limit: int | None = None,
    ) -> CommandOutcome:
        self._work()
        if self.run_error is not None:
            raise self.run_error
        command = shlex.join(argv)
        self.commands.append((command, timeout))
        return CommandOutcome(stdout=f"ran {command}", stderr="", exit_code=self.exit_code)

    async def stop_command(self, run_id: str) -> None:
        self.stopped_runs.append(run_id)


class Harness:
    """A running service plus the sandboxes it handed out."""

    def __init__(self, **config_kwargs: Any) -> None:
        self.built: dict[str, FakeSandbox] = {}
        self.next_start_error: Exception | None = None
        self.next_start_gate: threading.Event | None = None
        config = SandboxdConfig(
            token=SERVICE_TOKEN,
            runtimes={"python": "python:3.12-slim", "node": "node:20-slim"},
            default_runtime="python",
            **config_kwargs,
        )
        self.config = config
        self.app = create_app(config, sandbox_builder=self._build)

    def _build(self, session_id: str, runtime: Any) -> FakeSandbox:
        # The real builder creates the session's host workspace; this stands in
        # for it, so tests about purging and sweeping see the same directories.
        _session_volumes(self.config, session_id)
        sandbox = FakeSandbox(session_id, runtime)
        sandbox.start_error = self.next_start_error
        sandbox.start_gate = self.next_start_gate
        self.built[session_id] = sandbox
        return sandbox

    def client(self) -> TestClient:
        return TestClient(self.app)


@pytest.fixture
def harness() -> Harness:
    return Harness()


@pytest.fixture
def client(harness: Harness):
    with harness.client() as running:
        yield running


def _service_headers() -> dict[str, str]:
    return {wire.TOKEN_HEADER: SERVICE_TOKEN}


async def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    """Wait for something a worker thread will make true.

    `asyncio.sleep(0)` only reschedules on the event loop, which is enough for
    work that stays there and not enough for work handed to a thread pool — the
    thread needs real time to be given a turn.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.005)
    return predicate()


def _run(command: str) -> dict[str, Any]:
    """A `/run` body for a shell command, under a fixed run id."""
    return {"argv": ["sh", "-c", command], "run_id": "0" * 32}


def _open_session(client: TestClient, **body: Any) -> tuple[str, str]:
    """Open a session, returning `(session_id, session_token)`."""
    response = client.post("/sessions", json=body, headers=_service_headers())
    assert response.status_code == 200, response.text
    created = wire.SessionCreated.model_validate(response.json())
    return created.session.session_id, created.token


class TestSandboxdConfig:
    """Validation of the service policy object."""

    def test_token_is_required(self):
        with pytest.raises(ValueError, match="token must not be empty"):
            SandboxdConfig(token="")

    def test_at_least_one_runtime_is_required(self):
        with pytest.raises(ValueError, match="at least one image"):
            SandboxdConfig(token="t", runtimes={})

    def test_default_runtime_must_be_allowed(self):
        with pytest.raises(ValueError, match="not in runtimes"):
            SandboxdConfig(token="t", runtimes={"a": "img"}, default_runtime="b")

    def test_resolve_runtime_uses_the_default_for_none(self):
        config = SandboxdConfig(token="t", runtimes={"a": "img-a"}, default_runtime="a")

        alias, runtime = config.resolve_runtime(None)

        assert alias == "a"
        assert runtime.image == "img-a"

    def test_resolve_runtime_rejects_an_unknown_alias(self):
        config = SandboxdConfig(token="t", runtimes={"a": "img-a"}, default_runtime="a")
        with pytest.raises(KeyError):
            config.resolve_runtime("nope")


class TestIndex:
    """The root route — opening the base URL should not 404."""

    def test_root_describes_the_service(self, client: TestClient):
        response = client.get("/")

        assert response.status_code == 200
        body = wire.ServiceIndex.model_validate(response.json())
        assert body.service == "sandboxd"
        assert body.health.status == "ok"
        assert body.docs_url == "/docs"

    def test_root_lists_the_real_routes(self, client: TestClient):
        """Derived from the app, so it cannot drift from what is mounted."""
        body = wire.ServiceIndex.model_validate(client.get("/").json())

        assert "/healthz" in body.endpoints
        assert "/sessions" in body.endpoints
        assert "/sessions/{session_id}/run" in body.endpoints
        assert "/" not in body.endpoints

    def test_root_needs_no_token(self, client: TestClient):
        assert client.get("/").status_code == 200

    def test_ui_is_absent_unless_enabled(self, client: TestClient):
        """The dashboard is opt-in; the API is unaffected either way."""
        body = wire.ServiceIndex.model_validate(client.get("/").json())

        assert body.ui_url is None
        assert client.get("/ui").status_code == 404
        assert "/ui" not in body.endpoints


class TestDashboard:
    """The optional bundled UI."""

    def test_ui_is_served_when_enabled(self):
        harness = Harness(ui_enabled=True)
        with harness.client() as client:
            response = client.get("/ui")

            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/html")
            assert "sandboxd" in response.text
            # Self-contained: a strict environment must not need a CDN.
            assert "http://" not in response.text.replace("http://127.0.0.1", "")
            assert "<script" in response.text

    def test_index_advertises_the_ui_when_enabled(self):
        harness = Harness(ui_enabled=True)
        with harness.client() as client:
            body = wire.ServiceIndex.model_validate(client.get("/").json())

            assert body.ui_url == "/ui"

    def test_ui_needs_no_token_but_its_api_calls_do(self):
        """The page itself is static; every call it makes is authenticated."""
        harness = Harness(ui_enabled=True)
        with harness.client() as client:
            assert client.get("/ui").status_code == 200
            assert client.get("/sessions").status_code == 401


class TestHealth:
    """The unauthenticated probe endpoint."""

    def test_health_needs_no_token(self, client: TestClient):
        response = client.get("/healthz")

        assert response.status_code == 200
        body = wire.ServiceHealth.model_validate(response.json())
        assert body.status == "ok"
        assert body.sessions == 0
        assert body.runtimes == ["node", "python"]


class TestAuthentication:
    """Token handling — the boundary that keeps tenants apart."""

    def test_opening_a_session_requires_the_service_token(self, client: TestClient):
        assert client.post("/sessions", json={}).status_code == 401
        assert (
            client.post("/sessions", json={}, headers={wire.TOKEN_HEADER: "wrong"}).status_code
            == 401
        )

    def test_listing_requires_the_service_token(self, client: TestClient):
        assert client.get("/sessions").status_code == 401

    def test_operations_require_a_token(self, client: TestClient):
        session_id, _ = _open_session(client)

        response = client.post(f"/sessions/{session_id}/run", json=_run("echo hi"))

        assert response.status_code == 401

    def test_a_session_token_cannot_reach_another_session(self, client: TestClient):
        first, first_token = _open_session(client, session_id="tenant-a")
        second, _ = _open_session(client, session_id="tenant-b")

        response = client.post(
            f"/sessions/{second}/run",
            json=_run("cat /etc/shadow"),
            headers={wire.TOKEN_HEADER: first_token},
        )

        assert response.status_code == 401
        assert first != second

    def test_the_service_token_reaches_every_session(self, client: TestClient):
        session_id, _ = _open_session(client, session_id="tenant-a")

        response = client.post(
            f"/sessions/{session_id}/run",
            json=_run("echo hi"),
            headers=_service_headers(),
        )

        assert response.status_code == 200

    def test_unknown_session_with_a_valid_service_token_is_404(self, client: TestClient):
        response = client.get("/sessions/nope", headers=_service_headers())

        assert response.status_code == 404

    def test_unknown_session_without_a_token_is_401_not_404(self, client: TestClient):
        """Existence must not leak to an unauthenticated caller."""
        assert client.get("/sessions/nope").status_code == 401


class TestSessionLifecycle:
    """Opening, inspecting, listing and closing sessions."""

    def test_open_generates_an_id_and_starts_the_sandbox(
        self, client: TestClient, harness: Harness
    ):
        session_id, token = _open_session(client)

        assert session_id.startswith("s-")
        assert token
        assert harness.built[session_id].started == 1
        assert harness.built[session_id].alive is True

    def test_open_honours_a_supplied_id_and_runtime(self, client: TestClient, harness: Harness):
        session_id, _ = _open_session(client, session_id="my-session", runtime="node")

        assert session_id == "my-session"
        assert harness.built["my-session"].image == "node:20-slim"

    def test_open_rejects_a_runtime_outside_the_allowlist(self, client: TestClient):
        """A client naming its own image would be a host takeover."""
        response = client.post("/sessions", json={"runtime": "evil"}, headers=_service_headers())

        assert response.status_code == 400
        assert "Unknown runtime" in response.json()["detail"]

    def test_open_rejects_a_traversing_session_id(self, client: TestClient):
        response = client.post(
            "/sessions", json={"session_id": "../../etc/passwd"}, headers=_service_headers()
        )

        assert response.status_code == 422

    def test_open_conflicts_on_a_duplicate_id(self, client: TestClient):
        _open_session(client, session_id="taken")

        response = client.post(
            "/sessions", json={"session_id": "taken"}, headers=_service_headers()
        )

        assert response.status_code == 409

    def test_open_reports_capacity_with_429(self):
        harness = Harness(max_sessions=1)
        with harness.client() as client:
            _open_session(client, session_id="first")

            response = client.post(
                "/sessions", json={"session_id": "second"}, headers=_service_headers()
            )

            assert response.status_code == 429
            assert "Session limit" in response.json()["detail"]

    def test_open_reports_a_failed_sandbox_start_with_502(self, harness: Harness):
        harness.next_start_error = RuntimeError("daemon down")
        with harness.client() as client:
            response = client.post("/sessions", json={}, headers=_service_headers())

            assert response.status_code == 502
            assert "daemon down" in response.json()["detail"]

    def test_a_failed_open_does_not_consume_capacity(self, harness: Harness):
        harness.next_start_error = RuntimeError("daemon down")
        with harness.client() as client:
            client.post("/sessions", json={}, headers=_service_headers())
            harness.next_start_error = None

            session_id, _ = _open_session(client)
            assert harness.built[session_id].alive is True

    def test_inspect_reports_liveness_and_idleness(self, client: TestClient):
        session_id, token = _open_session(client, session_id="watched")

        response = client.get(f"/sessions/{session_id}", headers={wire.TOKEN_HEADER: token})

        info = wire.SessionInfo.model_validate(response.json())
        assert info.session_id == "watched"
        assert info.runtime == "python"
        assert info.alive is True
        assert info.idle_seconds >= 0
        assert info.usage is None

    def test_inspect_includes_usage_on_request(self, client: TestClient, harness: Harness):
        session_id, _ = _open_session(client)
        harness.built[session_id].usage = SandboxUsage(
            memory_bytes=1024, memory_limit_bytes=4096, cpu_percent=12.5, pids=7
        )

        response = client.get(
            f"/sessions/{session_id}", params={"usage": "true"}, headers=_service_headers()
        )

        info = wire.SessionInfo.model_validate(response.json())
        assert info.usage is not None
        assert info.usage.memory_bytes == 1024
        assert info.usage.cpu_percent == 12.5
        assert info.usage.pids == 7

    def test_listing_shows_open_sessions_and_the_limit(self, client: TestClient):
        _open_session(client, session_id="one")
        _open_session(client, session_id="two")

        response = client.get("/sessions", headers=_service_headers())

        listing = wire.SessionList.model_validate(response.json())
        assert {s.session_id for s in listing.sessions} == {"one", "two"}
        assert listing.limit == 20
        assert all(s.usage is None for s in listing.sessions)

    def test_listing_can_sample_usage(self, client: TestClient, harness: Harness):
        session_id, _ = _open_session(client)
        harness.built[session_id].usage = SandboxUsage(memory_bytes=99)

        response = client.get("/sessions", params={"usage": "true"}, headers=_service_headers())

        listing = wire.SessionList.model_validate(response.json())
        assert listing.sessions[0].usage is not None
        assert listing.sessions[0].usage.memory_bytes == 99

    def test_delete_stops_the_sandbox_and_forgets_it(self, client: TestClient, harness: Harness):
        session_id, token = _open_session(client)

        response = client.delete(f"/sessions/{session_id}", headers={wire.TOKEN_HEADER: token})

        assert response.status_code == 204
        assert harness.built[session_id].stopped == 1
        assert client.get(f"/sessions/{session_id}", headers=_service_headers()).status_code == 404

    def test_shutdown_releases_every_session(self, harness: Harness):
        with harness.client() as client:
            first, _ = _open_session(client, session_id="one")
            second, _ = _open_session(client, session_id="two")

        assert harness.built[first].stopped == 1
        assert harness.built[second].stopped == 1


class TestWireModels:
    """Protocol-level details worth pinning."""

    def test_session_id_pattern_rejects_traversal(self):
        import re

        assert re.match(wire.SESSION_ID_PATTERN, "user-123.v2") is not None
        assert re.match(wire.SESSION_ID_PATTERN, "../etc") is None
        assert re.match(wire.SESSION_ID_PATTERN, "a/b") is None
        assert re.match(wire.SESSION_ID_PATTERN, "") is None

    def test_create_session_request_rejects_a_bad_id(self):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            wire.CreateSessionRequest(session_id="../escape")

    def test_a_run_request_needs_a_program_and_a_hex_run_id(self):
        with pytest.raises(ValueError):
            wire.RunRequest(argv=[], run_id="0" * 32)
        with pytest.raises(ValueError):
            wire.RunRequest(argv=["true"], run_id="../../etc")
        with pytest.raises(ValueError):
            wire.RunRequest(argv=["true"], run_id="0" * 32, timeout_seconds=0)


class TestServiceInternals:
    """Paths not reachable through a plain request/response cycle."""

    def test_default_builder_applies_every_configured_ceiling(self):
        """The client supplies none of this — that is the security property."""
        from pydantic_ai_backends.remote.server import _default_builder

        config = SandboxdConfig(
            token="t",
            runtimes={"python": "python:3.12-slim"},
            work_dir="/srv",
            network_mode="none",
            mem_limit="256m",
            cpus=0.5,
            pids_limit=64,
            idle_timeout=120,
            max_read_bytes=4096,
        )

        from pydantic_ai_backends.remote.server import SandboxRuntime

        sandbox = _default_builder(config)("sess-1", SandboxRuntime(image="python:3.12-slim"))

        assert sandbox._image == "python:3.12-slim"
        assert sandbox.session_id == "sess-1"
        assert sandbox._work_dir == "/srv"
        assert sandbox._network_mode == "none"
        assert sandbox._mem_limit == "256m"
        assert sandbox._cpus == 0.5
        assert sandbox._pids_limit == 64
        assert sandbox._idle_timeout == 120

    async def test_shutdown_without_startup_is_safe(self):
        """`shutdown` runs even if the lifespan never created a pool."""
        from pydantic_ai_backends.remote.server import _Service

        service = _Service(
            SandboxdConfig(token="t", runtimes={"python": "img"}),
            lambda sid, image: FakeSandbox(sid, image),
        )

        await service.shutdown()

    def test_peek_refuses_a_session_without_a_sandbox(self):
        """Inspection must not create anything, so a gap is a 404."""
        from fastapi import HTTPException

        from pydantic_ai_backends.remote.server import _Service

        service = _Service(
            SandboxdConfig(token="t", runtimes={"python": "img"}),
            lambda sid, image: FakeSandbox(sid, image),
        )

        with pytest.raises(HTTPException) as excinfo:
            service.peek("ghost")

        assert excinfo.value.status_code == 404

    def test_inspect_does_not_revive_a_dead_sandbox(self, client: TestClient, harness: Harness):
        """An operator asking about a dead session must be told it is dead."""
        session_id, _ = _open_session(client, session_id="dead")
        harness.built[session_id].alive = False

        response = client.get(f"/sessions/{session_id}", headers=_service_headers())

        assert wire.SessionInfo.model_validate(response.json()).alive is False
        assert harness.built[session_id].started == 1

    @pytest.mark.parametrize("files_outlive", ["workspace_root", "persist_containers"])
    def test_operations_revive_a_dead_sandbox_whose_files_survive(
        self, tmp_path: Path, files_outlive: str
    ):
        """A client asking to run something wants a working sandbox, files and all."""
        config: dict[str, Any] = (
            {"workspace_root": str(tmp_path)}
            if files_outlive == "workspace_root"
            else {"persist_containers": True}
        )
        harness = Harness(**config)
        with harness.client() as client:
            session_id, _ = _open_session(client, session_id="healme")
            harness.built[session_id].alive = False

            response = client.post(
                f"/sessions/{session_id}/run",
                json=_run("echo hi"),
                headers=_service_headers(),
            )

            assert response.status_code == 200
            assert harness.built[session_id].alive is True

    def test_a_dead_sandbox_that_took_its_files_is_gone(self, client: TestClient, harness: Harness):
        """Replaced, it would be empty, and the client would carry on as if it were not."""
        session_id, _ = _open_session(client, session_id="lost")
        harness.built[session_id].alive = False

        response = client.post(
            f"/sessions/{session_id}/run",
            json=_run("echo hi"),
            headers=_service_headers(),
        )

        assert response.status_code == 410
        assert harness.built[session_id].started == 1

    async def test_a_removed_persisted_container_is_gone_not_recreated(self, monkeypatch):
        """A name proves nothing: the files were in the container, so a new one is empty."""
        from pydantic_ai_backends.backends.docker import sandbox as sandbox_mod
        from pydantic_ai_backends.remote.server import _default_builder, _Pending, _Service
        from tests.test_docker_sandbox import _StubClient

        stub = _StubClient()
        monkeypatch.setattr(sandbox_mod, "docker_client", lambda: stub)
        monkeypatch.setattr(sandbox_mod, "resolve_image", lambda *args: "img")
        config = SandboxdConfig(token="t", runtimes={"python": "img"}, persist_containers=True)
        service = _Service(
            config,
            _default_builder(config),
            reattach_sandbox=_default_builder(config, reattach_only=True),
        )
        service._pending["kept"] = _Pending(runtime=SandboxRuntime(image="img"), tenant=None)
        first = await service.sandbox("kept")
        first._container.status = "exited"  # the container is removed from under it
        first._alive_checked_at = None

        with pytest.raises(HTTPException) as excinfo:
            await service.sandbox("kept")

        assert excinfo.value.status_code == 410
        assert len(stub.containers.runs) == 1

    async def test_a_stopped_persisted_container_is_started_again(self, monkeypatch):
        from pydantic_ai_backends.backends.docker import sandbox as sandbox_mod
        from pydantic_ai_backends.remote.server import _default_builder, _Pending, _Service
        from tests.test_docker_sandbox import _StubClient

        stub = _StubClient()
        monkeypatch.setattr(sandbox_mod, "docker_client", lambda: stub)
        monkeypatch.setattr(sandbox_mod, "resolve_image", lambda *args: "img")
        config = SandboxdConfig(token="t", runtimes={"python": "img"}, persist_containers=True)
        service = _Service(
            config,
            _default_builder(config),
            reattach_sandbox=_default_builder(config, reattach_only=True),
        )
        service._pending["kept"] = _Pending(runtime=SandboxRuntime(image="img"), tenant=None)
        first = await service.sandbox("kept")
        container = first._container
        container.status = "exited"
        first._alive_checked_at = None
        stub.containers._existing["sandboxd-kept"] = container

        healed = await service.sandbox("kept")

        assert healed._container is container and container.started == 1
        assert len(stub.containers.runs) == 1

    def test_sandbox_lookup_404s_when_bookkeeping_is_gone(self):
        """A session known to auth but with no pending image cannot be built."""
        from fastapi import HTTPException

        from pydantic_ai_backends.remote.server import _Service

        service = _Service(
            SandboxdConfig(token="t", runtimes={"python": "img"}),
            lambda sid, image: FakeSandbox(sid, image),
        )

        async def scenario() -> int:
            try:
                await service.sandbox("orphan")
            except HTTPException as exc:
                return exc.status_code
            return 0

        import asyncio

        assert asyncio.run(scenario()) == 404


class TestServicePolicy:
    """The policy endpoint the dashboard reads its limits from."""

    def test_policy_requires_the_service_token(self, client: TestClient):
        assert client.get("/policy").status_code == 401

    def test_policy_reports_the_enforced_ceilings(self):
        harness = Harness(
            mem_limit="256m",
            cpus=0.5,
            pids_limit=64,
            network_mode="none",
            work_dir="/srv",
            idle_timeout=120,
            execute_timeout=30,
            max_read_bytes=4096,
            max_sessions=3,
        )
        with harness.client() as client:
            body = wire.ServicePolicy.model_validate(
                client.get("/policy", headers=_service_headers()).json()
            )

        assert body.mem_limit == "256m"
        assert body.cpus == 0.5
        assert body.pids_limit == 64
        assert body.network_mode == "none"
        assert body.work_dir == "/srv"
        assert body.idle_timeout == 120
        assert body.execute_timeout == 30
        assert body.max_read_bytes == 4096
        assert body.max_sessions == 3
        assert body.default_runtime == "python"
        assert [r.alias for r in body.runtimes] == ["node", "python"]
        assert [r.image for r in body.runtimes] == ["node:20-slim", "python:3.12-slim"]

    def test_unlimited_ceilings_are_reported_as_null(self):
        harness = Harness(mem_limit=None, cpus=None, pids_limit=None, network_mode=None)
        with harness.client() as client:
            body = wire.ServicePolicy.model_validate(
                client.get("/policy", headers=_service_headers()).json()
            )

        assert body.mem_limit is None
        assert body.cpus is None
        assert body.pids_limit is None
        assert body.network_mode is None


class TestSessionActivity:
    """The per-session operation log the dashboard's Activity tab reads."""

    def _events(self, client: TestClient, session_id: str, after: int = 0):
        response = client.get(
            f"/sessions/{session_id}/events",
            params={"after": after},
            headers=_service_headers(),
        )
        assert response.status_code == 200, response.text
        return wire.SessionEvents.model_validate(response.json())

    def test_a_fresh_session_has_no_activity(self, client: TestClient):
        session_id, _ = _open_session(client)

        log = self._events(client, session_id)

        assert log.events == []
        assert log.latest_seq == 0

    def test_operations_are_recorded_in_order(self, client: TestClient):
        session_id, _ = _open_session(client)
        headers = _service_headers()
        base = f"/sessions/{session_id}"

        for command in ("printf a", "echo hi", "ls /"):
            client.post(f"{base}/run", json=_run(command), headers=headers)

        log = self._events(client, session_id)

        assert [event.op for event in log.events] == ["run", "run", "run"]
        assert [event.target for event in log.events] == [
            "sh -c 'printf a'",
            "sh -c 'echo hi'",
            "sh -c 'ls /'",
        ]
        assert [event.seq for event in log.events] == [1, 2, 3]
        assert log.latest_seq == 3
        assert all(event.ok for event in log.events)
        assert all(event.duration_ms >= 0 for event in log.events)

    def test_the_log_records_the_command_and_its_outcome_not_its_output(self, client: TestClient):
        """An audit trail that stored output would be a data leak."""
        session_id, _ = _open_session(client)
        client.post(f"/sessions/{session_id}/run", json=_run("cat key"), headers=_service_headers())

        event = self._events(client, session_id).events[0]

        assert event.target == "sh -c 'cat key'"
        assert event.detail == "exit 0"
        assert "ran" not in event.model_dump_json()

    def test_a_failing_operation_is_recorded_as_not_ok(self, client: TestClient, harness: Harness):
        session_id, _ = _open_session(client)
        harness.built[session_id].exit_code = 1

        client.post(
            f"/sessions/{session_id}/run",
            json=_run("false"),
            headers=_service_headers(),
        )

        event = self._events(client, session_id).events[0]
        assert event.ok is False
        assert event.detail == "exit 1"

    def test_a_raising_operation_is_still_recorded(self, client: TestClient, harness: Harness):
        """The case an operator most wants to see must not be the one that is lost."""
        session_id, _ = _open_session(client)

        harness.built[session_id].run_error = RuntimeError("daemon vanished")

        # TestClient re-raises server exceptions rather than surfacing the 500,
        # so the point here is that the entry survives the failure either way.
        with pytest.raises(RuntimeError, match="daemon vanished"):
            client.post(
                f"/sessions/{session_id}/run",
                json=_run("boom"),
                headers=_service_headers(),
            )

        event = self._events(client, session_id).events[0]
        assert event.op == "run"
        assert event.target == "sh -c boom"
        assert event.ok is False

    def test_after_returns_only_newer_entries(self, client: TestClient):
        session_id, _ = _open_session(client)
        for index in range(3):
            client.post(
                f"/sessions/{session_id}/run",
                json=_run(f"test -f f{index}"),
                headers=_service_headers(),
            )

        tail = self._events(client, session_id, after=2)

        assert [event.seq for event in tail.events] == [3]
        assert tail.latest_seq == 3

    def test_long_targets_are_truncated(self, client: TestClient):
        session_id, _ = _open_session(client)
        client.post(
            f"/sessions/{session_id}/run",
            json=_run("echo " + "x" * 500),
            headers=_service_headers(),
        )

        event = self._events(client, session_id).events[0]
        assert len(event.target) <= 201
        assert event.target.endswith("…")

    def test_history_is_bounded(self, client: TestClient, harness: Harness):
        """A long-lived session must not grow the service's memory forever."""
        from pydantic_ai_backends.remote.server import _EVENT_HISTORY

        session_id, _ = _open_session(client)
        service = harness.app.state.service
        for _ in range(_EVENT_HISTORY + 25):
            with service.observe(session_id, "run", "noop") as outcome:
                outcome.ok = True

        log = self._events(client, session_id)
        assert len(log.events) == _EVENT_HISTORY
        assert log.latest_seq == _EVENT_HISTORY + 25

    def test_activity_needs_authorization(self, client: TestClient):
        session_id, _ = _open_session(client)

        assert client.get(f"/sessions/{session_id}/events").status_code == 401

    def test_a_session_token_reads_only_its_own_activity(self, client: TestClient):
        first, first_token = _open_session(client, session_id="tenant-a")
        _open_session(client, session_id="tenant-b")

        allowed = client.get(f"/sessions/{first}/events", headers={wire.TOKEN_HEADER: first_token})
        denied = client.get("/sessions/tenant-b/events", headers={wire.TOKEN_HEADER: first_token})

        assert allowed.status_code == 200
        assert denied.status_code == 401

    def test_events_for_an_untracked_session_are_not_recorded(self, harness: Harness):
        """`observe` is a no-op once the session is gone, rather than a KeyError."""
        with harness.client() as client:
            _open_session(client, session_id="doomed")
            service = harness.app.state.service
            client.delete("/sessions/doomed", headers=_service_headers())

            with service.observe("doomed", "run", "after the fact") as outcome:
                outcome.ok = True

            assert (
                client.get("/sessions/doomed/events", headers=_service_headers()).status_code == 404
            )


class TestSessionReuse:
    """A sandbox that must outlive the run which created it."""

    def test_a_colliding_id_is_refused_by_default(self, client: TestClient):
        """Silently sharing another caller's sandbox is the worse failure."""
        session_id, _ = _open_session(client, session_id="shared")

        response = client.post(
            "/sessions", json={"session_id": session_id}, headers=_service_headers()
        )

        assert response.status_code == 409
        assert "Session exists" in response.text

    def test_reuse_attaches_to_the_open_session(self, harness: Harness):
        with harness.client() as client:
            session_id, token = _open_session(client, session_id="conv-1")

            response = client.post(
                "/sessions",
                json={"session_id": session_id, "reuse": True},
                headers=_service_headers(),
            )

            assert response.status_code == 200
            attached = wire.SessionCreated.model_validate(response.json())
            # The same sandbox, and the token the first caller still holds.
            assert attached.session.session_id == session_id
            assert attached.token == token
            assert harness.built[session_id].started == 1

    def test_reuse_reaches_the_sandbox_the_first_run_used(
        self, client: TestClient, harness: Harness
    ):
        _open_session(client, session_id="conv-2", reuse=True)
        first = harness.built["conv-2"]

        _open_session(client, session_id="conv-2", reuse=True)

        assert harness.built["conv-2"] is first
        assert first.started == 1

    def test_reuse_without_an_open_session_creates_one(self, client: TestClient, harness: Harness):
        _open_session(client, session_id="conv-3", reuse=True)

        assert harness.built["conv-3"].alive is True

    def test_attaching_with_a_different_runtime_is_refused(self, client: TestClient):
        """Honouring it would replace a live sandbox and drop its files."""
        session_id, _ = _open_session(client, session_id="conv-4", runtime="python")

        response = client.post(
            "/sessions",
            json={"session_id": session_id, "runtime": "node", "reuse": True},
            headers=_service_headers(),
        )

        assert response.status_code == 409
        assert "Close it before changing runtime" in response.text


class TestReapedSessionsAreForgotten:
    """Idle cleanup must not leave bookkeeping behind."""

    async def test_reaping_drops_the_session_record(self, harness: Harness):
        with harness.client() as client:
            session_id, _ = _open_session(client, session_id="idle-1")
            service = harness.app.state.service

            assert await service.manager.cleanup_idle(max_idle=0) == 1

            assert session_id not in service._sessions
            assert service.health().sessions == 0

    async def test_reuse_after_reaping_opens_a_fresh_sandbox(self, harness: Harness):
        with harness.client() as client:
            session_id, _ = _open_session(client, session_id="idle-2")
            service = harness.app.state.service
            reaped = harness.built[session_id]
            await service.manager.cleanup_idle(max_idle=0)

            response = client.post(
                "/sessions",
                json={"session_id": session_id, "reuse": True},
                headers=_service_headers(),
            )

            assert response.status_code == 200
            # A new sandbox, not the reaped one revived — and its files are gone,
            # which is exactly why `workspace_root` exists.
            assert harness.built[session_id] is not reaped
            assert harness.built[session_id].alive is True


class TestWorkspacePersistence:
    """`workspace_root` gives a session files that survive its container."""

    def test_no_workspace_root_mounts_nothing(self):
        from pydantic_ai_backends.remote.server import SandboxdConfig, _session_volumes

        config = SandboxdConfig(token="t")

        assert _session_volumes(config, "s1") is None

    def test_each_session_gets_its_own_directory(self, tmp_path):
        from pydantic_ai_backends.remote.server import SandboxdConfig, _session_volumes

        config = SandboxdConfig(token="t", workspace_root=str(tmp_path))

        volumes = _session_volumes(config, "s1")

        assert volumes == {str((tmp_path / "s1" / "workspace").resolve()): "/workspace"}
        assert (tmp_path / "s1" / "workspace").is_dir()
        assert _session_volumes(config, "s2") != volumes


class TestPerTenantCapacity:
    """One tenant must not be able to occupy the whole pool."""

    def test_a_tenant_is_refused_at_its_own_ceiling(self):
        harness = Harness(max_sessions_per_tenant=2)
        with harness.client() as client:
            for index in range(2):
                _open_session(client, session_id=f"a-{index}", tenant="org-a")

            response = client.post(
                "/sessions",
                json={"session_id": "a-2", "tenant": "org-a"},
                headers=_service_headers(),
            )

            assert response.status_code == 429
            assert "org-a" in response.text

    def test_another_tenant_still_gets_a_session(self):
        harness = Harness(max_sessions_per_tenant=1)
        with harness.client() as client:
            _open_session(client, session_id="a-0", tenant="org-a")

            response = client.post(
                "/sessions",
                json={"session_id": "b-0", "tenant": "org-b"},
                headers=_service_headers(),
            )

            assert response.status_code == 200

    def test_releasing_frees_the_tenant_slot(self):
        harness = Harness(max_sessions_per_tenant=1)
        with harness.client() as client:
            _open_session(client, session_id="a-0", tenant="org-a")
            client.delete("/sessions/a-0", headers=_service_headers())

            response = client.post(
                "/sessions",
                json={"session_id": "a-1", "tenant": "org-a"},
                headers=_service_headers(),
            )

            assert response.status_code == 200

    def test_unlabelled_sessions_are_not_counted(self):
        """A client that declares no tenant is subject only to the global cap."""
        harness = Harness(max_sessions_per_tenant=1)
        with harness.client() as client:
            _open_session(client, session_id="a-0")

            response = client.post(
                "/sessions", json={"session_id": "a-1"}, headers=_service_headers()
            )

            assert response.status_code == 200

    def test_the_tenant_is_reported_back(self, client: TestClient):
        session_id, _ = _open_session(client, session_id="a-0", tenant="org-a")

        listed = wire.SessionList.model_validate(
            client.get("/sessions", headers=_service_headers()).json()
        )

        assert [s.tenant for s in listed.sessions if s.session_id == session_id] == ["org-a"]

    def test_the_ceiling_is_visible_in_the_policy(self):
        harness = Harness(max_sessions_per_tenant=3)
        with harness.client() as client:
            policy = wire.ServicePolicy.model_validate(
                client.get("/policy", headers=_service_headers()).json()
            )

        assert policy.max_sessions_per_tenant == 3


class TestPersistedContainers:
    """A stable container name is what makes installed packages survive."""

    def test_off_by_default(self):
        from pydantic_ai_backends.remote.server import SandboxdConfig, _container_name

        assert _container_name(SandboxdConfig(token="t"), "s1") is None

    def test_named_after_the_session_when_enabled(self):
        from pydantic_ai_backends.remote.server import SandboxdConfig, _container_name

        config = SandboxdConfig(token="t", persist_containers=True)

        assert _container_name(config, "org-conv1") == "sandboxd-org-conv1"

    def test_the_setting_is_visible_in_the_policy(self):
        harness = Harness(persist_containers=True)
        with harness.client() as client:
            policy = wire.ServicePolicy.model_validate(
                client.get("/policy", headers=_service_headers()).json()
            )

        assert policy.persist_containers is True


class TestPurge:
    """Closing a session can discard everything it accumulated."""

    def test_purge_removes_the_workspace(self, tmp_path):
        harness = Harness(workspace_root=str(tmp_path))
        with harness.client() as client:
            _open_session(client, session_id="gone")
            workspace = tmp_path / "gone"
            assert workspace.is_dir()

            client.delete("/sessions/gone", params={"purge": "true"}, headers=_service_headers())

            assert not workspace.exists()

    def test_a_plain_close_keeps_the_workspace(self, tmp_path):
        """That is what lets a later attach find the same files."""
        harness = Harness(workspace_root=str(tmp_path))
        with harness.client() as client:
            _open_session(client, session_id="kept")

            client.delete("/sessions/kept", headers=_service_headers())

            assert (tmp_path / "kept" / "workspace").is_dir()

    def test_purge_asks_the_sandbox_to_remove_itself(self, harness: Harness):
        with harness.client() as client:
            _open_session(client, session_id="removed")
            sandbox = harness.built["removed"]

            client.delete("/sessions/removed", params={"purge": "true"}, headers=_service_headers())

            assert sandbox.removed is True

    def test_purge_tolerates_a_sandbox_that_cannot_remove(self, harness: Harness):
        """The base sandbox surface has `stop()` with no `remove` argument."""
        with harness.client() as client:
            _open_session(client, session_id="plain")
            sandbox = harness.built["plain"]
            sandbox.accepts_remove = False

            response = client.delete(
                "/sessions/plain", params={"purge": "true"}, headers=_service_headers()
            )

            assert response.status_code == 204
            assert sandbox.alive is False
            assert sandbox.removed is False


class TestWorkspaceSweep:
    """Workspaces outlive their sessions, so something has to reclaim them."""

    def _config(self, tmp_path, **kwargs):
        from pydantic_ai_backends.remote.server import SandboxdConfig

        return SandboxdConfig(token="t", workspace_root=str(tmp_path), **kwargs)

    def _aged(self, tmp_path, name: str, age: float) -> Path:
        directory = tmp_path / name
        (directory / "workspace").mkdir(parents=True)
        os.utime(directory, (0, 1_000_000 - age))
        return directory

    def test_nothing_is_swept_without_a_ttl(self, tmp_path):
        from pydantic_ai_backends.remote.server import sweep_workspaces

        old = self._aged(tmp_path, "old", age=10_000)

        assert sweep_workspaces(self._config(tmp_path), (), 1_000_000) == []
        assert old.is_dir()

    def test_an_unused_workspace_past_the_ttl_is_deleted(self, tmp_path):
        from pydantic_ai_backends.remote.server import sweep_workspaces

        old = self._aged(tmp_path, "old", age=10_000)

        swept = sweep_workspaces(self._config(tmp_path, workspace_ttl=100), (), 1_000_000)

        assert swept == ["old"]
        assert not old.exists()

    def test_a_recent_workspace_is_kept(self, tmp_path):
        from pydantic_ai_backends.remote.server import sweep_workspaces

        fresh = self._aged(tmp_path, "fresh", age=10)

        assert sweep_workspaces(self._config(tmp_path, workspace_ttl=100), (), 1_000_000) == []
        assert fresh.is_dir()

    def test_an_open_session_is_never_swept(self, tmp_path):
        """It may be older than the TTL precisely because it stayed open."""
        from pydantic_ai_backends.remote.server import sweep_workspaces

        old = self._aged(tmp_path, "busy", age=10_000)

        swept = sweep_workspaces(self._config(tmp_path, workspace_ttl=100), ["busy"], 1_000_000)

        assert swept == []
        assert old.is_dir()

    def test_files_are_ignored(self, tmp_path):
        import os

        from pydantic_ai_backends.remote.server import sweep_workspaces

        stray = tmp_path / "stray.txt"
        stray.write_text("not a workspace")
        os.utime(stray, (0, 0))

        assert sweep_workspaces(self._config(tmp_path, workspace_ttl=1), (), 1_000_000) == []
        assert stray.exists()

    def test_a_missing_root_sweeps_nothing(self, tmp_path):
        from pydantic_ai_backends.remote.server import sweep_workspaces

        config = self._config(tmp_path / "absent", workspace_ttl=1)

        assert sweep_workspaces(config, (), 1_000_000) == []

    def test_opening_a_session_refreshes_its_directory(self, tmp_path):
        """The sweep ages a directory from when its session was last opened."""
        config = self._config(tmp_path, workspace_ttl=100)
        _session_volumes(config, "s1")
        os.utime(tmp_path / "s1", (0, 0))

        _session_volumes(config, "s1")

        assert (tmp_path / "s1").stat().st_mtime > 0

    def test_a_workspace_deleted_mid_pass_does_not_abort_the_sweep(self, tmp_path, monkeypatch):
        """A purge runs on the same worker pool, so it can land between calls."""
        from pydantic_ai_backends.remote.server import sweep_workspaces

        for name in ("aged", "vanishing"):
            (tmp_path / name / "workspace").mkdir(parents=True)
            os.utime(tmp_path / name, (0, 0))

        real_stat = Path.stat

        def stat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
            if self.name == "vanishing":
                raise FileNotFoundError(2, "No such file or directory", str(self))
            return real_stat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", stat)

        swept = sweep_workspaces(self._config(tmp_path, workspace_ttl=1), [], 1_800_000_000.0)

        assert swept == ["aged"]
        assert not (tmp_path / "aged").exists()


class TestSweepLoop:
    """The background pass that reclaims workspaces."""

    def test_the_loop_runs_even_without_a_ttl(self, tmp_path):
        """It ends long-asleep sessions too, which no TTL governs."""
        harness = Harness(workspace_root=str(tmp_path))
        with harness.client():
            assert harness.app.state.service._sweep_task is not None

        harness = Harness(workspace_root=str(tmp_path), workspace_ttl=60)
        with harness.client():
            task = harness.app.state.service._sweep_task
            assert task is not None
        # Shutdown cancels it, so it cannot outlive the app.
        assert harness.app.state.service._sweep_task is None
        assert task.cancelled() or task.cancelling()

    async def test_a_pass_deletes_what_the_sweep_finds(self, tmp_path, monkeypatch):
        from pydantic_ai_backends.remote import server as server_mod

        harness = Harness(workspace_root=str(tmp_path), workspace_ttl=1, cleanup_interval=0)
        service = harness.app.state.service
        aged = tmp_path / "old"
        (aged / "workspace").mkdir(parents=True)
        os.utime(aged, (0, 0))

        passes: list[int] = []
        real_sweep = server_mod.sweep_workspaces

        def counted(*args: Any) -> list[str]:
            passes.append(1)
            return real_sweep(*args)

        monkeypatch.setattr(server_mod, "sweep_workspaces", counted)

        task = asyncio.create_task(service._sweep_loop())
        # Two passes: the one that finds the aged workspace, and one after that
        # finds nothing left to delete.
        assert await _wait_until(lambda: len(passes) >= 2)
        task.cancel()

        assert not aged.exists()
        assert not task.done()

    async def test_a_failing_pass_is_logged_and_the_loop_survives(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch, caplog
    ):
        """A loop that exits leaves every later workspace to accumulate."""
        from pydantic_ai_backends.remote import server as server_mod

        harness = Harness(workspace_root=str(tmp_path), workspace_ttl=1, cleanup_interval=0)
        service = harness.app.state.service
        calls: list[int] = []

        def explode(*args: Any, **kwargs: Any) -> list[str]:
            calls.append(1)
            raise RuntimeError("disk gone")

        monkeypatch.setattr(server_mod, "sweep_workspaces", explode)

        with caplog.at_level("ERROR"):
            task = asyncio.create_task(service._sweep_loop())
            assert await _wait_until(lambda: len(calls) >= 2)
            task.cancel()

        assert len(calls) >= 2
        assert "Sweep failed" in caplog.text


class TestWorkspaceArchiveRoutes:
    """Listing and reading a session's files with no sandbox running."""

    @pytest.fixture
    def stored(self, tmp_path):
        """A service with a workspace already on disk, and no session open."""
        harness = Harness(workspace_root=str(tmp_path))
        workspace = tmp_path / "cold" / "workspace"
        (workspace / "src").mkdir(parents=True)
        (workspace / "report.md").write_text("# Findings\nline two\nline three\n")
        (workspace / "src" / "app.py").write_text("print('hi')\n")
        return harness, workspace

    def test_listing_needs_no_container(self, stored):
        harness, _ = stored
        with harness.client() as client:
            response = client.post(
                "/workspaces/cold/ls", json={"path": "."}, headers=_service_headers()
            )

            assert response.status_code == 200
            rows = [wire.FileEntry.model_validate(row) for row in response.json()]
            assert [(r.name, r.is_dir) for r in rows] == [("src", True), ("report.md", False)]
            # Nothing was started to answer that.
            assert harness.built == {}

    def test_listing_reports_when_a_file_was_modified(self, stored):
        """A stored file's row carries its mtime; a directory's carries none."""
        harness, workspace = stored
        with harness.client() as client:
            response = client.post(
                "/workspaces/cold/ls", json={"path": "."}, headers=_service_headers()
            )

            rows = {row["name"]: row for row in response.json()}
            stat = (workspace / "report.md").stat()
            expected = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
            assert rows["report.md"]["modified_at"] == expected
            assert rows["src"]["modified_at"] is None

    def test_a_row_from_an_older_service_still_validates(self):
        """A service released before `modified_at` sends rows without it."""
        entry = wire.FileEntry.model_validate(
            {"name": "a.txt", "path": "a.txt", "is_dir": False, "size": 2}
        )

        assert entry.modified_at is None

    def test_reading_needs_no_container(self, stored):
        harness, _ = stored
        with harness.client() as client:
            response = client.post(
                "/workspaces/cold/read", json={"path": "report.md"}, headers=_service_headers()
            )

            content = wire.ReadResponse.model_validate(response.json()).content
            assert content.startswith("# Findings")
            assert harness.built == {}

    def test_an_in_container_path_resolves_to_the_same_file(self, stored):
        """A UI hands back exactly what a live listing showed it."""
        harness, _ = stored
        with harness.client() as client:
            response = client.post(
                "/workspaces/cold/read",
                json={"path": "/workspace/src/app.py"},
                headers=_service_headers(),
            )

            assert "print" in wire.ReadResponse.model_validate(response.json()).content

    def test_traversal_is_refused(self, stored):
        harness, _ = stored
        with harness.client() as client:
            response = client.post(
                "/workspaces/cold/read",
                json={"path": "../../../etc/passwd"},
                headers=_service_headers(),
            )

            assert response.status_code == 400
            assert "outside the workspace" in response.text

    def test_a_symlink_out_of_the_workspace_is_refused(self, stored):
        """Untrusted code in the sandbox can plant one; the host must not follow it."""
        harness, workspace = stored
        secret = workspace.parent.parent / "host-secret.txt"
        secret.write_text("do not read me")
        (workspace / "escape.txt").symlink_to(secret)

        with harness.client() as client:
            response = client.post(
                "/workspaces/cold/read",
                json={"path": "escape.txt"},
                headers=_service_headers(),
            )

            assert response.status_code == 400
            listed = client.post(
                "/workspaces/cold/ls", json={"path": "."}, headers=_service_headers()
            ).json()
            assert "escape.txt" not in [row["name"] for row in listed]

    def test_a_listing_through_a_link_is_refused(self, stored):
        harness, workspace = stored
        (workspace / "elsewhere").symlink_to(workspace.parent.parent)
        with harness.client() as client:
            response = client.post(
                "/workspaces/cold/ls", json={"path": "elsewhere"}, headers=_service_headers()
            )
        assert response.status_code == 400

    def test_a_link_inside_the_workspace_is_not_followed_either(self, stored):
        """Resolving and then opening left a window in which a live sandbox could
        swap the target for a link out; so no link is followed at all now."""
        harness, workspace = stored
        (workspace / "real.txt").write_text("inside\n")
        (workspace / "alias.txt").symlink_to("real.txt")

        with harness.client() as client:
            response = client.post(
                "/workspaces/cold/read_bytes",
                json={"path": "alias.txt"},
                headers=_service_headers(),
            )
            listed = client.post(
                "/workspaces/cold/ls", json={"path": "."}, headers=_service_headers()
            ).json()

        assert response.status_code == 400
        assert "alias.txt" not in [row["name"] for row in listed]

    def test_an_absolute_host_path_lands_inside_the_workspace(self, stored):
        """`/etc/passwd` becomes `etc/passwd` under the workspace, so it is absent."""
        harness, _ = stored
        with harness.client() as client:
            response = client.post(
                "/workspaces/cold/read",
                json={"path": "/etc/passwd"},
                headers=_service_headers(),
            )

            assert response.status_code == 404
            assert "etc/passwd" in response.text

    def test_a_missing_file_is_404(self, stored):
        harness, _ = stored
        with harness.client() as client:
            response = client.post(
                "/workspaces/cold/read", json={"path": "nope.md"}, headers=_service_headers()
            )

            assert response.status_code == 404

    def test_a_missing_workspace_is_404(self, stored):
        harness, _ = stored
        with harness.client() as client:
            response = client.post(
                "/workspaces/never/ls", json={"path": "."}, headers=_service_headers()
            )

            assert response.status_code == 404

    def test_listing_a_file_is_404(self, stored):
        harness, _ = stored
        with harness.client() as client:
            response = client.post(
                "/workspaces/cold/ls", json={"path": "report.md"}, headers=_service_headers()
            )

            assert response.status_code == 404

    def test_an_oversized_file_is_refused(self, tmp_path):
        harness = Harness(workspace_root=str(tmp_path), max_read_bytes=16)
        workspace = tmp_path / "big" / "workspace"
        workspace.mkdir(parents=True)
        (workspace / "huge.txt").write_text("x" * 100)

        with harness.client() as client:
            response = client.post(
                "/workspaces/big/read", json={"path": "huge.txt"}, headers=_service_headers()
            )

            assert response.status_code == 400
            assert "read limit" in response.text

    def test_without_workspace_root_the_archive_says_so(self, harness: Harness):
        with harness.client() as client:
            response = client.post(
                "/workspaces/any/ls", json={"path": "."}, headers=_service_headers()
            )

            assert response.status_code == 409
            assert "workspace_root" in response.text

    def test_a_session_token_is_not_enough(self, stored):
        """A reaped session has none, and the caller here is an application."""
        harness, _ = stored
        with harness.client() as client:
            _, session_token = _open_session(client, session_id="cold")

            response = client.post(
                "/workspaces/cold/ls",
                json={"path": "."},
                headers={wire.TOKEN_HEADER: session_token},
            )

            assert response.status_code == 401

    def test_a_pagination_footer_reports_what_is_left(self, stored):
        harness, _ = stored
        with harness.client() as client:
            response = client.post(
                "/workspaces/cold/read",
                json={"path": "report.md", "offset": 0, "limit": 1},
                headers=_service_headers(),
            )

            content = wire.ReadResponse.model_validate(response.json()).content
            assert "2 more lines" in content

    def test_reading_past_the_end(self, stored):
        harness, _ = stored
        with harness.client() as client:
            response = client.post(
                "/workspaces/cold/read",
                json={"path": "report.md", "offset": 500},
                headers=_service_headers(),
            )

            assert wire.ReadResponse.model_validate(response.json()).content == "[End of file]"


PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
)
"""A one-pixel PNG. Bytes that do not survive being decoded as text, which is
the whole reason `read_bytes` exists."""


class TestWorkspaceArchiveTree:
    """A directory and everything under it, in the one request a file browser makes."""

    @pytest.fixture
    def stored(self, tmp_path):
        harness = Harness(workspace_root=str(tmp_path))
        workspace = tmp_path / "cold" / "workspace"
        (workspace / "uploads" / "deep").mkdir(parents=True)
        (workspace / "uploads" / "deep" / "c.txt").write_text("c")
        (workspace / "uploads" / "b.txt").write_text("b")
        (workspace / "a.md").write_text("a")
        (workspace / "elsewhere").symlink_to("/etc")
        return harness, workspace

    @staticmethod
    def _tree(harness, **body):
        with harness.client() as client:
            response = client.post("/workspaces/cold/tree", json=body, headers=_service_headers())
        return response

    def test_every_level_comes_back_breadth_first(self, stored):
        harness, _ = stored
        response = self._tree(harness)

        assert response.status_code == 200
        tree = wire.TreeResponse.model_validate(response.json())
        assert [e.path for e in tree.entries] == [
            "uploads",
            "a.md",
            "uploads/deep",
            "uploads/b.txt",
            "uploads/deep/c.txt",
        ]
        assert tree.truncated is False
        # Links are left out, as `ls` leaves them, and nothing was started.
        assert harness.built == {}

    def test_one_level_is_ls_and_says_what_it_left_unopened(self, stored):
        harness, _ = stored
        tree = wire.TreeResponse.model_validate(self._tree(harness, max_depth=1).json())

        assert [e.path for e in tree.entries] == ["uploads", "a.md"]
        assert tree.truncated is True

    def test_the_entry_bound_truncates_only_when_more_remain(self, stored):
        harness, _ = stored
        cut = wire.TreeResponse.model_validate(self._tree(harness, max_entries=2).json())
        whole = wire.TreeResponse.model_validate(self._tree(harness, max_entries=5).json())

        assert [e.path for e in cut.entries] == ["uploads", "a.md"]
        assert cut.truncated is True
        assert len(whole.entries) == 5
        assert whole.truncated is False

    def test_a_subdirectory_that_cannot_be_read_marks_the_listing(self, stored, monkeypatch):
        """The sandbox may delete or relink a directory between two listings."""
        from pydantic_ai_backends.remote import _workspace

        harness, _ = stored
        real = _workspace._scan

        def flaky(root, path, *, limit):
            if path == "uploads":
                raise _workspace.WorkspacePathError("uploads became a link")
            return real(root, path, limit=limit)

        monkeypatch.setattr(_workspace, "_scan", flaky)
        tree = wire.TreeResponse.model_validate(self._tree(harness).json())

        assert [e.path for e in tree.entries] == ["uploads", "a.md"]
        assert tree.truncated is True

    def test_a_wide_directory_is_read_only_as_far_as_the_bound(self, tmp_path, monkeypatch):
        """AUD-1019-12: `max_entries=1` used to stat and sort a thousand files."""
        import os as os_module

        from pydantic_ai_backends.remote import _workspace

        workspace = tmp_path / "wide" / "workspace"
        workspace.mkdir(parents=True)
        for index in range(1000):
            (workspace / f"f{index:04}").write_text("x")
        read: list[str] = []
        real_scandir = os_module.scandir

        class Counting:
            def __init__(self, fd):
                self._inner = real_scandir(fd)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self._inner.close()

            def __iter__(self):
                for item in self._inner:
                    read.append(item.name)
                    yield item

        monkeypatch.setattr(_workspace.os, "scandir", Counting)
        entries, truncated = _workspace.walk_workspace(workspace, ".", max_depth=6, max_entries=1)

        assert len(entries) == 1
        assert truncated is True
        # The entry wanted, one more to learn there are more, and the name past
        # that which says the bound was reached - not the thousand.
        assert len(read) == 3

    def test_names_left_unread_mark_the_listing_even_short_of_the_bound(self, tmp_path):
        """Links are read and left out, so a directory can be cut short while the
        listing still holds fewer entries than it may."""
        from pydantic_ai_backends.remote import _workspace

        workspace = tmp_path / "linked" / "workspace"
        workspace.mkdir(parents=True)
        (workspace / "only.txt").write_text("x")
        for index in range(3):
            (workspace / f"link{index}").symlink_to("/etc")

        entries, truncated = _workspace.walk_workspace(workspace, ".", max_depth=6, max_entries=2)

        assert len(entries) <= 1
        assert truncated is True

    def test_the_start_is_checked_like_ls(self, stored):
        harness, _ = stored

        assert self._tree(harness, path="a.md").status_code == 404
        assert self._tree(harness, path="../..").status_code == 400
        assert self._tree(harness, path="elsewhere").status_code == 400

    def test_the_bounds_are_validated(self, stored):
        harness, _ = stored

        assert self._tree(harness, max_depth=0).status_code == 422
        assert self._tree(harness, max_entries=0).status_code == 422

    def test_the_client_returns_a_workspace_tree(self, stored):
        from pydantic_ai_backends.remote import WorkspaceArchive, WorkspaceTree

        harness, _ = stored
        with harness.client() as client:
            tree = WorkspaceArchive(token=SERVICE_TOKEN, client=client).tree(
                "cold", "uploads", max_depth=1
            )

        assert isinstance(tree, WorkspaceTree)
        assert [e["path"] for e in tree.entries] == ["uploads/deep", "uploads/b.txt"]
        assert tree.entries[1]["size"] == 1
        assert tree.truncated is True


class TestWorkspaceArchiveTrees:
    """Several workspaces in one request, each answered on its own."""

    @pytest.fixture
    def stored(self, tmp_path):
        harness = Harness(workspace_root=str(tmp_path))
        for name, files in {"one": ["a.md"], "two": ["b.txt", "c.txt"]}.items():
            workspace = tmp_path / name / "workspace"
            workspace.mkdir(parents=True)
            for file in files:
                (workspace / file).write_text(file)
        return harness

    def test_each_workspace_answers_in_the_order_asked(self, stored):
        with stored.client() as client:
            response = client.post(
                "/workspaces/trees",
                json={"sessions": ["two", "missing", "one"]},
                headers=_service_headers(),
            )

        assert response.status_code == 200
        results = wire.TreesResponse.model_validate(response.json()).results
        assert [r.session_id for r in results] == ["two", "missing", "one"]
        assert [e.path for e in results[0].tree.entries] == ["b.txt", "c.txt"]
        # One workspace that is not there is its own error, not the request's.
        assert (results[1].tree, results[1].status_code) == (None, 404)
        assert [e.path for e in results[2].tree.entries] == ["a.md"]
        assert stored.built == {}

    def test_the_request_is_bounded_and_needs_the_service_token(self, stored):
        with stored.client() as client:
            assert (
                client.post(
                    "/workspaces/trees", json={"sessions": []}, headers=_service_headers()
                ).status_code
                == 422
            )
            many = {"sessions": [f"s{i}" for i in range(wire.MAX_TREES + 1)]}
            assert (
                client.post("/workspaces/trees", json=many, headers=_service_headers()).status_code
                == 422
            )
            assert (
                client.post(
                    "/workspaces/trees", json={"sessions": ["../etc"]}, headers=_service_headers()
                ).status_code
                == 422
            )
            assert client.post("/workspaces/trees", json={"sessions": ["one"]}).status_code == 401

    def test_the_client_returns_a_tree_or_the_error_per_workspace(self, stored):
        from pydantic_ai_backends.remote import (
            WorkspaceArchive,
            WorkspaceArchiveError,
            WorkspaceTree,
        )

        with stored.client() as client:
            trees = WorkspaceArchive(token=SERVICE_TOKEN, client=client).trees(
                ["one", "missing"], max_depth=1
            )

        assert isinstance(trees["one"], WorkspaceTree)
        assert [e["path"] for e in trees["one"].entries] == ["a.md"]
        missing = trees["missing"]
        assert isinstance(missing, WorkspaceArchiveError)
        assert missing.status_code == 404


class TestWorkspaceArchiveClient:
    """The typed client raises, because no model is waiting on it."""

    @pytest.fixture
    def archive(self, tmp_path):
        from pydantic_ai_backends.remote import WorkspaceArchive

        harness = Harness(workspace_root=str(tmp_path))
        workspace = tmp_path / "cold" / "workspace"
        workspace.mkdir(parents=True)
        (workspace / "notes.md").write_text("kept\n")
        # A real PNG header, because the point of `read_bytes` is the files that
        # are not text - and "it round-trips" is only meaningful for bytes that
        # would not have survived a decode.
        (workspace / "chart.png").write_bytes(PNG_BYTES)
        with harness.client() as client:
            yield WorkspaceArchive(token=SERVICE_TOKEN, client=client)

    def test_ls_returns_file_infos(self, archive):
        assert [row["name"] for row in archive.ls("cold")] == ["chart.png", "notes.md"]

    def test_read_returns_the_content(self, archive):
        assert archive.read("cold", "notes.md") == "kept"

    def test_read_bytes_serves_a_file_a_decode_would_have_ruined(self, archive):
        """The acceptance criterion from the issue: the first four bytes are a PNG.

        `read` decodes and re-encodes, which for a PNG yields a file that
        downloads successfully and will not open - the worst available outcome, so
        a consumer serving downloads had to allowlist text suffixes and refuse the
        one thing an agent is most likely to have made.
        """
        raw = archive.read_bytes("cold", "chart.png")

        assert raw == PNG_BYTES
        assert raw[:4] == b"\x89PNG"

    def test_read_bytes_reads_text_faithfully_too(self, archive):
        """No suffix allowlist anywhere in it: bytes are bytes, and a caller that
        wants the decoded, sliced, line-numbered form calls `read`."""
        assert archive.read_bytes("cold", "notes.md") == b"kept\n"

    def test_read_bytes_raises_for_a_missing_file(self, archive):
        from pydantic_ai_backends.remote import WorkspaceArchiveError

        with pytest.raises(WorkspaceArchiveError) as excinfo:
            archive.read_bytes("cold", "nothing.png")

        assert excinfo.value.status_code == 404

    def test_read_bytes_refuses_a_file_over_the_services_read_ceiling(self, tmp_path):
        """The ceiling is the service's, not the caller's: `read_bytes` returns a
        whole file, so without it a caller could ask the daemon to hold an
        arbitrarily large one in memory on their behalf."""
        from pydantic_ai_backends.remote import WorkspaceArchive, WorkspaceArchiveError

        harness = Harness(workspace_root=str(tmp_path), max_read_bytes=8)
        workspace = tmp_path / "cold" / "workspace"
        workspace.mkdir(parents=True)
        (workspace / "big.png").write_bytes(PNG_BYTES)

        with harness.client() as client:
            archive = WorkspaceArchive(token=SERVICE_TOKEN, client=client)
            with pytest.raises(WorkspaceArchiveError) as excinfo:
                archive.read_bytes("cold", "big.png")

        assert excinfo.value.status_code == 400
        assert "read limit" in str(excinfo.value)

    def test_read_bytes_refuses_a_path_outside_the_workspace(self, archive):
        """The archive reads the host volume directly, so this is the one that
        matters: a session id and a path are both attacker-shaped."""
        from pydantic_ai_backends.remote import WorkspaceArchiveError

        with pytest.raises(WorkspaceArchiveError) as excinfo:
            archive.read_bytes("cold", "../../etc/passwd")

        assert excinfo.value.status_code == 400

    def test_a_missing_workspace_raises_with_the_status(self, archive):
        from pydantic_ai_backends.remote import WorkspaceArchiveError

        with pytest.raises(WorkspaceArchiveError) as excinfo:
            archive.ls("never")

        assert excinfo.value.status_code == 404

    def test_an_unreachable_service_raises(self):
        from pydantic_ai_backends.remote import WorkspaceArchive, WorkspaceArchiveError

        class Broken:
            def post(self, *args: Any, **kwargs: Any) -> Any:
                raise OSError("connection refused")

        archive = WorkspaceArchive(token="t", client=Broken())

        with pytest.raises(WorkspaceArchiveError, match="Could not reach"):
            archive.read("any", "file.txt")

        assert archive.close() is None

    def test_it_builds_its_own_client_when_not_given_one(self):
        from pydantic_ai_backends.remote import WorkspaceArchive

        archive = WorkspaceArchive("http://sandboxd:8080", token="t")
        try:
            assert archive._owns_client is True
        finally:
            archive.close()


class TestSandboxRuntimeEntries:
    """The allowlist entry, which is the only thing a client can name."""

    def test_a_bare_image_string_still_works(self):
        config = SandboxdConfig(token="t", runtimes={"a": "img-a"}, default_runtime="a")

        _, runtime = config.resolve_runtime("a")

        assert runtime.image == "img-a"
        assert runtime.builds is False

    def test_exactly_one_of_image_or_runtime_is_required(self):
        from pydantic_ai_backends.remote.server import SandboxRuntime

        with pytest.raises(ValueError, match="exactly one"):
            SandboxRuntime()
        with pytest.raises(ValueError, match="exactly one"):
            SandboxRuntime(image="img", runtime="python-minimal")

    def test_a_named_built_in_runtime_resolves(self):
        from pydantic_ai_backends.remote.server import SandboxRuntime

        entry = SandboxRuntime(runtime="python-datascience")

        assert entry.builds is True
        assert entry.resolved_runtime().name == "python-datascience"
        assert "pandas" in entry.describes()
        assert "package(s)" in entry.image_label()

    def test_a_ready_made_runtime_config_reports_its_image(self):
        from pydantic_ai_backends.remote.server import SandboxRuntime

        entry = SandboxRuntime(runtime="node-minimal")

        assert entry.image_label() == "node:24-slim"

    def test_a_description_overrides_the_derived_one(self):
        from pydantic_ai_backends.remote.server import SandboxRuntime

        entry = SandboxRuntime(image="img", description="the house image")

        assert entry.describes() == "the house image"

    def test_a_bare_image_describes_itself(self):
        from pydantic_ai_backends.remote.server import SandboxRuntime

        assert SandboxRuntime(image="img-a").describes() == "img-a"

    def test_a_built_runtime_without_a_description_says_what_it_builds(self):
        from pydantic_ai_backends.remote.server import SandboxRuntime
        from pydantic_ai_backends.types import RuntimeConfig

        entry = SandboxRuntime(runtime=RuntimeConfig(name="bare", base_image="python:3.12-slim"))

        assert entry.describes() == "built from python:3.12-slim"


class TestPerRuntimeCeilings:
    """One number for a whole service starves some runtimes and over-commits others."""

    def _config(self, **kwargs):
        from pydantic_ai_backends.remote.server import SandboxRuntime

        return SandboxdConfig(
            token="t",
            runtimes={
                "small": "python:3.12-slim",
                "big": SandboxRuntime(image="python:3.12-slim", mem_limit="8g", cpus=4.0),
            },
            default_runtime="small",
            **kwargs,
        )

    def test_a_runtime_without_ceilings_takes_the_service_defaults(self):
        config = self._config(mem_limit="512m", cpus=1.0, pids_limit=128)

        limits = config.limits_for(config.resolve_runtime("small")[1])

        assert limits == {
            "mem_limit": "512m",
            "memswap_limit": None,
            "cpus": 1.0,
            "cpu_shares": None,
            "pids_limit": 128,
            "network_mode": "none",
            "oci_runtime": None,
        }

    def test_a_runtime_may_raise_above_the_service_default(self):
        """The service value is a default, not a maximum."""
        config = self._config(mem_limit="512m", cpus=1.0)

        limits = config.limits_for(config.resolve_runtime("big")[1])

        assert limits["mem_limit"] == "8g"
        assert limits["cpus"] == 4.0

    def test_an_unset_ceiling_on_both_stays_unlimited(self):
        config = self._config(mem_limit=None, cpus=None, pids_limit=None)

        limits = config.limits_for(config.resolve_runtime("small")[1])

        assert limits["mem_limit"] is None
        assert limits["pids_limit"] is None

    def test_one_runtime_can_be_given_the_network(self):
        from pydantic_ai_backends.remote.server import SandboxRuntime

        config = SandboxdConfig(
            token="t",
            runtimes={
                "offline": "python:3.12-slim",
                "online": SandboxRuntime(image="python:3.12-slim", network_mode="bridge"),
            },
            default_runtime="offline",
        )

        assert config.limits_for(config.resolve_runtime("offline")[1])["network_mode"] == "none"
        assert config.limits_for(config.resolve_runtime("online")[1])["network_mode"] == "bridge"

    def test_the_builder_applies_the_runtime_ceilings(self):
        from pydantic_ai_backends.remote.server import (
            SandboxRuntime,
            _default_builder,
        )

        config = self._config(mem_limit="512m", cpus=1.0)

        sandbox = _default_builder(config)(
            "s1",
            SandboxRuntime(image="python:3.12-slim", mem_limit="8g", cpus=4.0, pids_limit=1024),
        )

        assert sandbox._mem_limit == "8g"
        assert sandbox._cpus == 4.0
        assert sandbox._pids_limit == 1024

    def test_the_builder_forces_the_service_work_dir_on_a_built_runtime(self):
        """The volume mount, the archive and a client's paths must agree on one."""
        from pydantic_ai_backends.remote.server import (
            SandboxRuntime,
            _default_builder,
        )

        config = SandboxdConfig(
            token="t",
            runtimes={"node": SandboxRuntime(runtime="node-react")},
            default_runtime="node",
            work_dir="/srv",
        )

        sandbox = _default_builder(config)("s1", SandboxRuntime(runtime="node-react"))

        # node-react asks for /app; the service's directory wins.
        assert sandbox.runtime.work_dir == "/srv"
        assert sandbox._work_dir == "/srv"


class TestRuntimePolicyReporting:
    """An operator has to be able to read the catalogue off the running service."""

    def test_each_runtime_reports_its_effective_ceilings(self):
        from pydantic_ai_backends.remote.server import SandboxRuntime

        harness = Harness(mem_limit="512m", cpus=1.0)
        harness.config.runtimes["heavy"] = SandboxRuntime(
            runtime="python-datascience", mem_limit="4g", description="crunching"
        )
        with harness.client() as client:
            policy = wire.ServicePolicy.model_validate(
                client.get("/policy", headers=_service_headers()).json()
            )

        by_alias = {row.alias: row for row in policy.runtimes}
        assert by_alias["heavy"].mem_limit == "4g"
        assert by_alias["heavy"].cpus == 1.0  # inherited
        assert by_alias["heavy"].builds is True
        assert by_alias["heavy"].description == "crunching"
        assert by_alias["python"].mem_limit == "512m"
        assert by_alias["python"].builds is False


class TestShippedCatalogues:
    """What an operator gets by default, and what they can opt into."""

    def test_only_the_coding_runtime_builds_by_default(self):
        """`coding` is the one entry worth a build, and it is not left alone.

        A sandbox for an agent working on code without `git` is not one, so the
        default pays for a build — covered by `prewarm` at startup rather than
        inside a request. The ready-made entries stay beside it so a host that
        cannot reach a Debian mirror still has something that runs.
        """
        from pydantic_ai_backends.remote.server import DEFAULT_RUNTIMES

        building = {alias for alias, entry in DEFAULT_RUNTIMES.items() if entry.builds}

        assert building == {"coding"}
        assert set(DEFAULT_RUNTIMES) - building

    def test_the_default_allowlist_is_the_config_default(self):
        from pydantic_ai_backends.remote.server import DEFAULT_RUNTIMES

        config = SandboxdConfig(token="t")

        assert set(config.runtimes) == set(DEFAULT_RUNTIMES)
        assert config.default_runtime == "coding"

    def test_a_custom_allowlist_defaults_to_whichever_entry_is_listed_first(self):
        """Naming a fixed alias would make every custom allowlist carry that key."""
        config = SandboxdConfig(token="t", runtimes={"mine": "img", "other": "img2"})

        assert config.default_runtime == "mine"

    def test_naming_one_explicitly_still_wins(self):
        config = SandboxdConfig(
            token="t", runtimes={"mine": "img", "other": "img2"}, default_runtime="other"
        )

        assert config.default_runtime == "other"

    def test_naming_one_that_is_not_allowed_is_still_refused(self):
        with pytest.raises(ValueError, match="is not in runtimes"):
            SandboxdConfig(token="t", runtimes={"mine": "img"}, default_runtime="absent")

    def test_the_suggested_catalogue_is_usable_as_is(self):
        from pydantic_ai_backends.remote.server import SUGGESTED_RUNTIMES

        config = SandboxdConfig(token="t", runtimes=SUGGESTED_RUNTIMES, default_runtime="python")

        for alias in config.runtimes:
            _, runtime = config.resolve_runtime(alias)
            assert runtime.image_label()
            assert config.limits_for(runtime)["mem_limit"]

    def test_only_the_runtimes_that_need_it_are_given_the_network(self):
        """Network access is the decision most worth being explicit about.

        Pinning the set means adding a networked runtime is a deliberate edit
        here rather than something that slips into the catalogue.
        """
        from pydantic_ai_backends.remote.server import SUGGESTED_RUNTIMES

        online = {
            alias for alias, entry in SUGGESTED_RUNTIMES.items() if entry.network_mode == "bridge"
        }

        # Scraping fetches pages; polyglot exists to install what it is missing;
        # coding installs whatever the project it is working on declares.
        assert online == {"python-scraping", "polyglot", "coding"}


class TestTmpfsAndCpuShares:
    """Two knobs that only matter on a host small enough to notice."""

    def test_every_sandbox_gets_an_in_memory_tmp_by_default(self):
        """Scratch writes otherwise land in the overlay and grow the disk."""
        from pydantic_ai_backends.remote.server import (
            SandboxRuntime,
            _default_builder,
        )

        config = SandboxdConfig(token="t")
        sandbox = _default_builder(config)("s1", SandboxRuntime(image="python:3.12-slim"))

        assert sandbox._tmpfs == {"/tmp": "size=64m"}

    def test_tmpfs_can_be_turned_off(self):
        from pydantic_ai_backends.remote.server import (
            SandboxRuntime,
            _default_builder,
        )

        config = SandboxdConfig(token="t", tmpfs_size=None)
        sandbox = _default_builder(config)("s1", SandboxRuntime(image="python:3.12-slim"))

        assert sandbox._tmpfs == {}

    def test_the_tmpfs_mount_is_executable(self):
        """Docker mounts a tmpfs noexec, which breaks pip building from source."""
        from pydantic_ai_backends.backends.docker.sandbox import DockerSandbox

        sandbox = DockerSandbox(tmpfs={"/tmp": "size=64m"})

        assert sandbox._run_kwargs()["tmpfs"] == {"/tmp": "size=64m,exec"}

    def test_an_explicit_exec_is_not_repeated(self):
        from pydantic_ai_backends.backends.docker.sandbox import DockerSandbox

        sandbox = DockerSandbox(tmpfs={"/tmp": "size=64m,exec"})

        assert sandbox._run_kwargs()["tmpfs"] == {"/tmp": "size=64m,exec"}

    def test_options_may_be_only_exec(self):
        from pydantic_ai_backends.backends.docker.sandbox import DockerSandbox

        assert DockerSandbox(tmpfs={"/tmp": ""})._run_kwargs()["tmpfs"] == {"/tmp": "exec"}

    def test_cpu_shares_reach_the_container(self):
        from pydantic_ai_backends.backends.docker.sandbox import DockerSandbox

        kwargs = DockerSandbox(cpu_shares=512)._run_kwargs()

        assert kwargs["cpu_shares"] == 512

    def test_a_runtime_may_set_its_own_weight(self):
        from pydantic_ai_backends.remote.server import SandboxRuntime

        config = SandboxdConfig(
            token="t",
            runtimes={
                "light": SandboxRuntime(image="python:3.12-slim", cpu_shares=256),
                "heavy": "python:3.12-slim",
            },
            default_runtime="light",
            cpu_shares=1024,
        )

        assert config.limits_for(config.resolve_runtime("light")[1])["cpu_shares"] == 256
        assert config.limits_for(config.resolve_runtime("heavy")[1])["cpu_shares"] == 1024

    def test_shares_are_visible_in_the_policy(self):
        harness = Harness(cpu_shares=512, tmpfs_size="128m")
        with harness.client() as client:
            policy = wire.ServicePolicy.model_validate(
                client.get("/policy", headers=_service_headers()).json()
            )

        assert policy.cpu_shares == 512
        assert policy.tmpfs_size == "128m"
        assert all(row.cpu_shares == 512 for row in policy.runtimes)


class TestPrewarming:
    """The first session on a built runtime should not pay for the build."""

    async def test_the_allowlist_is_warmed_at_startup(self):
        warmed: list[int] = []
        harness = Harness()
        service = harness.app.state.service
        service._prewarm = lambda: warmed.append(1)

        with harness.client():
            for _ in range(100):
                await asyncio.sleep(0)
                if warmed:
                    break

        assert warmed == [1]

    async def test_it_can_be_turned_off(self):
        warmed: list[int] = []
        harness = Harness(prewarm=False)
        service = harness.app.state.service
        service._prewarm = lambda: warmed.append(1)

        with harness.client():
            for _ in range(20):
                await asyncio.sleep(0)

        assert warmed == []
        assert service._prewarm_task is None

    async def test_a_failure_does_not_take_the_service_down(self, caplog):
        def explode() -> None:
            raise RuntimeError("no daemon")

        harness = Harness()
        harness.app.state.service._prewarm = explode

        with caplog.at_level("ERROR"), harness.client() as client:
            for _ in range(100):
                await asyncio.sleep(0)
                if "Prewarming" in caplog.text:
                    break
            assert client.get("/healthz").status_code == 200

        assert "Prewarming the runtime allowlist failed" in caplog.text

    def test_an_injected_builder_gets_no_prewarm(self):
        """Nothing else knows how to warm a builder the service did not make."""
        assert Harness().app.state.service._prewarm is None

    def test_the_default_path_does_get_one(self):
        from pydantic_ai_backends.remote.server import create_app

        app = create_app(SandboxdConfig(token="t"))

        assert app.state.service._prewarm is not None

    def test_the_routine_pulls_ready_images_and_builds_the_rest(self, monkeypatch):
        from pydantic_ai_backends.remote import server as server_mod
        from pydantic_ai_backends.remote.server import SandboxRuntime, _default_prewarm

        pulled: list[str] = []
        built: list[str] = []

        module = types.ModuleType("pydantic_ai_backends.backends.docker._client")
        module.docker_client = lambda: object()
        monkeypatch.setitem(sys.modules, "pydantic_ai_backends.backends.docker._client", module)

        image_module = types.ModuleType("pydantic_ai_backends.backends.docker._image")
        image_module.pull_if_absent = lambda _client, image: bool(pulled.append(image)) or True
        image_module.resolve_image = lambda _client, runtime, _fallback: built.append(runtime.name)
        monkeypatch.setitem(
            sys.modules, "pydantic_ai_backends.backends.docker._image", image_module
        )

        config = SandboxdConfig(
            token="t",
            runtimes={
                "ready": "python:3.12-slim",
                "builds": SandboxRuntime(runtime="python-datascience"),
            },
            default_runtime="ready",
            work_dir="/srv",
        )

        _default_prewarm(config)()

        assert pulled == ["python:3.12-slim"]
        assert built == ["python-datascience"]
        assert server_mod is not None

    def test_one_bad_runtime_does_not_stop_the_others(self, monkeypatch, caplog):
        from pydantic_ai_backends.remote.server import _default_prewarm

        pulled: list[str] = []

        client_module = types.ModuleType("pydantic_ai_backends.backends.docker._client")
        client_module.docker_client = lambda: object()
        monkeypatch.setitem(
            sys.modules, "pydantic_ai_backends.backends.docker._client", client_module
        )

        def pull(_client, image):
            if "broken" in image:
                raise RuntimeError("manifest unknown")
            pulled.append(image)
            return True

        image_module = types.ModuleType("pydantic_ai_backends.backends.docker._image")
        image_module.pull_if_absent = pull
        image_module.resolve_image = lambda *a: None
        monkeypatch.setitem(
            sys.modules, "pydantic_ai_backends.backends.docker._image", image_module
        )

        config = SandboxdConfig(
            token="t",
            runtimes={"a-broken": "broken:1", "z-fine": "python:3.12-slim"},
            default_runtime="z-fine",
        )

        monkeypatch.setattr("pydantic_ai_backends.remote.server.time.sleep", lambda _s: None)
        with caplog.at_level("ERROR"):
            _default_prewarm(config)()

        assert pulled == ["python:3.12-slim"]
        assert "Could not prepare runtime a-broken" in caplog.text

    def _fake_docker(self, monkeypatch, resolve) -> None:
        client_module = types.ModuleType("pydantic_ai_backends.backends.docker._client")
        client_module.docker_client = lambda: object()
        monkeypatch.setitem(
            sys.modules, "pydantic_ai_backends.backends.docker._client", client_module
        )
        image_module = types.ModuleType("pydantic_ai_backends.backends.docker._image")
        image_module.pull_if_absent = lambda _client, _image: False
        image_module.resolve_image = resolve
        monkeypatch.setitem(
            sys.modules, "pydantic_ai_backends.backends.docker._image", image_module
        )

    def test_a_build_that_fails_once_is_tried_again(self, monkeypatch, caplog):
        """The first build of a changed runtime on a production host died
        exporting a layer, and the next one succeeded."""
        from pydantic_ai_backends.remote.server import SandboxRuntime, prepare_runtimes

        tries: list[str] = []

        def resolve(_client, runtime, _fallback):
            tries.append(runtime.name)
            if len(tries) == 1:
                raise RuntimeError("failed to export layer: CreateDiff")

        self._fake_docker(monkeypatch, resolve)
        waited: list[float] = []
        config = SandboxdConfig(
            token="t",
            runtimes={"lab": SandboxRuntime(runtime="python-datascience")},
            default_runtime="lab",
        )

        with caplog.at_level("WARNING"):
            failed = prepare_runtimes(config, attempts=2, pause=7, sleep=waited.append)

        assert failed == []
        assert tries == ["python-datascience", "python-datascience"]
        assert waited == [7]
        assert "attempt 1 of 2" in caplog.text

    @pytest.mark.parametrize("sandbox_uid", [None, 10001])
    def test_what_is_prepared_is_what_a_session_runs(self, monkeypatch, sandbox_uid):
        """AUD-1019-08: prepare overrode the work directory and not the sandbox
        user, so with `sandbox_uid` it built an image no session asked for."""
        from pydantic_ai_backends.remote.server import (
            SandboxRuntime,
            _default_builder,
            prepare_runtimes,
        )

        prepared: list[object] = []
        self._fake_docker(monkeypatch, lambda _client, runtime, _fallback: prepared.append(runtime))
        runtime = SandboxRuntime(runtime="python-datascience")
        config = SandboxdConfig(
            token="t", runtimes={"lab": runtime}, default_runtime="lab", sandbox_uid=sandbox_uid
        )

        prepare_runtimes(config, attempts=1)
        session = _default_builder(config)("s-1", runtime)

        assert prepared == [session._runtime]

    def test_a_runtime_that_never_builds_is_named(self, monkeypatch):
        from pydantic_ai_backends.remote.server import SandboxRuntime, prepare_runtimes

        def resolve(_client, _runtime, _fallback):
            raise RuntimeError("no space left on device")

        self._fake_docker(monkeypatch, resolve)
        config = SandboxdConfig(
            token="t",
            runtimes={
                "lab": SandboxRuntime(runtime="python-datascience"),
                "plain": "python:3.12-slim",
            },
            default_runtime="plain",
        )

        failed = prepare_runtimes(config, attempts=3, sleep=lambda _s: None)

        assert failed == ["lab"]

    def test_the_background_pass_tries_each_runtime_twice(self, monkeypatch):
        from pydantic_ai_backends.remote import server as server_mod

        calls: list[dict[str, object]] = []
        monkeypatch.setattr(
            server_mod, "prepare_runtimes", lambda _config, **kwargs: calls.append(kwargs) or []
        )

        server_mod._default_prewarm(SandboxdConfig(token="t"))()

        assert calls == [{"attempts": 2}]


class TestUsageSamplingScales:
    """One stats call costs over a second, so N of them cannot be sequential."""

    async def test_samples_are_taken_concurrently(self, monkeypatch: pytest.MonkeyPatch):
        """Every sample must start before any sample can finish."""
        samples_started = threading.Barrier(6, timeout=10)
        original_sample = FakeSandbox.resource_usage

        def sample_after_all_started(sandbox: FakeSandbox) -> SandboxUsage | None:
            # A sequential implementation breaks the barrier; runner load does
            # not determine whether the six samples overlap.
            samples_started.wait()
            return original_sample(sandbox)

        monkeypatch.setattr(FakeSandbox, "resource_usage", sample_after_all_started)
        harness = Harness()
        with harness.client() as client:
            for index in range(6):
                _open_session(client, session_id=f"s-{index}")

            for sandbox in harness.built.values():
                sandbox.usage = SandboxUsage(memory_bytes=1024)

            service = harness.app.state.service
            listing = await service.listing(usage=True)

        assert len(listing.sessions) == 6
        assert all(sandbox.usage_calls == 1 for sandbox in harness.built.values())

    async def test_a_sample_is_reused_within_the_cache_window(self):
        harness = Harness()
        with harness.client() as client:
            _open_session(client, session_id="cached")
            sandbox = harness.built["cached"]
            sandbox.usage = SandboxUsage(memory_bytes=2048)
            service = harness.app.state.service

            await service.listing(usage=True)
            await service.listing(usage=True)
            await service.listing(usage=True)

        assert sandbox.usage_calls == 1

    async def test_the_cache_expires(self, monkeypatch):
        """Advance the service's clock, not the process's.

        This patched `server_mod.time.monotonic`, which is the global function —
        and therefore the one the event loop schedules against. Freezing it to a
        constant behind real time stalls timers and makes everything running
        concurrently racy; the test failed under a newer starlette/httpx stack
        while passing under the older one, on a change that touched neither.
        """
        from pydantic_ai_backends.remote import server as server_mod

        harness = Harness()
        with harness.client() as client:
            _open_session(client, session_id="expiring")
            sandbox = harness.built["expiring"]
            sandbox.usage = SandboxUsage(memory_bytes=2048)
            service = harness.app.state.service

            # Seeded from where the service already is, so the clock only ever
            # moves forwards: a sample taken before the patch must not read as
            # newer than "now" and stay fresh for good.
            clock = [service.now()]
            monkeypatch.setattr(service, "now", lambda: clock[0])
            await service.listing(usage=True)
            clock[0] += server_mod.USAGE_CACHE_SECONDS + 0.1
            await service.listing(usage=True)

        assert sandbox.usage_calls == 2

    async def test_nothing_is_sampled_when_usage_is_not_asked_for(self):
        harness = Harness()
        with harness.client() as client:
            _open_session(client, session_id="unsampled")
            sandbox = harness.built["unsampled"]
            sandbox.usage = SandboxUsage(memory_bytes=2048)

            listing = await harness.app.state.service.listing(usage=False)

        assert sandbox.usage_calls == 0
        assert listing.sessions[0].usage is None

    async def test_a_released_session_drops_its_cached_sample(self):
        harness = Harness()
        with harness.client() as client:
            _open_session(client, session_id="dropped")
            harness.built["dropped"].usage = SandboxUsage(memory_bytes=1)
            service = harness.app.state.service
            await service.listing(usage=True)

            await service.close_session("dropped")

        assert "dropped" not in service._usage_cache


class TestUncappedSessions:
    """`max_sessions=None` is for hosts where something else does the bounding."""

    def test_the_ceiling_can_be_removed(self):
        config = SandboxdConfig(token="t", max_sessions=None)

        assert config.max_sessions is None

    def test_an_uncapped_service_reports_it(self):
        harness = Harness(max_sessions=None)
        with harness.client() as client:
            listing = wire.SessionList.model_validate(
                client.get("/sessions", headers=_service_headers()).json()
            )

        assert listing.limit is None

    async def test_nothing_is_evicted_without_a_ceiling(self, tmp_path):
        harness = Harness(max_sessions=None, evict_idle_after=0, workspace_root=str(tmp_path))
        with harness.client():
            assert await harness.app.state.service.make_room() is None


class TestEviction:
    """Turning the session ceiling into a working-set size."""

    def _harness(self, tmp_path, **kwargs) -> Harness:
        return Harness(workspace_root=str(tmp_path), **kwargs)

    def test_eviction_needs_a_workspace_to_come_back_to(self):
        with pytest.raises(ValueError, match="evict_idle_after needs workspace_root"):
            SandboxdConfig(token="t", evict_idle_after=60)

    async def test_the_least_recently_used_idle_session_makes_room(self, tmp_path):
        harness = self._harness(tmp_path, max_sessions=2, evict_idle_after=0)
        with harness.client() as client:
            _open_session(client, session_id="oldest")
            _open_session(client, session_id="newest")
            harness.built["oldest"]._last_activity = time.time() - 500
            harness.built["newest"]._last_activity = time.time()

            response = client.post(
                "/sessions", json={"session_id": "third"}, headers=_service_headers()
            )

            assert response.status_code == 200
            service = harness.app.state.service
            # Hibernated, not closed: the record survives so the caller's token
            # and event log do, and only the sandbox is given up.
            assert "oldest" not in service.manager.sessions
            assert service._sessions["oldest"].hibernated_at is not None
            assert "newest" in service.manager.sessions
            assert "third" in service.manager.sessions

    async def test_an_evicted_session_keeps_its_workspace(self, tmp_path):
        """Which is what makes eviction cheap rather than destructive."""
        harness = self._harness(tmp_path, max_sessions=1, evict_idle_after=0)
        with harness.client() as client:
            _open_session(client, session_id="kept")
            harness.built["kept"]._last_activity = time.time() - 500

            client.post("/sessions", json={"session_id": "next"}, headers=_service_headers())

        assert (tmp_path / "kept" / "workspace").is_dir()

    async def test_a_busy_session_is_not_evicted(self, tmp_path):
        """Killing an agent's work to serve someone's first request is worse."""
        harness = self._harness(tmp_path, max_sessions=1, evict_idle_after=60)
        with harness.client() as client:
            _open_session(client, session_id="busy")
            harness.built["busy"]._last_activity = time.time()

            response = client.post(
                "/sessions", json={"session_id": "next"}, headers=_service_headers()
            )

            assert response.status_code == 429
            assert "busy" in harness.app.state.service._sessions

    async def test_without_the_setting_the_cap_still_refuses(self, tmp_path):
        harness = self._harness(tmp_path, max_sessions=1)
        with harness.client() as client:
            _open_session(client, session_id="only")
            harness.built["only"]._last_activity = time.time() - 5000

            response = client.post(
                "/sessions", json={"session_id": "next"}, headers=_service_headers()
            )

            assert response.status_code == 429

    async def test_room_is_only_made_when_the_pool_is_full(self, tmp_path):
        harness = self._harness(tmp_path, max_sessions=5, evict_idle_after=0)
        with harness.client() as client:
            _open_session(client, session_id="alone")
            harness.built["alone"]._last_activity = time.time() - 500

            assert await harness.app.state.service.make_room() is None
            assert "alone" in harness.app.state.service._sessions

    def test_the_setting_is_visible_in_the_policy(self, tmp_path):
        harness = self._harness(tmp_path, evict_idle_after=45)
        with harness.client() as client:
            policy = wire.ServicePolicy.model_validate(
                client.get("/policy", headers=_service_headers()).json()
            )

        assert policy.evict_idle_after == 45


class TestHibernation:
    """An evicted session gives up its sandbox, not its identity."""

    def _harness(self, tmp_path, **kwargs) -> Harness:
        return Harness(workspace_root=str(tmp_path), evict_idle_after=0, **kwargs)

    async def test_a_hibernated_session_is_still_listed(self, tmp_path):
        harness = self._harness(tmp_path)
        with harness.client() as client:
            _open_session(client, session_id="asleep")
            await harness.app.state.service.hibernate("asleep")

            listing = wire.SessionList.model_validate(
                client.get("/sessions", headers=_service_headers()).json()
            )

        assert [session.session_id for session in listing.sessions] == ["asleep"]
        assert listing.sessions[0].state == "hibernated"
        assert listing.sessions[0].alive is False

    async def test_inspecting_one_reports_it_rather_than_404(self, tmp_path):
        """Looking at a session must not wake it, and must not lose it either."""
        harness = self._harness(tmp_path)
        with harness.client() as client:
            _open_session(client, session_id="asleep")
            service = harness.app.state.service
            await service.hibernate("asleep")

            response = client.get("/sessions/asleep?usage=true", headers=_service_headers())

            assert response.status_code == 200
            info = wire.SessionInfo.model_validate(response.json())
            assert info.state == "hibernated"
            assert info.usage is None
            # Still asleep: inspection has no side effects.
            assert "asleep" not in service.manager.sessions

    async def test_the_next_command_wakes_it_on_the_same_token(self, tmp_path):
        harness = self._harness(tmp_path)
        with harness.client() as client:
            _, token = _open_session(client, session_id="asleep")
            service = harness.app.state.service
            await service.hibernate("asleep")

            response = client.post(
                "/sessions/asleep/run",
                json=_run("echo hi"),
                headers={wire.TOKEN_HEADER: token},
            )

            assert response.status_code == 200
            assert "asleep" in service.manager.sessions
            assert service._sessions["asleep"].hibernated_at is None

    async def test_reopening_one_wakes_it(self, tmp_path):
        harness = self._harness(tmp_path)
        with harness.client() as client:
            _open_session(client, session_id="asleep")
            service = harness.app.state.service
            await service.hibernate("asleep")

            response = client.post(
                "/sessions",
                json={"session_id": "asleep", "reuse": True},
                headers=_service_headers(),
            )

            assert response.status_code == 200
            created = wire.SessionCreated.model_validate(response.json())
            assert created.session.state == "running"
            assert "asleep" in service.manager.sessions

    async def test_waking_is_refused_when_every_slot_is_busy(self, tmp_path):
        """Backpressure, not an error: the work is still there to come back to."""
        harness = Harness(workspace_root=str(tmp_path), max_sessions=1, evict_idle_after=60)
        with harness.client() as client:
            _, token = _open_session(client, session_id="asleep")
            service = harness.app.state.service
            await service.hibernate("asleep")
            _open_session(client, session_id="busy")
            harness.built["busy"]._last_activity = time.time()

            response = client.post(
                "/sessions/asleep/run",
                json=_run("echo hi"),
                headers={wire.TOKEN_HEADER: token},
            )

            assert response.status_code == 429
            assert "Cannot wake session asleep" in response.json()["detail"]

    async def test_one_asleep_past_the_idle_timeout_is_closed(self, tmp_path):
        harness = self._harness(tmp_path, idle_timeout=0)
        with harness.client() as client:
            _open_session(client, session_id="forgotten")
            service = harness.app.state.service
            await service.hibernate("forgotten")

            await service._reap_hibernated()

            assert "forgotten" not in service._sessions

    async def test_one_asleep_with_an_operation_under_way_is_kept(self, tmp_path):
        """AUD-1019-06: a native read of a sleeping session was ended under it."""
        harness = self._harness(tmp_path, idle_timeout=0)
        with harness.client() as client:
            _open_session(client, session_id="busy")
            service = harness.app.state.service
            await service.hibernate("busy")

            with service.observe("busy", "read", "/workspace/a"):
                await service._reap_hibernated()

            assert "busy" in service._sessions

    async def test_a_native_file_operation_on_one_asleep_counts_as_activity(self, tmp_path):
        harness = self._harness(tmp_path)
        with harness.client() as client:
            _, token = _open_session(client, session_id="asleep")
            service = harness.app.state.service
            await service.hibernate("asleep")
            service._sessions["asleep"].hibernated_at = time.time() - 500

            response = client.post(
                "/sessions/asleep/files/stat",
                json={"path": "/workspace"},
                headers={wire.TOKEN_HEADER: token},
            )

            assert response.status_code == 200
            assert time.time() - service._sessions["asleep"].hibernated_at < 5
            # Served without waking it.
            assert "asleep" not in service.manager

    async def test_closing_one_forgets_it(self, tmp_path):
        """The manager has nothing to release, so nothing fires `on_release`."""
        harness = self._harness(tmp_path)
        with harness.client() as client:
            _open_session(client, session_id="asleep")
            service = harness.app.state.service
            await service.hibernate("asleep")

            await service.close_session("asleep")

            assert "asleep" not in service._sessions
            assert "asleep" not in service._pending

    async def test_purging_one_takes_its_workspace_too(self, tmp_path):
        """No sandbox to discard and no daemon to ask; the files still go."""
        harness = self._harness(tmp_path)
        with harness.client() as client:
            _open_session(client, session_id="asleep")
            service = harness.app.state.service
            await service.hibernate("asleep")

            await service.close_session("asleep", purge=True)

            assert "asleep" not in service._sessions
            assert not (tmp_path / "asleep").exists()


class TestOpenSessionCeiling:
    """Hibernated sessions cost disk, so they are bounded separately."""

    def _harness(self, tmp_path, **kwargs) -> Harness:
        return Harness(workspace_root=str(tmp_path), evict_idle_after=0, **kwargs)

    def test_it_cannot_sit_below_the_resident_ceiling(self):
        with pytest.raises(ValueError, match="is below max_sessions"):
            SandboxdConfig(token="t", max_sessions=10, max_open_sessions=5)

    async def test_the_longest_asleep_session_is_closed_at_the_ceiling(self, tmp_path):
        harness = self._harness(tmp_path, max_sessions=1, max_open_sessions=2)
        with harness.client() as client:
            _open_session(client, session_id="first")
            service = harness.app.state.service
            await service.hibernate("first")
            _open_session(client, session_id="second")
            await service.hibernate("second")
            # Asleep longer than "second", and so the one given up.
            service._sessions["first"].hibernated_at = time.time() - 500

            response = client.post(
                "/sessions", json={"session_id": "third"}, headers=_service_headers()
            )

            assert response.status_code == 200
            assert "first" not in service._sessions
            assert "second" in service._sessions

    async def test_a_full_ceiling_of_working_sessions_refuses(self, tmp_path):
        harness = self._harness(tmp_path, max_sessions=1, max_open_sessions=1)
        with harness.client() as client:
            _open_session(client, session_id="only")

            response = client.post(
                "/sessions", json={"session_id": "next"}, headers=_service_headers()
            )

            assert response.status_code == 429
            assert "all of them are in use" in response.json()["detail"]

    def test_both_ceilings_are_visible_in_the_policy(self, tmp_path):
        harness = self._harness(tmp_path, max_sessions=2, max_open_sessions=50)
        with harness.client() as client:
            policy = wire.ServicePolicy.model_validate(
                client.get("/policy", headers=_service_headers()).json()
            )
            health = wire.ServiceHealth.model_validate(client.get("/healthz").json())

        assert (policy.max_sessions, policy.max_open_sessions) == (2, 50)
        assert (health.limit, health.open_limit) == (2, 50)


class TestPurgingAHibernatedSession:
    """A stopped container is still a container, and a purge means all of it."""

    def test_the_named_container_is_removed(self):
        from pydantic_ai_backends.remote.server import _container_name, remove_persisted_container

        removed: list[str] = []

        class FakeContainer:
            def remove(self, force: bool) -> None:
                removed.append(f"force={force}")

        class FakeContainers:
            def get(self, name: str) -> FakeContainer:
                removed.append(name)
                return FakeContainer()

        config = SandboxdConfig(token="t", persist_containers=True)
        assert remove_persisted_container(
            config, lambda: types.SimpleNamespace(containers=FakeContainers()), "gone"
        )
        assert removed == [_container_name(config, "gone"), "force=True"]

    def test_a_service_that_persists_nothing_has_nothing_to_remove(self):
        from pydantic_ai_backends.remote.server import remove_persisted_container

        config = SandboxdConfig(token="t")

        assert not remove_persisted_container(config, lambda: None, "gone")

    def test_a_daemon_that_refuses_is_not_an_error(self):
        """The container may already be gone, which is the outcome anyway."""
        from pydantic_ai_backends.remote.server import remove_persisted_container

        def explode() -> Any:
            raise RuntimeError("no daemon")

        config = SandboxdConfig(token="t", persist_containers=True)

        assert not remove_persisted_container(config, explode, "gone")

    async def test_purging_a_hibernated_session_reaches_its_container(self, tmp_path):
        harness = Harness(workspace_root=str(tmp_path), evict_idle_after=0, persist_containers=True)
        with harness.client() as client:
            from pydantic_ai_backends.remote.server import _container_name

            _open_session(client, session_id="asleep")
            service = harness.app.state.service
            await service.hibernate("asleep")
            asked: list[str] = []
            service._docker_client = lambda: types.SimpleNamespace(
                containers=types.SimpleNamespace(
                    get=lambda name: asked.append(name) or _Removable()
                )
            )

            response = client.delete("/sessions/asleep?purge=true", headers=_service_headers())

            assert response.status_code == 204
            assert asked == [_container_name(service.config, "asleep")]
            assert not (tmp_path / "asleep").exists()


class _Removable:
    """Stand-in for a container the purge reaches through the daemon."""

    def remove(self, force: bool) -> None:
        assert force


class TestEvictionNeverInterruptsWork:
    """`last_activity` is stamped when a command starts, so it is not enough."""

    async def test_a_session_running_a_command_is_not_evicted(self, tmp_path):
        harness = Harness(max_sessions=1, evict_idle_after=0, workspace_root=str(tmp_path))
        with harness.client() as client:
            _open_session(client, session_id="working")
            service = harness.app.state.service
            # A command that began a while ago and is still going: idle by the
            # timestamp, plainly busy in reality.
            harness.built["working"]._last_activity = time.time() - 600

            with service.observe("working", "exec", "sleep 600"):
                assert await service.make_room() is None

            assert "working" in service._sessions

    async def test_the_same_session_becomes_evictable_once_it_finishes(self, tmp_path):
        harness = Harness(max_sessions=1, evict_idle_after=0, workspace_root=str(tmp_path))
        with harness.client() as client:
            _open_session(client, session_id="finished")
            service = harness.app.state.service
            harness.built["finished"]._last_activity = time.time() - 600

            with service.observe("finished", "exec", "true"):
                pass

            assert await service.make_room() == "finished"

    async def test_nested_operations_are_counted(self, tmp_path):
        harness = Harness(max_sessions=1, evict_idle_after=0, workspace_root=str(tmp_path))
        with harness.client() as client:
            _open_session(client, session_id="busy")
            service = harness.app.state.service
            harness.built["busy"]._last_activity = time.time() - 600

            with service.observe("busy", "read", "/a"):
                with service.observe("busy", "read", "/b"):
                    pass
                # The outer one is still in flight.
                assert await service.make_room() is None

            assert await service.make_room() == "busy"


class _FakeContainer:
    def __init__(self, name: str, finished: str, running: bool = False):
        self.name = name
        self.attrs = {"State": {"Running": running, "FinishedAt": finished}}
        self.removed = False

    def remove(self, force: bool = False) -> None:
        self.removed = True


class _FakeContainers:
    def __init__(self, containers: list[_FakeContainer]):
        self._containers = containers
        self.filters: dict | None = None

    def list(self, all: bool = False, filters: dict | None = None):
        self.filters = filters
        return self._containers


class _FakeDocker:
    def __init__(self, containers: list[_FakeContainer]):
        self.containers = _FakeContainers(containers)


class TestContainerSweep:
    """Reclaiming what a session built, while its files stay put.

    The clock passed in is 2027, comfortably after the stop times the fakes
    report — a "now" before them would make every container read as not yet old.
    """

    def _config(self, tmp_path, **kwargs):
        return SandboxdConfig(
            token="t",
            workspace_root=str(tmp_path),
            persist_containers=True,
            **kwargs,
        )

    def test_a_long_stopped_container_is_removed(self, tmp_path):
        from pydantic_ai_backends.remote.server import sweep_containers

        old = _FakeContainer("sandboxd-old", "2026-06-01T10:00:00.000000000Z")
        client = _FakeDocker([old])

        removed = sweep_containers(
            self._config(tmp_path, container_ttl=3600), client, 1_800_000_000.0
        )

        assert removed == ["sandboxd-old"]
        assert old.removed is True

    def test_the_workspace_is_not_touched(self, tmp_path):
        """The whole point: the build goes, the files stay."""
        from pydantic_ai_backends.remote.server import sweep_containers

        workspace = tmp_path / "old" / "workspace"
        workspace.mkdir(parents=True)
        (workspace / "notes.md").write_text("kept")
        client = _FakeDocker([_FakeContainer("sandboxd-old", "2026-06-01T10:00:00Z")])

        sweep_containers(self._config(tmp_path, container_ttl=3600), client, 1_800_000_000.0)

        assert (workspace / "notes.md").read_text() == "kept"

    def test_a_running_container_is_left_alone(self, tmp_path):
        from pydantic_ai_backends.remote.server import sweep_containers

        live = _FakeContainer("sandboxd-live", "0001-01-01T00:00:00Z", running=True)

        removed = sweep_containers(
            self._config(tmp_path, container_ttl=1), _FakeDocker([live]), 1_800_000_000.0
        )

        assert removed == []
        assert live.removed is False

    def test_a_recently_stopped_container_is_kept(self, tmp_path):
        from pydantic_ai_backends.remote.server import sweep_containers

        recent = _FakeContainer("sandboxd-recent", "2026-07-31T10:00:00Z")
        stopped_at = datetime.fromisoformat("2026-07-31T10:00:00+00:00").timestamp()

        removed = sweep_containers(
            self._config(tmp_path, container_ttl=86400), _FakeDocker([recent]), stopped_at + 60
        )

        assert removed == []

    def test_a_container_that_never_ran_is_skipped(self, tmp_path):
        """Docker writes a zero timestamp, which must not read as ancient."""
        from pydantic_ai_backends.remote.server import sweep_containers

        never = _FakeContainer("sandboxd-never", "0001-01-01T00:00:00Z")

        assert (
            sweep_containers(
                self._config(tmp_path, container_ttl=1), _FakeDocker([never]), 1_800_000_000.0
            )
            == []
        )

    def test_an_unparseable_timestamp_is_skipped(self, tmp_path):
        from pydantic_ai_backends.remote.server import sweep_containers

        odd = _FakeContainer("sandboxd-odd", "not a timestamp")

        assert (
            sweep_containers(
                self._config(tmp_path, container_ttl=1), _FakeDocker([odd]), 1_800_000_000.0
            )
            == []
        )

    def test_a_missing_state_is_skipped(self, tmp_path):
        from pydantic_ai_backends.remote.server import sweep_containers

        blank = _FakeContainer("sandboxd-blank", "2026-01-01T00:00:00Z")
        blank.attrs = {}

        assert (
            sweep_containers(
                self._config(tmp_path, container_ttl=1), _FakeDocker([blank]), 1_800_000_000.0
            )
            == []
        )

    def test_nothing_is_swept_without_a_ttl(self, tmp_path):
        from pydantic_ai_backends.remote.server import sweep_containers

        old = _FakeContainer("sandboxd-old", "2026-01-01T00:00:00Z")

        assert sweep_containers(self._config(tmp_path), _FakeDocker([old]), 1_800_000_000.0) == []

    def test_nothing_is_swept_when_containers_are_not_persisted(self, tmp_path):
        from pydantic_ai_backends.remote.server import sweep_containers

        config = SandboxdConfig(token="t", workspace_root=str(tmp_path), container_ttl=1)
        old = _FakeContainer("sandboxd-old", "2026-01-01T00:00:00Z")

        assert sweep_containers(config, _FakeDocker([old]), 1_800_000_000.0) == []

    def test_only_sandbox_containers_are_considered(self, tmp_path):
        from pydantic_ai_backends.remote.server import sweep_containers

        client = _FakeDocker([])
        sweep_containers(self._config(tmp_path, container_ttl=1), client, 1_800_000_000.0)

        assert client.containers.filters == {"name": "sandboxd-"}

    def test_a_removal_failure_does_not_stop_the_sweep(self, tmp_path):
        from pydantic_ai_backends.remote.server import sweep_containers

        class Stubborn(_FakeContainer):
            def remove(self, force: bool = False) -> None:
                raise RuntimeError("removal in progress")

        stubborn = Stubborn("sandboxd-a", "2026-01-01T00:00:00Z")
        fine = _FakeContainer("sandboxd-b", "2026-01-01T00:00:00Z")

        removed = sweep_containers(
            self._config(tmp_path, container_ttl=1), _FakeDocker([stubborn, fine]), 1_800_000_000.0
        )

        assert removed == ["sandboxd-b"]

    def test_a_listing_failure_does_not_break_the_loop(self, tmp_path):
        from pydantic_ai_backends.remote.server import sweep_containers

        class Exploding:
            @property
            def containers(self):
                raise RuntimeError("daemon gone")

        config = self._config(tmp_path, container_ttl=1)

        assert sweep_containers(config, Exploding(), 1_800_000_000.0) == []

    def test_the_ttl_is_visible_in_the_policy(self, tmp_path):
        harness = Harness(
            workspace_root=str(tmp_path), persist_containers=True, container_ttl=2_592_000
        )
        with harness.client() as client:
            policy = wire.ServicePolicy.model_validate(
                client.get("/policy", headers=_service_headers()).json()
            )

        assert policy.container_ttl == 2_592_000

    async def test_the_sweep_loop_runs_for_containers_alone(self, tmp_path):
        """A deployment keeping files for ever still wants builds reclaimed."""
        harness = Harness(
            workspace_root=str(tmp_path),
            persist_containers=True,
            container_ttl=1,
            workspace_ttl=None,
        )
        with harness.client():
            assert harness.app.state.service._sweep_task is not None


class TestMalformedTokens:
    """A token the comparison cannot even look at must be a 401, not a 500."""

    def test_a_non_ascii_service_token_is_rejected(self, client: TestClient):
        """Header values arrive latin-1 decoded, so a client can send byte 0xE9."""
        response = client.get("/sessions", headers={b"x-sandbox-token": b"\xe9"})

        assert response.status_code == 401

    def test_a_non_ascii_session_token_is_rejected(self, client: TestClient):
        _open_session(client, session_id="guarded")

        response = client.post(
            "/sessions/guarded/run",
            json=_run("true"),
            headers={b"x-sandbox-token": b"\xe9"},
        )

        assert response.status_code == 401

    def test_matching_tokens_still_compare_equal(self):
        from pydantic_ai_backends.remote.server import _token_matches

        assert _token_matches(SERVICE_TOKEN, SERVICE_TOKEN) is True
        assert _token_matches(SERVICE_TOKEN, "other") is False


class TestSessionsThatVanishMidRequest:
    """Sampling usage is a second-long await, and the reaper runs on a timer."""

    async def test_inspecting_a_session_reaped_mid_sample_is_a_404(self):
        harness = Harness()
        with harness.client() as client:
            _open_session(client, session_id="vanishing")
            sandbox = harness.built["vanishing"]
            sandbox.usage = SandboxUsage(memory_bytes=1)
            sandbox.sample_delay = 0.05
            service = harness.app.state.service

            describing = asyncio.create_task(service.described("vanishing", sandbox, usage=True))
            await asyncio.sleep(0.01)
            await service.manager.release("vanishing")

            with pytest.raises(HTTPException) as caught:
                await describing

        assert caught.value.status_code == 404

    async def test_a_listing_drops_the_vanished_row_and_keeps_the_rest(self):
        """One reaped session must not fail the operator's whole view."""
        harness = Harness()
        with harness.client() as client:
            _open_session(client, session_id="staying")
            _open_session(client, session_id="going")
            service = harness.app.state.service
            for sandbox in harness.built.values():
                sandbox.usage = SandboxUsage(memory_bytes=1)
                sandbox.sample_delay = 0.05

            listing = asyncio.create_task(service.listing(usage=True))
            await asyncio.sleep(0.01)
            await service.manager.release("going")
            result = await listing

        assert [row.session_id for row in result.sessions] == ["staying"]


class TestConcurrentOpens:
    """Starting a sandbox suspends, so two requests can reach one id at once."""

    async def test_an_open_whose_caller_is_cancelled_leaves_nothing_pending(self):
        """AUD-1019-05: `except Exception` let a cancellation keep the id claimed."""
        harness = Harness()
        harness.next_start_gate = threading.Event()
        with harness.client():
            service = harness.app.state.service
            body = wire.CreateSessionRequest(session_id="dropped")
            opening = asyncio.create_task(service.open_session(body))
            assert await _wait_until(lambda: "dropped" in service._pending)

            opening.cancel()
            with pytest.raises(asyncio.CancelledError):
                await opening
            harness.next_start_gate.set()
            await asyncio.gather(*service.manager._opening)

            assert "dropped" not in service._pending
            # The start finished and its sandbox is the manager's to reap.
            assert "dropped" in service.manager

    async def test_one_caller_wins_the_id_and_the_other_is_told(self):
        """The second request arrives while the id is claimed but not registered."""
        harness = Harness()
        harness.next_start_gate = threading.Event()
        with harness.client():
            service = harness.app.state.service
            body = wire.CreateSessionRequest(session_id="contested")

            # Parked inside `start()`, which is exactly the window the
            # reservation exists for — and the one an image pull makes wide.
            first = asyncio.create_task(service.open_session(body))
            assert await _wait_until(lambda: "contested" in service._pending)

            with pytest.raises(HTTPException) as caught:
                await service.open_session(body)

            harness.next_start_gate.set()
            created = await first

            # The winner's token must still work: the loser overwriting the
            # record would have invalidated it without telling anybody.
            service.check_session_token("contested", created.token)

        assert caught.value.status_code == 409
        assert "opening" in caught.value.detail

    async def test_a_failed_open_releases_the_id(self):
        """A reservation that outlived its request would wedge the id for good."""
        harness = Harness()
        harness.next_start_error = RuntimeError("no daemon")
        with harness.client():
            service = harness.app.state.service

            with pytest.raises(HTTPException) as caught:
                await service.open_session(wire.CreateSessionRequest(session_id="doomed"))
            assert caught.value.status_code == 502

            harness.next_start_error = None
            created = await service.open_session(wire.CreateSessionRequest(session_id="doomed"))

        assert created.session.session_id == "doomed"

    async def test_a_tenant_ceiling_counts_opens_still_in_flight(self):
        """Counting only registered sessions let a burst walk straight past it."""
        harness = Harness(max_sessions_per_tenant=1)
        harness.next_start_gate = threading.Event()
        with harness.client():
            service = harness.app.state.service

            first = asyncio.create_task(
                service.open_session(wire.CreateSessionRequest(session_id="a", tenant="acme"))
            )
            assert await _wait_until(lambda: "a" in service._pending)

            with pytest.raises(HTTPException) as caught:
                await service.open_session(wire.CreateSessionRequest(session_id="b", tenant="acme"))

            harness.next_start_gate.set()
            await first

        assert caught.value.status_code == 429
        assert "acme" in caught.value.detail


class TestContainerSweepIsWired:
    """A `container_ttl` nothing acts on is worse than one that is absent."""

    async def test_the_sweep_loop_removes_a_stale_stopped_container(self, tmp_path):
        from pydantic_ai_backends.remote import server as server_mod

        stale = _FakeContainer("sandboxd-stale", "2020-01-01T00:00:00Z")
        docker = _FakeDocker([stale])
        config = SandboxdConfig(
            token=SERVICE_TOKEN,
            runtimes={"python": "python:3.12-slim"},
            workspace_root=str(tmp_path),
            persist_containers=True,
            container_ttl=1,
            cleanup_interval=0,
            prewarm=False,
        )
        service = server_mod._Service(
            config,
            lambda session_id, runtime: FakeSandbox(session_id, runtime),
            docker_client=lambda: docker,
        )
        service.startup()
        try:
            assert await _wait_until(lambda: stale.removed)
        finally:
            await service.shutdown()

        assert stale.removed is True

    async def test_an_injected_builder_is_not_asked_for_a_daemon(self, tmp_path):
        """A service embedding another sandbox type has no Docker to sweep."""
        harness = Harness(workspace_root=str(tmp_path), persist_containers=True, container_ttl=1)
        with harness.client():
            service = harness.app.state.service
            assert service._docker_client is None
            service._sweep_once()  # must not reach for a daemon

    def test_the_default_client_factory_defers_its_import(self, monkeypatch):
        from pydantic_ai_backends.backends.docker import _client as client_mod
        from pydantic_ai_backends.remote import server as server_mod

        monkeypatch.setattr(client_mod, "docker_client", lambda: "the-daemon")

        assert server_mod._default_docker_client() == "the-daemon"


class TestReadRequestBounds:
    """A slice request that cannot mean anything is refused at the edge."""

    @pytest.mark.parametrize("field,value", [("offset", -1), ("limit", 0), ("limit", -5)])
    def test_nonsense_slices_are_rejected(self, field: str, value: int):
        with pytest.raises(ValueError):
            wire.ReadRequest(path="/f.txt", **{field: value})

    def test_a_negative_offset_is_refused_by_the_route(self, client: TestClient, tmp_path):
        response = client.post(
            "/workspaces/slicing/read",
            json={"path": "/f.txt", "offset": -1},
            headers=_service_headers(),
        )

        assert response.status_code == 422


class TestDanglingSymlinks:
    """A link to nothing is a listing entry we skip, not a failed listing."""

    @pytest.fixture
    def stored(self, tmp_path):
        harness = Harness(workspace_root=str(tmp_path))
        workspace = tmp_path / "linky" / "workspace"
        workspace.mkdir(parents=True)
        (workspace / "real.txt").write_text("kept\n")
        # `ln -s missing.txt report.md` inside the container. The target stays
        # inside the workspace, so containment passes and only the stat fails.
        (workspace / "report.md").symlink_to("missing.txt")
        return harness, workspace

    def test_one_broken_link_does_not_fail_the_whole_directory(self, stored):
        harness, _ = stored
        with harness.client() as client:
            response = client.post(
                "/workspaces/linky/ls", json={"path": "."}, headers=_service_headers()
            )

            assert response.status_code == 200, response.text
            rows = [wire.FileEntry.model_validate(row) for row in response.json()]
            assert [row.name for row in rows] == ["real.txt"]

    def test_a_broken_link_inside_a_subdirectory_is_skipped_too(self, stored):
        harness, workspace = stored
        nested = workspace / "src"
        nested.mkdir()
        (nested / "app.py").write_text("print('hi')\n")
        (nested / "gone.py").symlink_to("nowhere.py")

        with harness.client() as client:
            response = client.post(
                "/workspaces/linky/ls", json={"path": "src"}, headers=_service_headers()
            )

            assert response.status_code == 200, response.text
            rows = [wire.FileEntry.model_validate(row) for row in response.json()]
            assert [row.name for row in rows] == ["app.py"]


class TestDashboardIsReadOnce:
    """The bundled page is an asset, not something to re-read per request."""

    def test_the_markup_is_cached_across_requests(self, monkeypatch):
        from pydantic_ai_backends.remote import server as server_mod

        server_mod._ui_html.cache_clear()
        reads: list[int] = []
        real_read_text = Path.read_text

        def counting_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
            if self.name == "index.html":
                reads.append(1)
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", counting_read_text)

        harness = Harness(ui_enabled=True)
        with harness.client() as client:
            assert client.get("/ui").status_code == 200
            assert client.get("/ui").status_code == 200
            assert client.get("/ui").status_code == 200

        assert reads == [1]


class TestOciRuntimeSelection:
    """Which low-level runtime the daemon starts a sandbox with."""

    def test_the_service_default_reaches_every_sandbox(self):
        config = SandboxdConfig(
            token=SERVICE_TOKEN,
            runtimes={"python": "python:3.12-slim"},
            oci_runtime="runsc",
        )

        limits = config.limits_for(config.resolve_runtime("python")[1])

        assert limits["oci_runtime"] == "runsc"

    def test_a_runtime_overrides_the_service_default(self):
        """The runtime that installs off the network is the one worth gVisor."""
        config = SandboxdConfig(
            token=SERVICE_TOKEN,
            runtimes={
                "shell": SandboxRuntime(image="alpine:3"),
                "scraping": SandboxRuntime(image="python:3.12-slim", oci_runtime="runsc"),
            },
            default_runtime="shell",
            oci_runtime=None,
        )

        assert config.limits_for(config.resolve_runtime("shell")[1])["oci_runtime"] is None
        assert config.limits_for(config.resolve_runtime("scraping")[1])["oci_runtime"] == "runsc"

    def test_the_policy_reports_the_effective_runtime(self):
        """An operator needs the one in force, not the one before the override."""
        harness = Harness(oci_runtime="runsc")
        with harness.client() as client:
            policy = wire.ServicePolicy.model_validate(
                client.get("/policy", headers=_service_headers()).json()
            )

        assert policy.oci_runtime == "runsc"
        assert {entry.oci_runtime for entry in policy.runtimes} == {"runsc"}

    def test_it_defaults_to_the_daemon_choice(self):
        """Naming a runtime the host has not registered turns sessions into 502s."""
        assert SandboxdConfig(token=SERVICE_TOKEN).oci_runtime is None


class TestUnprivilegedSandboxes:
    """`sandbox_uid` is what turns a root sandbox into an unprivileged one."""

    def test_it_is_off_unless_an_operator_asks(self):
        """It changes filesystem ownership, so it is not a silent default."""
        assert SandboxdConfig(token="t").sandbox_uid is None

    def test_a_built_runtime_is_handed_the_uid(self, tmp_path):
        from pydantic_ai_backends.remote.server import (
            SandboxRuntime,
            _as_runtime,
            _default_builder,
        )

        config = SandboxdConfig(
            token="t",
            runtimes={"built": SandboxRuntime(runtime="python-analytics")},
            workspace_root=str(tmp_path),
            sandbox_uid=os.getuid(),
        )
        sandbox = _default_builder(config)("s1", _as_runtime(config.runtimes["built"]))

        assert sandbox._runtime.run_as_uid == os.getuid()

    def test_a_ready_made_image_is_left_as_root(self, tmp_path):
        """Nobody built it around the user, so it has no venv the agent owns —
        an agent inside one could install nothing at all."""
        from pydantic_ai_backends.remote.server import (
            SandboxRuntime,
            _as_runtime,
            _default_builder,
        )

        config = SandboxdConfig(
            token="t",
            runtimes={"ready": SandboxRuntime(image="python:3.12-slim")},
            workspace_root=str(tmp_path),
            sandbox_uid=os.getuid(),
        )
        sandbox = _default_builder(config)("s1", _as_runtime(config.runtimes["ready"]))

        assert sandbox._runtime is None

    def test_the_workspace_is_given_to_the_user_that_will_write_it(self, tmp_path):
        config = SandboxdConfig(token="t", workspace_root=str(tmp_path), sandbox_uid=os.getuid())

        volumes = _session_volumes(config, "s1")

        assert volumes is not None
        assert Path(next(iter(volumes))).stat().st_uid == os.getuid()

    def test_a_service_that_cannot_chown_is_told_so_at_once(self, tmp_path, monkeypatch):
        """Rather than starting a sandbox whose first file write would fail."""
        from pydantic_ai_backends.remote import server as server_mod

        def refuse(*args: Any, **kwargs: Any) -> None:
            raise PermissionError("not permitted")

        monkeypatch.setattr(server_mod.os, "chown", refuse)
        config = SandboxdConfig(token="t", workspace_root=str(tmp_path), sandbox_uid=4242)

        with pytest.raises(RuntimeError, match="run sandboxd with the privilege to chown"):
            _session_volumes(config, "s1")

    def test_nothing_is_chowned_when_it_is_off(self, tmp_path, monkeypatch):
        from pydantic_ai_backends.remote import server as server_mod

        def refuse(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("chown must not be reached")

        monkeypatch.setattr(server_mod.os, "chown", refuse)

        assert _session_volumes(SandboxdConfig(token="t", workspace_root=str(tmp_path)), "s1")

    def test_it_is_visible_in_the_policy(self, tmp_path):
        harness = Harness(workspace_root=str(tmp_path), sandbox_uid=os.getuid())
        with harness.client() as client:
            policy = wire.ServicePolicy.model_validate(
                client.get("/policy", headers=_service_headers()).json()
            )

        assert policy.sandbox_uid == os.getuid()


class TestEventsRaceWithTheReaper:
    """`describe` re-looks-up and 404s; `events`, its sibling, subscripted."""

    def test_a_session_reaped_mid_request_is_a_404_not_a_500(self, client: TestClient):
        created = client.post(
            "/sessions", json={"session_id": "vanishing"}, headers=_service_headers()
        ).json()
        service = client.app.state.service
        service._sessions.pop("vanishing")

        with pytest.raises(HTTPException) as raised:
            service.events("vanishing", 0)

        assert raised.value.status_code == 404
        assert created["token"]


class AsyncFakeSandbox:
    """A natively async sandbox handed to the service as its builder."""

    def __init__(self, session_id: str, runtime: Any) -> None:
        self._id = session_id
        self.runtime_entry = runtime
        self.last_activity = 1_000.0
        self.idle_timeout = 60
        self.dead = False
        self.stops = 0
        self.removed = False
        self.commands: list[str] = []
        self.usage: SandboxUsage | None = None

    async def start(self) -> None:
        pass

    async def stop(self, remove: bool = False) -> None:
        self.stops += 1
        self.removed = self.removed or remove

    async def is_alive(self) -> bool:
        return not self.dead

    async def resource_usage(self) -> SandboxUsage | None:
        return self.usage

    async def run_command(
        self,
        argv: Sequence[str],
        *,
        run_id: str,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        output_limit: int | None = None,
    ) -> CommandOutcome:
        self.commands.append(shlex.join(argv))
        return CommandOutcome(stdout="ok", stderr="", exit_code=0)

    async def stop_command(self, run_id: str) -> None: ...

    def touch(self) -> None:
        self.last_activity = 1_000.0


class TestAsyncSandboxThroughTheService:
    """A natively async sandbox from a custom builder must work through sandboxd."""

    @pytest.fixture
    def async_harness(self):
        built: dict[str, AsyncFakeSandbox] = {}

        def build(session_id: str, runtime: Any) -> AsyncFakeSandbox:
            built[session_id] = AsyncFakeSandbox(session_id, runtime)
            return built[session_id]

        config = SandboxdConfig(
            token=SERVICE_TOKEN,
            runtimes={"python": "python:3.12-slim"},
            prewarm=False,
        )
        app = create_app(config, sandbox_builder=build)
        return app, built

    def test_liveness_is_resolved_not_reported_as_a_truthy_coroutine(self, async_harness):
        app, built = async_harness
        with TestClient(app) as client:
            created = client.post(
                "/sessions", json={"session_id": "a1"}, headers=_service_headers()
            )
            assert created.status_code == 200, created.text
            assert created.json()["session"]["alive"] is True

            built["a1"].dead = True
            seen = client.get("/sessions/a1", headers=_service_headers())

        assert seen.json()["alive"] is False

    def test_commands_run_against_it(self, async_harness):
        app, built = async_harness
        with TestClient(app) as client:
            _open_session(client, session_id="a2")

            answer = client.post(
                "/sessions/a2/run", json=_run("echo hi"), headers=_service_headers()
            )

        assert answer.json()["stdout"] == "ok"
        assert built["a2"].commands == ["sh -c 'echo hi'"]

    def test_usage_is_awaited_rather_than_thread_wrapped(self, async_harness):
        """In a thread its coroutine never runs, so usage read as unavailable."""
        app, built = async_harness
        with TestClient(app) as client:
            _open_session(client, session_id="a3")
            built["a3"].usage = SandboxUsage(memory_bytes=4096)

            seen = client.get("/sessions/a3?usage=true", headers=_service_headers())

        assert seen.json()["usage"]["memory_bytes"] == 4096

    def test_a_purge_actually_discards_the_container(self, async_harness):
        app, built = async_harness
        with TestClient(app) as client:
            _open_session(client, session_id="a4")

            closed = client.delete("/sessions/a4?purge=true", headers=_service_headers())

        assert closed.status_code == 204
        assert built["a4"].removed is True

    def test_a_purge_falls_back_when_stop_takes_no_remove(self, async_harness):
        """The base sandbox surface has nothing to discard beyond stopping."""
        app, built = async_harness

        class NoRemove(AsyncFakeSandbox):
            async def stop(self) -> None:  # type: ignore[override]
                self.stops += 1

        with TestClient(app) as client:
            _open_session(client, session_id="a5")
            plain = NoRemove("a5", built["a5"].runtime_entry)
            app.state.service.manager._sessions["a5"] = plain

            closed = client.delete("/sessions/a5?purge=true", headers=_service_headers())

        assert closed.status_code == 204
        assert plain.stops >= 1

    def test_reattaching_reports_liveness_too(self, async_harness):
        app, _ = async_harness
        with TestClient(app) as client:
            _open_session(client, session_id="a6")

            again = client.post(
                "/sessions",
                json={"session_id": "a6", "reuse": True},
                headers=_service_headers(),
            )

        assert again.status_code == 200, again.text
        assert again.json()["session"]["alive"] is True

    def test_a_sandbox_reporting_nothing_has_no_usage(self, async_harness):
        app, _ = async_harness
        with TestClient(app) as client:
            _open_session(client, session_id="a7")

            seen = client.get("/sessions/a7?usage=true", headers=_service_headers())

        assert seen.json()["usage"] is None

    def test_a_sandbox_without_usage_reports_none(self, async_harness):
        app, _ = async_harness

        class NoUsage:
            pass

        from pydantic_ai_backends.remote.server import _usage_of

        assert _usage_of(NoUsage()) is None
        del app


class TestNativeFiles:
    """A live session's file operations, served off its host directory (#perf)."""

    def _workspace(self, harness: Harness, session_id: str) -> Path:
        assert harness.config.workspace_root is not None
        return Path(harness.config.workspace_root) / session_id / "workspace"

    def _call(self, client: TestClient, sid: str, token: str, op: str, path: str):
        return client.post(
            f"/sessions/{sid}/files/{op}", json={"path": path}, headers={wire.TOKEN_HEADER: token}
        )

    def test_the_policy_says_what_is_native(self, tmp_path: Path) -> None:
        with Harness(workspace_root=str(tmp_path)).client() as client:
            policy = client.get("/policy", headers=_service_headers()).json()
        assert policy["native_files"] is True
        assert policy["native_writes"] is True

    def test_without_a_workspace_root_nothing_is(self, client: TestClient) -> None:
        sid, token = _open_session(client)
        policy = client.get("/policy", headers=_service_headers()).json()
        assert (policy["native_files"], policy["native_writes"]) == (False, False)
        response = self._call(client, sid, token, "read", "/workspace/a")
        assert response.status_code == wire.NOT_NATIVE_STATUS

    def test_a_runtime_running_as_another_user_keeps_its_writes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AUD-1019-15: only the service-wide `sandbox_uid` was looked at."""
        from pydantic_ai_backends.remote import server as server_module
        from pydantic_ai_backends.types import RuntimeConfig

        harness = Harness(workspace_root=str(tmp_path))
        with harness.client() as client:
            sid, _ = _open_session(client)
            service = harness.app.state.service
            assert service.writes_natively(sid) is True
            other = RuntimeConfig(
                name="other", base_image="python:3.12-slim", run_as_uid=os.geteuid() + 1
            )
            monkeypatch.setattr(server_module, "_session_runtime", lambda _config, _runtime: other)
            assert service.writes_natively(sid) is False
            # A session this service holds no record of is judged by the
            # service-wide rule alone.
            assert service.writes_natively("unknown") is True

    @pytest.mark.parametrize(
        ("user", "native"),
        [
            ("", True),
            ("root", True),
            ("0:0", True),
            (f"{os.geteuid()}:20", True),
            ("node", False),
            ("4242", False),
        ],
    )
    def test_the_containers_own_user_decides(self, tmp_path: Path, user: str, native: bool) -> None:
        harness = Harness(workspace_root=str(tmp_path))
        with harness.client() as client:
            sid, _ = _open_session(client)
            harness.built[sid].container_user = lambda: user  # type: ignore[attr-defined]
            assert harness.app.state.service.writes_natively(sid) is native

    def test_a_sandbox_of_another_user_keeps_its_writes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Files this service creates would be its own user's, not the sandbox's."""
        from pydantic_ai_backends.remote import server as server_module

        harness = Harness(workspace_root=str(tmp_path), sandbox_uid=os.geteuid())
        with harness.client() as client:
            sid, token = _open_session(client)
            # The service running as somebody else than the sandbox, after the open
            # that needed them to match to hand the workspace over.
            monkeypatch.setattr(server_module.os, "geteuid", lambda: 0)
            (self._workspace(harness, sid) / "a.txt").write_text("readable")
            assert (
                client.get("/policy", headers=_service_headers()).json()["native_writes"] is False
            )
            assert self._call(client, sid, token, "read", "/workspace/a.txt").content == b"readable"
            for op in ("mkdir", "remove"):
                assert self._call(client, sid, token, op, "/workspace/x").status_code == 409
            written = client.post(
                f"/sessions/{sid}/files/write",
                params={"path": "/workspace/b"},
                content=b"x",
                headers={wire.TOKEN_HEADER: token},
            )
            assert written.status_code == wire.NOT_NATIVE_STATUS

    def test_a_round_trip_through_every_route(self, tmp_path: Path) -> None:
        harness = Harness(workspace_root=str(tmp_path))
        with harness.client() as client:
            sid, token = _open_session(client)
            headers = {wire.TOKEN_HEADER: token}

            written = client.post(
                f"/sessions/{sid}/files/write",
                params={"path": "/workspace/src/main.py"},
                content=b"print(1)\n",
                headers=headers,
            )
            assert written.status_code == 204
            assert self._call(client, sid, token, "read", "/workspace/src/main.py").content == (
                b"print(1)\n"
            )
            assert self._call(client, sid, token, "stat", "/workspace/src/main.py").json() == {
                "name": "main.py",
                "path": "/workspace/src/main.py",
                "is_dir": False,
                "size": 9,
                "modified_at": None,
            }
            listed = self._call(client, sid, token, "list", "/workspace/src").json()
            assert [row["name"] for row in listed] == ["main.py"]
            assert self._call(client, sid, token, "mkdir", "/workspace/out").status_code == 204
            assert self._call(client, sid, token, "remove", "/workspace/src").status_code == 204
            assert not (self._workspace(harness, sid) / "src").exists()

            ops = [
                event["op"]
                for event in client.get(f"/sessions/{sid}/events", headers=headers).json()["events"]
            ]
            assert ops == ["write", "read", "stat", "ls", "mkdir", "remove"]

    def test_what_the_sandbox_must_resolve_is_handed_back(self, tmp_path: Path) -> None:
        harness = Harness(workspace_root=str(tmp_path))
        with harness.client() as client:
            sid, token = _open_session(client)
            (self._workspace(harness, sid) / "link").symlink_to("/etc/hostname")

            linked = self._call(client, sid, token, "read", "/workspace/link")
            outside = self._call(client, sid, token, "read", "/etc/hostname")

        assert linked.status_code == wire.NOT_NATIVE_STATUS
        assert outside.status_code == wire.NOT_NATIVE_STATUS

    def test_path_errors_carry_their_type(self, tmp_path: Path) -> None:
        harness = Harness(workspace_root=str(tmp_path))
        with harness.client() as client:
            sid, token = _open_session(client)
            (self._workspace(harness, sid) / "dir").mkdir()

            missing = self._call(client, sid, token, "read", "/workspace/absent")
            directory = self._call(client, sid, token, "read", "/workspace/dir")
            relative = self._call(client, sid, token, "read", "relative")

        assert missing.status_code == 404
        assert missing.json()["detail"]["error"] == "FileNotFoundError"
        assert directory.status_code == 400
        assert directory.json()["detail"]["error"] == "IsADirectoryError"
        assert relative.json()["detail"]["error"] == "ValueError"

    def test_a_file_the_service_may_not_open_is_handed_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The sandbox may still be able to read it."""
        from pydantic_ai_backends.remote import _hostfs

        def refused(*_args: Any, **_kwargs: Any) -> bytes:
            raise PermissionError("denied")

        monkeypatch.setattr(_hostfs, "read", refused)
        with Harness(workspace_root=str(tmp_path)).client() as client:
            sid, token = _open_session(client)
            response = self._call(client, sid, token, "read", "/workspace/a")
        assert response.status_code == wire.NOT_NATIVE_STATUS

    def test_a_read_with_a_limit_is_refused_past_it_and_served_within_it(
        self, tmp_path: Path
    ) -> None:
        harness = Harness(workspace_root=str(tmp_path), max_read_bytes=8)
        with harness.client() as client:
            sid, token = _open_session(client)
            workspace = self._workspace(harness, sid)
            (workspace / "small").write_bytes(b"four")
            (workspace / "big").write_bytes(b"x" * 6)
            (workspace / "huge").write_bytes(b"x" * 20)
            headers = {wire.TOKEN_HEADER: token}
            route = f"/sessions/{sid}/files/read"

            def read(path: str, limit: int) -> httpx.Response:
                return client.post(route, json={"path": path, "limit": limit}, headers=headers)

            within = read("/workspace/small", 4)
            over = read("/workspace/big", 5)
            past_ceiling = read("/workspace/huge", 100)
            negative = read("/workspace/small", -1)
        assert (within.status_code, within.content) == (200, b"four")
        assert over.status_code == wire.OVER_LIMIT_STATUS
        assert b"x" * 6 not in over.content
        assert past_ceiling.status_code == wire.NOT_NATIVE_STATUS
        assert negative.status_code == 422

    def test_a_write_over_the_ceiling_is_the_sandboxs(self, tmp_path: Path) -> None:
        with Harness(workspace_root=str(tmp_path), max_read_bytes=4).client() as client:
            sid, token = _open_session(client)
            response = client.post(
                f"/sessions/{sid}/files/write",
                params={"path": "/workspace/big"},
                content=b"too large",
                headers={wire.TOKEN_HEADER: token},
            )
        assert response.status_code == wire.NOT_NATIVE_STATUS

    def test_realpath_of_a_plain_path_and_of_a_link(self, tmp_path: Path) -> None:
        harness = Harness(workspace_root=str(tmp_path))
        with harness.client() as client:
            sid, token = _open_session(client)
            workspace = self._workspace(harness, sid)
            (workspace / "a.txt").write_text("x")
            (workspace / "l").symlink_to(workspace / "a.txt")
            plain = self._call(client, sid, token, "realpath", "/workspace/a.txt")
            linked = self._call(client, sid, token, "realpath", "/workspace/l")
            policy = client.get("/policy", headers=_service_headers()).json()
        assert plain.json() == {"path": "/workspace/a.txt"}
        assert linked.status_code == wire.NOT_NATIVE_STATUS
        assert policy["native_realpath"] is True

    def test_a_chunked_write_over_the_ceiling_is_counted_not_trusted(self, tmp_path: Path) -> None:
        """AUD-1019-02: a body with no length used to be written whole."""

        def chunks():
            yield b"1234"
            yield b"5678"

        harness = Harness(workspace_root=str(tmp_path), max_read_bytes=4)
        with harness.client() as client:
            sid, token = _open_session(client)
            response = client.post(
                f"/sessions/{sid}/files/write",
                params={"path": "/workspace/big"},
                content=chunks(),
                headers={wire.TOKEN_HEADER: token},
            )
        assert response.status_code == wire.NOT_NATIVE_STATUS
        assert not (self._workspace(harness, sid) / "big").exists()

    def test_a_chunked_write_within_the_ceiling_lands(self, tmp_path: Path) -> None:
        def chunks():
            yield b"ab"
            yield b"cd"

        harness = Harness(workspace_root=str(tmp_path), max_read_bytes=4)
        with harness.client() as client:
            sid, token = _open_session(client)
            response = client.post(
                f"/sessions/{sid}/files/write",
                params={"path": "/workspace/small"},
                content=chunks(),
                headers={wire.TOKEN_HEADER: token},
            )
        assert response.status_code == 204
        assert (self._workspace(harness, sid) / "small").read_bytes() == b"abcd"

    def test_a_file_operation_counts_as_activity(self, tmp_path: Path) -> None:
        """A run that only edits files must not be reaped as idle."""
        harness = Harness(workspace_root=str(tmp_path))
        with harness.client() as client:
            sid, token = _open_session(client)
            touched: list[bool] = []
            harness.built[sid].touch = lambda: touched.append(True)  # type: ignore[attr-defined]
            self._call(client, sid, token, "stat", "/workspace")
        assert touched == [True]


async def test_the_service_sizes_the_command_pool_and_leaves_anyios_alone() -> None:
    """Forty, anyio's default, made the forty-first command wait for a slot; the
    commands now have a pool of their own (AUD-1019-04)."""
    import anyio.to_thread

    from pydantic_ai_backends.backends.docker import _exec

    default = anyio.to_thread.current_default_thread_limiter().total_tokens
    service = Harness(max_running_commands=123).app.state.service
    service.startup()
    try:
        assert _exec.command_limiter().total_tokens == 123
        assert anyio.to_thread.current_default_thread_limiter().total_tokens == default
    finally:
        await service.shutdown()
        _exec.set_command_capacity(_exec.DEFAULT_COMMAND_CAPACITY)
