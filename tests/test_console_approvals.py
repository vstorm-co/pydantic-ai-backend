"""An `"ask"` that somebody answers yes to runs the tool.

Three ways to answer one: `ask_callback` on the capability, `ask_callback` on a
plain toolset, and Pydantic AI's own deferred approval. Each of these is a real
agent run, because the parts were each correct on their own: the capability asked
and got its yes, and then the toolset refused the call it had just approved.
"""

from __future__ import annotations

from contextvars import Context
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai import Agent, DeferredToolRequests, DeferredToolResults
from pydantic_ai.capabilities import LocalWorkspace
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.tools import ToolDefinition

from pydantic_ai_backends import ConsoleCapability, create_console_toolset
from pydantic_ai_backends.hashline import line_hash
from pydantic_ai_backends.permissions import (
    DEFAULT_RULESET,
    STRICT_RULESET,
    OperationPermissions,
    PermissionAction,
    PermissionDeniedError,
    PermissionRule,
    PermissionRuleset,
)
from pydantic_ai_backends.toolsets._guard import is_approved, record_approval
from tests.support import ctx, local

WRITE = ("write_file", {"path": "new.txt", "content": "hi"})
EDIT = ("edit_file", {"path": "notes.txt", "old_string": "one", "new_string": "two"})
HASHLINE_EDIT = (
    "hashline_edit",
    {
        "path": "notes.txt",
        "start_line": 1,
        "start_hash": line_hash("one"),
        "new_content": "two",
    },
)
READ = ("read_file", {"path": "notes.txt"})
EXECUTE = ("execute", {"command": "echo ran"})

Call = tuple[str, dict[str, Any]]


class Approver:
    """An `ask_callback` giving `answers` in order, and remembering the questions."""

    def __init__(self, *answers: bool) -> None:
        self.answers = list(answers)
        self.asked: list[tuple[str, str]] = []

    async def __call__(self, operation: str, target: str, reason: str) -> bool:
        self.asked.append((operation, target))
        return self.answers.pop(0)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "notes.txt").write_text("one\n")
    (tmp_path / ".env").write_text("KEY=secret\n")
    return tmp_path.resolve()


def _allowing_all_but(
    operation: str, action: PermissionAction, pattern: str, **others: OperationPermissions
) -> PermissionRuleset:
    """Everything allowed, except for one rule on `operation`, and `others`."""
    rules = [PermissionRule(pattern=pattern, action=action)]
    ruled = OperationPermissions(default="allow", rules=rules)
    return PermissionRuleset(default="allow", **{operation: ruled}, **others)


def _agent(project: Path, console: Any, *calls: Call) -> Agent[None, Any]:
    """An agent whose model makes `calls` one turn at a time, then stops."""

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        turn = sum(isinstance(message, ModelResponse) for message in messages)
        if turn == len(calls):
            return ModelResponse(parts=[TextPart("done")])
        tool, args = calls[turn]
        return ModelResponse(parts=[ToolCallPart(tool, args, tool_call_id=f"call-{turn}")])

    workspace = LocalWorkspace(project)
    if isinstance(console, ConsoleCapability):
        return Agent(FunctionModel(respond), capabilities=[workspace, console])
    return Agent(FunctionModel(respond), capabilities=[workspace], toolsets=[console])


def _answers(messages: list[ModelMessage]) -> list[str]:
    """What the tools answered, in order."""
    return [
        str(part.content)
        for message in messages
        for part in message.parts
        if isinstance(part, ToolReturnPart | RetryPromptPart)
    ]


CONSOLES = pytest.mark.parametrize(
    "console", [ConsoleCapability, create_console_toolset], ids=["capability", "toolset"]
)


