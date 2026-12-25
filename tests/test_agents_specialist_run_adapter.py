"""A specialist's `run_adapter`: what it refuses, skips and reports back to the model."""

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, graph_result, install_model
from fake_registry import E1, FOUND_WWW, SUBFINDER_IMAGE, WWW, fixture_registry
from langchain_core.messages import ToolMessage
from specialist_support import capabilities_for, create_running_lead

from vante.adapters.base import AdapterRunError, RunContext
from vante.adapters.dns import DnsAdapter
from vante.adapters.registry import NativeAdapter, Registry
from vante.agents.checkpoints import open_checkpointer
from vante.agents.specialist import SpecialistRequest, run_specialist
from vante.config import Config, load_config
from vante.redaction import sync_redactor
from vante.runner import AdapterRunner
from vante.schema import ContractRecord, Entity, EntityType, VanteId
from vante.store import Actor, AnalystInput, LeadState, LeadTransition, NewLead, Store

pytestmark = pytest.mark.usefixtures("session_environment")


@pytest.fixture
def project(acme_project: Path) -> Path:
    return acme_project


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
            # e4 is mail.example.com discovered by the dns run above; e99 does not exist and
            # www isn't an ID.
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e4"]}),
                    ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e99"]}),
                    ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["www"]}),
                )
            ),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Only ran on subjects."}),)),
        ]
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
        updated = await store.get_lead(lead.id)

    assert outcome.succeeded
    assert len(updated.runs) == 1
    tool_msgs = [m for m in fake.calls[2].messages if isinstance(m, ToolMessage)]
    # tool_msgs[0] is the initial dns run; the others are refusals.
    assert "e4" in str(tool_msgs[1].content)
    assert "subject" in str(tool_msgs[1].content).lower()
    assert "e99" in str(tool_msgs[2].content)
    assert "subject" in str(tool_msgs[2].content).lower()
    assert "outside this lead's subjects: www" in str(tool_msgs[3].content)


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
                "acme", NewLead("infra-mapper", [E1, ip_entity.id], "mixed subjects", Actor.ANALYST)
            )
            await tx.transition_lead(lead.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST))
            lead = await tx.transition_lead(
                lead.id, LeadTransition(LeadState.RUNNING, Actor.SYSTEM)
            )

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
        caps = await capabilities_for("infra-mapper", config, reg, containers)

        async with open_checkpointer(project) as checkpointer:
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
        updated = await store.get_lead(lead.id)

    assert outcome.succeeded
    assert len(updated.runs) == 1
    tool_msgs = [m for m in fake.calls[2].messages if isinstance(m, ToolMessage)]
    mixed = graph_result(tool_msgs[0])
    all_skipped = graph_result(tool_msgs[1])
    assert mixed["inputs"] == ["e1"]
    assert mixed["skipped"] == [{"id": ip_id, "type": "ip", "reason": "dns accepts domain, not ip"}]
    assert all_skipped["ran"] is False
    assert all_skipped["skipped"] == [
        {"id": ip_id, "type": "ip", "reason": "dns accepts domain, not ip"}
    ]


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
    caps = await capabilities_for("infra-mapper", config, reg, containers)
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
            SpecialistRequest(lead=lead, capabilities=caps, config=config),
            runner=AdapterRunner(project=project, store=store, registry=reg, containers=containers),
            checkpointer=checkpointer,
        )
        [evidence] = (await store.get_lead(lead.id)).runs

    assert attempted == subjects[:2]
    [message] = [m for m in fake.calls[1].messages if isinstance(m, ToolMessage)]
    assert message.status == "success"
    assert sentinel_value not in str(message.content)
    result = graph_result(message)
    [run] = result["runs"]
    assert run["inputs"] == [ids[0]]
    assert run["evidence_ids"] == [str(evidence)]
    assert run["new_entity_ids"] == ["e4"]
    assert result["failed"]["id"] == ids[1]
    assert "bad token [REDACTED:keys.dummy]" in result["failed"]["error"]
    assert result["not_run"] == [ids[2]]


async def test_run_adapter_refusals_redact_secrets_the_model_sent(
    project: Path, monkeypatch: pytest.MonkeyPatch, config_with_key: tuple[Config, str]
) -> None:
    config, sentinel_value = config_with_key
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall(
                        "run_adapter",
                        {"name": "dns", "entity_ids": ["e1", f"e-{sentinel_value}", "e99"]},
                    ),
                    ScriptedCall("run_adapter", {"name": sentinel_value, "entity_ids": ["e1"]}),
                )
            ),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Refused."}),)),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    containers = FakeContainerCli()
    caps = await capabilities_for("infra-mapper", config, reg, containers)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        await run_specialist(
            SpecialistRequest(lead=lead, capabilities=caps, config=config),
            runner=AdapterRunner(project=project, store=store, registry=reg, containers=containers),
            checkpointer=checkpointer,
        )

    entities, adapter = [m for m in fake.calls[1].messages if isinstance(m, ToolMessage)]
    assert (
        "entity ID(s) outside this lead's subjects: e-[REDACTED:keys.dummy], e99. "
        "Only this lead's subjects (e1) may be passed to run_adapter; "
        "leave newly discovered entities to other leads."
    ) in str(entities.content)
    assert "adapter '[REDACTED:keys.dummy]' is outside" in str(adapter.content)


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

    assert not outcome.succeeded
    assert outcome.error == "subfinder failed and I cannot proceed"
    tool_msgs = [m for m in fake.calls[1].messages if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1
    assert tool_msgs[0].status == "error"
    assert "exited with status 2" in str(tool_msgs[0].content)
    assert sentinel_value not in str(tool_msgs[0].content)
