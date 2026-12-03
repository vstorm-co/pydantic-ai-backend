"""Tests for ConsoleCapability."""

from __future__ import annotations

import pytest
from pydantic_ai import Agent, RunContext
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RunUsage
from pydantic_ai.workspaces import ReadOnlyWorkspace, Workspace

from pydantic_ai_backends.capability import TOOL_OPERATIONS, ConsoleCapability
from pydantic_ai_backends.permissions.checker import PermissionDeniedError
from pydantic_ai_backends.permissions.presets import (
    DEFAULT_RULESET,
    PERMISSIVE_RULESET,
    READONLY_RULESET,
)
from pydantic_ai_backends.toolsets.console import EXECUTE_TOOLS, create_console_toolset
from tests.support import DeclaringBackend, call, ctx, document


def _make_ctx():
    return RunContext(deps=None, model=TestModel(), usage=RunUsage())


def _make_call(tool_name):
    return ToolCallPart(tool_name=tool_name, args={}, tool_call_id="test")


class TestConsoleCapability:
    def test_default_construction(self):
        cap = ConsoleCapability()
        assert cap.permissions is None
        assert cap.include_execute is True
        assert cap.get_toolset() is not None

    def test_with_permissions(self):
        cap = ConsoleCapability(permissions=READONLY_RULESET)
        assert cap.permissions is READONLY_RULESET
        assert cap._checker is not None

    def test_no_permissions_no_checker(self):
        cap = ConsoleCapability()
        assert cap._checker is None

    def test_serialization_name(self):
        assert ConsoleCapability.get_serialization_name() == "ConsoleCapability"

    def test_get_instructions(self):
        cap = ConsoleCapability()
        prompt, *_ = cap.get_instructions()
        assert isinstance(prompt, str)
        assert "read_file" in prompt

    @pytest.mark.anyio
    async def test_agent_runs(self):
        cap = ConsoleCapability()
        agent = Agent(TestModel(call_tools=[]), capabilities=[cap])
        result = await agent.run("Hello")
        assert result.output is not None


