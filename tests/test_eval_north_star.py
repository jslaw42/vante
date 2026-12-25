"""A dry run of the north-star eval against a fake ground truth, offline.

The eval drives a headless session with scripted models and fake adapters: the oracle
analyst decides what the specialists propose, asks the lead agent for leads, quits,
and the run is scored into the project directory. pytest-socket blocks the network.
"""

import asyncio
import json
from pathlib import Path

import pytest
from fake_containers import FakeContainerCli
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import FOUND_WWW, fixture_registry

from evals.north_star.drive import INVESTIGATION, LEAD_REQUEST, EvalError
from evals.north_star.run import EvalPaths, run_eval, score_again
from vante.agents import Surroundings
from vante.config import ModelRole
from vante.store import ClaimStatus, LeadState, Store

pytestmark = pytest.mark.usefixtures("session_environment")

GROUND_TRUTH = """
seeds = ["domain:example.com"]

[[entities]]
type = "domain"
value = "www.example.com"

[[entities]]
type = "organization"
value = "Example Inc"
aliases = ["Example Incorporated"]

[[entities]]
type = "ip"
value = "192.0.2.1"

[[relations]]
source = "domain:www.example.com"
type = "subdomain_of"
target = "domain:example.com"

[[relations]]
source = "organization:Example Inc"
type = "owns"
target = "domain:example.com"
"""


def turn(tool: str, **args: object) -> ScriptedTurn:
    return ScriptedTurn(tool_calls=(ScriptedCall(tool, dict(args)),))


