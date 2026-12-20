"""Specialist runtime (`vante.agents.specialist`): LangGraph subgraph, tools, usage and resume."""

import asyncio
import json
import os
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from fake_containers import FakeContainerCli, jsonl
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn
from langchain_core.messages import AIMessage, ToolMessage
from test_adapters_dns import RESOLVER, replay_fixtures

from vante import llm
from vante.adapters.base import AdapterRunError, RunContext
from vante.adapters.dns import DnsAdapter
from vante.adapters.registry import NativeAdapter, Registry, load_registry
from vante.agents import observe_thinking
from vante.agents.checkpoints import open_checkpointer
from vante.agents.specialist import run_specialist, thread_id
from vante.config import Config, ModelRole, load_config
from vante.project import init_project, new_investigation
from vante.redaction import sync_redactor
from vante.schema import (
    AdapterInfo,
    ContractRecord,
    Entity,
    EntityRecord,
    EntityType,
    HeaderRecord,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    VanteId,
)
from vante.specialists import Specialist, specialist_capabilities
from vante.store import Actor, AnalystInput, Lead, LeadState, Store

E1 = VanteId.parse("e1")
REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"
DIGEST = "sha256:" + "ab" * 32
SUBFINDER_IMAGE = f"ghcr.io/jslaw42/vante-adapter-subfinder@{DIGEST}"

HEADER = HeaderRecord(
    contract_version="1.1", adapter=AdapterInfo(name="subfinder", version="2.6.7")
)
WWW = EntityRecord(ref="www", type=EntityType.DOMAIN, value="www.example.com")
WWW_UNDER_E1 = RelationRecord(
    type=RelationType.SUBDOMAIN_OF, source=RefEndpoint(ref="www"), target=IdEndpoint(id=E1)
)
FOUND_WWW = jsonl(HEADER, WWW, WWW_UNDER_E1)


@pytest.fixture(autouse=True)
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_DNS__RESOLVER", RESOLVER)


@pytest.fixture
async def project(tmp_path: Path) -> Path:
    directory = await init_project(tmp_path / "case")
    await new_investigation(directory, "acme", ["domain:example.com"])
    return directory


def fixture_registry() -> Registry:
    return load_registry(
        adapters_dir=REGISTRY_FIXTURES / "adapters",
        lock=REGISTRY_FIXTURES / "images.lock",
    )


def dns_transport() -> httpx.MockTransport:
    return httpx.MockTransport(replay_fixtures)


def install_model(
    monkeypatch: pytest.MonkeyPatch,
    factory: Callable[[ModelRole, Config, str], ScriptedChatModel],
) -> None:
    monkeypatch.setattr(llm, "test_chat_model", factory)


async def create_running_lead(
    store: Store,
    *,
    specialist: str = "infra-mapper",
    subjects: list[VanteId] | None = None,
) -> Lead:
    async with store.write() as tx:
        lead = await tx.create_lead(
            "acme",
            specialist=specialist,
            subjects=subjects if subjects is not None else [E1],
            rationale="map seed",
            proposed_by=Actor.ANALYST,
        )
        lead = await tx.transition_lead(lead.id, LeadState.APPROVED, actor=Actor.ANALYST)
        return await tx.transition_lead(lead.id, LeadState.RUNNING, actor=Actor.SYSTEM)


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

    def factory(role: ModelRole, config: Config, model_spec: str) -> ScriptedChatModel:
        seen_models.append((role, model_spec))
        return fake

    install_model(monkeypatch, factory)
    reg = fixture_registry()
    containers = FakeContainerCli(stdout=FOUND_WWW)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    [caps] = await specialist_capabilities(config, reg, containers)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        outcome = await run_specialist(
            project=project,
            store=store,
            lead=lead,
            capabilities=caps,
            config=config,
            checkpointer=checkpointer,
            registry=reg,
            containers=containers,
            transport=dns_transport(),
        )

        assert outcome.succeeded
        assert outcome.report == "Mapped example.com via dns and subfinder."
        assert outcome.error is None
        assert fake.exhausted
        assert seen_models == [(ModelRole.SPECIALIST, config.models.specialist)]

        # Specialists have graph tools, run_adapter and finish, and NO propose_lead.
        bound = set(fake.calls[0].tool_names)
        assert {"run_adapter", "finish", "find_entities", "neighbors", "evidence_for"} <= bound
        assert "propose_lead" not in bound

        # Evidence from both adapter runs is linked to the lead.
        updated = await store.get_lead(lead.id)
        assert len(updated.runs) == 2

        # Tool replies are compact JSON summaries (counts + new IDs), never raw stdout.
        tool_msgs = [m for m in fake.calls[-1].messages if isinstance(m, ToolMessage)]
        dns_summary = json.loads(str(tool_msgs[0].content))
        subfinder_summary = json.loads(str(tool_msgs[1].content))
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
        assert all(row.model == config.models.specialist for row in usage)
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

    def factory(role: ModelRole, config: Config, model_spec: str) -> ScriptedChatModel:
        seen.append(model_spec)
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
        config, reg, containers, specialists={"infra-mapper": custom}
    )

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        outcome = await run_specialist(
            project=project,
            store=store,
            lead=lead,
            capabilities=caps,
            config=config,
            checkpointer=checkpointer,
            registry=reg,
            containers=containers,
            transport=dns_transport(),
        )

        assert outcome.succeeded
        assert seen == ["anthropic:claude-opus-5-5"]
        [row] = await store.list_usage("acme")
        assert row.model == "anthropic:claude-opus-5-5"
        assert row.lead == lead.id


