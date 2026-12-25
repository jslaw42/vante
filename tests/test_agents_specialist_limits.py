"""What a specialist is told when a source limits its answers."""

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import httpx2
import pytest
from fake_companies_house import officer_register
from fake_containers import FakeContainerCli
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, graph_result, install_model
from fake_registry import E1, FOUND_WWW, WWW, fixture_registry
from specialist_support import capabilities_for, create_running_lead, tool_results

from vante.adapters.base import RunContext
from vante.adapters.dns import DnsAdapter
from vante.adapters.http import SourceClient, SourceError
from vante.adapters.registry import NativeAdapter, Registry
from vante.adapters.run import AdapterRunRequest
from vante.agents.checkpoints import open_checkpointer
from vante.agents.specialist import SpecialistRequest, run_specialist
from vante.config import load_config
from vante.project import init_project, new_investigation
from vante.runner import AdapterRunner
from vante.schema import ContractRecord, Entity, EntityType, VanteId
from vante.specialists import Specialist
from vante.store import AnalystInput, Store

pytestmark = pytest.mark.usefixtures("session_environment")


@pytest.fixture
def project(acme_project: Path) -> Path:
    return acme_project


LOOKUP_API = "https://lookup.test/domains/"


def limited_dns(*, batch: bool) -> Registry:
    """A registry whose `dns` asks `LOOKUP_API` about each subject through a `SourceClient`.

    A subject the API answers is found to have www.example.com under it; a give-up is
    reported as the subject's outcome, as a native adapter on the shared helper does.
    """

    class LimitedDns:
        manifest = replace(DnsAdapter.manifest, batch=batch)

        async def run(self, context: RunContext[None]) -> AsyncIterator[ContractRecord]:
            yield self.manifest.header()
            source = SourceClient(context.http)
            for subject in context.inputs:
                try:
                    (await source.send("GET", LOOKUP_API + subject.value)).raise_for_status()
                except SourceError as error:
                    yield error.outcome(subject.id)
                else:
                    yield WWW

    adapter = NativeAdapter(adapter=LimitedDns(), settings=lambda _: None, endpoint=lambda _: None)
    return Registry(adapters={**fixture_registry().adapters, "dns": adapter})


def lookup_api(attempted: list[str]) -> httpx2.MockTransport:
    """Rate limits a.example.com, fails b.example.com and answers every other domain.

    `attempted` records each domain asked about once, however often its request is retried.
    """

    def handle(request: httpx2.Request) -> httpx2.Response:
        domain = request.url.path.rpartition("/")[2]
        if domain not in attempted:
            attempted.append(domain)
        code = {"a.example.com": 429, "b.example.com": 503}.get(domain, 200)
        return httpx2.Response(code, request=request)

    return httpx2.MockTransport(handle)


async def add_domains(store: Store, *domains: str) -> list[VanteId]:
    async with store.write() as tx:
        ev = await tx.record_evidence(AnalystInput(investigation="acme", description="seeds"))
        return [
            (await tx.upsert_entity(Entity(type=EntityType.DOMAIN, value=d), evidence=ev)).id
            for d in domains
        ]


async def test_a_rate_limited_adapter_is_cut_off_for_the_rest_of_the_lead_and_the_model_told(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempted: list[str] = []
    reg = limited_dns(batch=True)
    containers = FakeContainerCli(stdout=FOUND_WWW)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await capabilities_for("infra-mapper", config, reg, containers)
    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        b, a = await add_domains(store, "b.example.com", "a.example.com")
        lead = await create_running_lead(store, subjects=[E1, b, a])
        everyone = [str(E1), str(b), str(a)]
        fake = ScriptedChatModel(
            script=[
                ScriptedTurn(
                    tool_calls=(
                        ScriptedCall("run_adapter", {"name": "dns", "entity_ids": everyone}),
                    )
                ),
                ScriptedTurn(
                    tool_calls=(ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e1"]}),)
                ),
                ScriptedTurn(
                    tool_calls=(
                        ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                    )
                ),
                ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),)),
            ]
        )
        install_model(monkeypatch, lambda *_: fake)
        outcome = await run_specialist(
            SpecialistRequest(lead=lead, capabilities=caps, config=config),
            runner=AdapterRunner(
                project=project,
                store=store,
                registry=reg,
                containers=containers,
                transport=lookup_api(attempted),
            ),
            checkpointer=checkpointer,
        )
        [dns_run, subfinder_run] = (await store.get_lead(lead.id)).runs

    assert outcome.succeeded
    assert attempted == ["example.com", "b.example.com", "a.example.com"]
    first, refused, other = tool_results(fake)
    summary = graph_result(first)
    assert summary["inputs"] == everyone
    assert summary["evidence_ids"] == [str(dns_run)]
    assert summary["rate_limited_subjects"] == [str(a)]
    assert summary["failed_subjects"] == [str(b)]
    assert "rest of this lead" in summary["rate_limited"]
    assert refused.status == "error"
    assert f"reported {a} rate limited in {dns_run}" in str(refused.content)
    assert "rest of this lead" in str(refused.content)
    assert other.status == "success"
    assert graph_result(other)["evidence_ids"] == [str(subfinder_run)]


