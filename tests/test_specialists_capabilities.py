"""Specialist capabilities and effective allowlists (ADR-0020, ADR-0023, ADR-0024)."""

import shutil
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import override

import pytest
from fake_containers import DAEMON_DOWN, FakeContainerCli
from fake_registry import adapters_with_holehe_keys
from keyring.backend import KeyringBackend
from pydantic import SecretStr

from vante import container_runner
from vante.adapters.base import RunnerError
from vante.adapters.dns import DnsAdapter
from vante.adapters.registry import Registry, load_registry
from vante.config import Config, ContainerSettings, EgressProfile, EgressSettings
from vante.container_runner import Completed
from vante.schema import AdapterScope, EntityType
from vante.specialists import (
    AdapterState,
    SessionPulls,
    Specialist,
    SpecialistCapabilities,
    UnknownSpecialistError,
    allowlist_manifests,
    bundled_specialists,
    specialist_capabilities,
)

pytestmark = pytest.mark.usefixtures("registry_specialists")

REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"
SUBFINDER = "ghcr.io/jslaw42/vante-adapter-subfinder@sha256:" + "ab" * 32
FORWARDER = "ghcr.io/jslaw42/vante-adapter-egress-forwarder@sha256:" + "11" * 32
HOLEHE = "ghcr.io/jslaw42/vante-adapter-holehe@sha256:" + "cd" * 32


def fixture_registry() -> Registry:
    return load_registry(
        adapters_dir=REGISTRY_FIXTURES / "adapters",
        lock=REGISTRY_FIXTURES / "images.lock",
    )


def registry_with_lock(tmp_path: Path, lock_text: str) -> Registry:
    lock = tmp_path / "images.lock"
    lock.write_text(lock_text, encoding="utf-8")
    return load_registry(adapters_dir=REGISTRY_FIXTURES / "adapters", lock=lock)


def pinned_holehe_registry(tmp_path: Path, *, required_keys: str = '["hibp"]') -> Registry:
    adapters_dir = adapters_with_holehe_keys(tmp_path, required_keys)
    repo = "ghcr.io/jslaw42/vante-adapter"
    lock = tmp_path / "images.lock"
    lock.write_text(
        "[images]\n"
        f'egress-forwarder = "{repo}-egress-forwarder:1.0.0-aaaaaaaaaaaa@sha256:{"11" * 32}"\n'
        f'subfinder = "{repo}-subfinder:2.6.7-0123456789ab@sha256:{"ab" * 32}"\n'
        f'holehe = "{repo}-holehe:1.61.0-bbbbbbbbbbbb@sha256:{"cd" * 32}"\n',
        encoding="utf-8",
    )
    return load_registry(adapters_dir=adapters_dir, lock=lock)


def proxied_config(
    *, pins: dict[str, str] | None = None, keys: dict[str, str] | None = None
) -> Config:
    return Config(
        egress=EgressSettings(
            profile="tor",
            profiles={"tor": EgressProfile(url="socks5h://127.0.0.1:9050")},
            adapters=pins or {},
        ),
        keys={k: SecretStr(v) for k, v in (keys or {}).items()},
    )


def make_specialist(name: str, accepts: set[EntityType], adapters: tuple[str, ...]) -> Specialist:
    return Specialist(
        name=name,
        description=f"{name} specialist",
        accepts=frozenset(accepts),
        adapters=adapters,
        prompt=f"Run {', '.join(adapters)} and report.",
    )


def mapper_catalog(registry: Registry) -> dict[str, Specialist]:
    return {"infra-mapper": bundled_specialists(registry)["infra-mapper"]}


async def test_all_adapters_runnable_when_images_are_pulled() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    cli = FakeContainerCli()

    [mapper] = await specialist_capabilities(Config(), registry, cli, specialists=specialists)

    assert mapper.specialist.name == "infra-mapper"
    assert mapper.enabled is True
    assert mapper.disabled_reason is None
    assert [(a.name, a.state) for a in mapper.adapters] == [
        ("dns", AdapterState.RUNNABLE),
        ("subfinder", AdapterState.RUNNABLE),
        ("crtsh", AdapterState.RUNNABLE),
        ("rdap", AdapterState.RUNNABLE),
    ]
    assert [a.name for a in mapper.proposing_allowlist] == [
        "dns",
        "subfinder",
        "crtsh",
        "rdap",
    ]
    assert [a.name for a in mapper.starting_allowlist] == [
        "dns",
        "subfinder",
        "crtsh",
        "rdap",
    ]
    [in_session] = await specialist_capabilities(
        Config(), registry, cli, specialists=specialists, session=SessionPulls()
    )
    assert [a.name for a in in_session.starting_allowlist] == ["dns", "subfinder", "crtsh", "rdap"]


