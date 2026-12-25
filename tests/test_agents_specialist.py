"""Specialist runtime (`vante.agents.specialist`): a lead's run from tools to report, and usage."""

from pathlib import Path

import httpx2
import pytest
from fake_containers import FakeContainerCli, jsonl
from fake_dns import dns_transport
from fake_gleif import recorded as gleif_response
from fake_llm import (
    FAKE_LEAD,
    ScriptedCall,
    ScriptedChatModel,
    ScriptedTurn,
    graph_result,
    install_model,
)
from fake_registry import E1, FOUND_WWW, fixture_registry
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from specialist_support import capabilities_for, create_running_lead, tool_results

from vante.agents.checkpoints import open_checkpointer
from vante.agents.claims import ClaimProposals
from vante.agents.specialist import SpecialistRequest, run_specialist
from vante.config import Config, ModelRole, load_config
from vante.project import init_project, new_investigation
from vante.runner import AdapterRunner
from vante.schema import AdapterInfo, EntityType, HeaderRecord
from vante.specialists import AdapterEnvironment, Specialist, definition, specialist_capabilities
from vante.specialists.definition import read_specialist_file
from vante.store import Actor, Lead, LeadState, LeadTransition, Store

pytestmark = pytest.mark.usefixtures("session_environment")


@pytest.fixture
def project(acme_project: Path) -> Path:
    return acme_project


async def test_specialist_runs_dns_and_subfinder_queries_graph_and_finishes_with_report(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e1"]}),),
                input_tokens=100,
                output_tokens=20,
            ),
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                ),
                input_tokens=150,
                output_tokens=25,
            ),
            ScriptedTurn(
                tool_calls=(ScriptedCall("find_entities", {"type": "domain"}),),
                input_tokens=180,
                output_tokens=15,
            ),
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("finish", {"report": "Mapped example.com via dns and subfinder."}),
                ),
                input_tokens=210,
                output_tokens=30,
            ),
        ]
    )
    seen_models: list[tuple[ModelRole, str]] = []

    def factory(role: ModelRole, config: Config, model_reference: str) -> ScriptedChatModel:
        seen_models.append((role, model_reference))
        return fake

    install_model(monkeypatch, factory)
    reg = fixture_registry()
    containers = FakeContainerCli(stdout=FOUND_WWW)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await capabilities_for("infra-mapper", config, reg, containers)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        outcome = await run_specialist(
            SpecialistRequest(lead=lead, capabilities=caps, config=config),
            runner=AdapterRunner(
                project=project,
                store=store,
                registry=reg,
                containers=containers,
                transport=dns_transport(),
            ),
            checkpointer=checkpointer,
        )

        assert outcome.succeeded
        assert outcome.report == "Mapped example.com via dns and subfinder."
        assert outcome.error is None
        assert fake.exhausted
        assert seen_models == [(ModelRole.SPECIALIST, FAKE_LEAD)]

        # Specialists have graph tools, run_adapter and finish, and NO propose_lead.
        bound = set(fake.calls[0].tool_names)
        assert {"run_adapter", "finish", "find_entities", "neighbors", "evidence_for"} <= bound
        assert "propose_lead" not in bound

        # Evidence from both adapter runs is linked to the lead.
        updated = await store.get_lead(lead.id)
        assert len(updated.runs) == 2

        # Tool replies are compact JSON summaries (counts + new IDs), never raw stdout.
        tool_msgs = [m for m in fake.calls[-1].messages if isinstance(m, ToolMessage)]
        dns_summary = graph_result(tool_msgs[0])
        subfinder_summary = graph_result(tool_msgs[1])
        assert dns_summary["adapter"] == "dns"
        assert dns_summary["new_entities_count"] == 5
        assert len(dns_summary["new_entity_ids"]) == 5
        assert subfinder_summary["adapter"] == "subfinder"
        assert subfinder_summary["new_entities_count"] == 1
        assert "contract_version" not in str(tool_msgs[1].content)

        # One usage row written per LLM call against this lead.
        usage = await store.list_usage("acme")
        assert len(usage) == 4
        assert all(row.lead == lead.id for row in usage)
        assert all(row.role == "specialist" for row in usage)
        assert all(row.model == FAKE_LEAD for row in usage)
        assert [(row.input_tokens, row.output_tokens) for row in usage] == [
            (100, 20),
            (150, 25),
            (180, 15),
            (210, 30),
        ]