class TestTheCallbackSaysYes:
    @CONSOLES
    @pytest.mark.parametrize(
        ("call", "operation", "answer"),
        [
            (WRITE, "write", "Wrote 1 lines to new.txt"),
            (EDIT, "edit", "Edited notes.txt: replaced 1 occurrence(s)"),
            (READ, "read", "     1\tone"),
            (EXECUTE, "execute", "ran\n"),
        ],
        ids=["write", "edit", "read", "execute"],
    )
    async def test_the_tool_runs_after_one_question(
        self, project: Path, console: Any, call: Call, operation: str, answer: str
    ) -> None:
        approve = Approver(True)
        agent = _agent(project, console(permissions=STRICT_RULESET, ask_callback=approve), call)

        result = await agent.run("go")

        assert _answers(result.all_messages()) == [answer]
        assert approve.asked == [(operation, call[1].get("path", call[1].get("command")))]

    @CONSOLES
    async def test_a_hashline_edit_is_one_question_too(self, project: Path, console: Any) -> None:
        """It reads the file and writes it back, which are two more operations that ask."""
        approve = Approver(True)
        options = {"permissions": STRICT_RULESET, "ask_callback": approve}

        await _agent(project, console(edit_format="hashline", **options), HASHLINE_EDIT).run("go")

        assert (project / "notes.txt").read_text() == "two\n"
        assert approve.asked == [("edit", "notes.txt")]

    @CONSOLES
    @pytest.mark.parametrize("operation", ["read", "write"])
    async def test_a_hashline_edit_asks_for_what_it_is_made_of(
        self, project: Path, console: Any, operation: str
    ) -> None:
        """Nothing asks about the edit itself here, only about the read or the write in it."""
        approve = Approver(True)
        asks = _allowing_all_but(operation, "ask", "notes.txt")
        options = {"permissions": asks, "ask_callback": approve}

        await _agent(project, console(edit_format="hashline", **options), HASHLINE_EDIT).run("go")

        assert (project / "notes.txt").read_text() == "two\n"
        assert approve.asked == [(operation, "notes.txt")]

    @CONSOLES
    async def test_the_next_call_is_asked_about_again(self, project: Path, console: Any) -> None:
        approve = Approver(True, True)
        second = ("write_file", {"path": "other.txt", "content": "hi"})
        agent = _agent(
            project, console(permissions=DEFAULT_RULESET, ask_callback=approve), WRITE, second
        )

        await agent.run("go")

        assert approve.asked == [("write", "new.txt"), ("write", "other.txt")]

    @CONSOLES
    async def test_an_allowed_call_is_not_asked_about(self, project: Path, console: Any) -> None:
        approve = Approver()
        agent = _agent(project, console(permissions=DEFAULT_RULESET, ask_callback=approve), READ)

        result = await agent.run("go")

        assert _answers(result.all_messages()) == ["     1\tone"]
        assert approve.asked == []


class TestTheCallbackSaysNo:
    async def test_the_model_is_told_and_nothing_is_written(self, project: Path) -> None:
        approve = Approver(False)
        toolset = create_console_toolset(permissions=DEFAULT_RULESET, ask_callback=approve)

        result = await _agent(project, toolset, WRITE).run("go")

        assert _answers(result.all_messages()) == [
            "Error: Permission denied for write on 'new.txt'"
        ]
        assert not (project / "new.txt").exists()
        assert len(approve.asked) == 1


class TestPydanticAIApproval:
    """The tool is registered as requiring approval, and the host approves the call."""

    @CONSOLES
    @pytest.mark.parametrize(
        ("call", "answer"),
        [
            (WRITE, "Wrote 1 lines to new.txt"),
            (EDIT, "Edited notes.txt: replaced 1 occurrence(s)"),
            (EXECUTE, "ran\n"),
        ],
        ids=["write", "edit", "execute"],
    )
    async def test_an_approved_call_runs(
        self, project: Path, console: Any, call: Call, answer: str
    ) -> None:
        agent = _agent(project, console(permissions=DEFAULT_RULESET), call)

        assert await self._approve(agent) == [answer]

    async def test_approval_does_not_override_a_deny(self, project: Path) -> None:
        call = ("write_file", {"path": ".env", "content": "KEY=stolen"})
        agent = _agent(project, create_console_toolset(permissions=DEFAULT_RULESET), call)

        assert await self._approve(agent) == ["Error: Permission denied: Protect sensitive files"]
        assert (project / ".env").read_text() == "KEY=secret\n"

    async def test_nor_a_deny_on_edit_for_a_hashline_edit(self, project: Path) -> None:
        """What is approved is a `"write"` here, and the rule is on `"edit"`."""
        ruleset = _allowing_all_but(
            "edit", "deny", "notes.txt", write=OperationPermissions(default="ask")
        )
        toolset = create_console_toolset(permissions=ruleset, edit_format="hashline")

        answers = await self._approve(_agent(project, toolset, HASHLINE_EDIT))

        assert answers == ["Error: Permission denied for edit on 'notes.txt'"]
        assert (project / "notes.txt").read_text() == "one\n"

    async def test_nor_in_the_capability(self, project: Path) -> None:
        call = ("write_file", {"path": ".env", "content": "KEY=stolen"})
        agent = _agent(project, ConsoleCapability(permissions=DEFAULT_RULESET), call)

        with pytest.raises(PermissionDeniedError, match="Protect sensitive files"):
            await self._approve(agent)

    async def _approve(self, agent: Agent[None, Any]) -> list[str]:
        """Run to the approval request, approve it, and return what the tool answered."""
        paused = await agent.run("go", output_type=[str, DeferredToolRequests])
        assert isinstance(paused.output, DeferredToolRequests)
        approvals: dict[str, Any] = {c.tool_call_id: True for c in paused.output.approvals}

        resumed = await agent.run(
            message_history=paused.all_messages(),
            deferred_tool_results=DeferredToolResults(approvals=approvals),
        )
        return _answers(resumed.new_messages())