async def test_adapters_whose_sources_state_terms_are_on_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    terms = "No commercial use without a paid licence."
    adapters_dir = shutil.copytree(REGISTRY_FIXTURES / "adapters", tmp_path / "adapters")
    manifest = adapters_dir / "subfinder" / "manifest.toml"
    manifest.write_text(f'terms = "{terms}"\n' + manifest.read_text())
    monkeypatch.setattr(DnsAdapter, "manifest", replace(DnsAdapter.manifest, terms=terms))
    registry = load_registry(adapters_dir=adapters_dir, lock=REGISTRY_FIXTURES / "images.lock")

    [mapper] = await specialist_capabilities(
        Config(), registry, FakeContainerCli(), specialists=mapper_catalog(registry)
    )

    assert [a.name for a in mapper.proposing_allowlist] == ["dns", "subfinder", "crtsh", "rdap"]
    assert [a.name for a in mapper.starting_allowlist] == ["dns", "subfinder", "crtsh", "rdap"]


async def test_missing_pinned_image_is_pullable_on_proposing_and_off_outside_session() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    cli = FakeContainerCli(missing_images={SUBFINDER})

    [mapper] = await specialist_capabilities(Config(), registry, cli, specialists=specialists)

    assert mapper.enabled is True
    assert [(a.name, a.state) for a in mapper.adapters] == [
        ("dns", AdapterState.RUNNABLE),
        ("subfinder", AdapterState.PULLABLE),
        ("crtsh", AdapterState.RUNNABLE),
        ("rdap", AdapterState.RUNNABLE),
    ]

    proposing = mapper.proposing_allowlist
    assert [(a.name, a.state, a.pullable) for a in proposing] == [
        ("dns", AdapterState.RUNNABLE, False),
        ("subfinder", AdapterState.PULLABLE, True),
        ("crtsh", AdapterState.RUNNABLE, False),
        ("rdap", AdapterState.RUNNABLE, False),
    ]

    outside = mapper.starting_allowlist
    assert [a.name for a in outside] == ["dns", "crtsh", "rdap"]

    [unapproved] = await specialist_capabilities(
        Config(), registry, cli, specialists=specialists, session=SessionPulls()
    )
    assert [a.name for a in unapproved.starting_allowlist] == ["dns", "crtsh", "rdap"]

    [approved] = await specialist_capabilities(
        Config(),
        registry,
        cli,
        specialists=specialists,
        session=SessionPulls(approved=frozenset({"subfinder"})),
    )
    assert [(a.name, a.state) for a in approved.starting_allowlist] == [
        ("dns", AdapterState.RUNNABLE),
        ("subfinder", AdapterState.PULLABLE),
        ("crtsh", AdapterState.RUNNABLE),
        ("rdap", AdapterState.RUNNABLE),
    ]
    assert cli.pulls == []


async def test_declined_pullable_adapter_is_unavailable_until_pulled() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    cli = FakeContainerCli(missing_images={SUBFINDER})
    declined = SessionPulls(declined=frozenset({"subfinder"}))

    [declined_cap] = await specialist_capabilities(
        Config(), registry, cli, specialists=specialists, session=declined
    )
    by_name = {a.name: a for a in declined_cap.adapters}
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason == "the analyst declined to pull it this session"
    assert [a.name for a in declined_cap.proposing_allowlist] == ["dns", "crtsh", "rdap"]
    assert [a.name for a in declined_cap.starting_allowlist] == ["dns", "crtsh", "rdap"]

    # If the image was pulled meanwhile (e.g. via `vante tools pull`), a fresh check sees it
    # as runnable.
    cli.missing_images.discard(SUBFINDER)
    [pulled_cap] = await specialist_capabilities(
        Config(), registry, cli, specialists=specialists, session=declined
    )
    assert {a.name: a.state for a in pulled_cap.adapters}["subfinder"] is AdapterState.RUNNABLE


