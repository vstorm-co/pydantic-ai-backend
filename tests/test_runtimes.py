"""Tests for RuntimeConfig and runtimes module."""

import re
from pathlib import Path
from typing import get_args

import pytest

from pydantic_ai_backends import BUILTIN_RUNTIMES, RuntimeConfig, ShellType, get_runtime


class TestRuntimeConfig:
    """Tests for RuntimeConfig model."""

    def test_minimal_config(self):
        """Test creating a minimal runtime config."""
        config = RuntimeConfig(name="test")
        assert config.name == "test"
        assert config.description == ""
        assert config.image is None
        assert config.base_image is None
        assert config.packages == []
        assert config.package_manager == "pip"
        assert config.setup_commands == []
        assert config.env_vars == {}
        assert config.work_dir == "/workspace"
        assert config.cache_image is True

    def test_full_config(self):
        """Test creating a full runtime config."""
        config = RuntimeConfig(
            name="full-test",
            description="Full test config",
            base_image="python:3.12",
            packages=["pandas", "numpy"],
            package_manager="pip",
            setup_commands=["apt-get update"],
            env_vars={"DEBUG": "true"},
            work_dir="/app",
            cache_image=False,
        )
        assert config.name == "full-test"
        assert config.description == "Full test config"
        assert config.base_image == "python:3.12"
        assert config.packages == ["pandas", "numpy"]
        assert config.package_manager == "pip"
        assert config.setup_commands == ["apt-get update"]
        assert config.env_vars == {"DEBUG": "true"}
        assert config.work_dir == "/app"
        assert config.cache_image is False

    def test_image_config(self):
        """Test config with ready-to-use image."""
        config = RuntimeConfig(
            name="prebuilt",
            image="myregistry/my-image:v1",
        )
        assert config.image == "myregistry/my-image:v1"
        assert config.base_image is None

    def test_package_managers(self):
        """Test different package managers."""
        for pm in ["pip", "npm", "apt", "cargo"]:
            config = RuntimeConfig(name="test", package_manager=pm)
            assert config.package_manager == pm

    def test_invalid_package_manager(self):
        """Test that invalid package manager raises error."""
        with pytest.raises(ValueError):
            RuntimeConfig(name="test", package_manager="invalid")

    def test_model_dump_json(self):
        """Test JSON serialization for hashing."""
        config = RuntimeConfig(
            name="test",
            packages=["pkg1", "pkg2"],
        )
        json_str = config.model_dump_json()
        assert "test" in json_str
        assert "pkg1" in json_str


class TestBuiltinRuntimes:
    """Tests for built-in runtime configurations."""

    def test_python_minimal(self):
        """Test python-minimal runtime."""
        runtime = BUILTIN_RUNTIMES["python-minimal"]
        assert runtime.name == "python-minimal"
        assert runtime.image == "python:3.12-slim"
        assert runtime.packages == []

    def test_python_datascience(self):
        """Test python-datascience runtime."""
        runtime = BUILTIN_RUNTIMES["python-datascience"]
        assert runtime.name == "python-datascience"
        assert runtime.base_image == "python:3.12-slim"
        assert "pandas" in runtime.packages
        assert "numpy" in runtime.packages
        assert "matplotlib" in runtime.packages
        assert runtime.package_manager == "pip"

    def test_python_web(self):
        """Test python-web runtime."""
        runtime = BUILTIN_RUNTIMES["python-web"]
        assert runtime.name == "python-web"
        assert "fastapi" in runtime.packages
        assert "uvicorn" in runtime.packages

    def test_node_minimal(self):
        """Test node-minimal runtime."""
        runtime = BUILTIN_RUNTIMES["node-minimal"]
        assert runtime.name == "node-minimal"
        assert runtime.image == "node:24-slim"
        assert runtime.work_dir == "/app"

    def test_node_react(self):
        """Test node-react runtime."""
        runtime = BUILTIN_RUNTIMES["node-react"]
        assert runtime.name == "node-react"
        assert runtime.base_image == "node:24-slim"
        assert "typescript" in runtime.packages
        assert "react" in runtime.packages
        assert runtime.package_manager == "npm"
        assert runtime.work_dir == "/app"

    def test_all_runtimes_valid(self):
        """Test that all built-in runtimes are valid."""
        for name, runtime in BUILTIN_RUNTIMES.items():
            assert runtime.name == name
            assert isinstance(runtime, RuntimeConfig)
            # Must have either image or base_image
            assert runtime.image or runtime.base_image


