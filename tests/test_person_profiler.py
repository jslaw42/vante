"""The built-in `person-profiler` and the rule for its leads (ADR-0038), on invented people.

The specialists are the shipped ones, the registers are replayed and the models are scripted.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import httpx2
import pytest
from fake_companies_house import both_registers
from fake_containers import FakeContainerCli
from fake_llm import (
    FAKE_LEAD,
    ScriptedCall,
    ScriptedChatModel,
    ScriptedTurn,
    graph_result,
    install_model,
)
from fake_terminal import PanelOutput, Script, capture_console
from langchain_core.messages import SystemMessage, ToolMessage

from vante.adapters.registry import bundled_registry
from vante.adapters.run import AdapterRunRequest
from vante.agents import Surroundings, TurnSetup, chat_turn, open_checkpointer
from vante.agents.specialist import SpecialistRequest, run_specialist
from vante.blackboard import Blackboard, FinishedLead, finish_lead, load_blackboard
from vante.config import AutoApprovePolicy, Config, load_config
from vante.project import add_seeds, init_project, new_investigation, parse_seed
from vante.runner import AdapterRunner, AdapterRunResult
from vante.schema import EntityType, RelationType, VanteId
from vante.session import Session, SessionHost, run_session
from vante.specialists import AdapterEnvironment, SpecialistCapabilities
from vante.store import (
    Actor,
    AnalystInput,
    Lead,
    LeadState,
    LeadTransition,
    NewClaim,
    NewLead,
    Relation,
    Store,
    StoredEntity,
)

FIXTURES = Path(__file__).parent / "fixtures"
FRENCH = json.loads((FIXTURES / "recherche-entreprises" / "search-exemple.json").read_text())

E1, E2 = VanteId.parse("e1"), VanteId.parse("e2")


@pytest.fixture(autouse=True)
def environment(clean_environment: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)
    monkeypatch.setenv("VANTE_KEYS__COMPANIES_HOUSE", "test-api-key")
    monkeypatch.setenv("VANTE_AUTO_APPROVE", "passive")


def registers(request: httpx2.Request) -> httpx2.Response:
    """The British register, with one company and three officers named Robin Sample, and the
    French one, with 10,000 companies and one more Robin Sample."""
    if request.url.host == "recherche-entreprises.api.gouv.fr":
        officer = {
            "nom": "SAMPLE",
            "prenoms": "ROBIN",
            "date_de_naissance": "1970-03",
            "qualite": "Gérant",
            "type_dirigeant": "personne physique",
        }
        company = FRENCH["results"][0] | {"dirigeants": [officer]}
        return httpx2.Response(200, json={"results": [company], "total_results": 10_000})
    return both_registers(request)


@dataclass(frozen=True)
class Case:
    """A project with the investigation `acme` and its blackboard, under `passive`."""

    project: Path
    store: Store
    board: Blackboard

    @property
    def config(self) -> Config:
        return load_config(
            project_dir=self.project, investigation_dir=self.project / "investigations" / "acme"
        )

    def capabilities(self, name: str) -> SpecialistCapabilities:
        return next(c for c in self.board.specialists if c.specialist.name == name)

    async def seed(
        self, *seeds: str, investigation: str = "acme", board: Blackboard | None = None
    ) -> list[Lead]:
        """Add seeds as `/seed` does, and return the leads proposed for them."""
        async with self.store.write() as tx:
            targets = [(text, parse_seed(text)) for text in seeds]
            return (await add_seeds(tx, investigation, targets, board or self.board)).proposals

    async def start(self, specialist: str, *subjects: VanteId) -> Lead:
        """A running lead that the analyst proposed."""
        async with self.store.write() as tx:
            lead = await tx.create_lead(
                "acme", NewLead(specialist, subjects, "look", Actor.ANALYST)
            )
            await tx.transition_lead(lead.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST))
            return await tx.transition_lead(
                lead.id, LeadTransition(LeadState.RUNNING, Actor.SYSTEM)
            )

    async def look_up(
        self,
        adapter: str,
        subject: VanteId,
        *,
        lead: Lead | None = None,
        board: Blackboard | None = None,
    ) -> AdapterRunResult:
        """Run `adapter` inside `lead`, or outside any lead as `vante dev run` does."""
        runner = AdapterRunner(
            project=self.project,
            store=self.store,
            transport=httpx2.MockTransport(registers),
            blackboard=(board or self.board) if lead is None else None,
        )
        return await runner.run(
            AdapterRunRequest(
                adapter=adapter,
                entities=(subject,),
                investigation="acme",
                lead=None if lead is None else lead.id,
            )
        )

    async def finish(self, lead: Lead, **how: str) -> FinishedLead:
        return await finish_lead(self.store, lead.id, self.board, **(how or {"report": "done"}))

    async def merge(self, first: VanteId, second: VanteId) -> VanteId:
        """Confirm that two people are the same, and return the ID that survives."""
        async with self.store.write() as tx:
            [cited, *_] = (await tx.get_entity(first)).evidence
            claim = await tx.propose_claim(
                NewClaim(
                    Relation(RelationType.SAME_AS, first, second),
                    0.9,
                    "the same month of birth",
                    [cited],
                ),
                investigation="acme",
            )
            await tx.confirm_claim(
                claim.id, investigation="acme", merge=await tx.merge_preview(claim.id)
            )
            return (await tx.get_entity(second)).id


@pytest.fixture
async def case(tmp_path: Path) -> AsyncIterator[Case]:
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "acme", [])
    config = load_config(project_dir=project)
    board = await load_blackboard(
        AdapterEnvironment(config, bundled_registry(), FakeContainerCli(), env={}, uid=1000)
    )
    async with await Store.open(project) as store:
        yield Case(project, store, board)


def people(entities: Sequence[StoredEntity]) -> list[VanteId]:
    return [e.id for e in entities if e.type is EntityType.PERSON]


def proposed(leads: Sequence[Lead]) -> list[tuple[str, tuple[VanteId, ...]]]:
    return [(lead.specialist, lead.subjects) for lead in leads]


async def found_officer(case: Case) -> VanteId:
    """The one director that an `org-profiler` lead on a new organization seed found."""
    await case.seed("organization:Example")
    seed = (await case.store.seeds("acme"))[-1]
    lead = await case.start("org-profiler", seed.id)
    result = await case.look_up("companies-house", seed.id, lead=lead)
    await case.finish(lead)
    [officer] = people(result.new_entities)
    return officer


async def test_a_new_investigation_proposes_one_lead_for_its_person_seeds(case: Case) -> None:
    async def board() -> Blackboard:
        return case.board

    created = await new_investigation(
        case.project, "people", ["person:Robin Sample", "person:SMITH, Lee"], blackboard=board
    )

    assert proposed(created.proposals) == [("person-profiler", (E1, E2))]
    [lead] = created.proposals
    assert lead.state is LeadState.APPROVED
    assert lead.rationale == "2 Persons from new seeds"


async def test_officers_a_company_lookup_finds_propose_nothing(case: Case) -> None:
    await case.seed("organization:Example")
    lead = await case.start("org-profiler", E1)
    result = await case.look_up("companies-house", E1, lead=lead)

    finished = await case.finish(lead)

    assert people(result.new_entities)
    assert [specialist for specialist, _ in proposed(finished.proposals)] == ["org-profiler"]
    subjects = {s for proposal in finished.proposals for s in proposal.subjects}
    assert subjects.isdisjoint(people(result.new_entities))


async def test_a_found_officer_the_analyst_seeds_proposes_one_lead(case: Case) -> None:
    officer = await found_officer(case)

    [lead] = await case.seed(str(officer))

    assert proposed([lead]) == [("person-profiler", (officer,))]
    assert (lead.state, lead.depth) == (LeadState.APPROVED, 0)
    assert await case.seed(str(officer)) == []


async def test_a_found_officer_is_seeded_per_investigation(case: Case) -> None:
    officer = await found_officer(case)
    await case.seed(str(officer))
    await new_investigation(case.project, "other", [])

    leads = await case.seed(str(officer), investigation="other")

    assert proposed(leads) == [("person-profiler", (officer,))]


@pytest.mark.parametrize("how", [{"report": "done"}, {"error": "step limit reached"}])
async def test_a_finished_person_search_proposes_nothing(case: Case, how: dict[str, str]) -> None:
    await case.seed("person:Robin Sample")
    lead = await case.start("person-profiler", E1)
    british = await case.look_up("companies-house", E1, lead=lead)
    french = await case.look_up("recherche-entreprises", E1, lead=lead)

    finished = await case.finish(lead, **how)

    for result in (british, french):
        assert {e.type for e in result.new_entities} == {
            EntityType.PERSON,
            EntityType.ORGANIZATION,
        }
    assert finished.proposals == ()


async def test_a_person_seed_is_proposed_even_at_max_depth_0(case: Case) -> None:
    board = replace(case.board, max_depth=0)

    leads = await case.seed("person:Robin Sample", board=board)

    assert [specialist for specialist, _ in proposed(leads)] == ["person-profiler"]


async def test_a_seed_merged_with_a_found_person_proposes_nothing_more(case: Case) -> None:
    await case.seed("person:Lee Smith", "organization:Example")
    lead = await case.start("org-profiler", E2)
    [officer] = people((await case.look_up("companies-house", E2, lead=lead)).new_entities)
    before = await case.store.list_leads("acme")

    survivor = await case.merge(E1, officer)

    assert survivor == E1
    assert await case.store.list_leads("acme") == before
    finished = await case.finish(lead)
    assert "person-profiler" not in [specialist for specialist, _ in proposed(finished.proposals)]
    assert await case.seed(str(officer)) == []


async def test_a_found_person_merged_with_a_later_seed_proposes_nothing_more(case: Case) -> None:
    """The found person survives, and is then a seed and the running lead's find at once."""
    await case.seed("organization:Example")
    lead = await case.start("org-profiler", E1)
    [officer] = people((await case.look_up("companies-house", E1, lead=lead)).new_entities)
    [search] = await case.seed("person:Lee Smith")
    [typed] = search.subjects

    survivor = await case.merge(officer, typed)

    assert survivor == officer
    finished = await case.finish(lead)
    assert "person-profiler" not in [specialist for specialist, _ in proposed(finished.proposals)]
    assert await case.seed(str(officer)) == []