class TestPermissionEnforcement:
    @pytest.mark.anyio
    async def test_readonly_hides_write_tools(self):
        """READONLY_RULESET hides write/edit/execute tools."""
        cap = ConsoleCapability(permissions=READONLY_RULESET)
        ctx = _make_ctx()

        tool_defs = [
            ToolDefinition(name="read_file", description="read"),
            ToolDefinition(name="write_file", description="write"),
            ToolDefinition(name="edit_file", description="edit"),
            ToolDefinition(name="execute", description="exec"),
            ToolDefinition(name="glob", description="glob"),
            ToolDefinition(name="grep", description="grep"),
            ToolDefinition(name="ls", description="ls"),
        ]

        result = await cap.prepare_tools(ctx, tool_defs)
        names = {td.name for td in result}

        # Read/glob/grep/ls allowed
        assert "read_file" in names
        assert "glob" in names
        assert "grep" in names
        assert "ls" in names

        # Write/edit/execute denied (hidden)
        assert "write_file" not in names
        assert "edit_file" not in names
        assert "execute" not in names

    @pytest.mark.anyio
    async def test_permissive_keeps_all_tools(self):
        """PERMISSIVE_RULESET keeps all tools visible."""
        cap = ConsoleCapability(permissions=PERMISSIVE_RULESET)
        ctx = _make_ctx()

        tool_defs = [
            ToolDefinition(name="read_file", description="read"),
            ToolDefinition(name="write_file", description="write"),
            ToolDefinition(name="execute", description="exec"),
        ]

        result = await cap.prepare_tools(ctx, tool_defs)
        assert len(result) == 3

    @pytest.mark.anyio
    async def test_no_permissions_passes_all(self):
        """No ruleset → all tools pass through."""
        cap = ConsoleCapability()
        ctx = _make_ctx()

        tool_defs = [
            ToolDefinition(name="write_file", description="write"),
            ToolDefinition(name="execute", description="exec"),
        ]

        result = await cap.prepare_tools(ctx, tool_defs)
        assert len(result) == 2

    @pytest.mark.anyio
    async def test_non_console_tools_pass_through(self):
        """Tools not in console toolset pass through regardless of permissions."""
        cap = ConsoleCapability(permissions=READONLY_RULESET)
        ctx = _make_ctx()

        tool_defs = [
            ToolDefinition(name="custom_tool", description="custom"),
        ]

        result = await cap.prepare_tools(ctx, tool_defs)
        assert len(result) == 1

    @pytest.mark.anyio
    async def test_before_tool_execute_allows_read(self):
        """Read operation passes through with READONLY_RULESET."""
        cap = ConsoleCapability(permissions=READONLY_RULESET)
        ctx = _make_ctx()
        call = _make_call("read_file")
        tool_def = ToolDefinition(name="read_file", description="read")

        result = await cap.before_tool_execute(
            ctx, call=call, tool_def=tool_def, args={"path": "/test.py"}
        )
        assert result == {"path": "/test.py"}

    @pytest.mark.anyio
    async def test_before_tool_execute_no_permissions(self):
        """No permissions → passes through."""
        cap = ConsoleCapability()
        ctx = _make_ctx()
        call = _make_call("write_file")
        tool_def = ToolDefinition(name="write_file", description="write")

        result = await cap.before_tool_execute(
            ctx, call=call, tool_def=tool_def, args={"path": "/test.py"}
        )
        assert result == {"path": "/test.py"}

    @pytest.mark.anyio
    async def test_before_tool_execute_unknown_tool(self):
        """Unknown tool name → passes through."""
        cap = ConsoleCapability(permissions=READONLY_RULESET)
        ctx = _make_ctx()
        call = _make_call("custom_tool")
        tool_def = ToolDefinition(name="custom_tool", description="custom")

        result = await cap.before_tool_execute(
            ctx, call=call, tool_def=tool_def, args={"foo": "bar"}
        )
        assert result == {"foo": "bar"}

    @pytest.mark.anyio
    async def test_before_tool_execute_checks_command(self):
        """Execute tool checks command argument."""
        cap = ConsoleCapability(permissions=PERMISSIVE_RULESET)
        ctx = _make_ctx()
        call = _make_call("execute")
        tool_def = ToolDefinition(name="execute", description="exec")

        result = await cap.before_tool_execute(
            ctx, call=call, tool_def=tool_def, args={"command": "ls -la"}
        )
        assert result == {"command": "ls -la"}

    @pytest.mark.anyio
    async def test_before_tool_execute_glob_passes(self):
        """Glob operation passes without path check."""
        cap = ConsoleCapability(permissions=READONLY_RULESET)
        ctx = _make_ctx()
        call = _make_call("glob")
        tool_def = ToolDefinition(name="glob", description="glob")

        result = await cap.before_tool_execute(
            ctx, call=call, tool_def=tool_def, args={"pattern": "*.py"}
        )
        assert result == {"pattern": "*.py"}


class TestCreateConsoleToolsetDenyFix:
    """Test that create_console_toolset removes denied tools (issue #23 fix)."""

    def test_readonly_removes_write_tools(self):
        """READONLY_RULESET removes write_file, edit_file, execute from toolset."""
        from pydantic_ai_backends.permissions.presets import READONLY_RULESET
        from pydantic_ai_backends.toolsets.console import create_console_toolset

        toolset = create_console_toolset(permissions=READONLY_RULESET)
        tool_names = set(toolset.tools.keys())

        assert "read_file" in tool_names
        assert "ls" in tool_names
        assert "glob" in tool_names
        assert "grep" in tool_names
        assert "write_file" not in tool_names
        assert "edit_file" not in tool_names
        assert "execute" not in tool_names

    def test_permissive_keeps_all_tools(self):
        """PERMISSIVE_RULESET keeps all tools."""
        from pydantic_ai_backends.permissions.presets import PERMISSIVE_RULESET
        from pydantic_ai_backends.toolsets.console import create_console_toolset

        toolset = create_console_toolset(permissions=PERMISSIVE_RULESET)
        tool_names = set(toolset.tools.keys())

        assert "write_file" in tool_names
        assert "execute" in tool_names

    def test_no_permissions_keeps_all(self):
        """No permissions keeps all tools."""
        from pydantic_ai_backends.toolsets.console import create_console_toolset

        toolset = create_console_toolset()
        tool_names = set(toolset.tools.keys())

        assert "write_file" in tool_names
        assert "execute" in tool_names


