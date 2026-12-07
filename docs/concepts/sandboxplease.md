# SandboxPlease

`SandboxPleaseWorkspace` gives an agent a [SandboxPlease](https://sandboxplease.com) sandbox
as its [workspace](workspaces.md). SandboxPlease starts the sandbox on one of several
providers (E2B, Blaxel, Fly.io Sprites, Northflank, Tensorlake, onshore.sh and others, plus
Daytona and Modal with your own keys) through one API and one key, billed on pay-as-you-go
credits or on your own provider keys.

!!! warning "Not checked against a live account in CI"
    The unit tests drive a fake client. `tests/test_workspace_sandboxplease_conformance.py`
    runs Pydantic AI's conformance suite against real sandboxes when `SANDBOXPLEASE_API_KEY`
    is set: `uv run pytest -m sandboxplease tests/test_workspace_sandboxplease_conformance.py`.

```bash
pip install "pydantic-ai-backend[console,sandboxplease]"
```

## Basic Usage

```python
from pydantic_ai import Agent

from pydantic_ai_backends import ConsoleCapability, SandboxPleaseWorkspace

sandboxes = SandboxPleaseWorkspace(size="small", provider={"sort": "price"}, lifetime=900)
agent = Agent("anthropic:claude-opus-5-5", capabilities=[sandboxes, ConsoleCapability()])
```

Without `api_key`, the SDK reads `SANDBOXPLEASE_API_KEY`. The fields that shape a new
sandbox are passed to the API as they are:

- `sandbox`: `"auto"` (the default), a provider id such as `"e2b"`, or a provider and size
  such as `"e2b/standard"`.
- `size`: `"small"`, `"standard"`, `"large"`, or `{"cpu": 4, "memory_gb": 8}`.
- `provider`: routing preferences, such as `{"sort": "price"}`,
  `{"order": ["e2b", "blaxel"]}`, `{"only": ["e2b"], "allow_fallbacks": False}` or
  `{"require": ["pause"]}`.
- `template`: the image to start from, such as a public container image.
- `lifetime`: seconds the sandbox may live (the API's `timeout`), and `idle_timeout`:
  seconds without a call before it is killed.

```python
sandboxes = SandboxPleaseWorkspace(
    template="python:3.12-slim",
    provider={"order": ["e2b", "blaxel"], "allow_fallbacks": True},
    lifetime=1800,
    idle_timeout=600,
)
```

The first operation creates a sandbox and records its id as the run's ref. A later run
attaches to it, resuming it when it was paused; one that was killed or is gone fails with
`WorkspaceUnavailableError`. `destroy(ref)` kills it. A sandbox also ends when its
`lifetime` or `idle_timeout` runs out, so pick them to cover the time between runs.
SandboxPlease has no sandbox names, so there is no `sandbox_name`: the ref is the way back.

## How a command runs

Through SandboxPlease's streamed exec, which reports stdout and stderr apart along with the
exit code. Each command runs as its own `sh`, in a session of its own where the image has
`setsid`, with stdin at `/dev/null`, so nothing a command does to its shell carries into
the next one. Closing the stream does not stop a command on every provider, so a command
whose caller times out or is cancelled, or whose output passes 10 MiB, is stopped by a
second command that signals its process group. Output so far comes with the timeout.

On some providers, E2B among them, a command returns only once every process holding its
output open has exited. Redirect the output of a background job (`server > log 2>&1 &`) so
the command that starts it returns.

Some providers refuse an exec request over 64 KiB. A longer command line, such as a chunk
of a file `Workspace` writes, is uploaded as a script and run from there.

Without `client=`, each operation opens and closes its own `AsyncSandboxPlease`; pass one
you own to share its connection across runs.
