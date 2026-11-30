# boxd

`BoxdWorkspace` gives an agent an isolated [boxd](https://boxd.sh?ref=pydantic-ai-backend)
machine as its [workspace](workspaces.md). A boxd machine is a full Ubuntu VM with its own
disk. It is kept between runs, so packages the agent installed and files it wrote are still
there when a later run attaches to it.

!!! warning "Not checked against a live account in CI"
    The unit tests drive a fake client. `tests/test_workspace_boxd_conformance.py` runs
    Pydantic AI's conformance suite against real machines when `BOXD_API_KEY` is set:
    `uv run pytest -m boxd tests/test_workspace_boxd_conformance.py`.

```bash
pip install "pydantic-ai-backend[console,boxd]"
```

## Basic Usage

```python
from pydantic_ai import Agent

from pydantic_ai_backends import BoxdWorkspace, ConsoleCapability
from pydantic_ai_backends.permissions import PERMISSIVE_RULESET

machines = BoxdWorkspace(region="fra")
agent = Agent(
    "anthropic:claude-opus-5-5",
    capabilities=[machines, ConsoleCapability(permissions=PERMISSIVE_RULESET)],
)

result = agent.run_sync("Write fib.py that prints the first 15 Fibonacci numbers, then run it.")
print(result.output)

# Continue in the same machine later, from any process:
ref = result.workspace.ref
result = agent.run_sync("Run fib.py again and give me its 10th line.", workspace=ref)
print(result.output)
```

The machine is isolated, so this example lets the agent write files and run commands
without asking. Keep the default ruleset, or pass an `ask_callback`, to approve each
command yourself. `await machines.destroy(ref)` deletes the machine when you are done.

Without `api_key`, the SDK reads `BOXD_API_KEY` (or `BOXD_TOKEN`). Without `region`, it
reads `BOXD_REGION`. `org` picks the organization a new machine belongs to.
`create_options` passes more arguments to the SDK's `machines.create`, such as
`vcpu`, `memory`, `from_snapshot`, `labels` or `auto_suspend_timeout`. The name, `org`,
`region`, `isolated`, `networks`, `shared`, `os` and `spec` are the workspace's own and
are refused there:

```python
machines = BoxdWorkspace(
    region="fra",
    create_options={"vcpu": 4, "memory": "16G", "labels": {"team": "agents"}},
)
```

The first operation creates a machine and records its id as the run's ref. If the answer to
the create is lost, the next operation finds the machine by the name it was created under
rather than making a second one. A later run
attaches to it. A stopped machine is started, and a suspended or hibernated one wakes on its
first command. One that is deleted or failed raises `WorkspaceUnavailableError`.
`destroy(ref)` deletes it.

`machine_name` names the machine instead: a run with no ref creates it under that name, or
attaches to the machine that already has it. Its ref carries the name. A ref is still
attach-only, so a machine deleted meanwhile is `WorkspaceUnavailableError` rather than a new
one.

```python
machines = BoxdWorkspace(region="fra", machine_name=f"conv-{conversation_id}")
```

## Isolation

Every machine `BoxdWorkspace` creates is isolated: it holds no boxd credentials and has no
route to your organization's other machines. A ref, or a `machine_name`, that points at a
machine that is not isolated raises `WorkspaceUnavailableError`, and `destroy` refuses to
delete one. Commands run as the machine's user, `boxd` on the default image, and start in its
home directory.

## How a command runs

Each command is its own `sh -c` line in the working directory, with stdin at `/dev/null`, so
nothing a command does to its shell carries into the next one. stdout and stderr come back
apart, with the exit status as soon as the command exits, even when a background child
keeps running. A command whose caller times out or is cancelled is stopped by closing its
stream: its process group is signalled. Output so far comes with the timeout. A command
boxd ends on its side is reported as a timeout too.

A command that boxd refuses because the machine was stopped since the last one starts the
machine and runs once it is up, within the same `timeout`. Any other failure is raised as it
is, and nothing is run twice: a command that may have started is never retried.

## Clients

`BoxdWorkspace` opens one `AsyncBoxd` for the event loop it is used on and shares it between
all its backends; a new event loop, such as a second `run_sync`, gets a new one.
`await machines.aclose()` closes it; the machines keep running. Pass `client=` to use an
`AsyncBoxd` you own instead.
