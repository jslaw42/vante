"""Specialists' effective allowlists, selection and scope (ADR-0020, ADR-0023, ADR-0024)."""

from dataclasses import replace
from pathlib import Path
from types import ModuleType

import pytest
from capabilities_support import (
    make_specialist,
    mapper_catalog,
    registry_with_lock,
)
from fake_containers import FakeContainerCli
from fake_registry import (
    REGISTRY_FIXTURES,
    adapters_with_terms,
    fixture_registry,
)
from fake_registry import SUBFINDER_IMAGE as SUBFINDER

from vante.adapters.dns import DnsAdapter
from vante.adapters.registry import load_registry
from vante.config import Config
from vante.schema import AdapterScope, EntityType
from vante.specialists import (
    AdapterEnvironment,
    AdapterState,
    SessionPulls,
    UnknownSpecialistError,
    allowlist_manifests,
    specialist_capabilities,
)

pytestmark = pytest.mark.usefixtures("registry_specialists")


async def test_all_adapters_runnable_when_images_are_pulled() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    cli = FakeContainerCli()

    [mapper] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, cli), specialists=specialists
    )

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
        AdapterEnvironment(Config(), registry, cli), specialists=specialists, session=SessionPulls()
    )
    assert [a.name for a in in_session.starting_allowlist] == ["dns", "subfinder", "crtsh", "rdap"]


async def test_adapters_whose_sources_state_terms_are_on_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    terms = "No commercial use without a paid licence."
    adapters_dir = adapters_with_terms(tmp_path, "subfinder", terms)
    monkeypatch.setattr(DnsAdapter, "manifest", replace(DnsAdapter.manifest, terms=terms))
    registry = load_registry(adapters_dir=adapters_dir, lock=REGISTRY_FIXTURES / "images.lock")

    [mapper] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, FakeContainerCli()),
        specialists=mapper_catalog(registry),
    )

    assert [a.name for a in mapper.proposing_allowlist] == ["dns", "subfinder", "crtsh", "rdap"]
    assert [a.name for a in mapper.starting_allowlist] == ["dns", "subfinder", "crtsh", "rdap"]


async def test_missing_pinned_image_is_pullable_on_proposing_and_off_outside_session() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    cli = FakeContainerCli(missing_images={SUBFINDER})

    [mapper] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, cli), specialists=specialists
    )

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
        AdapterEnvironment(Config(), registry, cli), specialists=specialists, session=SessionPulls()
    )
    assert [a.name for a in unapproved.starting_allowlist] == ["dns", "crtsh", "rdap"]

    [approved] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, cli),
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
        AdapterEnvironment(Config(), registry, cli), specialists=specialists, session=declined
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
        AdapterEnvironment(Config(), registry, cli), specialists=specialists, session=declined
    )
    assert {a.name: a.state for a in pulled_cap.adapters}["subfinder"] is AdapterState.RUNNABLE


async def test_declining_the_only_pullable_adapter_disables_the_specialist() -> None:
    registry = fixture_registry()
    subfinder_only = make_specialist("sub-only", {EntityType.DOMAIN}, ("subfinder",))
    cli = FakeContainerCli(missing_images={SUBFINDER})

    [cap] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, cli),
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


async def test_specialist_with_no_runnable_or_pullable_adapters_is_disabled_with_reason(
    tmp_path: Path,
) -> None:
    registry = registry_with_lock(tmp_path, "[images]\n")
    subfinder_only = make_specialist("infra-mapper", {EntityType.DOMAIN}, ("subfinder",))
    cli = FakeContainerCli()

    [mapper] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, cli), specialists={"infra-mapper": subfinder_only}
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
        AdapterEnvironment(Config(), registry, cli), specialists={"sub-only": subfinder_only}
    )

    assert cap.enabled is True
    assert cap.disabled_reason is None
    assert [(a.name, a.state) for a in cap.proposing_allowlist] == [
        ("subfinder", AdapterState.PULLABLE)
    ]
    assert cap.starting_allowlist == ()
    assert cap.effective_accepts == frozenset({EntityType.DOMAIN})


async def test_project_config_specialists_list_selects_enabled_specialists() -> None:
    registry = fixture_registry()
    all_specialists = {
        "infra-mapper": make_specialist("infra-mapper", {EntityType.DOMAIN}, ("dns", "subfinder")),
        "sub-only": make_specialist("sub-only", {EntityType.DOMAIN}, ("subfinder",)),
    }
    cli = FakeContainerCli()

    caps = await specialist_capabilities(
        AdapterEnvironment(Config(specialists=("infra-mapper",)), registry, cli),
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
        AdapterEnvironment(Config(specialists=()), registry, cli), specialists=all_specialists
    )
    assert all(not c.enabled for c in none_caps)


async def test_unknown_specialists_in_config_are_all_refused_naming_their_source() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)

    with pytest.raises(UnknownSpecialistError) as caught:
        await specialist_capabilities(
            AdapterEnvironment(
                Config(specialists=("infra-maper", "infra-mapper", "email-recon")),
                registry,
                FakeContainerCli(),
            ),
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
        AdapterEnvironment(Config(specialists=()), registry, FakeContainerCli()),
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
        AdapterEnvironment(Config(), registry, FakeContainerCli()), specialists={"mixed": mixed}
    )

    assert cap.enabled is True
    assert cap.effective_accepts == frozenset({EntityType.DOMAIN})


async def test_a_specialists_scope_is_passive_when_every_adapter_for_proposing_is(
    tmp_path: Path,
) -> None:
    caps = await specialist_capabilities(
        AdapterEnvironment(Config(), fixture_registry(), FakeContainerCli())
    )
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
        AdapterEnvironment(Config(), registry, FakeContainerCli()), specialists={"mapper": mapper}
    )
    [unavailable] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, FakeContainerCli(not_installed=True)),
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
        AdapterEnvironment(Config(), registry, FakeContainerCli()), specialists={"mapper": mapper}
    )

    assert cap.scope is AdapterScope.PER_HOST


def test_capabilities_submodule_stays_importable_as_a_module() -> None:
    import vante.specialists.capabilities as module

    assert isinstance(module, ModuleType)
    assert module.AdapterState is AdapterState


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
        AdapterEnvironment(config, fixture_registry(), FakeContainerCli(not_installed=not runtime))
    )
    hunter = next(c for c in caps if c.specialist.name == "username-hunter")
    assert hunter.enabled == bool(expected)
    assert hunter.effective_accepts == ({EntityType.USERNAME} if expected else set())
    assert [a.name for a in hunter.proposing_allowlist] == expected
    assert [a.name for a in hunter.starting_allowlist] == expected