async def test_declining_the_only_pullable_adapter_disables_the_specialist() -> None:
    registry = fixture_registry()
    subfinder_only = make_specialist("sub-only", {EntityType.DOMAIN}, ("subfinder",))
    cli = FakeContainerCli(missing_images={SUBFINDER})

    [cap] = await specialist_capabilities(
        Config(),
        registry,
        cli,
        specialists={"sub-only": subfinder_only},
        session=SessionPulls(declined=frozenset({"subfinder"})),
    )

    assert cap.enabled is False
    assert cap.disabled_reason == (
        "no runnable or pullable adapters (subfinder: the analyst declined to pull it this session)"
    )
    assert cap.proposing_allowlist == ()
    assert cap.starting_allowlist == ()
    assert cap.effective_accepts == frozenset()


def test_session_pulls_refuse_an_adapter_both_approved_and_declined() -> None:
    with pytest.raises(ValueError, match="subfinder"):
        SessionPulls(approved=frozenset({"subfinder"}), declined=frozenset({"subfinder"}))


async def test_unpinned_container_adapter_is_unavailable(tmp_path: Path) -> None:
    registry = registry_with_lock(tmp_path, "[images]\n")
    specialists = mapper_catalog(registry)
    cli = FakeContainerCli()

    [mapper] = await specialist_capabilities(Config(), registry, cli, specialists=specialists)

    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["dns"].state is AdapterState.RUNNABLE
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason is not None
    assert "images.lock" in by_name["subfinder"].reason
    assert [a.name for a in mapper.proposing_allowlist] == ["dns", "crtsh", "rdap"]
    assert [a.name for a in mapper.starting_allowlist] == ["dns", "crtsh", "rdap"]


async def test_specialist_with_no_runnable_or_pullable_adapters_is_disabled_with_reason(
    tmp_path: Path,
) -> None:
    registry = registry_with_lock(tmp_path, "[images]\n")
    subfinder_only = make_specialist("infra-mapper", {EntityType.DOMAIN}, ("subfinder",))
    cli = FakeContainerCli()

    [mapper] = await specialist_capabilities(
        Config(), registry, cli, specialists={"infra-mapper": subfinder_only}
    )

    assert mapper.enabled is False
    assert mapper.disabled_reason is not None
    assert "subfinder" in mapper.disabled_reason
    assert mapper.proposing_allowlist == ()
    assert mapper.starting_allowlist == ()
    assert mapper.effective_accepts == frozenset()


async def test_specialist_with_only_pullable_adapter_is_still_enabled_for_proposing() -> None:
    registry = fixture_registry()
    subfinder_only = make_specialist("sub-only", {EntityType.DOMAIN}, ("subfinder",))
    cli = FakeContainerCli(missing_images={SUBFINDER})

    [cap] = await specialist_capabilities(
        Config(), registry, cli, specialists={"sub-only": subfinder_only}
    )

    assert cap.enabled is True
    assert cap.disabled_reason is None
    assert [(a.name, a.state) for a in cap.proposing_allowlist] == [
        ("subfinder", AdapterState.PULLABLE)
    ]
    assert cap.starting_allowlist == ()
    assert cap.effective_accepts == frozenset({EntityType.DOMAIN})


async def test_missing_required_key_makes_adapter_unavailable_until_provided(
    tmp_path: Path, fake_keyring: KeyringBackend
) -> None:
    registry = pinned_holehe_registry(tmp_path, required_keys='["hibp"]')
    email_recon = make_specialist("email-recon", {EntityType.EMAIL}, ("holehe",))
    cli = FakeContainerCli()

    [without_key] = await specialist_capabilities(
        Config(), registry, cli, specialists={"email-recon": email_recon}
    )
    assert without_key.enabled is False
    assert without_key.adapters[0].state is AdapterState.UNAVAILABLE
    assert without_key.adapters[0].reason is not None
    assert "hibp" in without_key.adapters[0].reason

    config_with_key = Config(keys={"hibp": SecretStr("secret-key")})
    [from_config] = await specialist_capabilities(
        config_with_key, registry, cli, specialists={"email-recon": email_recon}
    )
    assert from_config.enabled is True
    assert from_config.adapters[0].state is AdapterState.RUNNABLE

    fake_keyring.set_password("vante", "keys.hibp", "from-keychain")
    [from_keychain] = await specialist_capabilities(
        Config(), registry, cli, specialists={"email-recon": email_recon}
    )
    assert from_keychain.enabled is True
    assert from_keychain.adapters[0].state is AdapterState.RUNNABLE