async def test_a_rate_limit_stops_a_one_subject_adapter_before_the_next_subject(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempted: list[str] = []
    reg = limited_dns(batch=False)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await capabilities_for("infra-mapper", config, reg, FakeContainerCli())
    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        [a] = await add_domains(store, "a.example.com")
        lead = await create_running_lead(store, subjects=[a, E1])
        fake = ScriptedChatModel(
            script=[
                ScriptedTurn(
                    tool_calls=(
                        ScriptedCall("run_adapter", {"name": "dns", "entity_ids": [str(a), "e1"]}),
                    )
                ),
                ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),)),
            ]
        )
        install_model(monkeypatch, lambda *_: fake)
        await run_specialist(
            SpecialistRequest(lead=lead, capabilities=caps, config=config),
            runner=AdapterRunner(
                project=project,
                store=store,
                registry=reg,
                containers=FakeContainerCli(),
                transport=lookup_api(attempted),
            ),
            checkpointer=checkpointer,
        )

    assert attempted == ["a.example.com"]
    [message] = tool_results(fake)
    summary = graph_result(message)
    assert summary["inputs"] == [str(a)]
    assert summary["rate_limited_subjects"] == [str(a)]
    assert summary["not_run"] == ["e1"]


async def test_the_model_is_told_the_sources_total_when_a_list_is_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VANTE_KEYS__COMPANIES_HOUSE", "test-api-key")
    project = await init_project(tmp_path / "people")
    await new_investigation(project, "acme", ["person:Robin Sample"])
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    reg = fixture_registry()
    containers = FakeContainerCli()
    people = Specialist(
        name="people",
        description="Finds people",
        accepts=frozenset({EntityType.PERSON}),
        adapters=("companies-house",),
        prompt="Find them.",
    )
    caps = await capabilities_for("people", config, reg, containers, {"people": people})
    run = ScriptedCall("run_adapter", {"name": "companies-house", "entity_ids": ["e1"]})
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(tool_calls=(run,)),
            ScriptedTurn(tool_calls=(run,)),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Incomplete."}),)),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        outcome = await run_specialist(
            SpecialistRequest(
                lead=await create_running_lead(store, specialist="people"),
                capabilities=caps,
                config=config,
            ),
            runner=AdapterRunner(
                project=project,
                store=store,
                registry=reg,
                containers=containers,
                transport=httpx2.MockTransport(officer_register),
            ),
            checkpointer=checkpointer,
        )

    assert outcome.succeeded, outcome.error
    first, again = [graph_result(r) for r in tool_results(fake)[:2]]
    assert first["incomplete_subjects"] == ["e1"]
    assert first["source_totals"] == {"e1": 137}
    assert "failed_subjects" not in first
    assert again["ran"]  # unlike a rate limit, it doesn't cut the adapter off


async def test_a_resumed_lead_remembers_which_adapters_were_rate_limited(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempted: list[str] = []
    reg = limited_dns(batch=True)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await capabilities_for("infra-mapper", config, reg, FakeContainerCli())
    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        [a] = await add_domains(store, "a.example.com")
        lead = await create_running_lead(store, subjects=[a, E1])
        # An earlier attempt at the lead ran dns and was then interrupted.
        earlier = await AdapterRunner(
            project=project, store=store, registry=reg, transport=lookup_api(attempted)
        ).run(
            AdapterRunRequest(
                adapter="dns", entities=(a,), investigation="acme", lead=lead.id, config=config
            )
        )
        lead = await store.get_lead(lead.id)
        fake = ScriptedChatModel(
            script=[
                ScriptedTurn(
                    tool_calls=(ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e1"]}),)
                ),
                ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),)),
            ]
        )
        install_model(monkeypatch, lambda *_: fake)
        await run_specialist(
            SpecialistRequest(lead=lead, capabilities=caps, config=config),
            runner=AdapterRunner(
                project=project,
                store=store,
                registry=reg,
                containers=FakeContainerCli(),
                transport=lookup_api(attempted),
            ),
            checkpointer=checkpointer,
        )

    assert attempted == ["a.example.com"]
    [refused] = tool_results(fake)
    assert refused.status == "error"
    assert f"reported {a} rate limited in {earlier.summary.evidence}" in str(refused.content)