async def test_run_adapter_refuses_out_of_allowlist_and_pullable_adapters_back_to_model(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                    ScriptedCall("run_adapter", {"name": "whois", "entity_ids": ["e1"]}),
                )
            ),
            ScriptedTurn(
                tool_calls=(ScriptedCall("finish", {"report": "Refusals handled cleanly."}),)
            ),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    # subfinder image is missing locally -> pullable, NOT on starting_allowlist outside a session.
    containers = FakeContainerCli(stdout=FOUND_WWW, missing_images={SUBFINDER_IMAGE})
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    [caps] = await specialist_capabilities(config, reg, containers)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        outcome = await run_specialist(
            project=project,
            store=store,
            lead=lead,
            capabilities=caps,
            config=config,
            checkpointer=checkpointer,
            registry=reg,
            containers=containers,
            transport=dns_transport(),
        )

    assert outcome.succeeded
    assert containers.runs == []
    tool_msgs = [m for m in fake.calls[1].messages if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 2
    assert "vante tools pull subfinder" in str(tool_msgs[0].content)
    assert "whois" in str(tool_msgs[1].content)
    assert "allowlist" in str(tool_msgs[1].content).lower()


async def test_run_adapter_refuses_entities_outside_subjects_including_newly_found_entities(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e1"]}),)
            ),
            # e4 is mail.example.com discovered by the dns run above; e99 does not exist.
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e4"]}),
                    ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e99"]}),
                )
            ),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Only ran on subjects."}),)),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    containers = FakeContainerCli(stdout=FOUND_WWW)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    [caps] = await specialist_capabilities(config, reg, containers)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        outcome = await run_specialist(
            project=project,
            store=store,
            lead=lead,
            capabilities=caps,
            config=config,
            checkpointer=checkpointer,
            registry=reg,
            containers=containers,
            transport=dns_transport(),
        )
        updated = await store.get_lead(lead.id)

    assert outcome.succeeded
    assert len(updated.runs) == 1
    tool_msgs = [m for m in fake.calls[2].messages if isinstance(m, ToolMessage)]
    # tool_msgs[0] is the initial dns run; [1] and [2] are the two refusals.
    assert "e4" in str(tool_msgs[1].content)
    assert "subject" in str(tool_msgs[1].content).lower()
    assert "e99" in str(tool_msgs[2].content)
    assert "subject" in str(tool_msgs[2].content).lower()