async def test_specialist_front_matter_model_override_is_used_and_recorded_in_usage(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(ScriptedCall("finish", {"report": "Done with override."}),),
                input_tokens=42,
                output_tokens=11,
            )
        ]
    )
    seen: list[str] = []

    def factory(role: ModelRole, config: Config, model_reference: str) -> ScriptedChatModel:
        seen.append(model_reference)
        return fake

    install_model(monkeypatch, factory)
    reg = fixture_registry()
    containers = FakeContainerCli(stdout=FOUND_WWW)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    custom = Specialist(
        name="infra-mapper",
        description="Custom model",
        accepts=frozenset({EntityType.DOMAIN}),
        adapters=("dns",),
        model="anthropic:claude-opus-5-5",
        prompt="Custom specialist.",
    )
    [caps] = await specialist_capabilities(
        AdapterEnvironment(config, reg, containers), specialists={"infra-mapper": custom}
    )

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        outcome = await run_specialist(
            SpecialistRequest(lead=lead, capabilities=caps, config=config),
            runner=AdapterRunner(
                project=project,
                store=store,
                registry=reg,
                containers=containers,
                transport=dns_transport(),
            ),
            checkpointer=checkpointer,
        )

        assert outcome.succeeded
        assert seen == ["anthropic:claude-opus-5-5"]
        [row] = await store.list_usage("acme")
        assert row.model == "anthropic:claude-opus-5-5"
        assert row.lead == lead.id


async def test_step_limit_fails_with_step_limit(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(tool_calls=(ScriptedCall("find_entities", {}),)),
            ScriptedTurn(tool_calls=(ScriptedCall("find_entities", {}),)),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "too late"}),)),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    containers = FakeContainerCli(stdout=FOUND_WWW)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    capped = Specialist(
        name="infra-mapper",
        description="Short leash",
        accepts=frozenset({EntityType.DOMAIN}),
        adapters=("dns",),
        max_steps=2,
        prompt="Short leash.",
    )
    [caps] = await specialist_capabilities(
        AdapterEnvironment(config, reg, containers), specialists={"infra-mapper": capped}
    )

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        outcome = await run_specialist(
            SpecialistRequest(lead=lead, capabilities=caps, config=config),
            runner=AdapterRunner(
                project=project,
                store=store,
                registry=reg,
                containers=containers,
                transport=dns_transport(),
            ),
            checkpointer=checkpointer,
        )
        usage = await store.list_usage("acme")

    assert not outcome.succeeded
    assert outcome.report is None
    assert outcome.error == "step limit"
    assert len(fake.calls) == 2
    assert len(usage) == 2


@pytest.mark.parametrize(
    ("returned", "tokens", "expected"),
    [
        pytest.param("gpt-6-2026-11-01", (0, 7), ("gpt-6-2026-11-01", 0, 7), id="reported"),
        pytest.param(None, (None, None), (None, None, None), id="not-reported"),
    ],
)
async def test_usage_records_configured_and_returned_model_and_unknown_counts(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    returned: str | None,
    tokens: tuple[int | None, int | None],
    expected: tuple[str | None, int | None, int | None],
) -> None:
    input_tokens, output_tokens = tokens
    fake = ScriptedChatModel(
        model_name=returned,
        script=[
            ScriptedTurn(
                tool_calls=(ScriptedCall("finish", {"report": "Done."}),),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
        ],
    )
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    containers = FakeContainerCli(stdout=FOUND_WWW)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await capabilities_for("infra-mapper", config, reg, containers)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        outcome = await run_specialist(
            SpecialistRequest(lead=lead, capabilities=caps, config=config),
            runner=AdapterRunner(
                project=project,
                store=store,
                registry=reg,
                containers=containers,
                transport=dns_transport(),
            ),
            checkpointer=checkpointer,
        )
        [row] = await store.list_usage("acme")

    assert outcome.succeeded
    assert row.model == FAKE_LEAD
    assert row.lead == lead.id
    assert row.role == "specialist"
    assert (row.returned_model, row.input_tokens, row.output_tokens) == expected


async def test_replaying_a_specialist_call_keeps_the_decision_and_notice_count(
    project: Path,
) -> None:
    thread = [HumanMessage(content="Investigate l1", id="start"), AIMessage(content="", id="reply")]
    args = {
        "type": "person",
        "value": "Jane",
        "confidence": 0.8,
        "rationale": "Name in source",
        "evidence": ["v1"],
    }
    call = {"name": "propose_entity", "args": args, "type": "tool_call", "id": "call"}
    async with await Store.open(project) as store:
        lead = await create_running_lead(store)

        async def propose() -> ClaimProposals:
            proposals = ClaimProposals(store, "acme", lead=lead.id)
            proposals.follow(thread)
            tool = next(t for t in proposals.tools() if t.name == "propose_entity")
            await tool.ainvoke(call)
            return proposals

        [claim] = (await propose()).proposed
        assert claim.originating_lead == lead.id
        async with store.write() as tx:
            assert await tx.take_claim_notices(lead.id) == [claim]
            await tx.reject_claim(claim.id, investigation="acme")
        [retry] = (await propose()).proposed
        assert retry.id == claim.id
        assert retry.status.value == "rejected"
        async with store.write() as tx:
            assert await tx.take_claim_notices(lead.id) == []


async def test_username_hunter_runs_both_adapters_on_the_subject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VANTE_SEARCH__URL", "https://search.example")
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "acme", ["username:blue"])
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(ScriptedCall("run_adapter", {"name": name, "entity_ids": ["e1"]}),)
            )
            for name in ("maigret", "web-search")
        ]
        + [ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Checked e1."}),))]
    )
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    containers = FakeContainerCli(
        stdout=jsonl(
            HeaderRecord(
                contract_version="1.2", adapter=AdapterInfo(name="maigret", version="0.6.7")
            )
        )
    )
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(AdapterEnvironment(config, reg, containers))
    hunter = next(c for c in caps if c.specialist.name == "username-hunter")

    def search(request: httpx2.Request) -> httpx2.Response:
        assert request.url.params["q"] == '"blue"'
        return httpx2.Response(200, json={"results": []})

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store, specialist="username-hunter")
        outcome = await run_specialist(
            SpecialistRequest(lead=lead, capabilities=hunter, config=config),
            runner=AdapterRunner(
                project=project,
                store=store,
                registry=reg,
                containers=containers,
                transport=httpx2.MockTransport(search),
            ),
            checkpointer=checkpointer,
        )
        assert outcome.succeeded
        assert outcome.report == "Checked e1."
        assert len((await store.get_lead(lead.id)).runs) == 2
    replies = [graph_result(m) for m in tool_results(fake)]
    assert [(r["adapter"], r["inputs"]) for r in replies] == [
        ("maigret", ["e1"]),
        ("web-search", ["e1"]),
    ]