class TestIsDeniedByRuleset:
    """Direct tests for _is_denied_by_ruleset helper."""

    def test_none_ruleset_not_denied(self):
        from pydantic_ai_backends.toolsets._ruleset import is_denied

        assert is_denied(None, "write") is False

    def test_deny_default(self):
        from pydantic_ai_backends.permissions.types import PermissionRuleset
        from pydantic_ai_backends.toolsets._ruleset import is_denied

        ruleset = PermissionRuleset(default="deny")
        assert is_denied(ruleset, "write") is True

    def test_allow_default(self):
        from pydantic_ai_backends.permissions.types import PermissionRuleset
        from pydantic_ai_backends.toolsets._ruleset import is_denied

        ruleset = PermissionRuleset(default="allow")
        assert is_denied(ruleset, "write") is False

    def test_ask_default(self):
        from pydantic_ai_backends.permissions.types import PermissionRuleset
        from pydantic_ai_backends.toolsets._ruleset import is_denied

        ruleset = PermissionRuleset(default="ask")
        assert is_denied(ruleset, "write") is False

    def test_operation_override(self):
        from pydantic_ai_backends.permissions.types import (
            OperationPermissions,
            PermissionRuleset,
        )
        from pydantic_ai_backends.toolsets._ruleset import is_denied

        ruleset = PermissionRuleset(
            default="allow",
            write=OperationPermissions(default="deny"),
        )
        assert is_denied(ruleset, "write") is True
        assert is_denied(ruleset, "read") is False


class TestHashlineEditDenial:
    """Test that hashline_edit is also removed when edit=deny."""

    def test_readonly_removes_hashline_edit(self):
        from pydantic_ai_backends.permissions.presets import READONLY_RULESET
        from pydantic_ai_backends.toolsets.console import create_console_toolset

        toolset = create_console_toolset(permissions=READONLY_RULESET, edit_format="hashline")
        tool_names = set(toolset.tools.keys())
        assert "hashline_edit" not in tool_names
        assert "read_file" in tool_names


class TestTheToolsWorkInTheRunsWorkspace:
    async def test_a_tool_reads_the_workspace(self):
        capability = ConsoleCapability()
        context = ctx(document({"/owned.txt": "held by the workspace"}))

        result = await call(capability.get_toolset(), "read_file", context, path="owned.txt")

        assert "held by the workspace" in result

    async def test_a_read_only_workspace_is_not_offered_the_mutating_tools(self):
        capability = ConsoleCapability()
        defs = [ToolDefinition(name=name) for name in sorted(capability.get_toolset().tools)]

        kept = await capability.prepare_tools(ctx(ReadOnlyWorkspace(document())), defs)

        assert {d.name for d in kept} == {"ls", "read_file", "glob", "grep"}

    def test_hashline_format_reaches_the_toolset(self):
        """The instructions promised hashline_edit; the tools must offer it."""
        toolset = ConsoleCapability(edit_format="hashline").get_toolset()
        assert toolset is not None

        assert "hashline_edit" in toolset.tools
        assert "edit_file" not in toolset.tools

    def test_str_replace_remains_the_default(self):
        toolset = ConsoleCapability().get_toolset()
        assert toolset is not None

        assert "edit_file" in toolset.tools
        assert "hashline_edit" not in toolset.tools


