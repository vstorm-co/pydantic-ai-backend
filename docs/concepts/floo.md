# Floo

`FlooWorkspace` gives an agent a [Floo](https://getfloo.com) sandbox as its
[workspace](workspaces.md). A Floo sandbox's files need no machine; a micro-VM
attaches while a command runs and lets go once the sandbox goes idle, and the
sandbox keeps its files, env and id between machines.

!!! warning "Not checked against a live account in CI"
    The unit tests drive a fake SDK. `tests/test_workspace_floo_conformance.py` runs
    Pydantic AI's conformance suite against real sandboxes when `FLOO_API_KEY` is set:
    `uv run pytest -m floo tests/test_workspace_floo_conformance.py`.

```bash
pip install "pydantic-ai-backend[console,workspaces,floo]"
export FLOO_API_KEY=your-api-key
```

The extra installs the `floo-sandbox` package, whose module is `floo_sandbox`.
Set `FLOO_API_KEY` to a Floo API key; for a person's key, also set `FLOO_ORG_ID`
to the org the program acts in. See the [Floo docs](https://docs.getfloo.com).

## Basic Usage

```python
from pydantic_ai import Agent

from pydantic_ai_backends import ConsoleCapability, FlooWorkspace

sandboxes = FlooWorkspace()
agent = Agent("anthropic:claude-opus-5-5", capabilities=[sandboxes, ConsoleCapability()])
```

Sandboxes are created on the `pydantic-ai-backend` app unless `app_name` names
another. `image` (a `floo_sandbox.Image`) shapes a new sandbox, and `timeout`
is how many seconds it lives before Floo ends it (one hour by default).

The first operation creates a sandbox and records its id as the run's ref. A
later run attaches to it; one that has finished or is gone fails with
`WorkspaceUnavailableError`. `destroy(ref)` terminates it.

`sandbox_name` names the sandbox instead: a run with no ref creates it under
that name, or attaches to the sandbox that already has it, so an application
can key a sandbox on its own record without storing a ref first. Two clients
creating the same name at once end up in one sandbox. A ref is still
attach-only, so a sandbox ended meanwhile is `WorkspaceUnavailableError`
rather than a new one.

```python
sandboxes = FlooWorkspace(sandbox_name=f"conv-{conversation_id}")
```

## How a command runs

Through the SDK's `Sandbox.exec`, which reports stdout and stderr apart along
with the exit code. Each command runs as its own `sh`, so nothing a command
does carries into the next one, with stdin at EOF. A command whose caller
times out or is cancelled is stopped by a second command that signals its
process group; a timed-out command comes back with no partial output.

Commands start in the directory the sandbox reports for `pwd`, asked once on
first use, unless `work_dir` names one.
