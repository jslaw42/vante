"""The config settings a container adapter's manifest declares, and what its run gets on stdin."""

import os
import shutil
from pathlib import Path

import pytest
from fake_containers import FakeContainerCli, jsonl
from pydantic import BaseModel, HttpUrl, JsonValue, SecretStr

from vante.adapters.images import PinnedImage
from vante.adapters.manifest import ManifestError, read_manifest_file
from vante.adapters.registry import ContainerAdapter, Registry, bundled_registry, load_registry
from vante.adapters.settings import settings_problems
from vante.config import Config
from vante.project import init_project, new_investigation
from vante.runner import run_adapter
from vante.schema import AdapterInfo, AdapterInput, HeaderRecord
from vante.store import Store

ADAPTERS = Path(__file__).parents[1] / "adapters"
FIXTURES = Path(__file__).parent / "fixtures" / "registry"
DIGEST = "sha256:" + "ab" * 32


class _FixtureSection(BaseModel):
    depth: int = 3
    label: str = "plain"
    token: SecretStr = SecretStr("hunter2")
    url: HttpUrl = HttpUrl("https://user:hunter2@api.example/")


class _FixtureConfig(Config):
    """vante's config with a section for the adapter `fixture-tool`."""

    fixture_tool: _FixtureSection = _FixtureSection()