@pytest.mark.docker
@pytest.mark.parametrize(
    ("name", "tools"),
    [
        ("node-typescript", ["tsc", "tsx", "vitest"]),
        ("node-react", ["tsc", "vite"]),
    ],
)
def test_an_npm_runtime_builds_and_its_tools_run(name: str, tools: list[str]):
    """npm installs the newest release, so a base image's Node can fall behind it.

    vitest 5 and vite 8 dropped Node 20, and npm 10 on `node:20-slim` crashed
    building both runtimes instead of saying so.
    """
    docker = pytest.importorskip("docker")
    from pydantic_ai_backends.backends.docker._image import build_image

    client = docker.from_env()
    image = build_image(client, BUILTIN_RUNTIMES[name])
    try:
        script = " && ".join(f"npx --no-install {tool} --version" for tool in tools)
        client.containers.run(image, ["sh", "-c", script], remove=True)
    finally:
        client.images.remove(image, force=True)


class TestRuntimesDeclareTheirCommands:
    """`tools` is what a model types, which is not what apt installs."""

    def test_every_built_in_runtime_declares_some(self):
        for name, runtime in BUILTIN_RUNTIMES.items():
            assert runtime.tools, name

    def test_coding_names_commands_not_packages(self):
        tools = BUILTIN_RUNTIMES["coding"].tools

        for command in ("git", "rg", "fd", "jq", "uv", "curl", "less", "ps"):
            assert command in tools, command
        for package in ("ripgrep", "fd-find", "procps", "ca-certificates"):
            assert package not in tools, package

    def test_a_custom_runtime_declares_nothing_by_default(self):
        runtime = RuntimeConfig(name="mine", image="mine:1")
        assert (runtime.tools, runtime.missing_tools) == ([], [])

    def test_nothing_is_both_present_and_missing(self):
        for name, runtime in BUILTIN_RUNTIMES.items():
            assert not set(runtime.tools) & set(runtime.missing_tools), name

    def test_an_unknown_shell_is_refused(self):
        with pytest.raises(ValueError, match="shell"):
            RuntimeConfig(name="mine", image="mine:1", shell="fish")  # type: ignore[arg-type]

    def test_every_built_in_runtime_names_its_shell(self):
        for name, runtime in BUILTIN_RUNTIMES.items():
            assert runtime.shell in get_args(ShellType), name

    def test_alpine_runtimes_say_they_have_no_bash(self):
        """BusyBox `sh` only: a model writing bash-isms there gets an error instead."""
        for name in ("deno", "go"):
            assert "bash" in BUILTIN_RUNTIMES[name].missing_tools, name


DOCS = Path(__file__).parent.parent / "docs"


def documented_runtimes() -> list[RuntimeConfig]:
    """Every runtime a docs page builds that tells the model what it can run.

    Each Python block that constructs one is run, so a page can never claim a
    command its own example does not install.
    """
    found: list[RuntimeConfig] = []
    for page in sorted(DOCS.rglob("*.md")):
        for block in re.findall(r"```python\n(.*?)```", page.read_text(), re.S):
            if "RuntimeConfig(" not in block or not re.search(r"\b(tools|shell)=", block):
                continue
            namespace: dict[str, object] = {}
            exec("from pydantic_ai_backends import *\n" + block, namespace)
            found += [v for v in namespace.values() if isinstance(v, RuntimeConfig)]
    return found


def test_the_docs_have_a_runtime_example_to_check():
    """Guards the scan below: a regex that stops matching would check nothing."""
    assert [runtime.name for runtime in documented_runtimes()] == ["api-client"]