async def test_unproxyable_adapter_is_unavailable_behind_proxy_unless_pinned_direct(
    tmp_path: Path,
) -> None:
    registry = pinned_holehe_registry(tmp_path, required_keys="[]")
    email_recon = make_specialist("email-recon", {EntityType.EMAIL}, ("holehe",))
    cli = FakeContainerCli()

    [behind_proxy] = await specialist_capabilities(
        proxied_config(), registry, cli, specialists={"email-recon": email_recon}
    )
    assert behind_proxy.enabled is False
    assert behind_proxy.adapters[0].state is AdapterState.UNAVAILABLE
    assert behind_proxy.adapters[0].reason is not None
    assert "tor" in behind_proxy.adapters[0].reason

    [pinned_direct] = await specialist_capabilities(
        proxied_config(pins={"holehe": "direct"}),
        registry,
        cli,
        specialists={"email-recon": email_recon},
    )
    assert pinned_direct.enabled is True
    assert pinned_direct.adapters[0].state is AdapterState.RUNNABLE


async def test_proxied_container_adapter_needs_egress_forwarder_image(tmp_path: Path) -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    cli = FakeContainerCli(missing_images={FORWARDER})

    [mapper] = await specialist_capabilities(
        proxied_config(), registry, cli, specialists=specialists
    )
    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["dns"].state is AdapterState.RUNNABLE
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason is not None
    assert "egress-forwarder" in by_name["subfinder"].reason

    repo = "ghcr.io/jslaw42/vante-adapter"
    unpinned_forwarder = registry_with_lock(
        tmp_path,
        f'[images]\nsubfinder = "{repo}-subfinder:2.6.7-0123456789ab@sha256:{"ab" * 32}"\n',
    )
    [unpinned_cap] = await specialist_capabilities(
        proxied_config(), unpinned_forwarder, FakeContainerCli(), specialists=specialists
    )
    sub = {a.name: a for a in unpinned_cap.adapters}["subfinder"]
    assert sub.state is AdapterState.UNAVAILABLE
    assert sub.reason is not None
    assert "egress-forwarder" in sub.reason


async def test_missing_container_cli_makes_container_adapters_unavailable_but_keeps_native() -> (
    None
):
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    cli = FakeContainerCli(not_installed=True)

    [mapper] = await specialist_capabilities(Config(), registry, cli, specialists=specialists)

    assert mapper.enabled is True
    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["dns"].state is AdapterState.RUNNABLE
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason is not None
    assert "docker" in by_name["subfinder"].reason


async def test_project_config_specialists_list_selects_enabled_specialists() -> None:
    registry = fixture_registry()
    all_specialists = {
        "infra-mapper": make_specialist("infra-mapper", {EntityType.DOMAIN}, ("dns", "subfinder")),
        "sub-only": make_specialist("sub-only", {EntityType.DOMAIN}, ("subfinder",)),
    }
    cli = FakeContainerCli()

    caps = await specialist_capabilities(
        Config(specialists=("infra-mapper",)),
        registry,
        cli,
        specialists=all_specialists,
    )
    by_name = {c.specialist.name: c for c in caps}
    assert by_name["infra-mapper"].enabled is True
    assert by_name["sub-only"].enabled is False
    assert by_name["sub-only"].disabled_reason is not None
    assert "config" in by_name["sub-only"].disabled_reason
    assert by_name["sub-only"].proposing_allowlist == ()
    assert by_name["sub-only"].effective_accepts == frozenset()

    none_caps = await specialist_capabilities(
        Config(specialists=()),
        registry,
        cli,
        specialists=all_specialists,
    )
    assert all(not c.enabled for c in none_caps)