async def test_org_profiler_proposes_a_registry_match_and_reuses_it_after_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "acme", ["organization:Tesco Personal Finance"])
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    reg = fixture_registry()
    containers = FakeContainerCli()
    # The autouse fixture swaps in reduced specialists; read the shipped org-profiler itself.
    shipped = Path(definition.__file__).parent / "org-profiler.md"
    profiler = read_specialist_file(shipped, reg)
    caps = await capabilities_for(
        "org-profiler", config, reg, containers, {profiler.name: profiler}
    )
    search = ScriptedTurn(
        tool_calls=(ScriptedCall("run_adapter", {"name": "gleif", "entity_ids": ["e1"]}),)
    )
    propose = ScriptedTurn(
        tool_calls=(
            ScriptedCall(
                "propose_relation",
                {
                    "type": "same_as",
                    "source": "e1",
                    "target": "e2",
                    "confidence": 0.9,
                    "rationale": "The operating company matches, unlike its parent.",
                    "evidence": ["v2"],
                },
            ),
        )
    )
    finish = ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Registry checked."}),))
    fake = ScriptedChatModel(script=[search, propose, finish, search, finish])
    install_model(monkeypatch, lambda *_: fake)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:

        async def profile() -> Lead:
            lead = await create_running_lead(store, specialist="org-profiler")
            outcome = await run_specialist(
                SpecialistRequest(lead=lead, capabilities=caps, config=config),
                runner=AdapterRunner(
                    project=project,
                    store=store,
                    registry=reg,
                    containers=containers,
                    transport=httpx2.MockTransport(gleif_response),
                ),
                checkpointer=checkpointer,
            )
            assert outcome.succeeded, outcome.error
            async with store.write() as tx:
                return await tx.transition_lead(
                    lead.id,
                    LeadTransition(LeadState.DONE, Actor.SYSTEM, result_summary=outcome.report),
                )

        first = await profile()
        [claim] = await store.claims()
        assert claim.originating_lead == first.id
        assert claim.evidence == first.runs
        assert (await store.get_entity(E1)).identifiers == ()
        preview = await store.merge_preview(claim.id)
        async with store.write() as tx:
            await tx.confirm_claim(claim.id, investigation="acme", merge=preview)

        second = await profile()
        subject = await store.get_entity(E1)
        assert set(subject.identifiers) == {"lei:213800J17G8WI3MJ5660", "gb-coh:SC173199"}
        [rerun] = second.runs
        assert rerun in subject.evidence
        assert graph_result(tool_results(fake)[0])["new_entities_count"] == 0
        assert "same_as" in str(fake.calls[0].messages[0].content)
