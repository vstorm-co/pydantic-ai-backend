# Workspaces

Pydantic AI 2.52 added [workspaces](https://pydantic.dev/docs/ai/core-concepts/workspace/):
the environment an agent run works in, which every tool reaches through `ctx.workspace`
without knowing whether it is a directory on the host or a sandbox somewhere else. The
harness's `Coder`, `Shell` and `FileSystem` are built on it, and so is this library's
[`ConsoleCapability`](capability.md).

This library supplies the workspaces Pydantic AI does not ship:

| Capability | Environment | Extra | Checked against the real thing |
|---|---|---|---|
| `DockerWorkspace` | A container on this host | `docker` | Yes — conformance suite on a real daemon |
| `SandboxdWorkspace` | A [`sandboxd`](remote.md) session, so the agent's process holds no Docker socket | — | Yes — real daemon, and real HTTP in CI |
| `KubernetesWorkspace` | A pod, through `pods/exec` | `kubernetes` | No — a fake API in CI; a cluster suite behind `-m kubernetes` |
| `DaytonaWorkspace` | A Daytona sandbox | `daytona` | No — a fake client in CI; a live suite behind `-m daytona` |
| `FlooWorkspace` | A Floo sandbox | `floo` | Fake SDK in CI. Run the live suite with `-m floo`. |
| `BoxdWorkspace` | An isolated boxd machine | `boxd` | No. A fake client in CI; a live suite behind `-m boxd` |
| `SandboxPleaseWorkspace` | A SandboxPlease sandbox | `sandboxplease` | No — a fake client in CI; a live suite behind `-m sandboxplease` |
| `StateWorkspace` | A JSON document, files only | — | Yes — the conformance suite, in CI |

Pydantic AI's own `LocalWorkspace` covers a directory on the host, and the harness covers
E2B, Modal and Sprites. `ConsoleCapability` works in any of them.

## How a workspace is used

```python
from pydantic_ai import Agent

from pydantic_ai_backends import ConsoleCapability, SandboxdWorkspace

sandbox = SandboxdWorkspace(service_url="http://sandboxd:8080", token=SANDBOXD_TOKEN)
agent = Agent("anthropic:claude-opus-5-5", capabilities=[sandbox, ConsoleCapability()])

first = await agent.run("Clone the repo and run its tests.")
# Same environment: the ref travels on the message history.
second = await agent.run("Fix the failing test.", message_history=first.all_messages())
```

Every capability here follows the same rules:

- **Created on first use.** Nothing starts until a tool touches the workspace; the run then
  records the environment as a `WorkspaceRef` on its responses.
- **Attached by ref.** A later run with that history — or `workspace=ref` — attaches to the
  same environment. One whose environment is gone fails with `WorkspaceUnavailableError`
  rather than carrying on in an empty one; pass `workspace="new"` to start over on purpose.
- **Never deleted for you.** An environment lives until whoever holds its ref removes it:
  `await capability.destroy(ref)`. A failed run returns no result, so delete its environment
  in an `on_run_error` hook, where `ctx.workspace.ref` names it.
- **Refs are per provider.** A capability attaches only to refs carrying its provider name.
  Give each service or cluster its own `provider` when an agent can reach several, so a ref
  from one is never offered to another.
- **Refs are input.** A ref travels on the message history, so an application that accepts
  history from its client accepts refs from it too. `DockerWorkspace` attaches only to a
  container named the way it names the ones it creates, and `KubernetesWorkspace` only to its
  own `pab-sandbox-` pods; `BoxdWorkspace` only to isolated machines; `SandboxdWorkspace`,
  `DaytonaWorkspace`, `FlooWorkspace` and `SandboxPleaseWorkspace` attach to any session or sandbox their credentials reach. Check a ref against your own records before a run when
  the history comes from somewhere you do not trust.

## Commands and their failures

Every command-capable workspace here runs commands the same way. A small `sh` wrapper
records the command's process-group leader, so a caller that times out or is cancelled can
stop the command *and everything it started* with a second command. stdout and stderr come
back apart, `env` is layered per command, a command that does not exist exits 127, and the
failures the contract names are raised as such: `WorkspaceTimeoutError` (with partial
output where the provider streams it), `WorkspaceOutputLimitError` past 10 MiB, and
`WorkspaceUnavailableError` for an environment that is gone — including one destroyed while
a command was running.

None of these backends implements `SupportsFilesystem`: `Workspace` derives file
operations through the shell, one round trip each, chunked for large files. Correct, and
slower than a native file API would be.

## sandboxd

```python
sandbox = SandboxdWorkspace(service_url="http://sandboxd:8080", token=SANDBOXD_TOKEN)
```

Each workspace is one `sandboxd` session, run through the service's `/run`. Opening a
workspace from a ref uses `attach`, which never creates: a session that is closed and whose
workspace the service no longer holds answers `404`. A session the idle reaper closed still
attaches for as long as the service keeps its files (`workspace_ttl`).

**Every command is bounded by the service's `execute_timeout`**, including one that asks for
no timeout. A timeout past that ceiling reports the sandbox's limit rather than the number
asked for. Without `client=` each request opens a connection; a host making many runs passes
an `httpx.AsyncClient` it owns.

**Opening a session can take minutes.** The service builds a runtime's image inside the
first open that needs it, so opening waits up to `opening_timeout` (ten minutes by default)
rather than `request_timeout`. A host that shows the run to a person can pass `on_wait`. It
is awaited once when opening has taken more than a few seconds, so the person learns why
nothing is happening yet:

```python
async def tell_the_person() -> None:
    await chat.status("Preparing the sandbox")


sandbox = SandboxdWorkspace(
    service_url="http://sandboxd:8080", token=SANDBOXD_TOKEN, on_wait=tell_the_person
)
```

## State documents

```python
from pydantic_ai_backends import StateBackend, StateWorkspace

workspace = StateWorkspace()  # an in-process store
```

A `StateBackend` is a filesystem kept as a JSON document — `files` and the `directories`
created — so a host can keep a workspace in a database row. `StateWorkspace` serves such
documents by id from `store`, a mapping the application owns: fill it with documents loaded
for the run, and save `files` and `sorted(directories)` afterwards. There is nothing to run a
command in, so `execute` answers with the workspace's refusal, and `glob` and `grep` walk
the files instead.

## The console tools in any workspace

`ConsoleCapability` points `ls`, `read_file`, `write_file`, `edit_file`, `glob`, `grep` and
`execute` at `ctx.workspace` — the same tools, text and permission rules in whichever
environment the run was given. A workspace that cannot answer — none attached, its
environment gone — is reported as the call's error, never as an empty directory or a missing
file. File operations go through the workspace's own methods, so a
policy wrapped around it — `ReadOnlyWorkspace`, or a `WrapperWorkspace` of your own —
applies to every one of them, and on a read-only workspace the write and execute tools are
not offered at all.

## Keeping the file tools in one directory

Pydantic AI's `LocalWorkspace` points a run at a directory but confines nothing: an absolute
path, a `..` or a symlink reaches any file the process can. `ConfinedWorkspace` wraps a
workspace and refuses a file operation whose path - resolved against the working directory,
then through every symlink - leads outside it, with `WorkspacePathError` (a
`PermissionError`). The console's `glob` and `grep` check their search root the same way.
A refused call reaches the model as the tool's error, not as the end of the run.

```python
from pydantic_ai.workspaces import LocalWorkspaceBackend, Workspace

from pydantic_ai_backends.workspaces import ConfinedWorkspace

project = ConfinedWorkspace(Workspace(LocalWorkspaceBackend("./project")))
result = await agent.run(prompt, workspace=project)
```

**Commands are not confined.** A shell reaches whatever its user can, and inspecting a
command line is not a boundary; `ConfinedWorkspace` keeps the file tools - which usually run
without approval - where they were pointed, as `LocalBackend(root_dir=...)` did before 0.2.30.
To isolate commands, give the run a sandbox such as `DockerWorkspace`.

## What was checked

`DockerWorkspace` and `SandboxdWorkspace` pass Pydantic AI's own `WorkspaceBackendSuite`
against a real Docker daemon (`tests/test_workspace_*_conformance.py`, marked `docker`); the
`sandboxd` client also passes it in ordinary CI, over real HTTP, with commands run by
Pydantic AI's local backend. `StateWorkspace` passes every filesystem rule in CI. The
Kubernetes, Daytona, boxd, Floo and SandboxPlease suites exist and are skipped without a cluster or an API key.

Known limits, stated rather than implied:

- **A backgrounded child delays a finished Docker command by about two seconds.** Docker
  closes an exec's streams that long after the command exits when a child still holds them.
- **`realpath` comes from the shell fallback.** It follows links with `readlink` in one
  command; there is no native implementation.
- **Durable execution rebuilds the backend from its ref on every call**, so each workspace
  call under Temporal, DBOS or Prefect pays an attach first.