async def test_a_dry_run_scores_what_the_oracle_analyst_let_the_session_find(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    truth = tmp_path / "persona.toml"
    truth.write_text(GROUND_TRUTH)
    claims = {"evidence": ["v1"], "confidence": 0.7, "rationale": "the site says so"}
    specialist = ScriptedChatModel(
        script=[
            # The seed's lead finds www.example.com and proposes two organizations.
            turn("run_adapter", name="subfinder", entity_ids=["e1"]),
            turn("propose_entity", type="organization", value="Example Inc", **claims),
            turn("propose_entity", type="organization", value="Other Corp", **claims),
            turn("propose_entity", type="organization", value="Example Incorporated", **claims),
            turn("propose_relation", source="c1", type="same_as", target="c3", **claims),
            turn("finish", report="Found www.example.com; proposed two organizations."),
            # The blackboard's lead on www.example.com finds nothing new.
            turn("finish", report="Nothing new."),
        ]
    )
    lead = ScriptedChatModel(script=["Noted."] * 20)
    install_model(
        monkeypatch, lambda role, *_: specialist if role is ModelRole.SPECIALIST else lead
    )
    project = tmp_path / "run"
    lines: list[str] = []
    world = Surroundings(registry=fixture_registry(), containers=FakeContainerCli(stdout=FOUND_WWW))

    async with asyncio.timeout(60):
        result = await run_eval(EvalPaths(truth, project), world=world, log=lines.append)

    card = result.scorecard
    assert {c.ref: c.status.value for c in card.entities} == {
        "domain:www.example.com": "fact",
        "organization:Example Inc": "confirmed",
        "ip:192.0.2.1": "missing",
    }
    assert {c.ref: c.status.value for c in card.relations} == {
        "domain:www.example.com subdomain_of domain:example.com": "fact",
        "organization:Example Inc owns domain:example.com": "missing",
    }
    assert [(f.text, f.detail) for f in card.false_claims] == [
        ("organization: Other Corp", "rejected")
    ]
    assert [(f.id, f.text, f.detail) for f in card.decisions] == [
        ("c1", "confirmed", "is organization:Example Inc"),
        ("c2", "rejected", "not in the ground truth"),
        ("c3", "confirmed", "is organization:Example Inc"),
        # The merge waited for both organizations, and the oracle accepted its preview.
        ("c4", "confirmed", "both are organization:Example Inc"),
    ]
    assert card.false_merges == ()
    assert card.leads["done"] == 2
    assert [a.adapter for a in card.adapters] == ["subfinder"]
    assert {t.role for t in card.tokens} >= {"specialist", "total"}

    async with await Store.open(project) as store:
        decided = {c.status for c in await store.claims()}
        leads = await store.list_leads(INVESTIGATION)
    assert decided == {ClaimStatus.CONFIRMED, ClaimStatus.REJECTED}
    assert {lead.state for lead in leads} == {LeadState.DONE}
    # Having confirmed a claim, the oracle asked the lead agent what to follow next.
    assert any(LEAD_REQUEST in str(call.messages[-1].content) for call in lead.calls)
    assert lines[-1] == "Stopped: nothing left to decide."

    data = json.loads(result.json.read_text())
    assert data["run"]["policy"] == "passive"
    assert data["run"]["max_depth"] == 3
    assert data["run"]["rounds"] == 1
    assert result.markdown.parent == project
    transcript = (project / "investigations" / INVESTIGATION / "transcript.txt").read_text()
    assert "/confirm c1" in transcript
    assert "/reject c2 -- not in the ground truth" in transcript

    # Scoring again needs no session and gives the same score.
    again = await score_again(EvalPaths(truth, project))
    assert again.scorecard.entities == card.entities
    assert again.scorecard.decisions[0].detail == ""
    assert again.json != result.json
    assert result.json.exists()


async def test_the_eval_refuses_a_ground_truth_or_project_inside_the_repository(
    tmp_path: Path,
) -> None:
    truth = tmp_path / "persona.toml"
    truth.write_text(GROUND_TRUTH)

    with pytest.raises(EvalError, match="ground truth outside the repository"):
        await run_eval(EvalPaths(truth, tmp_path / "run", repository=tmp_path))
    repository = tmp_path / "repo"
    with pytest.raises(EvalError, match="project outside the repository"):
        await run_eval(EvalPaths(truth, repository / "run", repository=repository))
    assert not (tmp_path / "run").exists()


async def test_failed_adapter_and_report_still_produce_a_score(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    truth = tmp_path / "persona.toml"
    truth.write_text(GROUND_TRUTH)
    specialist = ScriptedChatModel(
        script=[
            turn("run_adapter", name="subfinder", entity_ids=["e1"]),
            turn("finish", report="Adapter failed."),
        ]
    )
    lead = ScriptedChatModel(script=[RuntimeError("provider unavailable")] * 5)
    install_model(
        monkeypatch, lambda role, *_: specialist if role is ModelRole.SPECIALIST else lead
    )
    world = Surroundings(registry=fixture_registry(), containers=FakeContainerCli(exit_status=1))
    async with asyncio.timeout(12):
        result = await run_eval(EvalPaths(truth, tmp_path / "run"), world=world)
    data = json.loads(result.json.read_text())
    assert "pending report" in data["run"]["stopped"]
    assert data["adapter_errors"][0]["text"] == "subfinder"
    assert "subfinder" in result.markdown.read_text()


async def test_startup_is_busy_and_cannot_grant_provider_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vante.approvals import ProviderNotApproved, ProviderUse
    from vante.project import ProjectLock
    from vante.session import Session

    truth = tmp_path / "persona.toml"
    truth.write_text(GROUND_TRUTH)
    world = Surroundings(registry=fixture_registry(), containers=FakeContainerCli())
    install_model(monkeypatch, lambda *_: ScriptedChatModel(script=["Noted."]))
    checked = asyncio.Event()
    summary = Session.show_start_summary

    async def check(session: Session, lock: ProjectLock) -> None:
        assert not session.idle
        use = ProviderUse("other", "https://other.example/v1", "other:model", "report", None)
        with pytest.raises(ProviderNotApproved, match="no one is here"):
            await session.models.gate.clear(use)
        checked.set()
        await summary(session, lock)

    monkeypatch.setattr(Session, "show_start_summary", check)
    async with asyncio.timeout(12):
        await run_eval(EvalPaths(truth, tmp_path / "run"), world=world)
    assert checked.is_set()