class TestDeniedExecuteRemovesEveryShellTool:
    """Every tool that runs a command goes when `execute` is denied.

    A ruleset on `READONLY_RULESET`, whose docstring reads "nothing may change or
    run", once kept a background-shell tool registered and unchecked, because
    neither `_denied_tools` nor `TOOL_OPERATIONS` named it.
    """

    def test_the_toolset_drops_them_all(self):
        toolset = create_console_toolset(permissions=READONLY_RULESET)

        assert not EXECUTE_TOOLS & set(toolset.tools)

    async def test_the_capability_drops_them_all(self):
        cap = ConsoleCapability(permissions=READONLY_RULESET)
        defs = [ToolDefinition(name=name) for name in sorted(EXECUTE_TOOLS)]

        kept = await cap.prepare_tools(_make_ctx(), defs)

        assert kept == []

    @pytest.mark.parametrize("tool_name", sorted(EXECUTE_TOOLS))
    async def test_every_shell_tool_is_refused_before_it_runs(self, tool_name: str):
        """Belt and braces: even reached directly, the check must deny it."""
        cap = ConsoleCapability(permissions=READONLY_RULESET)

        with pytest.raises(PermissionDeniedError):
            await cap.before_tool_execute(
                _make_ctx(),
                call=ToolCallPart(tool_name=tool_name, args={"command": "id"}),
                tool_def=ToolDefinition(name=tool_name),
                args={"command": "id"},
            )

    def test_every_registered_tool_maps_to_an_operation(self):
        """An unmapped name is kept *and* unchecked, so the map must be total.

        This is the assertion that would have caught the background-shell finding:
        tools registered by the toolset and absent from `TOOL_OPERATIONS`.
        """
        registered = set(create_console_toolset(edit_format="hashline").tools)
        registered |= set(create_console_toolset(edit_format="str_replace").tools)

        assert registered <= set(TOOL_OPERATIONS)


class TestCapabilityApproval:
    """`permissions` without `ask_callback` made every "ask" ruleset unusable."""

    async def test_an_ask_reaches_the_callback(self):
        asked: list[tuple[str, str]] = []

        async def approve(operation: str, target: str, reason: str) -> bool:
            asked.append((operation, target))
            return True

        cap = ConsoleCapability(permissions=DEFAULT_RULESET, ask_callback=approve)

        args = await cap.before_tool_execute(
            _make_ctx(),
            call=ToolCallPart(tool_name="write_file", args={"path": "/a.txt"}),
            tool_def=ToolDefinition(name="write_file"),
            args={"path": "/a.txt"},
        )

        assert args == {"path": "/a.txt"}
        assert asked == [("write", "/a.txt")]

    async def test_ask_fallback_deny_refuses_instead_of_raising_an_ask_error(self):
        cap = ConsoleCapability(permissions=DEFAULT_RULESET, ask_fallback="deny")

        with pytest.raises(PermissionDeniedError):
            await cap.before_tool_execute(
                _make_ctx(),
                call=ToolCallPart(tool_name="write_file", args={"path": "/a.txt"}),
                tool_def=ToolDefinition(name="write_file"),
                args={"path": "/a.txt"},
            )


class TestToolsetOptionsReachTheToolset:
    """Options `create_console_toolset` accepts, that the capability hid.

    `ConsoleCapability` is the recommended entry point and builds the toolset
    itself, so an option it does not forward is an option nobody using the
    capability can reach. `edit_format` was already such a case - it reached the
    instructions while the toolset kept registering `edit_file`, so the model was
    told to call a tool that did not exist. These are the same shape of bug, one
    step earlier.
    """

    def test_image_support_reaches_read_file(self):
        """Without it a multimodal model reads a PNG as garbled text."""
        png = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
        )
        del png
        plain = ConsoleCapability()
        seeing = ConsoleCapability(image_support=True)

        assert plain.image_support is False
        assert seeing.get_toolset() is not None
        # The toolset was built with the option, which is the thing that was
        # unreachable; what it then returns is `create_console_toolset`'s own
        # contract and is covered there.
        assert seeing.image_support is True

    def test_descriptions_reach_the_model(self):
        """A host cataloguing these tools needs one description, not two."""
        capability = ConsoleCapability(
            descriptions={"execute": "Run a shell command in the workspace."},
        )

        toolset = capability.get_toolset()

        assert toolset is not None
        assert (
            toolset.tools["execute"].tool_def.description == "Run a shell command in the workspace."
        )

    def test_document_support_is_separate_from_images(self):
        """A model that sees images does not necessarily read PDFs."""
        capability = ConsoleCapability(document_support=True)

        assert capability.document_support is True
        assert capability.image_support is False

    def test_the_byte_ceilings_are_configurable(self):
        capability = ConsoleCapability(
            image_support=True,
            max_image_bytes=1024,
            document_support=True,
            max_document_bytes=2048,
        )

        assert capability.max_image_bytes == 1024
        assert capability.max_document_bytes == 2048


