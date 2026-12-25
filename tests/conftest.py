import os
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import override

import httpx2
import keyring
import pytest
from cli_support import ACCOUNT, GLOBAL, replace_dependencies, runner
from cli_support import new_investigation as run_inv_new
from container_cli_support import REAL_START, STAND_IN
from fake_containers import FakeContainerCli
from fake_dns import RESOLVER, dns_transport
from fake_llm import FAKE_LEAD
from fake_provider import FakeEndpoint
from fake_proxy import FakeProxy
from fake_registry import (
    FORWARDER_IMAGE,
    REGISTRY_FIXTURES,
    SUBFINDER_IMAGE,
    fixture_registry,
    pinned_registry,
)
from keyring.backend import KeyringBackend
from provider_support import GLOBAL_CONFIG

from vante.adapters.registry import Registry, load_registry
from vante.agent_tools import AgentTools
from vante.cli import app
from vante.container_runner import DockerCli
from vante.project import init_project, new_investigation
from vante.store import Store

PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


def _clear_langsmith_cache() -> None:
    utils = sys.modules.get("langsmith.utils")
    if utils is None:
        return
    get_env_var = getattr(utils, "get_env_var", None)
    cache_clear = getattr(get_env_var, "cache_clear", None)
    if callable(cache_clear):
        cache_clear()


class MemoryKeyring(KeyringBackend):
    """An in-memory `KeyringBackend` so tests never touch the real OS keychain."""

    priority = 1

    def __init__(self) -> None:
        self._passwords: dict[tuple[str, str], str] = {}

    @override
    def get_password(self, service: str, username: str) -> str | None:
        return self._passwords.get((service, username))

    @override
    def set_password(self, service: str, username: str, password: str) -> None:
        self._passwords[(service, username)] = password

    @override
    def delete_password(self, service: str, username: str) -> None:
        self._passwords.pop((service, username), None)


@pytest.fixture(autouse=True)
def no_proxy_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's proxy settings must not change what the tests see."""
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture(autouse=True)
def no_tracing_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A developer's LangSmith/LangChain env vars and cache must not leak across tests."""
    for name in list(os.environ):
        if name.startswith(("LANGSMITH_", "LANGCHAIN_")):
            monkeypatch.delenv(name, raising=False)
    _clear_langsmith_cache()
    try:
        yield
    finally:
        monkeypatch.undo()
        _clear_langsmith_cache()