async def test_run_adapter_skips_subjects_of_unsupported_type_and_names_them(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with await Store.open(project) as store:
        async with store.write() as tx:
            ev = await tx.record_evidence(AnalystInput(investigation="acme", description="seed ip"))
            ip_entity = await tx.upsert_entity(
                Entity(type=EntityType.IP, value="192.0.2.99"), evidence=ev
            )
            lead = await tx.create_lead(
                "acme",
                specialist="infra-mapper",
                subjects=[E1, ip_entity.id],
                rationale="mixed subjects",
                proposed_by=Actor.ANALYST,
            )
            lead = await tx.transition_lead(lead.id, LeadState.APPROVED, actor=Actor.ANALYST)
            lead = await tx.transition_lead(lead.id, LeadState.RUNNING, actor=Actor.SYSTEM)

        ip_id = str(ip_entity.id)
        fake = ScriptedChatModel(
            script=[
                # Mixed call: e1 (domain) runs, ip_id (ip) is skipped and named.
                ScriptedTurn(
                    tool_calls=(
                        ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e1", ip_id]}),
                    )
                ),
                # All-skipped call: dns does not run at all, returns skipped explanation.
                ScriptedTurn(
                    tool_calls=(
                        ScriptedCall("run_adapter", {"name": "dns", "entity_ids": [ip_id]}),
                    )
                ),
                ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),)),
            ]
        )
        install_model(monkeypatch, lambda *_: fake)
        reg = fixture_registry()
        containers = FakeContainerCli(stdout=FOUND_WWW)
        config = load_config(
            project_dir=project, investigation_dir=project / "investigations" / "acme"
        )
        [caps] = await specialist_capabilities(config, reg, containers)

        async with open_checkpointer(project) as checkpointer:
            outcome = await run_specialist(
                project=project,
                store=store,
                lead=lead,
                capabilities=caps,
                config=config,
                checkpointer=checkpointer,
                registry=reg,
                containers=containers,
                transport=dns_transport(),
            )
        updated = await store.get_lead(lead.id)

    assert outcome.succeeded
    assert len(updated.runs) == 1
    tool_msgs = [m for m in fake.calls[2].messages if isinstance(m, ToolMessage)]
    mixed = json.loads(str(tool_msgs[0].content))
    all_skipped = json.loads(str(tool_msgs[1].content))
    assert mixed["inputs"] == ["e1"]
    assert mixed["skipped"] == [{"id": ip_id, "type": "ip", "reason": "dns accepts domain, not ip"}]
    assert all_skipped["ran"] is False
    assert all_skipped["skipped"] == [
        {"id": ip_id, "type": "ip", "reason": "dns accepts domain, not ip"}
    ]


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
        config, reg, containers, specialists={"infra-mapper": capped}
    )

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        outcome = await run_specialist(
            project=project,
            store=store,
            lead=lead,
            capabilities=caps,
            config=config,
            checkpointer=checkpointer,
            registry=reg,
            containers=containers,
            transport=dns_transport(),
        )
        usage = await store.list_usage("acme")

    assert not outcome.succeeded
    assert outcome.report is None
    assert outcome.error == "step limit"
    assert len(fake.calls) == 2
    assert len(usage) == 2


@pytest.fixture
def config_with_key(project: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Config, str]:
    sentinel_value = "super-secret-api-key-987654"
    monkeypatch.setenv("VANTE_KEYS__DUMMY", sentinel_value)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    sync_redactor(config)
    return config, sentinel_value


async def test_run_adapter_reports_completed_failed_and_unattempted_subjects(
    project: Path, monkeypatch: pytest.MonkeyPatch, config_with_key: tuple[Config, str]
) -> None:
    config, sentinel_value = config_with_key
    attempted: list[VanteId] = []

    class SingleDomain:
        manifest = replace(DnsAdapter.manifest, batch=False)

        async def run(self, context: RunContext[None]) -> AsyncIterator[ContractRecord]:
            [subject] = context.inputs
            attempted.append(subject.id)
            if subject.value == "second.example.com":
                raise AdapterRunError(f"bad token {sentinel_value}")
            yield self.manifest.header()
            yield WWW

    adapter = NativeAdapter(
        adapter=SingleDomain(), settings=lambda _: None, endpoint=lambda _: None
    )
    reg = Registry(adapters={**fixture_registry().adapters, "dns": adapter})
    containers = FakeContainerCli()
    [caps] = await specialist_capabilities(config, reg, containers)
    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        subjects = [E1]
        async with store.write() as tx:
            ev = await tx.record_evidence(AnalystInput(investigation="acme", description="seeds"))
            for domain in ("second.example.com", "third.example.com"):
                entity = await tx.upsert_entity(
                    Entity(type=EntityType.DOMAIN, value=domain), evidence=ev
                )
                subjects.append(entity.id)
        lead = await create_running_lead(store, subjects=subjects)
        ids = [str(subject) for subject in subjects]
        fake = ScriptedChatModel(
            script=[
                ScriptedTurn(
                    tool_calls=(ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ids}),)
                ),
                ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),)),
            ]
        )
        install_model(monkeypatch, lambda *_: fake)
        await run_specialist(
            project=project,
            store=store,
            lead=lead,
            capabilities=caps,
            config=config,
            checkpointer=checkpointer,
            registry=reg,
            containers=containers,
        )
        [evidence] = (await store.get_lead(lead.id)).runs

    assert attempted == subjects[:2]
    [message] = [m for m in fake.calls[1].messages if isinstance(m, ToolMessage)]
    assert message.status == "success"
    assert sentinel_value not in str(message.content)
    result = json.loads(str(message.content))
    [run] = result["runs"]
    assert run["inputs"] == [ids[0]]
    assert run["evidence_ids"] == [str(evidence)]
    assert run["new_entity_ids"] == ["e4"]
    assert result["failed"]["id"] == ids[1]
    assert "bad token [REDACTED:keys.dummy]" in result["failed"]["error"]
    assert result["not_run"] == [ids[2]]