@pytest.fixture(autouse=True)
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No real global config or developer `VANTE_*` variables."""
    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


def fixture_registry(tmp_path: Path, declaration: str) -> Registry:
    """A registry of one adapter, `fixture-tool`: the subfinder fixture plus `declaration`."""
    path = tmp_path / "manifest.toml"
    source = (FIXTURES / "adapters" / "subfinder" / "manifest.toml").read_text()
    path.write_text(f"{declaration}\n{source}")
    manifest_file = read_manifest_file(path)
    image = PinnedImage(repository="example/fixture", tag="1.0-0123456789ab", digest=DIGEST)
    adapter = ContainerAdapter(
        name="fixture-tool",
        manifest_file=manifest_file,
        manifest=manifest_file.adapter_manifest("fixture-tool", image),
    )
    return Registry({adapter.name: adapter})


def shipped_registry(tmp_path: Path, adapter: str) -> Registry:
    """A registry with the manifest vante ships for `adapter`, its image pinned."""
    adapters = tmp_path / "adapters"
    (adapters / adapter).mkdir(parents=True)
    shutil.copy(ADAPTERS / adapter / "manifest.toml", adapters / adapter)
    lock = tmp_path / "images.lock"
    lock.write_text(f'[images]\n{adapter} = "example/{adapter}:1.0-0123456789ab@{DIGEST}"\n')

    return load_registry(adapters_dir=adapters, lock=lock)


async def sent_input(
    tmp_path: Path, registry: Registry, adapter: str, seed: str, config: Config | None = None
) -> AdapterInput:
    """What a run of `adapter` against `seed` gets on stdin, with `vante.toml` read from
    `tmp_path` when it is there."""
    project = await init_project(tmp_path / "case")
    if (extra := tmp_path / "vante.toml").exists():
        with (project / "vante.toml").open("a", encoding="utf-8") as file:
            file.write("\n" + extra.read_text())
    await new_investigation(project, "acme", ["domain:acme.com", seed])
    async with await Store.open(project) as store:
        value = seed.partition(":")[2]
        [entity] = [e.id for e in (await store.snapshot()).entities if e.value == value]
    manifest = registry.get(adapter).manifest
    assert manifest is not None
    header = HeaderRecord(
        contract_version="1.2", adapter=AdapterInfo(name=adapter, version=manifest.version)
    )
    containers = FakeContainerCli(stdout=jsonl(header))
    await run_adapter(
        project, adapter, entity, "acme", registry=registry, containers=containers, config=config
    )
    [run] = containers.runs
    return AdapterInput.model_validate_json(run.stdin)


async def test_an_adapter_receives_the_settings_it_declares_and_no_others(tmp_path: Path) -> None:
    registry = fixture_registry(tmp_path, 'settings = ["depth"]')
    config = _FixtureConfig(fixture_tool=_FixtureSection(depth=7))

    sent = await sent_input(tmp_path, registry, "fixture-tool", "domain:example.com", config)

    # The fixture's timeout is 300 s; less the 10% shutdown margin gives 270 s.
    assert sent.settings == {"timeout_seconds": 270, "depth": 7}


@pytest.mark.parametrize("name", ["token", "url"])
async def test_a_run_never_sends_a_setting_that_could_carry_a_secret(
    tmp_path: Path, name: str
) -> None:
    registry = fixture_registry(tmp_path, f'settings = ["{name}"]')

    with pytest.raises(ValueError, match=f"fixture_tool.{name} isn't a plain") as caught:
        await sent_input(tmp_path, registry, "fixture-tool", "domain:example.com", _FixtureConfig())

    assert "hunter2" not in str(caught.value)


@pytest.mark.parametrize(
    ("adapter", "seed", "config", "expected"),
    [
        (
            "maigret",
            "username:blue",
            "[maigret]\ntop_sites = 50\n",
            {"timeout_seconds": 840, "top_sites": 50},
        ),
        (
            "fetch-page",
            "url:https://news.example/story",
            '[fetch_page]\nuser_agent = "vante-test/1.0"\n',
            {"timeout_seconds": 540, "user_agent": "vante-test/1.0"},
        ),
        ("archive-page", "url:https://news.example/story", "", {"timeout_seconds": 540}),
        ("subfinder", "domain:example.com", "", {"timeout_seconds": 540}),
        ("user-scanner", "email:jane@example.com", "", {"timeout_seconds": 540}),
    ],
)
async def test_each_adapter_vante_ships_receives_exactly_its_settings(
    tmp_path: Path, adapter: str, seed: str, config: str, expected: dict[str, JsonValue]
) -> None:
    (tmp_path / "vante.toml").write_text(config)
    sent = await sent_input(tmp_path, shipped_registry(tmp_path, adapter), adapter, seed)

    assert sent.settings == expected


async def test_a_passive_fetch_page_run_also_receives_the_projects_subject_hosts(
    tmp_path: Path,
) -> None:
    registry = shipped_registry(tmp_path, "fetch-page")

    sent = await sent_input(tmp_path, registry, "fetch-page", "url:https://news.example/story")

    # news.example isn't a subject host, so the run is passive.
    assert sent.subject_hosts == ("acme.com",)


def test_the_adapters_vante_ships_declare_only_these_settings() -> None:
    declared = {
        adapter.name: adapter.manifest_file.settings
        for adapter in bundled_registry()
        if isinstance(adapter, ContainerAdapter)
    }

    assert declared == {
        "archive-page": [],
        "fetch-page": ["user_agent"],
        "maigret": ["top_sites"],
        "subfinder": [],
        "user-scanner": [],
    }


@pytest.mark.parametrize(
    ("adapter", "name", "problem"),
    [
        ("maigret", "top_site", "settings: the config has no maigret.top_site"),
        ("subfinder", "top_sites", "settings: the config has no subfinder.top_sites"),
        # Another section can't be reached, whether it holds one value or a table of them.
        ("maigret", "search.url", "settings: the config has no maigret.search.url"),
        ("keys", "hibp", "settings: the config has no keys.hibp"),
        ("maigret", "timeout_seconds", "settings: 'timeout_seconds' is the runner's own"),
        ("search", "url", "settings: search.url isn't a plain string, number or boolean"),
        ("container", "extra_args", "settings: container.extra_args isn't a plain string"),
    ],
)
def test_a_manifest_declaring_a_setting_it_cant_receive_is_refused(
    tmp_path: Path, adapter: str, name: str, problem: str
) -> None:
    path = tmp_path / "adapters" / adapter / "manifest.toml"
    path.parent.mkdir(parents=True)
    source = (FIXTURES / "adapters" / "subfinder" / "manifest.toml").read_text()
    path.write_text(f'settings = ["{name}"]\n{source}')

    with pytest.raises(ManifestError) as caught:
        load_registry(adapters_dir=tmp_path / "adapters", lock=FIXTURES / "images.lock")

    assert str(caught.value).startswith(f"{path}:\n  - {problem}")


def test_every_setting_that_cant_be_received_is_named() -> None:
    assert len(settings_problems("maigret", ["top_sites", "one", "two"])) == 2
