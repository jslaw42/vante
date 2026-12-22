"""The hidden `vante dev run` command: a native or container adapter run from the command line."""

import asyncio
import hashlib
import os
from pathlib import Path

import httpx
import pytest
from fake_containers import FakeContainerCli
from fake_registry import KNOWN_ADAPTERS
from test_adapters_companies_house import officer_register
from test_adapters_dns import RESOLVER, replay_fixtures
from test_container_runner import FOUND_WWW
from typer.testing import CliRunner

from vante import cli
from vante.adapters.registry import load_registry
from vante.cli import app
from vante.schema import IdKind, VanteId
from vante.store import Actor, AdapterRun, ArtifactRef, Lead, LeadState, Snapshot, Store

runner = CliRunner()


@pytest.fixture(autouse=True)
def environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry_specialists: None
) -> None:
    """No real global config or network: the resolver is fake and answers from fixtures."""
    for name in os.environ:
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_DNS__RESOLVER", RESOLVER)
    monkeypatch.setattr(cli, "dev_run_transport", lambda: httpx.MockTransport(replay_fixtures))
    monkeypatch.setattr(cli, "container_cli", FakeContainerCli)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "case"
    directory.mkdir()
    monkeypatch.chdir(directory)
    assert runner.invoke(app, ["init"]).exit_code == 0
    return directory


def new_investigation(name: str, *seeds: str) -> None:
    args = ["inv", "new", name]
    for seed in seeds:
        args += ["--seed", seed]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output


def snapshot(project: Path) -> Snapshot:
    async def read() -> Snapshot:
        async with await Store.open(project) as store:
            return await store.snapshot()

    return asyncio.run(read())


def test_dev_run_prints_the_evidence_and_the_new_entities(project: Path) -> None:
    new_investigation("acme", "domain:example.com")

    result = runner.invoke(app, ["dev", "run", "dns", "e1"])

    assert result.exit_code == 0, result.output
    assert result.output == (
        "Ran dns on e1 (domain example.com) in investigation acme: evidence v2\n"
        "New entities:\n"
        "e2  ip      192.0.2.1\n"
        "e3  ip      2001:db8::1\n"
        "e4  domain  mail.example.com\n"
        "e5  domain  ns1.example.com\n"
        "e6  domain  ns2.example.com\n"
        "Proposed leads:\n"
        "l2  infra-mapper  proposed  2 new IPs and 3 new Domains from dns run v2\n"
    )


def leads(project: Path, investigation: str = "acme") -> list[Lead]:
    async def read() -> list[Lead]:
        async with await Store.open(project) as store:
            return await store.list_leads(investigation)

    return asyncio.run(read())


def test_dev_run_proposes_one_lead_per_run_for_the_entities_it_created(project: Path) -> None:
    new_investigation("acme", "domain:example.com")

    result = runner.invoke(app, ["dev", "run", "dns", "e1"])

    assert result.exit_code == 0, result.output
    seed_lead, run_lead = leads(project)
    assert seed_lead.subjects == (VanteId(IdKind.ENTITY, 1),)
    assert run_lead.specialist == "infra-mapper"
    assert run_lead.subjects == tuple(VanteId(IdKind.ENTITY, n) for n in (2, 3, 4, 5, 6))
    assert run_lead.depth == 0
    assert run_lead.proposed_by is Actor.BLACKBOARD
    assert run_lead.rationale == "2 new IPs and 3 new Domains from dns run v2"


def test_rerunning_the_same_output_proposes_nothing(project: Path) -> None:
    new_investigation("acme", "domain:example.com")
    runner.invoke(app, ["dev", "run", "dns", "e1"])
    before = leads(project)

    result = runner.invoke(app, ["dev", "run", "dns", "e1"])

    assert result.exit_code == 0, result.output
    assert "Proposed leads" not in result.output
    assert leads(project) == before


def test_under_passive_a_dev_runs_lead_is_auto_approved(project: Path) -> None:
    (project / "vante.toml").write_text('auto_approve = "passive"\n')
    new_investigation("acme", "domain:example.com")

    result = runner.invoke(app, ["dev", "run", "dns", "e1"])

    assert result.exit_code == 0, result.output
    assert (
        "l2  infra-mapper  approved  2 new IPs and 3 new Domains from dns run v2\n" in result.output
    )
    assert [lead.state for lead in leads(project)] == [LeadState.APPROVED] * 2