async def test_a_found_person_merged_with_another_found_person_waits_to_be_chosen(
    case: Case,
) -> None:
    officer = await found_officer(case)
    lead = await case.start("person-profiler", officer)
    [match, *_] = people((await case.look_up("companies-house", officer, lead=lead)).new_entities)
    await case.finish(lead)
    before = await case.store.list_leads("acme")

    await case.merge(officer, match)

    assert await case.store.list_leads("acme") == before


@pytest.mark.parametrize("selected", [True, False])
async def test_a_person_search_outside_a_lead_proposes_nothing(case: Case, selected: bool) -> None:
    """Whether the results are strangers' doesn't depend on which specialists are enabled."""
    await case.seed("person:Robin Sample")
    board = replace(
        case.board,
        specialists=[
            c
            if selected or c.specialist.name != "person-profiler"
            else replace(c, deselected_by="vante.toml")
            for c in case.board.specialists
        ],
    )

    for adapter in ("companies-house", "recherche-entreprises"):
        result = await case.look_up(adapter, E1, board=board)

        assert EntityType.ORGANIZATION in {e.type for e in result.new_entities}
        assert result.proposals == ()


async def test_a_company_lookup_outside_a_lead_proposes_only_its_organizations(case: Case) -> None:
    await case.seed("organization:Example")

    result = await case.look_up("companies-house", E1)

    assert people(result.new_entities)
    assert [specialist for specialist, _ in proposed(result.proposals)] == ["org-profiler"]