async def test_unknown_specialists_in_config_are_all_refused_naming_their_source() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)

    with pytest.raises(UnknownSpecialistError) as caught:
        await specialist_capabilities(
            Config(specialists=("infra-maper", "infra-mapper", "email-recon")),
            registry,
            FakeContainerCli(),
            specialists=specialists,
            source=lambda key: "project config /case/vante.toml" if key == "specialists" else None,
        )

    assert str(caught.value) == (
        "specialists in project config /case/vante.toml names unknown specialists "
        "'infra-maper', 'email-recon'; known specialists: infra-mapper"
    )


async def test_deselected_specialist_names_the_config_source_that_left_it_out() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)

    [mapper] = await specialist_capabilities(
        Config(specialists=()),
        registry,
        FakeContainerCli(),
        specialists=specialists,
        source=lambda key: "VANTE_SPECIALISTS" if key == "specialists" else None,
    )

    assert mapper.enabled is False
    assert mapper.disabled_reason == "not selected by specialists in VANTE_SPECIALISTS"


async def test_effective_accepts_narrows_to_types_an_adapter_for_proposing_takes() -> None:
    registry = fixture_registry()
    mixed = make_specialist(
        "mixed",
        {EntityType.DOMAIN, EntityType.EMAIL},
        ("dns", "holehe"),
    )

    [cap] = await specialist_capabilities(
        Config(), registry, FakeContainerCli(), specialists={"mixed": mixed}
    )

    assert cap.enabled is True
    assert cap.effective_accepts == frozenset({EntityType.DOMAIN})


async def test_a_specialists_scope_is_passive_when_every_adapter_for_proposing_is(
    tmp_path: Path,
) -> None:
    caps = await specialist_capabilities(Config(), fixture_registry(), FakeContainerCli())
    mapper = next(c for c in caps if c.specialist.name == "infra-mapper")

    assert [(a.name, a.scope) for a in mapper.adapters] == [
        ("dns", AdapterScope.PASSIVE),
        ("subfinder", AdapterScope.PASSIVE),
        ("crtsh", AdapterScope.PASSIVE),
        ("rdap", AdapterScope.PASSIVE),
    ]
    assert mapper.scope is AdapterScope.PASSIVE


async def test_a_specialists_scope_is_active_when_any_allowlisted_adapter_is_even_unavailable(
    tmp_path: Path,
) -> None:
    adapters_dir = tmp_path / "adapters"
    (adapters_dir / "subfinder").mkdir(parents=True)
    manifest = (REGISTRY_FIXTURES / "adapters" / "subfinder" / "manifest.toml").read_text()
    (adapters_dir / "subfinder" / "manifest.toml").write_text(
        manifest.replace('scope = "passive"', 'scope = "active"')
    )
    registry = load_registry(adapters_dir=adapters_dir, lock=REGISTRY_FIXTURES / "images.lock")
    mapper = make_specialist("mapper", {EntityType.DOMAIN}, ("dns", "subfinder"))

    [active] = await specialist_capabilities(
        Config(), registry, FakeContainerCli(), specialists={"mapper": mapper}
    )
    [unavailable] = await specialist_capabilities(
        Config(),
        registry,
        FakeContainerCli(not_installed=True),
        specialists={"mapper": mapper},
    )

    assert active.scope is AdapterScope.ACTIVE
    assert [a.name for a in unavailable.proposing_allowlist] == ["dns"]
    assert unavailable.scope is AdapterScope.ACTIVE
    # Classifying needs no container CLI: the manifests decide.
    assert [a.scope for a in allowlist_manifests(mapper, registry)] == [
        AdapterScope.PASSIVE,
        AdapterScope.ACTIVE,
    ]


async def test_a_specialist_with_a_per_host_adapter_describes_itself_as_per_host(
    tmp_path: Path,
) -> None:
    adapters_dir = tmp_path / "adapters"
    (adapters_dir / "subfinder").mkdir(parents=True)
    manifest = (REGISTRY_FIXTURES / "adapters" / "subfinder" / "manifest.toml").read_text()
    (adapters_dir / "subfinder" / "manifest.toml").write_text(
        manifest.replace('scope = "passive"', 'scope = "per-host"')
    )
    registry = load_registry(adapters_dir=adapters_dir, lock=REGISTRY_FIXTURES / "images.lock")
    mapper = make_specialist("mapper", {EntityType.DOMAIN}, ("dns", "subfinder"))

    [cap] = await specialist_capabilities(
        Config(), registry, FakeContainerCli(), specialists={"mapper": mapper}
    )

    assert cap.scope is AdapterScope.PER_HOST


