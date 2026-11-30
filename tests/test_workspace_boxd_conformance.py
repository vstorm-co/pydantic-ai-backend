"""Pydantic AI's workspace conformance suite, against real boxd machines.

Creates and deletes isolated machines on the account `BOXD_API_KEY` names:
`uv run pytest -m boxd tests/test_workspace_boxd_conformance.py`.

`BOXD_REGION` picks the region. `BOXD_TEST_NAME_PREFIX` sets the start of the
machine names (default `pab-conformance-`) and `BOXD_TEST_LABELS` adds labels
as `key=value,key=value`, so the machines are easy to find.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Iterator

import anyio
import pytest
from pydantic_ai.workspaces import WorkspaceBackend, WorkspaceRef
from pydantic_ai.workspaces.conformance import WorkspaceBackendSuite

from pydantic_ai_backends.workspaces import BoxdWorkspace, BoxdWorkspaceBackend

pytestmark = [
    pytest.mark.boxd,
    pytest.mark.skipif(
        not (os.environ.get("BOXD_API_KEY") or os.environ.get("BOXD_TOKEN")),
        reason="needs BOXD_API_KEY",
    ),
]


def _labels() -> dict[str, str]:
    pairs = (item.split("=", 1) for item in os.environ.get("BOXD_TEST_LABELS", "").split(","))
    return {key.strip(): value.strip() for key, value in (p for p in pairs if len(p) == 2)}


CAPABILITY = BoxdWorkspace(
    create_options={"labels": _labels()},
    name_prefix=os.environ.get("BOXD_TEST_NAME_PREFIX", "pab-conformance-"),
)


def _purge(backend: BoxdWorkspaceBackend) -> None:
    anyio.run(backend.purge)


class TestBoxdWorkspaceConformance(WorkspaceBackendSuite):
    @pytest.fixture(scope="class")
    def anyio_backend(self) -> str:
        return "asyncio"

    @pytest.fixture(scope="class")
    def backend(self) -> Iterator[WorkspaceBackend]:
        backend = CAPABILITY.backend()
        yield backend
        _purge(backend)

    @pytest.fixture
    def fresh_backend(self) -> Iterator[Callable[[], WorkspaceBackend]]:
        created: list[BoxdWorkspaceBackend] = []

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