def investigations_of_evidence(project: Path) -> list[str]:
    """The investigation each piece of evidence was recorded in, oldest first."""
    return [e.record.investigation for e in snapshot(project).evidence]


def test_inv_chooses_the_investigation_the_run_is_recorded_in(project: Path) -> None:
    new_investigation("acme", "domain:example.com")
    new_investigation("other")

    result = runner.invoke(app, ["dev", "run", "dns", "e1", "--inv", "other"])

    assert result.exit_code == 0, result.output
    assert "in investigation other:" in result.output
    assert investigations_of_evidence(project) == ["acme", "other"]


def test_an_unknown_inv_is_an_error_and_stores_nothing(project: Path) -> None:
    new_investigation("acme", "domain:example.com")
    before = snapshot(project)

    result = runner.invoke(app, ["dev", "run", "dns", "e1", "--inv", "nope"])

    assert result.exit_code == 1
    assert result.stderr == (
        "error: no investigation named 'nope' in this project; "
        "create it with `vante inv new nope`\n"
    )
    assert snapshot(project) == before


@pytest.mark.parametrize("subdirectory", [".", "notes"])
def test_inside_an_investigation_directory_that_investigation_is_chosen(
    project: Path, monkeypatch: pytest.MonkeyPatch, subdirectory: str
) -> None:
    new_investigation("acme", "domain:example.com")
    new_investigation("other")
    monkeypatch.chdir(project / "investigations" / "other" / subdirectory)

    result = runner.invoke(app, ["dev", "run", "dns", "e1"])

    assert result.exit_code == 0, result.output
    assert investigations_of_evidence(project) == ["acme", "other"]


def test_with_several_investigations_and_none_chosen_it_asks_for_inv(project: Path) -> None:
    new_investigation("acme", "domain:example.com")
    new_investigation("other")
    before = snapshot(project)

    result = runner.invoke(app, ["dev", "run", "dns", "e1"])

    assert result.exit_code == 1
    assert result.stderr == (
        "error: this project has several investigations (acme, other); "
        "choose one with --inv or run the command inside its directory\n"
    )
    assert snapshot(project) == before


def test_without_investigations_it_says_how_to_create_one(project: Path) -> None:
    result = runner.invoke(app, ["dev", "run", "dns", "e1"])

    assert result.exit_code == 1
    assert result.stderr == (
        "error: this project has no investigations; create one with "
        "`vante inv new <name> --seed type:value`\n"
    )


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (
            ["whois", "e1"],
            f"no adapter named 'whois'; known adapters: {KNOWN_ADAPTERS}",
        ),
        (["dns", "e99"], "no entity e99"),
        (["dns", "e2"], "the dns adapter accepts domain entities, not email (e2)"),
        (["dns", "v1"], "'v1' is not an entity ID; entity IDs look like e42"),
        (["dns", "example.com"], "'example.com' is not an entity ID; entity IDs look like e42"),
    ],
)
def test_a_run_that_cant_start_is_an_error_and_stores_nothing(
    project: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], message: str
) -> None:
    use_registry(monkeypatch, REGISTRY_FIXTURES / "adapters")
    new_investigation("acme", "domain:example.com", "email:jane@example.com")
    before = snapshot(project)

    result = runner.invoke(app, ["dev", "run", *args])

    assert result.exit_code == 1
    assert result.stderr == f"error: {message}\n"
    assert snapshot(project) == before