def test_capabilities_submodule_stays_importable_as_a_module() -> None:
    import vante.specialists.capabilities as module

    assert isinstance(module, ModuleType)
    assert module.AdapterState is AdapterState


async def test_dead_container_daemon_makes_container_adapters_unavailable_not_pullable() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    down = Completed(
        exit_status=1,
        stdout="",
        stderr="Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
        "Is the docker daemon running?\n",
    )
    # A dead daemon fails `image inspect` just as a missing image does.
    cli = FakeContainerCli(results={"info": down}, missing_images={SUBFINDER})

    [mapper] = await specialist_capabilities(Config(), registry, cli, specialists=specialists)

    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["dns"].state is AdapterState.RUNNABLE
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason == (
        "docker's daemon doesn't answer: Cannot connect to the Docker daemon at "
        "unix:///var/run/docker.sock. Is the docker daemon running?"
    )
    assert [a.name for a in mapper.proposing_allowlist] == ["dns", "crtsh", "rdap"]


async def test_a_daemon_that_doesnt_answer_in_time_makes_container_adapters_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unbounded, a wedged daemon would hang even `vante inv new --seed`.
    monkeypatch.setattr(container_runner, "DAEMON_DEADLINE", 0.05)
    registry = fixture_registry()
    cli = FakeContainerCli(hanging={"info"})

    [mapper] = await specialist_capabilities(
        Config(), registry, cli, specialists=mapper_catalog(registry)
    )

    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason == (
        "docker's daemon doesn't answer: `docker info` took longer than 0.05 s"
    )
    assert [a.name for a in mapper.proposing_allowlist] == ["dns", "crtsh", "rdap"]


async def test_https_proxy_makes_container_adapters_unavailable_but_keeps_native() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    config = Config(
        egress=EgressSettings(
            profile="corp", profiles={"corp": EgressProfile(url="https://proxy.example:8443")}
        )
    )

    [mapper] = await specialist_capabilities(
        config, registry, FakeContainerCli(), specialists=specialists
    )

    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["dns"].state is AdapterState.RUNNABLE
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason == (
        "container adapters can't use the https:// proxy of egress profile corp yet; pin it to "
        'an http:// or socks5h:// profile, or to direct: [egress.adapters] subfinder = "direct"'
    )


PODMAN_INFO = {
    "host": {"os": "linux", "security": {"rootless": True}},
    "version": {"Version": "5.6.1"},
}


@pytest.mark.parametrize("binary", ["podman", "/usr/local/bin/docker"])
async def test_proxy_profile_under_podman_makes_container_adapters_unavailable(
    binary: str,
) -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    cli = FakeContainerCli(info=PODMAN_INFO)
    proxied = proxied_config().model_copy(
        update={"container": ContainerSettings(cli=binary)}, deep=True
    )

    [mapper] = await specialist_capabilities(proxied, registry, cli, specialists=specialists)

    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["dns"].state is AdapterState.RUNNABLE
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason == (
        "vante doesn't support proxied container runs on Podman yet; pin it to direct: "
        '[egress.adapters] subfinder = "direct"'
    )

    pinned = proxied_config(pins={"subfinder": "direct"}).model_copy(
        update={"container": ContainerSettings(cli=binary)}, deep=True
    )
    [direct] = await specialist_capabilities(pinned, registry, cli, specialists=specialists)
    assert {a.name: a.state for a in direct.adapters}["subfinder"] is AdapterState.RUNNABLE


async def test_proxy_variable_under_direct_egress_makes_every_adapter_unavailable() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    env = {"HTTPS_PROXY": "http://corp:3128"}
    refusal = (
        "HTTPS_PROXY is set, but the egress is direct: the run would bypass that proxy and "
        "expose your address. Unset it, or define an egress profile for the proxy and select it."
    )

    [mapper] = await specialist_capabilities(
        Config(), registry, FakeContainerCli(), specialists=specialists, env=env
    )

    assert [(a.name, a.state, a.reason) for a in mapper.adapters] == [
        ("dns", AdapterState.UNAVAILABLE, refusal),
        ("subfinder", AdapterState.UNAVAILABLE, refusal),
        ("crtsh", AdapterState.UNAVAILABLE, refusal),
        ("rdap", AdapterState.UNAVAILABLE, refusal),
    ]
    assert mapper.enabled is False

    # A proxy profile ignores the variables, as `run_adapter` does.
    [proxied] = await specialist_capabilities(
        proxied_config(), registry, FakeContainerCli(), specialists=specialists, env=env
    )
    assert [a.state for a in proxied.adapters] == [AdapterState.RUNNABLE] * 4


