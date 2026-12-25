"""`vante.approvals.ProviderGate`: the provider approval check the session, the lead
dispatcher and unattended commands share (ADR-0028)."""

import asyncio
from pathlib import Path

import pytest

from vante.agents._holds import clear_provider
from vante.approvals import (
    Approvals,
    ProviderGate,
    ProviderNotApproved,
    ProviderUse,
    SelectedModel,
    approvals_path,
    provider_use,
    trusted_providers,
)
from vante.config import ModelRole, load_config
from vante.schema import EntityType
from vante.specialists import Specialist

HOME = "http://localhost:8001/v1"
OTHER = "http://localhost:8002/v1"
TRUSTED = frozenset({("home", HOME)})


@pytest.fixture(autouse=True)
def environment(clean_environment: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VANTE_PROVIDERS__HOME__BASE_URL", HOME)
    monkeypatch.setenv("VANTE_PROVIDERS__HOME__AUTH", "false")
    monkeypatch.setenv("VANTE_PROVIDERS__OTHER__BASE_URL", OTHER)
    monkeypatch.setenv("VANTE_PROVIDERS__OTHER__AUTH", "false")
    monkeypatch.setenv("VANTE_MODELS__LEAD", "home:small")


def other(purpose: str = "the lead agent") -> ProviderUse:
    return ProviderUse(
        alias="other", endpoint=OTHER, model="other:big", purpose=purpose, source=None
    )


async def test_concurrent_uses_of_one_provider_ask_once(tmp_path: Path) -> None:
    asked: list[str] = []
    release = asyncio.Event()

    async def ask(use: ProviderUse) -> bool:
        asked.append(use.purpose)
        await release.wait()
        return True

    gate = ProviderGate(tmp_path, trusted=TRUSTED, ask=ask)
    clears = [
        asyncio.create_task(gate.clear(other(f"the specialist of lead {n}"))) for n in range(3)
    ]
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(*clears)

    assert asked == ["the specialist of lead 0"]
    assert [a.alias for a in Approvals().for_project(tmp_path)] == ["other"]


async def test_a_declined_provider_is_not_asked_about_again_by_the_same_gate(
    tmp_path: Path,
) -> None:
    asked: list[ProviderUse] = []

    async def ask(use: ProviderUse) -> bool:
        asked.append(use)
        return False

    gate = ProviderGate(tmp_path, trusted=TRUSTED, ask=ask)
    for _ in range(2):
        with pytest.raises(ProviderNotApproved, match="vante providers approve other"):
            await gate.clear(other())

    assert len(asked) == 1
    assert Approvals().for_project(tmp_path) == []


async def test_an_approval_made_elsewhere_clears_a_declined_provider(tmp_path: Path) -> None:
    async def ask(use: ProviderUse) -> bool:
        return False

    gate = ProviderGate(tmp_path, trusted=TRUSTED, ask=ask)
    with pytest.raises(ProviderNotApproved):
        await gate.clear(other())
    Approvals().approve(tmp_path, "other", OTHER)  # vante providers approve, in another terminal

    await gate.clear(other())


async def test_an_unattended_gate_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(ProviderNotApproved, match="no one is here to approve it"):
        await ProviderGate(tmp_path, trusted=TRUSTED).clear(other())


def test_defining_a_provider_trusts_nothing_but_a_global_role_default_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert trusted_providers(load_config()) == {("home", HOME)}

    monkeypatch.setenv("VANTE_MODELS__REPORT", "other:big")

    assert trusted_providers(load_config()) == {("home", HOME), ("other", OTHER)}


def test_a_project_override_is_not_trusted(tmp_path: Path) -> None:
    (tmp_path / "vante.toml").write_text('[models]\nlead = "other:big"\n')

    assert trusted_providers(load_config(project_dir=tmp_path)) == {("home", HOME)}


async def test_a_gate_trusts_what_the_config_snapshot_selected_not_the_global_config_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = load_config()
    monkeypatch.setenv("VANTE_MODELS__LEAD", "other:big")  # the analyst edits it mid-session

    gate = ProviderGate(tmp_path, trusted=trusted_providers(snapshot))

    assert gate.is_cleared(provider_use(snapshot, ModelRole.LEAD, purpose="x", source=_none))
    with pytest.raises(ProviderNotApproved):
        await gate.clear(other())


def _none(key: str) -> None:
    return None


def test_a_specialist_definition_names_itself_as_the_source(tmp_path: Path) -> None:
    config = load_config()

    use = provider_use(
        config,
        ModelRole.SPECIALIST,
        purpose="the web specialist",
        source=lambda key: None,
        model=SelectedModel(reference="other:tiny", source="the web specialist definition (model)"),
    )

    assert use == ProviderUse(
        alias="other",
        endpoint=OTHER,
        model="other:tiny",
        purpose="the web specialist",
        source="the web specialist definition (model)",
    )


async def test_a_specialist_with_its_own_model_is_cleared_for_that_models_provider(
    tmp_path: Path,
) -> None:
    specialist = Specialist(
        name="web",
        description="Reads the web",
        accepts=frozenset({EntityType.DOMAIN}),
        adapters=("dns",),
        model="other:tiny",
        prompt="Look it up.",
    )
    asked: list[ProviderUse] = []

    async def ask(use: ProviderUse) -> bool:
        asked.append(use)
        return True

    gate = ProviderGate(tmp_path, trusted=TRUSTED, ask=ask)
    await clear_provider(gate, specialist, load_config(), _none)

    assert asked == [
        ProviderUse(
            alias="other",
            endpoint=OTHER,
            model="other:tiny",
            purpose="the web specialist",
            source="the web specialist definition (model)",
        )
    ]


def test_a_model_naming_no_defined_provider_needs_no_approval(tmp_path: Path) -> None:
    use = provider_use(
        load_config(),
        ModelRole.LEAD,
        purpose="the lead agent",
        source=lambda key: None,
        model=SelectedModel(reference="nowhere:big", source="a specialist definition"),
    )

    assert use is None


def test_approvals_live_in_user_state_outside_the_project(tmp_path: Path) -> None:
    Approvals().approve(tmp_path / "case", "other", OTHER)

    path = approvals_path()
    assert path.is_file()
    assert path.stat().st_mode & 0o777 == 0o600
    assert not path.is_relative_to(tmp_path / "case")
    assert approvals_path({"HOME": "/home/analyst"}) == Path(
        "/home/analyst/.local/state/vante/approvals.json"
    )