@pytest.fixture(autouse=True)
def user_state_in_tmp(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """vante's user-local state, such as provider approvals, never lands in the real home."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))


@pytest.fixture(autouse=True)
def no_wait_between_llm_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retried LLM requests go again at once, so retry tests don't sleep."""
    from vante import llm

    monkeypatch.setattr(llm, "RETRY_WAIT", (0.0,) * len(llm.RETRY_WAIT))


@pytest.fixture(autouse=True)
def fake_keyring() -> Iterator[MemoryKeyring]:
    """Swap in an empty in-memory keyring backend for every test."""
    original = keyring.get_keyring()
    backend = MemoryKeyring()
    keyring.set_keyring(backend)
    try:
        yield backend
    finally:
        keyring.set_keyring(original)


@pytest.fixture(autouse=True)
def clean_process_redactor() -> Iterator[None]:
    """Secrets configured in one test must not leak into another test's redactor."""
    from vante.redaction import Redactor, using_redactor

    with using_redactor(Redactor()):
        yield


@pytest.fixture(autouse=True)
def no_error_log_left_installed() -> Iterator[None]:
    """A command run in one test must not leave its error log on the root logger."""
    from vante.error_log import remove_error_log

    yield
    remove_error_log()


@pytest.fixture(autouse=True)
def no_container_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """pytest never runs Docker (ADR-0020): tests that run containers pass a fake CLI."""

    async def refuse(self: object, *args: object, **streams: object) -> None:
        raise AssertionError(f"a test tried to run the container CLI: {args}")

    monkeypatch.setattr("vante.container_runner.DockerCli._start", refuse)


@pytest.fixture
def nonroot_uid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reach container lifecycle checks even when the test runner is root."""
    monkeypatch.setattr(os, "getuid", lambda: 1000)


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Which OS vante runs on, so the tests don't depend on the machine running them."""

    def on(platform: str) -> None:
        monkeypatch.setattr(sys, "platform", platform)

    on("darwin")
    return on


@pytest.fixture(autouse=True)
def backoff_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Native adapters' HTTP retries go again at once; the list records each requested wait."""
    from vante.adapters import http

    waits: list[float] = []

    async def record(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(http, "_sleep", record)
    return waits


@pytest.fixture
def registry_specialists(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pair the reduced fixture registry with its matching specialist definitions."""
    from vante.specialists import definition

    directory = REGISTRY_FIXTURES / "specialists"
    monkeypatch.setattr(definition, "bundled_specialists_dir", lambda: directory)
    replace_dependencies(monkeypatch, specialists_dir=directory)


@pytest.fixture
def clean_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No real global config, and none of a developer's vante or provider variables."""
    for name in list(os.environ):
        if name.startswith(("VANTE_", "OPENAI_", "AZURE_OPENAI_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    """An environment whose XDG config home is an empty tmp dir, never the real one."""
    return {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}


@pytest.fixture
def global_config(tmp_path: Path, clean_environment: None) -> Path:
    """Where the test's global config goes. The file doesn't exist yet; its directory does."""
    path = tmp_path / "xdg" / "vante" / "config.toml"
    path.parent.mkdir(parents=True)
    return path


@pytest.fixture
def keyed_resolver(clean_environment: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The resolver is the fake one, and its URL holds a key that must not be shown."""
    monkeypatch.setenv("VANTE_DNS__RESOLVER", f"{RESOLVER}?key=s3cret")


@pytest.fixture
async def lead_project(empty_project: Path) -> Path:
    """A project with the investigation `acme`, whose purpose the lead agent is told."""
    await new_investigation(
        empty_project,
        "acme",
        ["domain:example.com"],
        purpose="Map Acme's external perimeter",
    )
    return empty_project


@pytest.fixture
def dns_replay(clean_environment: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The resolver is fake, and commands get its recorded answers."""
    monkeypatch.setenv("VANTE_DNS__RESOLVER", RESOLVER)
    replace_dependencies(monkeypatch, transport=dns_transport())


@pytest.fixture
def source_environment(
    clean_environment: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What vante's own adapters need for fake sources: a cache, a lead model and a key."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)
    monkeypatch.setenv("VANTE_KEYS__COMPANIES_HOUSE", "ch-test-key")


@pytest.fixture
def shipped_environment(source_environment: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every setting the shipped adapters can use, for the sources of `shipped_sources`."""
    monkeypatch.setenv("VANTE_DNS__RESOLVER", RESOLVER)
    monkeypatch.setenv("VANTE_SEARCH__URL", "https://search.example/")


@pytest.fixture
def registry() -> Registry:
    return fixture_registry()


@pytest.fixture
def pinned() -> Registry:
    return pinned_registry()


@pytest.fixture
def cli_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Commands use the fixture registry instead of the shipped adapters."""
    replace_dependencies(monkeypatch, registry=fixture_registry)


@pytest.fixture
def containers(monkeypatch: pytest.MonkeyPatch) -> FakeContainerCli:
    """The container CLI that commands use: it never runs Docker, and has every image."""
    fake = FakeContainerCli()
    replace_dependencies(monkeypatch, containers=fake)
    return fake


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> FakeEndpoint:
    """The endpoint every LLM request reaches."""
    fake = FakeEndpoint()
    fake.install(monkeypatch)
    return fake


@pytest.fixture
def session_environment(
    dns_replay: None, registry_specialists: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a session reads from its surroundings: recorded DNS answers, the fixture specialists
    and a fake lead model."""
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)


@pytest.fixture
def provider_environment(
    global_config: Path,
    registry_specialists: None,
    cli_registry: None,
    containers: FakeContainerCli,
) -> None:
    """A global config with the two loopback providers of `provider_support`."""
    global_config.write_text(GLOBAL_CONFIG)


@pytest.fixture
def doctor_environment(
    global_config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured provider, the fixture registry without holehe and a wide table."""
    monkeypatch.setenv("COLUMNS", "400")
    monkeypatch.chdir(tmp_path)
    global_config.write_text(GLOBAL)
    replace_dependencies(monkeypatch, registry=pinned_registry)


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch) -> FakeProxy:
    """The network commands reach proxies over: every proxy on it answers."""
    fake = FakeProxy(handler=lambda request: httpx2.Response(200), protocol="http")
    replace_dependencies(monkeypatch, network=fake)
    return fake


@pytest.fixture
def setup_environment(
    global_config: Path,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured provider, a registry with sizes, no image pulled yet and a wide table."""
    monkeypatch.setenv("COLUMNS", "400")
    monkeypatch.chdir(tmp_path)
    global_config.write_text(GLOBAL)
    if "containers" in request.fixturenames:  # other tests must not reach a container CLI
        request.getfixturevalue("containers").missing_images = {FORWARDER_IMAGE, SUBFINDER_IMAGE}
    lock = tmp_path / "images.lock"
    lock.write_text(
        (REGISTRY_FIXTURES / "images.lock").read_text()
        + "\n[sizes.egress-forwarder]\namd64 = 12_300_000\narm64 = 12_300_000\n"
        + "\n[sizes.subfinder]\namd64 = 45_600_000\narm64 = 45_600_000\n"
    )

    def registry() -> Registry:
        return load_registry(adapters_dir=REGISTRY_FIXTURES / "adapters", lock=lock)

    replace_dependencies(monkeypatch, registry=registry)


@pytest.fixture
def provider(endpoint: FakeEndpoint) -> FakeEndpoint:
    """The endpoint of the configured provider."""
    return endpoint


@pytest.fixture
def stand_in_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The stand-in container CLI, which `DockerCli` really starts."""
    monkeypatch.setattr(DockerCli, "_start", REAL_START)
    script = tmp_path / "docker"
    script.write_text(STAND_IN, encoding="utf-8")
    script.chmod(0o755)
    return script


@pytest.fixture
def cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty current directory."""
    directory = tmp_path / "case"
    directory.mkdir()
    monkeypatch.chdir(directory)
    return directory


@pytest.fixture
def project(cwd: Path) -> Path:
    """A project in the current directory, made with `vante init`."""
    assert runner.invoke(app, ["init"]).exit_code == 0
    return cwd


@pytest.fixture
def bare_project(tmp_path: Path) -> Path:
    """An empty project directory, which `vante init` never touched."""
    path = tmp_path / "project"
    path.mkdir()
    return path


@pytest.fixture
def acme(project: Path) -> None:
    """The investigation `acme` in `project`, with example.com as its seed."""
    run_inv_new("acme", "domain:example.com")


@pytest.fixture
async def empty_project(tmp_path: Path) -> Path:
    """A project without investigations, made without the CLI."""
    return await init_project(tmp_path / "case")


@pytest.fixture
async def acme_project(empty_project: Path) -> Path:
    """`empty_project` with the investigation `acme`, whose seed example.com started no leads."""
    await new_investigation(empty_project, "acme", ["domain:example.com"])
    return empty_project


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    """The store in `tmp_path / "project"`, with the investigation `acme` in it."""
    project = tmp_path / "project"
    project.mkdir()
    async with await Store.open(project) as store:
        async with store.write() as tx:
            await tx.add_investigation("acme")
        yield store


@pytest.fixture
def tools(store: Store) -> AgentTools:
    """The graph queries of `acme` in `store`, with the default page size."""
    return AgentTools(store, "acme")


@pytest.fixture
def artifact_dir(tmp_path: Path) -> Path:
    """The empty directory an adapter run writes its artifacts to."""
    directory = tmp_path / "run"
    directory.mkdir()
    return directory


@pytest.fixture
def fresh_recherche_entreprises_pace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start with no requests to recherche-entreprises in the last second."""
    from vante.adapters import recherche_entreprises
    from vante.adapters.http import RequestPace

    monkeypatch.setattr(recherche_entreprises, "PACE", RequestPace(7, period=1))


@pytest.fixture
def provider_key(fake_keyring: MemoryKeyring) -> None:
    """The LLM provider's and Companies House's keys in the keychain, so only the tests about a
    missing key find none."""
    fake_keyring.set_password("vante", ACCOUNT, "sk-gw-doctor-test-key")
    fake_keyring.set_password("vante", "keys.companies_house", "doctor-api-key")