@pytest.mark.parametrize(
    "config", [Config(), proxied_config(pins={"email-domain": "tor"})], ids=["direct", "pinned"]
)
async def test_an_adapter_without_network_stays_runnable_whatever_the_egress(
    config: Config,
) -> None:
    email = make_specialist("email-recon", {EntityType.EMAIL}, ("email-domain",))
    env = {"HTTPS_PROXY": "http://corp:3128"}

    [recon] = await specialist_capabilities(
        config, fixture_registry(), FakeContainerCli(), specialists={"email-recon": email}, env=env
    )

    assert [(a.name, a.state) for a in recon.adapters] == [("email-domain", AdapterState.RUNNABLE)]


async def test_running_as_root_makes_container_adapters_unavailable_but_keeps_native() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)

    [mapper] = await specialist_capabilities(
        Config(), registry, FakeContainerCli(), specialists=specialists, uid=0
    )

    assert [(a.name, a.state, a.reason) for a in mapper.adapters] == [
        ("dns", AdapterState.RUNNABLE, None),
        (
            "subfinder",
            AdapterState.UNAVAILABLE,
            "vante won't run the subfinder container as root (UID 0); run vante as your own user",
        ),
        ("crtsh", AdapterState.RUNNABLE, None),
        ("rdap", AdapterState.RUNNABLE, None),
    ]


@pytest.mark.parametrize(
    ("info", "reason"),
    [
        (
            {"ServerErrors": [DAEMON_DOWN], "ServerVersion": ""},
            f"docker's daemon doesn't answer: {DAEMON_DOWN}",
        ),
        (
            {"ServerVersion": ""},
            "docker's daemon doesn't answer: `docker info` names no version",
        ),
    ],
)
async def test_daemon_errors_in_docker_info_make_container_adapters_unavailable(
    info: dict[str, object], reason: str
) -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    # Docker CLIs before 28.1 report a dead daemon inside `info`'s JSON and exit 0.
    cli = FakeContainerCli(info=info, missing_images={SUBFINDER})

    [mapper] = await specialist_capabilities(Config(), registry, cli, specialists=specialists)

    assert [(a.name, a.state, a.reason) for a in mapper.adapters] == [
        ("dns", AdapterState.RUNNABLE, None),
        ("subfinder", AdapterState.UNAVAILABLE, reason),
        ("crtsh", AdapterState.RUNNABLE, None),
        ("rdap", AdapterState.RUNNABLE, None),
    ]


async def test_container_cli_failing_partway_makes_the_rest_unavailable(tmp_path: Path) -> None:
    registry = pinned_holehe_registry(tmp_path, required_keys="[]")
    mixed = make_specialist(
        "mixed", {EntityType.DOMAIN, EntityType.EMAIL}, ("dns", "subfinder", "holehe")
    )

    class FailingOnHolehe(FakeContainerCli):
        @override
        async def has_image(self, reference: str) -> bool:
            if reference == HOLEHE:
                raise RunnerError("docker stopped answering")
            return await super().has_image(reference)

    [cap] = await specialist_capabilities(
        Config(), registry, FailingOnHolehe(), specialists={"mixed": mixed}
    )

    assert [(a.name, a.state, a.reason) for a in cap.adapters] == [
        ("dns", AdapterState.RUNNABLE, None),
        ("subfinder", AdapterState.RUNNABLE, None),
        ("holehe", AdapterState.UNAVAILABLE, "docker stopped answering"),
    ]


