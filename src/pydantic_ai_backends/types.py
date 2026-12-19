"""Type definitions for pydantic-ai-backends."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypedDict

from pydantic import BaseModel


class _FileDataFields(TypedDict):
    """The keys every stored file has. Split out so `encoding` can be optional."""

    content: list[str]  # Lines of the file, or one base64 chunk when encoded
    created_at: str  # ISO 8601 timestamp
    modified_at: str  # ISO 8601 timestamp


class FileData(_FileDataFields, total=False):
    """One file as `StateBackend` stores it.

    **A dictionary of these is a JSON document**, and callers depend on that:
    the backend's whole use beyond a single process is that a host can persist
    `StateBackend.files` and hand it back to `StateBackend(files=...)` later.
    That guarantee is what `encoding` exists for.

    Text is stored as `content`, split on newlines, with no `encoding` key.
    Content that is not valid UTF-8 — a PNG, a zip — is stored base64 in a
    single `content` entry with `encoding="base64"`, and only the backend's own
    readers ever see the difference.

    It used to be lines of text unconditionally, with bytes decoded using
    `errors="surrogateescape"`. That round-tripped correctly *in Python*, which
    is exactly why it survived: the lone surrogates it produces are re-encoded
    by `read_bytes` into the original bytes, and `json.dumps` emits them without
    complaint while `json.loads` reads them back. Nothing stricter accepts them.
    PostgreSQL `jsonb` rejects an unpaired escape outright, a `text` column
    cannot hold one because it is not valid UTF-8, and any non-Python reader of
    the same document refuses it. So a workspace was serialisable right up until
    an agent wrote an image into it, and the failure landed at the storage layer
    rather than at the write that caused it.

    A document written before `encoding` existed still loads: no key means text,
    and the surrogates such a document may contain are encoded back to their
    original bytes as they always were.
    """

    encoding: Literal["base64"]
    """Present only when `content` holds base64 rather than lines of text."""


class _FileInfoFields(TypedDict):
    """The keys every listing entry has. Split out so `modified_at` can be optional."""

    name: str
    path: str
    is_dir: bool
    size: int | None


class FileInfo(_FileInfoFields, total=False):
    """Information about a file or directory.

    `modified_at` is an ISO 8601 timestamp, present when the backend can report
    one: `StateBackend` records it on every write, filesystem-backed listings
    take `st_mtime`, and the remote wire carries it end to end. A backend that
    derives its listing from shell `ls` output has no reliable timestamp to
    give, so the key is absent there — read it with `.get("modified_at")` and
    treat a missing key as unknown, never as "just now".
    """

    modified_at: str | None


@dataclass
class WriteResult:
    """Result of a write operation."""

    path: str | None = None
    error: str | None = None


@dataclass
class EditResult:
    """Result of an edit operation."""

    path: str | None = None
    error: str | None = None
    occurrences: int | None = None


@dataclass
class ExecuteResponse:
    """Response from command execution in a sandbox."""

    output: str
    exit_code: int | None = None
    truncated: bool = False


@dataclass(frozen=True)
class CommandOutcome:
    """How one `CommandRunner.run_command` call ended.

    Exactly one of three shapes: finished (`exit_code` set, non-zero included),
    `timed_out`, or `output_limited`. The last two carry only the beginning of
    each stream and no exit code, because the command was stopped rather than
    allowed to finish. Undecodable bytes are replaced, never dropped.
    """

    stdout: str
    stderr: str
    exit_code: int | None = None
    timed_out: bool = False
    output_limited: bool = False


@dataclass(frozen=True)
class SandboxUsage:
    """Point-in-time resource usage of a sandbox.

    Every field is optional because the numbers come from whatever the
    underlying runtime reports, and a container that has just started (or has
    already exited) exposes only some of them.

    Attributes:
        memory_bytes: Resident memory currently used.
        memory_limit_bytes: Ceiling the runtime is enforcing, if any.
        cpu_percent: CPU use across the sample, as a percentage of one core
            multiplied by the number of cores available.
        pids: Number of processes running inside the sandbox.
    """

    memory_bytes: int | None = None
    memory_limit_bytes: int | None = None
    cpu_percent: float | None = None
    pids: int | None = None


class GrepMatch(TypedDict):
    """A single grep match result."""

    path: str
    line_number: int
    line: str


ShellType = Literal["bash", "dash", "busybox"]
"""The binary behind `/bin/sh` (BusyBox provides ash)."""


@dataclass(frozen=True)
class CommandDeclaration:
    """Commands and shell declared by a workspace backend."""

    commands: tuple[str, ...] = ()
    """Command names a model would type, e.g. `("git", "rg")`."""

    missing: tuple[str, ...] = ()
    """Commands a model would expect that the environment lacks, e.g. `("bash",)`."""

    shell: ShellType | None = None
    """What `/bin/sh` is; `None` when unknown."""

    standard_utilities: bool = False
    """Include standard shell utilities alongside commands, excluding any listed in `missing`."""


class RuntimeConfig(BaseModel):
    """Configuration for a Docker runtime environment.

    Describes a pre-configured execution environment so a `DockerSandbox` needs
    no manual package installation. Give it either a ready-made `image`, or a
    `base_image` plus `packages` to build from.

    Example:
        ```python
        from pydantic_ai_backends import RuntimeConfig, DockerSandbox

        # Custom runtime with ML packages
        ml_runtime = RuntimeConfig(
            name="ml-env",
            description="Machine learning environment",
            base_image="python:3.12-slim",
            packages=["torch", "transformers", "datasets"],
        )

        sandbox = DockerSandbox(runtime=ml_runtime)
        ```
    """

    name: str
    """Unique name for the runtime (e.g., "python-datascience")."""

    description: str = ""
    """Human-readable description of the runtime."""

    image: str | None = None
    """Ready-to-use Docker image (e.g., "myregistry/python-ds:v1")."""

    base_image: str | None = None
    """Base image to build upon (e.g., "python:3.12-slim")."""

    packages: list[str] = []
    """Packages to install (e.g., ["pandas", "numpy", "matplotlib"])."""

    tools: list[str] = []
    """Commands on `PATH` as a model types them (`rg`, not `ripgrep`); installs nothing.

    The standard shell utilities (`grep`, `sed`, ...) are assumed. Not part of
    the image tag, like `missing_tools` and `shell`.
    """

    missing_tools: list[str] = []
    """Commands a model would expect that the image lacks, standard utilities included."""

    shell: ShellType | None = None
    """What `/bin/sh` is; commands run under `/bin/sh -c`. `None` says nothing."""

    package_manager: Literal["pip", "npm", "apt", "cargo"] = "pip"
    """Package manager to use for installation."""

    setup_commands: list[str] = []
    """Additional setup commands to run (e.g., ["apt-get update"])."""

    env_vars: dict[str, str] = {}
    """Environment variables to set in the container."""

    work_dir: str = "/workspace"
    """Working directory inside the container."""

    cache_image: bool = True
    """Whether to cache the built image locally."""

    run_as_uid: int | None = None
    """Build the image around an unprivileged user, and run containers as them.

    `None` — the default — runs as root, which is what a container does unless
    told otherwise. Naming a uid instead adds three things to the generated
    image: a real user with that id (so `whoami` and anything else calling
    `getpwuid` works — the base image's own, if it has one at that id), a home
    directory it owns, and, if the image has `python3`, a virtualenv at
    :data:`VENV_PATH` it owns, put first on `PATH`.

    The virtualenv is the part that makes this workable rather than merely
    safer. A non-root user cannot write to the interpreter's own
    `site-packages`, so without one an agent's first `pip install` fails — and
    `uv`, unlike pip, has no `--user` mode to fall back on, so it fails with no
    way forward at all. Owning a virtualenv means both simply work, and console
    scripts land somewhere already on `PATH`.

    Only meaningful with `base_image`: a ready-made `image` was not built with
    this user, so running it unprivileged would leave an agent unable to install
    anything system-wide.

    The uid has to match whoever owns the workspace mounted into the container,
    which is why it is a number rather than a name.
    """
