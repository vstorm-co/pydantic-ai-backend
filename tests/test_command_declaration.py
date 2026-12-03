"""What the model is told about the commands a workspace provides."""

from __future__ import annotations

import pytest
from pydantic_ai.workspaces import ReadOnlyWorkspace, Workspace

from pydantic_ai_backends import (
    CommandDeclaration,
    get_available_commands_prompt,
    render_command_declaration,
)
from tests.support import DeclaringBackend, document

UTILITIES = "grep, sed, awk, find, xargs, sort, diff, tar"


@pytest.mark.parametrize(
    ("declaration", "expected"),
    [
        (CommandDeclaration(standard_utilities=True), None),
        (CommandDeclaration(commands=("git", "rg")), "Available commands: git, rg."),
        (CommandDeclaration(missing=("gcc",), standard_utilities=True), "Not installed: gcc."),
        (
            CommandDeclaration(commands=("git",), standard_utilities=True),
            f"Available commands: git, plus the standard shell utilities ({UTILITIES}).",
        ),
        (
            CommandDeclaration(commands=("python",), missing=("tar",), standard_utilities=True),
            "Available commands: python, plus the standard shell utilities "
            "(grep, sed, awk, find, xargs, sort, diff).\nNot installed: tar.",
        ),
        (
            CommandDeclaration(
                ("git",), missing=tuple(UTILITIES.split(", ")), standard_utilities=True
            ),
            f"Available commands: git.\nNot installed: {UTILITIES}.",
        ),
        (
            CommandDeclaration(shell="dash"),
            "Commands run under /bin/sh (dash), not bash; use `bash -c '...'` for bash syntax.",
        ),
        (
            CommandDeclaration(shell="busybox", missing=("bash",)),
            "Not installed: bash.\nCommands run under /bin/sh (BusyBox ash), not bash.",
        ),
        (CommandDeclaration(shell="bash"), "Commands run under /bin/sh (bash)."),
    ],
)
def test_render_command_declaration(declaration, expected):
    assert render_command_declaration(declaration) == expected


@pytest.mark.parametrize(
    ("workspace", "expected"),
    [
        (Workspace(DeclaringBackend(CommandDeclaration(("git",)))), "Available commands: git."),
        (ReadOnlyWorkspace(Workspace(DeclaringBackend(CommandDeclaration(("git",))))), None),
        (Workspace(DeclaringBackend(None)), None),
        (document(), None),
    ],
)
async def test_available_commands_prompt(workspace, expected):
    assert await get_available_commands_prompt(workspace) == expected
