"""Pydantic AI's workspace conformance suite, against real SandboxPlease sandboxes.

Creates and kills small sandboxes on the account `SANDBOXPLEASE_API_KEY` names:
`uv run pytest -m sandboxplease tests/test_workspace_sandboxplease_conformance.py`.

`SANDBOXPLEASE_TEST_SANDBOX` picks where they run: `"auto"` (the default), a provider
id such as `"e2b"`, or a provider and size.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Iterator

import anyio
import pytest
from pydantic_ai.workspaces import WorkspaceBackend, WorkspaceRef
from pydantic_ai.workspaces.conformance import WorkspaceBackendSuite

from pydantic_ai_backends.workspaces import (
    SandboxPleaseWorkspace,
    SandboxPleaseWorkspaceBackend,
)

pytestmark = [
    pytest.mark.sandboxplease,
    pytest.mark.skipif(
        not os.environ.get("SANDBOXPLEASE_API_KEY"), reason="needs SANDBOXPLEASE_API_KEY"
    ),
]

SANDBOX = os.environ.get("SANDBOXPLEASE_TEST_SANDBOX", "auto")

CAPABILITY = SandboxPleaseWorkspace(
    sandbox=SANDBOX,
    size="small",
    provider={"sort": "price"},
    lifetime=900,
)


def _purge(backend: SandboxPleaseWorkspaceBackend) -> None:
    anyio.run(backend.purge)


class TestSandboxPleaseWorkspaceConformance(WorkspaceBackendSuite):
    @pytest.fixture(scope="class")
    def anyio_backend(self) -> str:
        return "asyncio"

    @pytest.fixture
    def can_detect_exit_with_inherited_output_pipes(self) -> bool:
        """E2B's exec answers only once the command's output pipes close."""
        return SANDBOX.split("/")[0] != "e2b"

    @pytest.fixture(scope="class")
    def backend(self) -> Iterator[WorkspaceBackend]:
        backend = CAPABILITY.backend()
        yield backend
        _purge(backend)

    @pytest.fixture
    def fresh_backend(self) -> Iterator[Callable[[], WorkspaceBackend]]:
        created: list[SandboxPleaseWorkspaceBackend] = []

        def build() -> WorkspaceBackend:
            created.append(CAPABILITY.backend())
            return created[-1]

        yield build
        for backend in created:
            _purge(backend)

    @pytest.fixture
    def attach_backend(self) -> Callable[[WorkspaceRef], WorkspaceBackend]:
        return CAPABILITY.backend

    @pytest.fixture
    def destroy_environment(self) -> Callable[[WorkspaceBackend], Awaitable[None]]:
        async def destroy(backend: WorkspaceBackend) -> None:
            assert backend.ref is not None
            await CAPABILITY.destroy(backend.ref)

        return destroy
