"""What the model is told about the commands a workspace provides."""

from __future__ import annotations

import pytest
from pydantic_ai.workspaces import ReadOnlyWorkspace, Workspace

from pydantic_ai_backends import (
    BUILTIN_RUNTIMES,
    CommandDeclaration,
    DockerWorkspace,
    get_available_commands_prompt,
    render_command_declaration,
)
from tests.support import DeclaringBackend, document

UTILITIES = "grep, sed, awk, find, xargs, sort, diff, tar"


class TestRendering:
    def test_commands_alone(self):
        said = render_command_declaration(CommandDeclaration(commands=("git", "rg")))

        assert said == "Available commands: git, rg."

    def test_the_standard_utilities_are_named_only_when_declared(self):
        said = render_command_declaration(
            CommandDeclaration(commands=("git",), standard_utilities=True)
        )

        assert said == f"Available commands: git, plus the standard shell utilities ({UTILITIES})."

    def test_a_utility_declared_missing_is_not_also_promised(self):
        said = render_command_declaration(
            CommandDeclaration(commands=("python",), missing=("tar",), standard_utilities=True)
        )

        assert said == (
            "Available commands: python, plus the standard shell utilities "
            "(grep, sed, awk, find, xargs, sort, diff).\nNot installed: tar."
        )

    def test_missing_alone_does_not_read_as_a_complete_list(self):
        said = render_command_declaration(
            CommandDeclaration(missing=("gcc",), standard_utilities=True)
        )

        assert said == "Not installed: gcc."

    @pytest.mark.parametrize(
        ("declaration", "said"),
        [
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
        ids=["dash", "busybox-without-bash", "bash"],
    )
    def test_each_shell(self, declaration, said):
        assert render_command_declaration(declaration) == said

    def test_an_empty_declaration_says_nothing(self):
        assert render_command_declaration(CommandDeclaration(standard_utilities=True)) is None


class TestTheHelper:
    async def test_it_renders_the_backends_declaration(self):
        workspace = Workspace(DeclaringBackend(CommandDeclaration(commands=("git",))))

        assert await get_available_commands_prompt(workspace) == "Available commands: git."

    async def test_it_says_nothing_without_one(self):
        assert await get_available_commands_prompt(Workspace(DeclaringBackend(None))) is None
        assert await get_available_commands_prompt(document()) is None

    async def test_it_says_nothing_on_a_read_only_workspace(self):
        workspace = ReadOnlyWorkspace(Workspace(DeclaringBackend(CommandDeclaration(("git",)))))

        assert await get_available_commands_prompt(workspace) is None


class TestTheDocsShowWhatTheCodeSays:
    """The docs quote the `coding` runtime's instructions; they must be the real ones."""

    async def test_the_coding_example_in_the_docker_docs(self):
        workspace = Workspace(DockerWorkspace(runtime="coding").backend())
        said = await get_available_commands_prompt(workspace)

        assert said is not None
        with open("docs/concepts/docker.md") as docs:
            assert f"```text\n{said}\n```" in docs.read()

    def test_the_coding_runtime_is_the_one_quoted(self):
        assert BUILTIN_RUNTIMES["coding"].shell == "dash"
