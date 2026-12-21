"""Pydantic AI workspaces from self-hosted and hosted sandboxes.

A workspace is the environment an agent run works in, reached by every tool
through `ctx.workspace`. Each capability here supplies one, creates it on the
run's first operation, records it as the run's `WorkspaceRef` so a later run
attaches to the same environment, and never deletes it: `destroy(ref)` does.

| Capability | Environment | Extra |
|---|---|---|
| `DockerWorkspace` | A container on this host | `docker` |
| `SandboxdWorkspace` | A `sandboxd` session, so the agent's process holds no Docker socket | — |
| `KubernetesWorkspace` | A pod, reached through `pods/exec` | `kubernetes` |
| `DaytonaWorkspace` | A Daytona sandbox | `daytona` |
| `FlooWorkspace` | A Floo sandbox | `floo` |
| `BoxdWorkspace` | An isolated boxd machine | `boxd` |
| `SandboxPleaseWorkspace` | A sandbox on a provider SandboxPlease routes to | `sandboxplease` |
| `StateWorkspace` | A JSON document, files only | — |

`read_limited` reads a file from any of them without taking more than a byte
limit, refusing with `ReadLimitExceeded` a file that grows past it.

`ConfinedWorkspace` wraps any of them, or Pydantic AI's local workspace, to keep
file operations inside its working directory.

Compose one with tools that use the workspace: this library's
`ConsoleCapability`, or the harness's `Coder`, `Shell` and `FileSystem`.
"""

from pydantic_ai_backends._confined import ConfinedWorkspace, WorkspacePathError
from pydantic_ai_backends.remote.wire import FilesystemBinding
from pydantic_ai_backends.workspaces._boxd import BoxdWorkspace, BoxdWorkspaceBackend
from pydantic_ai_backends.workspaces._daytona import DaytonaWorkspace, DaytonaWorkspaceBackend
from pydantic_ai_backends.workspaces._docker import DockerWorkspace, DockerWorkspaceBackend
from pydantic_ai_backends.workspaces._floo import FlooWorkspace, FlooWorkspaceBackend
from pydantic_ai_backends.workspaces._kubernetes import (
    KubernetesWorkspace,
    KubernetesWorkspaceBackend,
)
from pydantic_ai_backends.workspaces._limited import (
    ReadLimitExceeded,
    SupportsLimitedRead,
    read_limited,
)
from pydantic_ai_backends.workspaces._sandboxd import (
    SandboxdSessionAccess,
    SandboxdWorkspace,
    SandboxdWorkspaceBackend,
)
from pydantic_ai_backends.workspaces._sandboxplease import (
    SandboxPleaseWorkspace,
    SandboxPleaseWorkspaceBackend,
)
from pydantic_ai_backends.workspaces._state import StateWorkspace, StateWorkspaceBackend

__all__ = [
    "BoxdWorkspace",
    "BoxdWorkspaceBackend",
    "ConfinedWorkspace",
    "DaytonaWorkspace",
    "DaytonaWorkspaceBackend",
    "DockerWorkspace",
    "DockerWorkspaceBackend",
    "FilesystemBinding",
    "FlooWorkspace",
    "FlooWorkspaceBackend",
    "KubernetesWorkspace",
    "KubernetesWorkspaceBackend",
    "ReadLimitExceeded",
    "SandboxdSessionAccess",
    "SandboxdWorkspace",
    "SandboxdWorkspaceBackend",
    "SandboxPleaseWorkspace",
    "SandboxPleaseWorkspaceBackend",
    "StateWorkspace",
    "StateWorkspaceBackend",
    "SupportsLimitedRead",
    "WorkspacePathError",
    "read_limited",
]