@pytest.mark.parametrize("binary", ["podman", "docker"])
async def test_an_info_that_isnt_json_makes_container_adapters_unavailable(binary: str) -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    cli = FakeContainerCli(results={"info": Completed(exit_status=0, stdout="not json", stderr="")})
    config = Config(container=ContainerSettings(cli=binary))

    [mapper] = await specialist_capabilities(config, registry, cli, specialists=specialists)

    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason == (
        f"{binary}'s daemon doesn't answer: `{binary} info` printed no JSON object"
    )


@pytest.mark.parametrize(
    ("cli", "expected_reason"),
    [
        (
            FakeContainerCli(
                results={"info": Completed(exit_status=1, stdout="", stderr=f"{DAEMON_DOWN}\n")},
                missing_images={SUBFINDER},
            ),
            f"docker's daemon doesn't answer: {DAEMON_DOWN}",
        ),
        (
            FakeContainerCli(not_installed=True, missing_images={SUBFINDER}),
            "the container CLI 'docker' isn't installed or isn't on PATH; "
            "install Docker, OrbStack, Colima or Podman, or set container.cli",
        ),
    ],
    ids=["daemon-not-running", "cli-missing"],
)
async def test_container_only_specialist_is_disabled_without_runtime(
    cli: FakeContainerCli, expected_reason: str
) -> None:
    registry = fixture_registry()
    catalog = {
        **bundled_specialists(registry),
        "sub-only": make_specialist("sub-only", {EntityType.DOMAIN}, ("subfinder",)),
    }

    caps = await specialist_capabilities(Config(), registry, cli, specialists=catalog)
    by_specialist = {c.specialist.name: c for c in caps}

    sub_only = by_specialist["sub-only"]
    assert sub_only.enabled is False
    assert sub_only.adapters[0].state is AdapterState.UNAVAILABLE
    assert sub_only.adapters[0].reason == expected_reason
    assert (
        sub_only.disabled_reason
        == f"no runnable or pullable adapters (subfinder: {expected_reason})"
    )
    assert sub_only.proposing_allowlist == ()
    assert sub_only.starting_allowlist == ()
    assert sub_only.effective_accepts == frozenset()

    mapper = by_specialist["infra-mapper"]
    assert mapper.enabled is True
    assert mapper.disabled_reason is None
    assert [(a.name, a.state) for a in mapper.adapters] == [
        ("dns", AdapterState.RUNNABLE),
        ("subfinder", AdapterState.UNAVAILABLE),
        ("crtsh", AdapterState.RUNNABLE),
        ("rdap", AdapterState.RUNNABLE),
    ]
    assert [a.name for a in mapper.proposing_allowlist] == ["dns", "crtsh", "rdap"]


async def test_web_search_is_unavailable_without_a_search_instance() -> None:
    specialist = make_specialist("email-recon", {EntityType.EMAIL}, ("web-search",))

    async def capability(config: Config) -> SpecialistCapabilities:
        [cap] = await specialist_capabilities(
            config,
            fixture_registry(),
            FakeContainerCli(),
            specialists={"email-recon": specialist},
            env={},
        )
        return cap

    without = await capability(Config())
    assert [(a.name, a.state) for a in without.adapters] == [
        ("web-search", AdapterState.UNAVAILABLE)
    ]
    assert "[search] url" in (without.adapters[0].reason or "")
    assert not without.proposing_allowlist
    assert "[search] url" in (without.disabled_reason or "")

    configured = Config.model_validate({"search": {"url": "http://localhost:8888"}})
    with_url = await capability(configured)
    assert [a.name for a in with_url.proposing_allowlist] == ["web-search"]


@pytest.mark.parametrize(
    ("runtime", "search", "expected"),
    [
        (True, False, ["maigret"]),
        (False, True, ["web-search"]),
        (False, False, []),
    ],
)
async def test_username_hunter_uses_only_available_adapters(
    runtime: bool, search: bool, expected: list[str]
) -> None:
    config = Config.model_validate({"search": {"url": "https://search.example"}} if search else {})
    caps = await specialist_capabilities(
        config, fixture_registry(), FakeContainerCli(not_installed=not runtime)
    )
    hunter = next(c for c in caps if c.specialist.name == "username-hunter")
    assert hunter.enabled == bool(expected)
    assert hunter.effective_accepts == ({EntityType.USERNAME} if expected else set())
    assert [a.name for a in hunter.proposing_allowlist] == expected
    assert [a.name for a in hunter.starting_allowlist] == expected