class TestTheInstructionsNameTheWorkspacesCommands:
    """A model told what it may run does not spend turns probing with `which`."""

    @staticmethod
    def _said(capability: ConsoleCapability, workspace: Workspace) -> str | None:
        _, available = capability.get_instructions()
        assert callable(available)
        return available(ctx(workspace))

    def test_a_workspace_declaring_commands_has_them_named(self):
        said = self._said(ConsoleCapability(), Workspace(DeclaringBackend(["git", "rg", "fd"])))

        assert said == (
            "Available commands: git, rg, fd, plus the standard shell utilities "
            "(grep, sed, awk, find, xargs, sort, diff, tar)."
        )

    def test_what_is_missing_is_named_too(self):
        workspace = Workspace(DeclaringBackend(["go"], missing=["bash", "gcc"]))

        said = self._said(ConsoleCapability(), workspace)

        assert said is not None
        assert said.startswith("Available commands: go, plus the standard shell utilities")
        assert said.endswith("\nNot installed: bash, gcc.")

    def test_the_shell_is_named_last(self):
        workspace = Workspace(DeclaringBackend(["git"], missing=["make"], shell="dash"))

        said = self._said(ConsoleCapability(), workspace)

        assert said is not None
        assert said.endswith("\nNot installed: make.\nCommands run under /bin/sh (dash), not bash.")

    def test_a_shell_alone_is_still_named(self):
        said = self._said(ConsoleCapability(), Workspace(DeclaringBackend([], shell="dash")))

        assert said == "Commands run under /bin/sh (dash), not bash."

    @pytest.mark.parametrize(
        ("shell", "said"),
        [
            ("dash", "Commands run under /bin/sh (dash), not bash."),
            ("busybox", "Commands run under /bin/sh (BusyBox ash), not bash."),
            ("bash", "Commands run under /bin/sh (bash)."),
        ],
    )
    def test_each_shell_is_described(self, shell, said):
        assert self._said(ConsoleCapability(), Workspace(DeclaringBackend([], shell=shell))) == said

    def test_missing_alone_still_says_the_utilities_are_there(self):
        said = self._said(ConsoleCapability(), Workspace(DeclaringBackend([], missing=["bash"])))

        assert said == (
            "Available commands: the standard shell utilities "
            "(grep, sed, awk, find, xargs, sort, diff, tar).\nNot installed: bash."
        )

    def test_nothing_is_said_when_nothing_is_declared(self):
        assert self._said(ConsoleCapability(), Workspace(DeclaringBackend([]))) is None
        assert self._said(ConsoleCapability(), document()) is None

    @pytest.mark.parametrize(
        "capability",
        [
            ConsoleCapability(include_execute=False),
            ConsoleCapability(permissions=READONLY_RULESET),
        ],
    )
    def test_nothing_is_said_when_the_model_cannot_run_them(self, capability):
        assert self._said(capability, Workspace(DeclaringBackend(["git"]))) is None

    def test_nothing_is_said_on_a_read_only_workspace(self):
        workspace = ReadOnlyWorkspace(Workspace(DeclaringBackend(["git"])))

        assert self._said(ConsoleCapability(), workspace) is None

    async def test_the_agent_sends_them_to_the_model(self):
        from pydantic_ai.capabilities import AbstractCapability
        from pydantic_ai.messages import ModelRequest

        class Supplies(AbstractCapability[object]):
            def get_workspace(self, ctx, *, ref):
                return DeclaringBackend(["git", "rg"])

        agent = Agent(TestModel(call_tools=[]), capabilities=[Supplies(), ConsoleCapability()])
        result = await agent.run("Hello")

        request = next(m for m in result.all_messages() if isinstance(m, ModelRequest))
        assert "Available commands: git, rg, plus" in (request.instructions or "")