def test_a_failed_adapter_run_is_an_error_and_stores_nothing(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new_investigation("acme", "domain:example.com")
    unavailable = httpx.MockTransport(lambda request: httpx.Response(503))
    monkeypatch.setattr(cli, "dev_run_transport", lambda: unavailable)
    before = snapshot(project)

    result = runner.invoke(app, ["dev", "run", "dns", "e1"])

    assert result.exit_code == 1
    assert result.stderr.startswith("error: ")
    assert "503" in result.stderr
    assert snapshot(project) == before


def test_a_second_run_lists_the_known_entities_it_merged_into(project: Path) -> None:
    new_investigation("acme", "domain:example.com")
    runner.invoke(app, ["dev", "run", "dns", "e1"])

    result = runner.invoke(app, ["dev", "run", "dns", "e1"])

    assert result.exit_code == 0, result.output
    assert result.output == (
        "Ran dns on e1 (domain example.com) in investigation acme: evidence v3\n"
        "Merged into known entities:\n"
        "e2  ip      192.0.2.1\n"
        "e3  ip      2001:db8::1\n"
        "e4  domain  mail.example.com\n"
        "e5  domain  ns1.example.com\n"
        "e6  domain  ns2.example.com\n"
    )


def test_dev_is_hidden_from_help() -> None:
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "dev" not in result.output.split()
    assert "│ dev " not in result.output


def test_a_run_that_finds_nothing_says_so(project: Path) -> None:
    new_investigation("acme", "domain:missing.test")

    result = runner.invoke(app, ["dev", "run", "dns", "e1"])

    assert result.exit_code == 0, result.output
    assert result.output == (
        "Ran dns on e1 (domain missing.test) in investigation acme: evidence v2\n"
        "It found no entities.\n"
    )


def test_a_run_whose_source_has_more_matches_says_the_list_is_incomplete(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VANTE_KEYS__COMPANIES_HOUSE", "test-api-key")
    monkeypatch.setattr(cli, "dev_run_transport", lambda: httpx.MockTransport(officer_register))
    new_investigation("acme", "person:Robin Sample")

    result = runner.invoke(app, ["dev", "run", "companies-house", "e1"])

    assert result.exit_code == 0, result.output
    assert "The list for e1 is incomplete: the source has 137 matches.\n" in result.output


REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"


def use_registry(monkeypatch: pytest.MonkeyPatch, adapters_dir: Path) -> None:
    lock = REGISTRY_FIXTURES / "images.lock"
    monkeypatch.setattr(
        cli, "adapter_registry", lambda: load_registry(adapters_dir=adapters_dir, lock=lock)
    )


def test_a_container_adapter_without_a_pinned_image_is_known_but_not_runnable(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_registry(monkeypatch, REGISTRY_FIXTURES / "adapters")
    new_investigation("acme", "domain:example.com")
    before = snapshot(project)

    result = runner.invoke(app, ["dev", "run", "holehe", "e1"])

    assert result.exit_code == 1
    assert result.stderr == (
        "error: holehe is a container adapter, but images.lock pins no image for it, "
        "so it can't run\n"
    )
    assert snapshot(project) == before


def test_dev_run_runs_a_container_adapter_and_prints_what_it_found(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_registry(monkeypatch, REGISTRY_FIXTURES / "adapters")
    containers = FakeContainerCli(stdout=FOUND_WWW, stderr=b"[INF] Found 1 subdomain\n")
    monkeypatch.setattr(cli, "container_cli", lambda: containers)
    new_investigation("acme", "domain:example.com")

    result = runner.invoke(app, ["dev", "run", "subfinder", "e1"])

    assert result.exit_code == 0, result.output
    assert result.output == (
        "Ran subfinder on e1 (domain example.com) in investigation acme: evidence v2\n"
        "New entities:\n"
        "e2  domain  www.example.com\n"
        "Proposed leads:\n"
        "l2  infra-mapper  proposed  1 new Domain from subfinder run v2\n"
    )
    [evidence] = [e.record for e in snapshot(project).evidence if isinstance(e.record, AdapterRun)]
    assert evidence.image_digest == "sha256:" + "ab" * 32
    assert evidence.command.startswith("docker run --rm -i --pull never --name vante-")
    assert "--user '<uid>:<gid>'" in evidence.command
    assert "src=<artifacts>" in evidence.command
    assert evidence.artifacts == (
        ArtifactRef(hashlib.sha256(b"[INF] Found 1 subdomain\n").hexdigest(), "text/x-stderr"),
    )


def test_a_broken_adapter_manifest_is_an_error_naming_the_file(
    project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manifest = tmp_path / "adapters" / "broken" / "manifest.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("accepts = []\n")
    new_investigation("acme", "domain:example.com")
    use_registry(monkeypatch, tmp_path / "adapters")

    result = runner.invoke(app, ["dev", "run", "dns", "e1"])

    assert result.exit_code == 1
    assert result.stderr.startswith(f"error: {manifest}:\n  - accepts: ")