async def test_the_lead_agent_can_propose_a_found_person_and_the_analyst_decides(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    await case.seed("organization:Example")
    # Found outside a lead, so that no report waits for the lead agent.
    [officer] = people((await case.look_up("companies-house", E1)).new_entities)
    call = {"specialist": "person-profiler", "subjects": [str(officer)], "rationale": "Chosen."}
    fake = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("propose_lead", call),)), "Proposed."]
    )
    install_model(monkeypatch, lambda *_: fake)

    async with open_checkpointer(case.project) as checkpointer:
        setup = TurnSetup(
            store=case.store,
            investigation="acme",
            capabilities=case.board.specialists,
            config=case.config,
            checkpointer=checkpointer,
        )
        turn = await chat_turn(setup, "Which companies does the director run?")

    assert case.config.auto_approve is AutoApprovePolicy.PASSIVE
    [lead] = turn.proposed_leads
    assert proposed([lead]) == [("person-profiler", (officer,))]
    assert (lead.proposed_by, lead.state) == (Actor.LEAD_AGENT, LeadState.PROPOSED)


async def test_the_analyst_can_run_it_on_a_found_person_in_a_session(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    await case.seed("organization:Example")
    # Found outside a lead, so that no report waits for the lead agent.
    [officer] = people((await case.look_up("companies-house", E1)).new_entities)
    before = await case.store.list_leads("acme")
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall(
                        "run_adapter", {"name": "companies-house", "entity_ids": [str(officer)]}
                    ),
                )
            ),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Two namesakes."}),)),
            "Noted.",
            "Brief.",
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    # The leads seeding approved would run too, on models this test doesn't script.
    async with case.store.write() as tx:
        for lead in before:
            if lead.state is LeadState.APPROVED:
                await tx.transition_lead(
                    lead.id, LeadTransition(LeadState.DISMISSED, Actor.ANALYST)
                )
    finished: list[FinishedLead] = []
    done = asyncio.Event()

    async def report(_session: Session, lead: FinishedLead) -> None:
        finished.append(lead)
        done.set()

    console, shown = capture_console()
    pipe = Script()
    session = asyncio.create_task(
        run_session(
            case.project,
            "acme",
            surroundings=Surroundings(
                registry=bundled_registry(),
                containers=FakeContainerCli(),
                transport=httpx2.MockTransport(registers),
            ),
            host=SessionHost(driver=pipe.drive(PanelOutput(), console), on_lead_finished=report),
        )
    )
    try:
        pipe.send_text(f"/run person-profiler {officer}\n")
        await asyncio.wait_for(done.wait(), 5)
    finally:
        pipe.send_text("/quit\ny\n")
        await asyncio.wait_for(session, 5)

    [run] = finished
    assert proposed([run.lead]) == [("person-profiler", (officer,))]
    assert run.lead.proposed_by is Actor.ANALYST
    assert run.lead.state is LeadState.DONE, run.lead.error
    assert run.proposals == ()
    assert len(await case.store.list_leads("acme")) == len(before) + 1
    assert f"(person-profiler on {officer})" in shown.getvalue()


