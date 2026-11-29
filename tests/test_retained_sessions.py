"""Disk retention cannot be reclaimed under a different session scope."""

import json

import pytest

from pydantic_ai_backends.remote._retained_sessions import (
    RetainedSessionConflict,
    bind_retained_session,
)
from pydantic_ai_backends.remote.server import SandboxdConfig, SandboxRuntime, _default_builder


def test_scope_survives_service_memory_and_refuses_tenant_or_runtime_change(tmp_path):
    bind_retained_session(tmp_path, "one", "tenant", "browser")
    bind_retained_session(tmp_path, "one", "tenant", "browser")
    for tenant, runtime in [("other", "browser"), ("tenant", "desktop")]:
        with pytest.raises(RetainedSessionConflict):
            bind_retained_session(tmp_path, "one", tenant, runtime)
    stored = json.loads((tmp_path / "one/.scope.json").read_text())
    assert stored == {"version": 1, "session_id": "one", "tenant": "tenant", "runtime": "browser"}
    assert (tmp_path / "one/.scope.json").stat().st_mode & 0o777 == 0o600


def test_scope_refuses_session_symlink(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (tmp_path / "one").symlink_to(other, target_is_directory=True)
    with pytest.raises(RetainedSessionConflict):
        bind_retained_session(tmp_path, "one", "tenant", "browser")


@pytest.mark.parametrize("home", ["relative", "/", "/tmp/a", "/home/a/../b"])
def test_home_operator_path_validation(home):
    with pytest.raises(ValueError, match="home_path"):
        SandboxRuntime(image="desktop:test", home_path=home)


def test_persistent_home_requires_durable_storage_and_known_custom_image_path(tmp_path):
    with pytest.raises(ValueError, match="workspace_root"):
        SandboxdConfig(token="secret", persist_desktop_home=True)
    with pytest.raises(ValueError, match="home_path"):
        SandboxdConfig(
            token="secret",
            workspace_root=str(tmp_path),
            persist_desktop_home=True,
            runtimes={"desktop": "desktop:test"},
        )


@pytest.mark.parametrize("uid,home", [(None, "/root"), (10001, "/home/agent")])
def test_builtin_desktop_home_is_separate_from_public_workspace(tmp_path, monkeypatch, uid, home):
    from pydantic_ai_backends.remote import server

    monkeypatch.setattr(server, "_hand_workspace_to", lambda _path, _uid: None)
    config = SandboxdConfig(
        token="secret", workspace_root=str(tmp_path), persist_desktop_home=True, sandbox_uid=uid
    )
    sandbox = _default_builder(config)("one", SandboxRuntime(runtime="desktop"))
    assert sandbox._volumes[str((tmp_path / "one/home").resolve())] == home
    assert sandbox._volumes[str((tmp_path / "one/workspace").resolve())] == "/workspace"
    sandbox._container = None


def test_custom_desktop_home_refuses_workspace_overlap_and_symlink(tmp_path):
    runtime = SandboxRuntime(image="desktop:test", home_path="/home/person")
    config = SandboxdConfig(
        token="secret",
        workspace_root=str(tmp_path),
        persist_desktop_home=True,
        runtimes={"desktop": runtime},
    )
    sandbox = _default_builder(config)("one", runtime)
    assert sandbox._volumes[str((tmp_path / "one/home").resolve())] == "/home/person"
    sandbox._container = None
    config.work_dir = "/home/person/work"
    with pytest.raises(ValueError, match="overlap"):
        _default_builder(config)("one", runtime)
    config.work_dir = "/workspace"
    (tmp_path / "one/home").rmdir()
    (tmp_path / "one/home").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic"):
        _default_builder(config)("one", runtime)


@pytest.mark.parametrize("kind", ["corrupt", "symlink", "fifo"])
def test_retained_scope_storage_errors_are_not_new_empty_sessions(tmp_path, kind):
    import os

    from pydantic_ai_backends.remote._retained_sessions import RetainedSessionUnavailable

    directory = tmp_path / "one"
    directory.mkdir()
    path = directory / ".scope.json"
    if kind == "corrupt":
        path.write_text("invalid")
    elif kind == "symlink":
        path.symlink_to(tmp_path / "missing")
    else:
        os.mkfifo(path)
    with pytest.raises(RetainedSessionUnavailable):
        bind_retained_session(tmp_path, "one", "tenant", "browser")


def test_invalid_session_cannot_escape_retained_scope_root(tmp_path):
    with pytest.raises(RetainedSessionConflict):
        bind_retained_session(tmp_path, "../escape", "tenant", "browser")


@pytest.mark.parametrize("change", ["tenant", "runtime", "corrupt"])
def test_service_reopen_checks_durable_scope_before_any_container_start(tmp_path, change):
    from fastapi.testclient import TestClient

    from tests.test_interactive_gateway import SERVICE, Harness

    original = Harness()
    original.config.workspace_root = str(tmp_path)
    with TestClient(original.app) as client:
        response = client.post(
            "/sessions",
            headers=SERVICE,
            json={"session_id": "one", "tenant": "tenant", "runtime": "browser"},
        )
        assert response.status_code == 200
    fresh = Harness()
    fresh.config.workspace_root = str(tmp_path)
    body = {
        "session_id": "one",
        "tenant": "other" if change == "tenant" else "tenant",
        "runtime": "desktop" if change == "runtime" else "browser",
    }
    if change == "corrupt":
        (tmp_path / "one/.scope.json").write_text("invalid")
    with TestClient(fresh.app) as client:
        response = client.post("/sessions", headers=SERVICE, json=body)
        assert response.status_code == (503 if change == "corrupt" else 409)
        assert fresh.built == {}


def test_default_runtime_omission_on_live_reuse_preserves_bound_runtime(tmp_path):
    from fastapi.testclient import TestClient

    from tests.test_interactive_gateway import SERVICE, Harness

    harness = Harness()
    harness.config.workspace_root = str(tmp_path)
    with TestClient(harness.app) as client:
        body = {"session_id": "one", "tenant": "tenant", "runtime": "desktop"}
        assert client.post("/sessions", headers=SERVICE, json=body).status_code == 200
        assert (
            client.post(
                "/sessions",
                headers=SERVICE,
                json={"session_id": "one", "tenant": "tenant", "reuse": True},
            ).status_code
            == 200
        )


def test_persistent_home_uses_effective_built_runtime_uid(tmp_path, monkeypatch):
    from pydantic_ai_backends.backends.docker.runtimes import get_runtime
    from pydantic_ai_backends.remote import server

    ownership = []
    monkeypatch.setattr(
        server, "_hand_workspace_to", lambda path, uid: ownership.append((path, uid))
    )
    runtime = get_runtime("desktop").model_copy(update={"run_as_uid": 10002})
    config = SandboxdConfig(token="secret", workspace_root=str(tmp_path), persist_desktop_home=True)
    sandbox = _default_builder(config)("one", SandboxRuntime(runtime=runtime))
    home = tmp_path / "one/home"
    assert sandbox._volumes[str(home.resolve())] == "/home/agent"
    assert (home, 10002) in ownership
    assert config.sandbox_uid is None
    sandbox._container = None


async def test_purge_racing_hibernation_revokes_the_original_scoped_token():
    import asyncio

    from fastapi import HTTPException

    from pydantic_ai_backends.remote import wire
    from tests.test_interactive_gateway import Harness

    service = Harness().app.state.service
    opened = await service.open_session(wire.CreateSessionRequest(session_id="one"))
    entered, unblock, hibernating = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def checkpoint(_id):
        entered.set()
        await unblock.wait()

    service.manager.before_release = checkpoint
    closing = asyncio.create_task(service.close_session("one", purge=True))
    await entered.wait()
    release = service.manager.release

    async def tracked_release(session_id):
        if session_id in service._hibernating:
            hibernating.set()
        return await release(session_id)

    service.manager.release = tracked_release
    sleeping = asyncio.create_task(service.hibernate("one"))
    try:
        await hibernating.wait()
        with pytest.raises(HTTPException) as blocked:
            await service.open_session(wire.CreateSessionRequest(session_id="one", reuse=True))
        assert blocked.value.status_code == 409
        with pytest.raises(HTTPException):
            await service.sandbox("one")
        with pytest.raises(HTTPException):
            await service.close_session("one", purge=True)
        unblock.set()
        await asyncio.gather(closing, sleeping)
        assert "one" not in service._sessions
        with pytest.raises(HTTPException) as revoked:
            service.check_session_token("one", opened.token)
        assert revoked.value.status_code == 401
    finally:
        unblock.set()
        await asyncio.gather(closing, sleeping, return_exceptions=True)
        await service.shutdown()


async def test_close_preserves_a_concurrently_replaced_record_and_its_files(tmp_path):
    from fastapi import HTTPException

    from pydantic_ai_backends.remote import wire
    from pydantic_ai_backends.remote.server import _Session
    from tests.test_interactive_gateway import Harness

    harness = Harness()
    service = harness.app.state.service
    service.config.workspace_root = str(tmp_path)
    await service.open_session(wire.CreateSessionRequest(session_id="one"))
    replacement = _Session(runtime="browser", token="replacement", created_at=0, tenant=None)

    async def replace(_id):
        service._sessions["one"] = replacement
        return True

    service.manager.release = replace
    marker = tmp_path / "one/private/data"
    marker.parent.mkdir(parents=True)
    marker.write_text("new-state")
    try:
        with pytest.raises(HTTPException) as conflict:
            await service.close_session("one", purge=True)
        assert conflict.value.status_code == 409
        assert service._sessions["one"] is replacement
        assert marker.read_text() == "new-state"
        assert "one" not in service._closing
    finally:
        await service.shutdown()


def test_missing_attach_does_not_create_or_reserve_retained_scope(tmp_path):
    from fastapi.testclient import TestClient

    from tests.test_interactive_gateway import SERVICE, Harness

    harness = Harness()
    harness.config.workspace_root = str(tmp_path)
    with TestClient(harness.app) as client:
        missing = client.post(
            "/sessions",
            headers=SERVICE,
            json={"session_id": "missing", "tenant": "original", "attach": True},
        )
        assert missing.status_code == 404
        assert not (tmp_path / "missing").exists()
        assert harness.built == {}
        created = client.post(
            "/sessions",
            headers=SERVICE,
            json={"session_id": "missing", "tenant": "different"},
        )
        assert created.status_code == 200


@pytest.mark.parametrize("quiet_refusal", [False, True])
def test_destructive_service_cleanup_uses_confirmed_docker_removal(quiet_refusal):
    from pydantic_ai_backends.backends.docker.sandbox import DockerSandbox
    from pydantic_ai_backends.protocol import SandboxUnavailableError
    from pydantic_ai_backends.remote.server import _remove_sandbox
    from tests.test_docker_retirement import Container

    sandbox = DockerSandbox(image="not-started")
    container = Container()
    sandbox._container = container
    try:
        if quiet_refusal:
            container.remove = lambda *, force: None
            with pytest.raises(SandboxUnavailableError):
                _remove_sandbox(sandbox)
            assert sandbox._container is container
        else:
            _remove_sandbox(sandbox)
            assert container.removed
            assert sandbox._container is None
    finally:
        sandbox._container = None


def test_attach_refuses_a_workspace_that_disappeared_during_scope_check(tmp_path, monkeypatch):
    import shutil

    from fastapi.testclient import TestClient

    from tests.test_interactive_gateway import SERVICE, Harness

    harness = Harness()
    service = harness.app.state.service
    service.config.workspace_root = str(tmp_path)
    workspace = tmp_path / "one/workspace"
    workspace.mkdir(parents=True)
    bind = service._bind_retained_scope

    async def disappeared(session_id, body, alias):
        await bind(session_id, body, alias)
        shutil.rmtree(workspace)

    monkeypatch.setattr(service, "_bind_retained_scope", disappeared)
    with TestClient(harness.app) as client:
        response = client.post(
            "/sessions", headers=SERVICE, json={"session_id": "one", "attach": True}
        )
        assert response.status_code == 404
        assert harness.built == {}
        assert service.manager.session_count == 0


@pytest.mark.parametrize("purge", [False, True])
def test_raw_session_delete_returns_retryable_503_without_losing_failed_retirement(
    monkeypatch, purge
):
    from fastapi.testclient import TestClient

    from pydantic_ai_backends.protocol import SandboxUnavailableError
    from tests.test_interactive_gateway import SERVICE, Harness

    harness = Harness()
    service = harness.app.state.service
    with TestClient(harness.app) as client:
        opened = client.post("/sessions", headers=SERVICE, json={"session_id": "one"})
        headers = {"X-Sandbox-Token": opened.json()["token"]}
        original = harness.built["one"]

        def refused(*, purge=False):
            raise SandboxUnavailableError("private provider payload")

        monkeypatch.setattr(original, "stop_confirmed", refused, raising=False)
        response = client.delete("/sessions/one", headers=headers, params={"purge": purge})
        assert response.status_code == 503
        assert "private provider payload" not in response.text
        assert service.manager.sessions["one"] is original
        assert service._sessions["one"].token == headers["X-Sandbox-Token"]
        monkeypatch.setattr(
            original, "stop_confirmed", lambda *, purge=False: original.stop(remove=purge)
        )
        assert (
            client.delete("/sessions/one", headers=headers, params={"purge": purge}).status_code
            == 204
        )


async def test_cancelled_purge_keeps_its_fence_until_filesystem_worker_finishes(
    tmp_path, monkeypatch
):
    import asyncio
    import threading

    from fastapi import HTTPException

    from pydantic_ai_backends.remote import server, wire
    from tests.test_interactive_gateway import Harness

    harness = Harness()
    service = harness.app.state.service
    service.config.workspace_root = str(tmp_path)
    opened = await service.open_session(wire.CreateSessionRequest(session_id="one"))
    entered, release = threading.Event(), threading.Event()
    original = server._purge_session_directory

    def delayed(directory):
        entered.set()
        assert release.wait(timeout=5)
        original(directory)

    monkeypatch.setattr(server, "_purge_session_directory", delayed)
    closing = asyncio.create_task(service.close_session("one", purge=True))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        closing.cancel()
        await asyncio.sleep(0)
        assert not closing.done()
        assert service._sessions["one"].token == opened.token
        with pytest.raises(HTTPException) as blocked:
            await service.open_session(wire.CreateSessionRequest(session_id="one", reuse=True))
        assert blocked.value.status_code == 409
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert "one" not in service._closing
        assert "one" in service._purging
        assert not (tmp_path / "one").exists()
        await service.close_session("one", purge=True)
        assert "one" not in service._purging
        assert "one" not in service._sessions
    finally:
        release.set()
        await asyncio.gather(closing, return_exceptions=True)
        await service.shutdown()


def test_workspace_sweep_retains_ownership_and_reports_no_success_after_payload_denial(
    tmp_path, monkeypatch
):
    from pydantic_ai_backends.remote import server

    bind_retained_session(tmp_path, "one", "tenant-one", "desktop")
    directory = tmp_path / "one"
    home = directory / "home"
    home.mkdir()
    (home / "private-file").write_text("private")
    original = server.shutil.rmtree

    def denied(path, *args, **kwargs):
        if path == home:
            raise PermissionError("private host details")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(server.shutil, "rmtree", denied)
    config = SandboxdConfig(token="service", workspace_root=str(tmp_path), workspace_ttl=1)
    assert server.sweep_workspaces(config, [], now=directory.stat().st_mtime + 2) == []
    assert (directory / ".scope.json").exists()
    assert (home / "private-file").read_text() == "private"
    with pytest.raises(RetainedSessionConflict):
        bind_retained_session(tmp_path, "one", "tenant-two", "desktop")
    monkeypatch.setattr(server.shutil, "rmtree", original)
    assert server.sweep_workspaces(config, [], now=directory.stat().st_mtime + 2) == ["one"]
    assert not directory.exists()


@pytest.mark.parametrize("operation", ["idle-reap", "open-capacity"])
async def test_pending_purge_does_not_starve_other_hibernated_cleanup(tmp_path, operation):
    from pydantic_ai_backends.remote import wire
    from tests.test_interactive_gateway import Harness

    harness = Harness()
    service = harness.app.state.service
    service.config.workspace_root = str(tmp_path)
    first = await service.open_session(wire.CreateSessionRequest(session_id="one"))
    await service.open_session(wire.CreateSessionRequest(session_id="two"))
    await service.hibernate("one")
    await service.hibernate("two")
    service._sessions["one"].hibernated_at = 1
    service._sessions["two"].hibernated_at = 2
    service._purging.add("one")
    try:
        if operation == "idle-reap":
            await service._reap_hibernated()
        else:
            service.config.max_open_sessions = 2
            await service.open_session(wire.CreateSessionRequest(session_id="three"))
            assert "three" in service._sessions
        assert service._sessions["one"].token == first.token
        assert "one" in service._purging
        assert "two" not in service._sessions
        await service.close_session("one", purge=True)
    finally:
        await service.shutdown()


async def test_filesystem_mount_refusal_is_sanitized_and_retains_deletion_for_retry(tmp_path):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from pydantic_ai_backends.remote import wire
    from pydantic_ai_backends.remote._filesystem import FilesystemMountError
    from tests.test_interactive_gateway import Harness

    harness = Harness()
    service = harness.app.state.service
    service.config.workspace_root = str(tmp_path)
    opened = await service.open_session(wire.CreateSessionRequest(session_id="one"))

    def denied(session_id, *, purge):
        raise FilesystemMountError("private adapter details")

    service.filesystem_mounts = SimpleNamespace(suspend=denied)
    try:
        with pytest.raises(HTTPException) as failed:
            await service.close_session("one", purge=True)
        assert failed.value.status_code == 503
        assert "private adapter details" not in failed.value.detail
        assert service._sessions["one"].token == opened.token
        assert (tmp_path / "one/.scope.json").exists()
        service.filesystem_mounts = None
        await service.close_session("one", purge=True)
        assert not (tmp_path / "one").exists()
    finally:
        service.filesystem_mounts = None
        await service.shutdown()


async def test_retirement_io_propagates_an_executor_cancelled_before_start(monkeypatch):
    import asyncio

    from tests.test_interactive_gateway import Harness

    service = Harness().app.state.service
    loop = asyncio.get_running_loop()
    queued = loop.create_future()
    queued.cancel()
    with monkeypatch.context() as patch:
        patch.setattr(loop, "run_in_executor", lambda executor, call: queued)
        with pytest.raises(asyncio.CancelledError):
            await service._retirement_io(lambda: pytest.fail("cancelled work must not run"))


async def test_reaper_rechecks_a_candidate_that_enters_purge_during_another_close(tmp_path):
    from pydantic_ai_backends.remote import wire
    from tests.test_interactive_gateway import Harness

    service = Harness().app.state.service
    service.config.workspace_root = str(tmp_path)
    for name in ("one", "two", "three"):
        await service.open_session(wire.CreateSessionRequest(session_id=name))
        await service.hibernate(name)
        service._sessions[name].hibernated_at = 1
    original = service.close_session

    async def closing(session_id, purge=False):
        if session_id == "one":
            service._purging.add("two")
        await original(session_id, purge=purge)

    service.close_session = closing
    try:
        await service._reap_hibernated()
        assert set(service._sessions) == {"two"}
        await original("two", purge=True)
    finally:
        await service.shutdown()


def test_purge_does_not_follow_a_symbolic_session_directory(tmp_path):
    from pydantic_ai_backends.remote.server import _purge_session_directory

    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "private"
    marker.write_text("untouched")
    session = tmp_path / "session"
    session.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError, match="symbolic link"):
        _purge_session_directory(session)
    assert marker.read_text() == "untouched"
    assert session.is_symlink()