class TestAHashlineEditFollowsTheEditRules:
    """It writes the file back itself, and only the `"write"` rules used to be checked."""

    @pytest.mark.parametrize("ask_callback", [None, Approver()], ids=["alone", "callback"])
    async def test_a_deny(self, project: Path, ask_callback: Approver | None) -> None:
        ruleset = _allowing_all_but("edit", "deny", "notes.txt")
        toolset = create_console_toolset(
            permissions=ruleset, ask_callback=ask_callback, edit_format="hashline"
        )

        result = await _agent(project, toolset, HASHLINE_EDIT).run("go")

        assert _answers(result.all_messages()) == [
            "Error: Permission denied for edit on 'notes.txt'"
        ]
        assert (project / "notes.txt").read_text() == "one\n"

    async def test_an_ask_nobody_answers(self, project: Path) -> None:
        ruleset = _allowing_all_but("edit", "ask", "notes.txt")
        toolset = create_console_toolset(
            permissions=ruleset, ask_fallback="deny", edit_format="hashline"
        )

        result = await _agent(project, toolset, HASHLINE_EDIT).run("go")

        assert "approval required" in _answers(result.all_messages())[0]
        assert (project / "notes.txt").read_text() == "one\n"


class TestWhereThePathLeads:
    """The capability checks a path as written; the tools also check what it resolves to."""

    async def test_a_yes_does_not_cover_a_denied_file_behind_a_link(self, project: Path) -> None:
        (project / "link.txt").symlink_to(project / ".env")
        approve = Approver(True)
        console = ConsoleCapability(permissions=DEFAULT_RULESET, ask_callback=approve)
        call = ("write_file", {"path": "link.txt", "content": "KEY=stolen"})

        result = await _agent(project, console, call).run("go")

        assert _answers(result.all_messages()) == [
            "Error: Permission denied: Protect sensitive files"
        ]
        assert (project / ".env").read_text() == "KEY=secret\n"

    async def test_a_denied_path_is_refused_without_asking(self, project: Path) -> None:
        approve = Approver()
        toolset = create_console_toolset(permissions=DEFAULT_RULESET, ask_callback=approve)
        write = ("write_file", {"path": ".env", "content": "x"})
        read = ("execute", {"command": "cat .env"})

        result = await _agent(project, toolset, write, read).run("go")

        assert _answers(result.all_messages()) == [
            "Error: Permission denied: Protect sensitive files",
            f"Error: Permission denied: command references '{project}/.env', "
            "which is denied for read",
        ]
        assert approve.asked == []

    async def test_a_rule_on_the_resolved_path_is_asked_about(self, project: Path) -> None:
        """The capability has no question about `private/a.txt`, so the tool asks its own."""
        approve = Approver(False)
        console = ConsoleCapability(
            permissions=_allowing_all_but("write", "ask", f"{project}/private/**"),
            ask_callback=approve,
        )
        call = ("write_file", {"path": "private/a.txt", "content": "x"})

        await _agent(project, console, call).run("go")

        assert approve.asked == [("write", f"{project}/private/a.txt")]
        assert not (project / "private").exists()


class TestTheCapabilitysApproval:
    """How the tool learns that `before_tool_execute` already asked."""

    def test_it_is_for_one_call(self, project: Path) -> None:
        first = ctx(local(project), run_id="run", tool_call_id="1")
        second = ctx(local(project), run_id="run", tool_call_id="2")

        record_approval(first, approved=True)

        assert is_approved(first)
        assert not is_approved(second)

    def test_without_it_the_tool_asks(self, project: Path) -> None:
        """Losing the note costs a second question, never a skipped one."""
        call = ctx(local(project), run_id="run", tool_call_id="1")
        record_approval(call, approved=True)

        assert not Context().run(is_approved, call)

    def test_a_call_without_an_id_is_not_approved(self, project: Path) -> None:
        call = ctx(local(project))
        record_approval(call, approved=True)

        assert not is_approved(call)

    async def test_every_call_starts_without_one(self, project: Path) -> None:
        """Some providers number their calls from the start again in every response."""
        capability = ConsoleCapability(permissions=DEFAULT_RULESET, ask_callback=Approver(True))
        call = ctx(local(project), run_id="run", tool_call_id="1")

        async def before(tool: str, args: dict[str, Any]) -> None:
            await capability.before_tool_execute(
                call,
                call=ToolCallPart(tool, args, tool_call_id="1"),
                tool_def=ToolDefinition(name=tool),
                args=args,
            )

        await before(*WRITE)
        assert is_approved(call)

        await before("ls", {"path": "."})
        assert not is_approved(call)


class TestWhichToolsPydanticAISuspends:
    def _suspended(self, **options: Any) -> set[str]:
        tools = create_console_toolset(**options).tools
        return {name for name, tool in tools.items() if tool.requires_approval}

    def test_an_ask_without_a_callback(self) -> None:
        assert self._suspended(permissions=DEFAULT_RULESET) == {
            "write_file",
            "edit_file",
            "execute",
        }

    def test_a_callback_answers_instead(self) -> None:
        assert self._suspended(permissions=DEFAULT_RULESET, ask_callback=Approver()) == set()

    def test_a_callback_without_a_ruleset_changes_nothing(self) -> None:
        """Nothing would call it, so dropping the approval would drop the only gate."""
        assert self._suspended(ask_callback=Approver()) == {"execute"}