async def test_it_reads_totals_and_proposes_a_match_that_more_than_the_name_supports(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    await case.seed("person:Robin Sample", "organization:Example")
    employer = (await case.look_up("companies-house", E2)).new_entities[0].id
    async with case.store.write() as tx:
        note = await tx.record_evidence(
            AnalystInput("acme", f"Robin Sample works at {employer}, Example Limited")
        )
        await tx.upsert_relation(Relation(RelationType.EMPLOYED_BY, E1, employer), evidence=note)
    lead = await case.start("person-profiler", E1)
    match = {
        "type": "same_as",
        "source": "e1",
        "target": "e6",
        "confidence": 0.8,
        "rationale": "The subject works at e3, and the match is a director there.",
        "evidence": ["v4", "v5"],
    }
    calls = [
        ("run_adapter", {"name": "companies-house", "entity_ids": ["e1"]}),
        ("run_adapter", {"name": "recherche-entreprises", "entity_ids": ["e1"]}),
        ("find_entities", {"type": "person"}),
        ("neighbors", {"entity_id": "e6"}),
        ("propose_relation", match),
        ("finish", {"report": "Many people share the name, and both lists are incomplete."}),
    ]
    fake = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall(*call),)) for call in calls]
    )
    install_model(monkeypatch, lambda *_: fake)

    async with open_checkpointer(case.project) as checkpointer:
        outcome = await run_specialist(
            SpecialistRequest(
                lead=lead,
                capabilities=case.capabilities("person-profiler"),
                config=case.config,
            ),
            runner=AdapterRunner(
                project=case.project,
                store=case.store,
                containers=FakeContainerCli(),
                transport=httpx2.MockTransport(registers),
            ),
            checkpointer=checkpointer,
        )

    assert outcome.succeeded, outcome.error
    system = next(m for m in fake.calls[0].messages if isinstance(m, SystemMessage))
    assert "A shared name is no evidence" in str(system.content)
    results = [m for m in fake.calls[-1].messages if isinstance(m, ToolMessage)]
    british, french, listed, companies, _claimed = (graph_result(m) for m in results)
    assert (british["incomplete_subjects"], british["source_totals"]) == (["e1"], {"e1": 137})
    assert (french["incomplete_subjects"], french["source_totals"]) == (["e1"], {"e1": 10_000})
    assert [e.get("attributes", {}).get("month_of_birth") for e in listed["entities"]] == [
        None,  # The subject, which no match merged with.
        None,  # The employer's director.
        "1970-03",
        None,
        "1970-03",
    ]
    assert str(employer) in [e["id"] for e in companies["neighbors"]]  # the employer, by its own ID
    [claim] = await case.store.claims()
    assert claim.originating_lead == lead.id
    assert claim.asserts == Relation(RelationType.SAME_AS, E1, VanteId.parse("e6"))
    assert [str(cited) for cited in claim.evidence] == ["v4", "v5"]