def check_declared(runtime: RuntimeConfig) -> None:
    """What the instructions say is there, is; what they say is missing, is."""
    docker = pytest.importorskip("docker")
    from pydantic_ai_backends.backends.docker._image import resolve_image
    from pydantic_ai_backends.toolsets.console import STANDARD_UTILITIES

    client = docker.from_env()
    image = resolve_image(client, runtime, "")
    present = [*runtime.tools]
    if runtime.tools:
        present += [u for u in STANDARD_UTILITIES if u not in runtime.missing_tools]
    if runtime.shell in ("dash", "busybox") and "bash" not in runtime.missing_tools:
        present.append("bash")  # the instructions suggest `bash -c` there
    script = " && ".join(
        [f"command -v {tool}" for tool in present]
        + [f"! command -v {tool}" for tool in runtime.missing_tools]
        # Each `ShellType` is named after the binary /bin/sh resolves to.
        + ([f'readlink -f /bin/sh | grep -q "/{runtime.shell}$"'] if runtime.shell else [])
    )
    try:
        # Exits non-zero on the first claim that is wrong, which raises.
        client.containers.run(image, ["sh", "-c", script], remove=True)
    finally:
        if runtime.image is None:
            client.images.remove(image, force=True)


@pytest.mark.docker
@pytest.mark.parametrize("name", sorted(BUILTIN_RUNTIMES))
def test_a_runtimes_declared_commands_are_on_its_path(name: str):
    check_declared(BUILTIN_RUNTIMES[name])


@pytest.mark.docker
@pytest.mark.parametrize("runtime", documented_runtimes(), ids=lambda r: r.name)
def test_a_documented_runtimes_declared_commands_are_on_its_path(runtime: RuntimeConfig):
    check_declared(runtime)


@pytest.mark.docker
async def test_a_container_from_another_runtime_is_not_described():
    """Docker records the image a container was made from as it was named; match it."""
    pytest.importorskip("docker")
    from pydantic_ai_backends import DockerWorkspace

    first = DockerWorkspace(runtime="python-minimal")
    backend = first.backend()
    await backend.run(["true"])
    assert backend.ref is not None
    try:
        same = first.backend(backend.ref)
        assert await same.command_declaration() is not None
        other = DockerWorkspace(runtime="deno").backend(backend.ref)
        assert await other.command_declaration() is None
    finally:
        await first.destroy(backend.ref)


class TestGetRuntime:
    """Tests for get_runtime function."""

    def test_get_existing_runtime(self):
        """Test getting an existing runtime."""
        runtime = get_runtime("python-datascience")
        assert runtime.name == "python-datascience"
        assert runtime is BUILTIN_RUNTIMES["python-datascience"]

    def test_get_nonexistent_runtime(self):
        """Test getting a non-existent runtime raises KeyError."""
        with pytest.raises(KeyError) as excinfo:
            get_runtime("nonexistent")
        assert "nonexistent" in str(excinfo.value)
        assert "Available:" in str(excinfo.value)

    def test_get_all_runtimes(self):
        """Test that all runtimes can be retrieved."""
        for name in BUILTIN_RUNTIMES:
            runtime = get_runtime(name)
            assert runtime.name == name


class TestCodingRuntime:
    """The runtime an agent working on code is given."""

    def test_it_ships_the_tools_an_agent_looks_at_code_with(self):
        """Measured at 4.3 MB between them, against 33.1 MB for git alone."""
        coding = get_runtime("coding")
        installed = " ".join(coding.setup_commands)

        for tool in ("git", "ripgrep", "fd-find", "jq", "less", "procps"):
            assert tool in installed, tool

    def test_debians_fdfind_is_reachable_as_fd(self):
        """A model that has read fd's documentation types `fd`."""
        installed = " ".join(get_runtime("coding").setup_commands)

        assert "ln -s /usr/bin/fdfind /usr/local/bin/fd" in installed

    def test_it_installs_uv_after_the_curl_it_needs(self):
        """The installer is fetched with curl, which the apt line provides."""
        commands = get_runtime("coding").setup_commands
        apt = next(i for i, c in enumerate(commands) if "apt-get install" in c)
        uv = next(i for i, c in enumerate(commands) if "astral.sh/uv" in c)

        assert apt < uv

    def test_it_carries_no_compiler(self):
        """`build-essential` is 94 MB to compile wheels manylinux ships built."""
        installed = " ".join(get_runtime("coding").setup_commands)

        assert "build-essential" not in installed

    def test_it_installs_no_libraries(self):
        """What an agent needs here is tools plus whatever its project declares."""
        assert get_runtime("coding").packages == []


class TestPolyglotNpm:
    """Debian's Node is current; its npm is a major version behind."""

    def test_npm_is_brought_up_to_the_version_the_node_runtimes_have(self):
        installed = " ".join(BUILTIN_RUNTIMES["polyglot"].setup_commands)

        assert "npm install -g npm@10" in installed