async def test_adapter_failure_redacts_secrets_and_giving_up_fails_lead(
    project: Path, monkeypatch: pytest.MonkeyPatch, config_with_key: tuple[Config, str]
) -> None:
    config, sentinel_value = config_with_key

    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
            # Model gives up without calling finish.
            ScriptedTurn(content="subfinder failed and I cannot proceed"),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    containers = FakeContainerCli(
        stderr=f"fatal: bad token {sentinel_value}\n".encode(),
        exit_status=2,
    )
    [caps] = await specialist_capabilities(config, reg, containers)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        outcome = await run_specialist(
            project=project,
            store=store,
            lead=lead,
            capabilities=caps,
            config=config,
            checkpointer=checkpointer,
            registry=reg,
            containers=containers,
            transport=dns_transport(),
        )

    assert not outcome.succeeded
    assert outcome.error == "subfinder failed and I cannot proceed"
    tool_msgs = [m for m in fake.calls[1].messages if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1
    assert tool_msgs[0].status == "error"
    assert "exited with status 2" in str(tool_msgs[0].content)
    assert sentinel_value not in str(tool_msgs[0].content)


async def test_interrupted_thread_resumes_from_newest_checkpoint_without_dangling_tool_calls(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Attempt 1: step 1 succeeds (find_entities), step 2 calls subfinder which hangs
    # and is cancelled mid-run.
    first_model = ScriptedChatModel(
        script=[
            ScriptedTurn(tool_calls=(ScriptedCall("find_entities", {}),)),
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
        ]
    )
    install_model(monkeypatch, lambda *_: first_model)
    reg = fixture_registry()
    hanging_containers = FakeContainerCli(stdout=FOUND_WWW, hangs=True)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    [caps] = await specialist_capabilities(config, reg, hanging_containers)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        task = asyncio.create_task(
            run_specialist(
                project=project,
                store=store,
                lead=lead,
                capabilities=caps,
                config=config,
                checkpointer=checkpointer,
                registry=reg,
                containers=hanging_containers,
                transport=dns_transport(),
            )
        )
        while not hanging_containers.runs and not task.done():
            await asyncio.sleep(0.01)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Confirm the container was killed and the checkpoint head has the dangling tool call.
        assert len(hanging_containers.kills) == 1
        latest = await checkpointer.aget_tuple({"configurable": {"thread_id": thread_id(lead.id)}})
        assert latest is not None
        latest_messages: list[Any] = latest.checkpoint["channel_values"]["messages"]
        assert isinstance(latest_messages[-1], AIMessage)
        assert latest_messages[-1].tool_calls

        # Attempt 2: resumes from the newest clean checkpoint (after find_entities,
        # without the dangling subfinder call).
        second_model = ScriptedChatModel(
            script=[
                ScriptedTurn(
                    tool_calls=(ScriptedCall("finish", {"report": "Resumed and finished."}),)
                )
            ]
        )
        install_model(monkeypatch, lambda *_: second_model)
        healthy_containers = FakeContainerCli(stdout=FOUND_WWW)
        [caps2] = await specialist_capabilities(config, reg, healthy_containers)

        outcome = await run_specialist(
            project=project,
            store=store,
            lead=lead,
            capabilities=caps2,
            config=config,
            checkpointer=checkpointer,
            registry=reg,
            containers=healthy_containers,
            transport=dns_transport(),
        )

    assert outcome.succeeded
    assert outcome.report == "Resumed and finished."
    # Check messages seen by the resumed model: no AIMessage with an unanswered tool call!
    resumed_messages = second_model.calls[0].messages
    tool_ids = {m.tool_call_id for m in resumed_messages if isinstance(m, ToolMessage)}
    for msg in resumed_messages:
        if isinstance(msg, AIMessage):
            for tc in msg.tool_calls:
                assert tc["id"] in tool_ids
    # Step 1's find_entities result is still present in the resumed conversation!
    assert any(isinstance(m, ToolMessage) and m.name == "find_entities" for m in resumed_messages)


async def test_specialist_thinking_is_scoped_to_its_lead(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VANTE_THINKING__SPECIALIST", "low")
    config = load_config(project_dir=project)
    reg = fixture_registry()
    containers = FakeContainerCli()
    caps = await specialist_capabilities(config, reg, containers)
    fake = ScriptedChatModel(
        script=[
            AIMessage(
                content=[{"type": "thinking", "thinking": "checking", "signature": "hidden"}],
                tool_calls=[{"name": "finish", "args": {"report": "Done"}, "id": "finish1"}],
            )
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    events: list[tuple[str, str | None]] = []
    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        with observe_thinking(lambda source, text, seconds: events.append((source, text))):
            result = await run_specialist(
                project=project,
                store=store,
                lead=lead,
                capabilities=next(c for c in caps if c.specialist.name == lead.specialist),
                config=config,
                checkpointer=checkpointer,
                registry=reg,
                containers=containers,
                transport=dns_transport(),
            )
        assert result.report == "Done"
        assert events == [(str(lead.id), "checking"), (str(lead.id), None)]
