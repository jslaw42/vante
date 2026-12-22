"""The lead dispatcher (`vante.agents.dispatcher`): lifecycle, concurrency, cancellation, resume."""

import asyncio
import os
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, override

import httpx2
import pytest
from fake_containers import FakeContainerCli, jsonl
from fake_llm import FAKE_LEAD, ScriptedCall, ScriptedChatModel, ScriptedTurn
from fake_registry import active_subfinder_registry
from fake_scope import per_host_reader
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from test_adapters_dns import RESOLVER, replay_fixtures

from vante import llm
from vante.adapters.registry import Registry, load_registry
from vante.agents import dispatcher as dispatcher_module
from vante.agents.checkpoints import open_checkpointer
from vante.agents.dispatcher import LeadDispatcher, LeadDispatchError, LeadHeldError
from vante.agents.specialist import STEP_LIMIT_ERROR, thread_id
from vante.config import AutoApprovePolicy, Config, ModelRole
from vante.progress import Job
from vante.project import init_project, new_investigation
from vante.schema import (
    AdapterInfo,
    Entity,
    EntityRecord,
    EntityType,
    HeaderRecord,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    Scope,
    VanteId,
)
from vante.specialists import Specialist
from vante.store import Actor, AnalystInput, Lead, LeadState, Store
from vante.store import store as store_module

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
def environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry_specialists: None
) -> None:
    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_DNS__RESOLVER", RESOLVER)
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)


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


def dns_transport() -> httpx2.MockTransport:
    return httpx2.MockTransport(replay_fixtures)


def install_model(
    monkeypatch: pytest.MonkeyPatch,
    factory: Callable[[ModelRole, Config, str], Any],
) -> None:
    monkeypatch.setattr(llm, "test_chat_model", factory)
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)


async def create_approved_lead(
    store: Store,
    *,
    specialist: str = "infra-mapper",
    subjects: list[VanteId] | None = None,
    rationale: str = "map seed",
) -> Lead:
    async with store.write() as tx:
        lead = await tx.create_lead(
            "acme",
            specialist=specialist,
            subjects=subjects if subjects is not None else [E1],
            rationale=rationale,
            proposed_by=Actor.ANALYST,
        )
        return await tx.transition_lead(lead.id, LeadState.APPROVED, actor=Actor.ANALYST)


async def test_dispatcher_runs_approved_lead_finishes_atomically_and_proposes_followup(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "vante.toml").write_text('auto_approve = "passive"\n', encoding="utf-8")
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e1"]}),)
            ),
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Mapped example.com."}),)),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    containers = FakeContainerCli(stdout=FOUND_WWW)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=reg,
            containers=containers,
            transport=dns_transport(),
        )
        finished = await dispatcher.run_lead(lead.id)

        assert finished.lead.state is LeadState.DONE
        assert finished.lead.result_summary == "Mapped example.com."
        assert len(finished.lead.runs) == 2

        # The blackboard grouped the new domains and IPs in one auto-approved lead.
        assert len(finished.proposals) == 1
        followup = finished.proposals[0]
        assert followup.specialist == "infra-mapper"
        assert followup.depth == 1
        assert followup.state is LeadState.APPROVED
        followup_values = sorted([(await store.get_entity(eid)).value for eid in followup.subjects])
        assert followup_values == [
            "192.0.2.1",
            "2001:db8::1",
            "mail.example.com",
            "ns1.example.com",
            "ns2.example.com",
            "www.example.com",
        ]

        # Audit log has start, done, proposal and auto-approval entries.
        audit = await store.audit_log("acme")
        lead_actions = [(e.action, e.actor) for e in audit if e.subject == lead.id]
        assert ("lead_running", Actor.SYSTEM) in lead_actions
        assert ("lead_done", Actor.SYSTEM) in lead_actions
        followup_actions = [(e.action, e.actor) for e in audit if e.subject == followup.id]
        assert followup_actions == [
            ("lead_proposed", Actor.BLACKBOARD),
            ("lead_approved", Actor.AUTO_APPROVE),
        ]


async def test_dispatcher_reports_each_step_of_a_job_to_subscribers(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e1"]}),)
            ),
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Partly mapped."}),)),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW, exit_status=2),
            transport=dns_transport(),
        )
        snapshots: list[tuple[Job, ...]] = []
        unsubscribe = dispatcher.progress.subscribe(
            lambda: snapshots.append(dispatcher.progress.jobs())
        )
        finished = await dispatcher.run_lead(lead.id)
        unsubscribe()
        (recent,) = dispatcher.progress.tracked()

    assert snapshots[0][0].started_at is None
    assert snapshots[-1] == ()
    assert (recent.finished_at, recent.error) == (finished.lead.finished_at, None)
    assert recent.proposals == len(finished.proposals) == 1
    assert recent.steps == snapshots[-2][0].steps
    job = snapshots[-2][0]
    assert job.specialist == "infra-mapper"
    assert job.subjects == ("example.com",)
    assert [(step.name, step.failed) for step in job.steps] == [
        ("model_call", False),
        ("run_adapter", False),
        ("dns", False),
        ("model_call", False),
        ("run_adapter", True),
        ("subfinder", True),
        ("model_call", False),
        ("finish", False),
    ]
    assert all(step.finished_at is not None for step in job.steps)
    assert [(s.subjects, s.exit_status, s.egress) for s in job.steps if s.egress is not None] == [
        (("example.com",), 0, "direct"),
        (("example.com",), 2, "direct"),
    ]


async def test_dispatcher_describes_a_job_waiting_for_a_free_slot(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "vante.toml").write_text("[concurrency]\nspecialists = 1\n", encoding="utf-8")
    release = asyncio.Event()

    class BlockingModel(ScriptedChatModel):
        @override
        async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
            await release.wait()
            return await super()._agenerate(*args, **kwargs)

    install_model(
        monkeypatch,
        lambda *_: BlockingModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
        ),
    )
    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        first = await create_approved_lead(store)
        second = await create_approved_lead(store, rationale="look again")
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
        )
        dispatcher.start(first.id)
        dispatcher.start(second.id)
        async with asyncio.timeout(5):
            while not (job := dispatcher.progress.job(second.id)) or not job.specialist:
                await asyncio.sleep(0.01)
            assert job.started_at is None
            assert job.subjects == ("example.com",)
            assert job.rationale == "look again"
            release.set()
            await dispatcher.drain()


async def test_dispatcher_starts_jobs_in_order_however_long_describing_them_takes(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "vante.toml").write_text("[concurrency]\nspecialists = 1\n", encoding="utf-8")
    install_model(
        monkeypatch,
        lambda *_: ScriptedChatModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
        ),
    )
    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        async with store.write() as tx:
            evidence = await tx.record_evidence(AnalystInput("acme", "hosts"))
            hosts = [
                await tx.upsert_entity(
                    Entity(type=EntityType.DOMAIN, value=f"h{n}.example.com"), evidence=evidence
                )
                for n in range(30)
            ]
        first = await create_approved_lead(store, subjects=[host.id for host in hosts])
        second = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
        )
        dispatcher.start(first.id)
        dispatcher.start(second.id)
        finished = await asyncio.wait_for(dispatcher.drain(), 5)

    started = [result.lead.started_at for result in finished]
    assert started[0] is not None
    assert started[1] is not None
    assert started[0] < started[1]


async def test_dispatcher_refuses_non_approved_lead(project: Path) -> None:
    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        async with store.write() as tx:
            proposed = await tx.create_lead(
                "acme",
                specialist="infra-mapper",
                subjects=[E1],
                rationale="not approved",
                proposed_by=Actor.ANALYST,
            )
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
        )
        with pytest.raises(LeadDispatchError, match="proposed"):
            await dispatcher.run_lead(proposed.id)


async def test_dispatcher_fails_lead_on_step_limit_and_still_proposes_discovered_entities(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    containers = FakeContainerCli(stdout=FOUND_WWW)
    capped = Specialist(
        name="infra-mapper",
        description="Capped",
        accepts=frozenset({EntityType.DOMAIN}),
        adapters=("dns", "subfinder"),
        max_steps=1,
        prompt="One step only.",
    )

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=reg,
            containers=containers,
            transport=dns_transport(),
            specialists={"infra-mapper": capped},
        )
        finished = await dispatcher.run_lead(lead.id)

        assert finished.lead.state is LeadState.FAILED
        assert finished.lead.error == STEP_LIMIT_ERROR
        assert len(finished.proposals) == 1
        assert [(await store.get_entity(e)).value for e in finished.proposals[0].subjects] == [
            "www.example.com"
        ]
        audit = await store.audit_log("acme")
        assert any(
            e.subject == lead.id and e.action == "lead_failed" and e.actor is Actor.SYSTEM
            for e in audit
        )


async def test_dispatcher_fails_lead_when_model_gives_up_on_adapter_failure(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
            ScriptedTurn(content="subfinder crashed; giving up"),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    containers = FakeContainerCli(stderr=b"boom\n", exit_status=2)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=containers,
            transport=dns_transport(),
        )
        finished = await dispatcher.run_lead(lead.id)

        assert finished.lead.state is LeadState.FAILED
        assert finished.lead.error == "subfinder crashed; giving up"
        audit = await store.audit_log("acme")
        assert any(e.subject == lead.id and e.action == "lead_failed" for e in audit)


async def test_dispatcher_fails_lead_with_pull_hint_when_no_adapters_are_startable(
    project: Path,
) -> None:
    reg = fixture_registry()
    containers = FakeContainerCli(stdout=FOUND_WWW, missing_images={SUBFINDER_IMAGE})
    subfinder_only = Specialist(
        name="subfinder-only",
        description="Only subfinder",
        accepts=frozenset({EntityType.DOMAIN}),
        adapters=("subfinder",),
        prompt="Run subfinder.",
    )

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_approved_lead(store, specialist="subfinder-only")
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=reg,
            containers=containers,
            transport=dns_transport(),
            specialists={"subfinder-only": subfinder_only},
        )
        finished = await dispatcher.run_lead(lead.id)

        assert finished.lead.state is LeadState.FAILED
        assert finished.lead.error is not None
        assert "vante tools pull subfinder" in finished.lead.error


async def test_dispatcher_cancellation_kills_container_and_returns_lead_to_approved_with_audit(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    containers = FakeContainerCli(stdout=FOUND_WWW, hangs=True)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=containers,
            transport=dns_transport(),
        )
        task = dispatcher.start(lead.id)
        while not containers.runs and not task.done():
            await asyncio.sleep(0.01)
        assert not task.done()
        assert (await store.get_lead(lead.id)).state is LeadState.RUNNING

        cancelled = await dispatcher.cancel(lead.id)

        assert cancelled is True
        assert len(containers.kills) == 1
        updated = await store.get_lead(lead.id)
        assert updated.state is LeadState.APPROVED
        assert updated.started_at is None

        audit = await store.audit_log("acme")
        cancel_entries = [
            e
            for e in audit
            if e.subject == lead.id
            and e.action == "lead_approved"
            and e.details.get("from") == "running"
        ]
        assert len(cancel_entries) == 1
        assert cancel_entries[0].actor is Actor.SYSTEM
        assert cancel_entries[0].details.get("reason") == "cancelled"


async def test_interrupted_lead_resumes_thread_while_retried_failed_lead_starts_fresh(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = fixture_registry()

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        # --- Part A: Interrupted lead resumes its thread with no dangling tool calls ---
        lead_a = await create_approved_lead(store, rationale="interrupt me")
        model_a1 = ScriptedChatModel(
            script=[
                ScriptedTurn(tool_calls=(ScriptedCall("find_entities", {}),)),
                ScriptedTurn(
                    tool_calls=(
                        ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                    )
                ),
            ]
        )
        install_model(monkeypatch, lambda *_: model_a1)
        hanging = FakeContainerCli(stdout=FOUND_WWW, hangs=True)
        dispatcher_a1 = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=reg,
            containers=hanging,
            transport=dns_transport(),
        )
        task = dispatcher_a1.start(lead_a.id)
        while not hanging.runs and not task.done():
            await asyncio.sleep(0.01)
        await dispatcher_a1.cancel(lead_a.id)
        assert (await store.get_lead(lead_a.id)).state is LeadState.APPROVED

        model_a2 = ScriptedChatModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Resumed OK."}),))]
        )
        install_model(monkeypatch, lambda *_: model_a2)
        dispatcher_a2 = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=reg,
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
        )
        finished_a = await dispatcher_a2.run_lead(lead_a.id)
        assert finished_a.lead.state is LeadState.DONE
        resumed_msgs = model_a2.calls[0].messages
        assert any(isinstance(m, ToolMessage) and m.name == "find_entities" for m in resumed_msgs)
        answered = {m.tool_call_id for m in resumed_msgs if isinstance(m, ToolMessage)}
        for msg in resumed_msgs:
            if isinstance(msg, AIMessage):
                for tc in msg.tool_calls:
                    assert tc["id"] in answered

        # --- Part B: Retried failed lead deletes its thread and starts fresh ---
        lead_b = await create_approved_lead(store, rationale="fail then retry")
        model_b1 = ScriptedChatModel(
            script=[
                ScriptedTurn(tool_calls=(ScriptedCall("find_entities", {}),)),
                ScriptedTurn(content="failed on attempt 1"),
            ]
        )
        install_model(monkeypatch, lambda *_: model_b1)
        dispatcher_b = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=reg,
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
        )
        failed_b = await dispatcher_b.run_lead(lead_b.id)
        assert failed_b.lead.state is LeadState.FAILED
        assert (
            await checkpointer.aget_tuple({"configurable": {"thread_id": thread_id(lead_b.id)}})
            is not None
        )

        # Re-approve failed lead -> must delete old thread and start fresh!
        async with store.write() as tx:
            await tx.transition_lead(lead_b.id, LeadState.APPROVED, actor=Actor.ANALYST)

        model_b2 = ScriptedChatModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Fresh retry."}),))]
        )
        install_model(monkeypatch, lambda *_: model_b2)
        retried_b = await dispatcher_b.run_lead(lead_b.id)

        assert retried_b.lead.state is LeadState.DONE
        assert retried_b.lead.result_summary == "Fresh retry."
        # No messages from attempt 1 (no find_entities ToolMessage, no attempt 1 AIMessage)!
        retry_msgs = model_b2.calls[0].messages
        assert not any(isinstance(m, (AIMessage, ToolMessage)) for m in retry_msgs)


async def test_dispatcher_caps_concurrent_specialists_at_concurrency_specialists(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "vante.toml").write_text("[concurrency]\nspecialists = 2\n", encoding="utf-8")

    active = 0
    peak = 0
    two_active = asyncio.Event()
    release = asyncio.Event()

    class BlockingScriptedModel(ScriptedChatModel):
        @override
        async def _agenerate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> Any:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 2:
                two_active.set()
            try:
                await release.wait()
                return self._next_result(messages, kwargs)
            finally:
                active -= 1

    install_model(
        monkeypatch,
        lambda *_: BlockingScriptedModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
        ),
    )

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        leads = [await create_approved_lead(store, rationale=f"lead {i}") for i in range(5)]
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
        )
        tasks = await dispatcher.dispatch_approved("acme")
        assert len(tasks) == 5

        await asyncio.wait_for(two_active.wait(), timeout=2.0)
        await asyncio.sleep(0.03)
        assert active == 2
        assert peak == 2
        running_in_store = await store.list_leads("acme", state=LeadState.RUNNING)
        assert len(running_in_store) == 2

        release.set()
        results = await dispatcher.drain()

        assert len(results) == 5
        assert all(r.lead.state is LeadState.DONE for r in results)
        assert peak == 2
        assert {r.lead.id for r in results} == {lead.id for lead in leads}


async def test_dispatcher_caps_concurrent_containers_across_concurrent_specialists(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "vante.toml").write_text(
        "[concurrency]\nspecialists = 4\ncontainers = 2\n", encoding="utf-8"
    )

    active_containers = 0
    peak_containers = 0
    two_containers = asyncio.Event()
    release_containers = asyncio.Event()

    class TrackingCli(FakeContainerCli):
        @override
        async def run(self, args: Any, *, stdin: bytes, env: Any = None) -> Any:
            nonlocal active_containers, peak_containers
            active_containers += 1
            peak_containers = max(peak_containers, active_containers)
            if active_containers == 2:
                two_containers.set()
            try:
                await release_containers.wait()
                return await super().run(args, stdin=stdin, env=env)
            finally:
                active_containers -= 1

    install_model(
        monkeypatch,
        lambda *_: ScriptedChatModel(
            script=[
                ScriptedTurn(
                    tool_calls=(
                        ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                    )
                ),
                ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),)),
            ]
        ),
    )
    containers = TrackingCli(stdout=FOUND_WWW)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        async with store.write() as tx:
            ev = await tx.record_evidence(AnalystInput(investigation="acme", description="extra"))
            await tx.upsert_entity(Entity(type=EntityType.DOMAIN, value="a.test"), evidence=ev)
        for i in range(4):
            await create_approved_lead(store, rationale=f"container lead {i}")

        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=containers,
            transport=dns_transport(),
        )
        await dispatcher.dispatch_approved("acme")

        await asyncio.wait_for(two_containers.wait(), timeout=2.0)
        await asyncio.sleep(0.03)
        # All 4 specialists are running, while at most 2 containers are active!
        assert len(await store.list_leads("acme", state=LeadState.RUNNING)) == 4
        assert active_containers == 2
        assert peak_containers == 2

        release_containers.set()
        results = await dispatcher.drain()

        assert len(results) == 4
        assert all(r.lead.state is LeadState.DONE for r in results)
        assert peak_containers == 2
        assert len(containers.runs) == 4


async def test_cancelling_a_lead_while_it_finishes_returns_it_to_approved(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_model(
        monkeypatch,
        lambda *_: ScriptedChatModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
        ),
    )
    finishing = asyncio.Event()

    async def finish_lead_waiting_for_the_write_lock(*_args: Any, **_kwargs: Any) -> Any:
        finishing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(dispatcher_module, "finish_lead", finish_lead_waiting_for_the_write_lock)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
        )
        dispatcher.start(lead.id)
        await asyncio.wait_for(finishing.wait(), timeout=2.0)

        assert await dispatcher.cancel(lead.id) is True

        assert (await store.get_lead(lead.id)).state is LeadState.APPROVED


@pytest.mark.parametrize(
    ("committing", "expected"),
    [(LeadState.RUNNING, LeadState.APPROVED), (LeadState.DONE, LeadState.DONE)],
)
async def test_cancellation_respects_the_in_flight_commit(
    project: Path, monkeypatch: pytest.MonkeyPatch, committing: LeadState, expected: LeadState
) -> None:
    # Only the writer thread can pause exactly between the state update and its commit.
    # This reproduces the race in #161 without relying on scheduling or sleeps.
    finish = ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Nothing new."}),))
    install_model(monkeypatch, lambda *_: ScriptedChatModel(script=[finish]))
    loop = asyncio.get_running_loop()
    commit_started = asyncio.Event()
    land_commit = threading.Event()
    real_commit = store_module._commit

    def hold_commit(conn: sqlite3.Connection) -> None:
        if conn.execute("SELECT 1 FROM leads WHERE state = ?", (committing.value,)).fetchone():
            loop.call_soon_threadsafe(commit_started.set)
            land_commit.wait(timeout=5.0)
        real_commit(conn)

    monkeypatch.setattr(store_module, "_commit", hold_commit)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
        )
        dispatcher.start(lead.id)
        await asyncio.wait_for(commit_started.wait(), timeout=2.0)

        # The commit lands once the reset has looked: after a read on the reader connection,
        # or as soon as a write is queued behind it on the writer.
        real_get_lead, real_write = store.get_lead, store.write

        async def get_lead_then_land(lead_id: VanteId) -> Lead:
            try:
                return await real_get_lead(lead_id)
            finally:
                land_commit.set()

        def land_then_write() -> Any:
            land_commit.set()
            return real_write()

        monkeypatch.setattr(store, "get_lead", get_lead_then_land)
        monkeypatch.setattr(store, "write", land_then_write)

        assert await dispatcher.cancel(lead.id) is True

        async with store.write():
            pass  # Anything still queued on the writer has landed.
        assert (await real_get_lead(lead.id)).state is expected
        resets = [
            e
            for e in await store.audit_log("acme")
            if e.subject == lead.id and e.details.get("reason") == "cancelled"
        ]
        if expected is LeadState.APPROVED:
            assert [entry.actor for entry in resets] == [Actor.SYSTEM]
        else:
            assert resets == []


async def test_a_failing_finish_returns_the_lead_to_approved_and_propagates(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_model(
        monkeypatch,
        lambda *_: ScriptedChatModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
        ),
    )

    async def failing_finish_lead(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("disk full")

    monkeypatch.setattr(dispatcher_module, "finish_lead", failing_finish_lead)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
        )

        with pytest.raises(RuntimeError, match="disk full"):
            await dispatcher.run_lead(lead.id)

        assert (await store.get_lead(lead.id)).state is LeadState.APPROVED


async def test_cancelling_while_the_usage_row_waits_for_the_write_lock_still_records_it(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_answered = asyncio.Event()
    lock_held = asyncio.Event()
    release_lock = asyncio.Event()

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:

        async def hold_write_lock() -> None:
            async with store.write():
                lock_held.set()
                await release_lock.wait()

        class LockHoldingModel(ScriptedChatModel):
            @override
            async def _agenerate(
                self,
                messages: list[BaseMessage],
                stop: list[str] | None = None,
                run_manager: Any = None,
                **kwargs: Any,
            ) -> Any:
                holder = asyncio.get_running_loop().create_task(hold_write_lock())
                holders.append(holder)
                await lock_held.wait()
                model_answered.set()
                return self._next_result(messages, kwargs)

        holders: list[asyncio.Task[None]] = []
        install_model(
            monkeypatch,
            lambda *_: LockHoldingModel(
                script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
            ),
        )
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
        )
        task = dispatcher.start(lead.id)
        await asyncio.wait_for(model_answered.wait(), timeout=2.0)
        await asyncio.sleep(0.03)

        task.cancel()
        await asyncio.sleep(0.01)
        release_lock.set()
        await asyncio.gather(*holders)
        with pytest.raises(asyncio.CancelledError):
            await task

        usage = await store.list_usage("acme")
        assert [row.lead for row in usage] == [lead.id]
        assert (await store.get_lead(lead.id)).state is LeadState.APPROVED


async def test_a_lead_restarted_before_the_old_task_is_reaped_stays_tracked(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()

    class BlockingScriptedModel(ScriptedChatModel):
        @override
        async def _agenerate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> Any:
            await release.wait()
            return self._next_result(messages, kwargs)

    install_model(
        monkeypatch,
        lambda *_: BlockingScriptedModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
        ),
    )

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
        )
        old = dispatcher.start(lead.id)
        await asyncio.sleep(0.03)
        old.cancel()
        while not old.done():
            await asyncio.sleep(0)
        # The old task is done, but its done-callback hasn't run yet.
        new = dispatcher.start(lead.id)
        assert new is not old
        await asyncio.sleep(0)

        assert dispatcher.active_leads() == (lead.id,)
        release.set()
        await new


async def test_dispatcher_reads_session_auto_approve_policy_without_changing_config(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Found www."}),)),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    policy = AutoApprovePolicy.OFF

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
            auto_approve=lambda: policy,
        )
        policy = AutoApprovePolicy.PASSIVE
        finished = await dispatcher.run_lead(lead.id)

        assert len(finished.proposals) == 1
        assert finished.proposals[0].state is LeadState.APPROVED
        assert 'auto_approve = "passive"' not in (project / "vante.toml").read_text(
            encoding="utf-8"
        )


async def test_cancel_returns_false_instead_of_reraising_task_exception(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    errors: list[tuple[VanteId, BaseException]] = []

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            transport=dns_transport(),
            on_error=lambda lid, exc: errors.append((lid, exc)),
        )

        async def _failing_run(_lead_id: VanteId) -> Any:
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                raise RuntimeError("cleanup exploded") from None

        monkeypatch.setattr(dispatcher, "_run_one", _failing_run)
        dispatcher.start(lead.id)
        await asyncio.wait_for(started.wait(), timeout=2.0)

        assert await dispatcher.cancel(lead.id) is False
        await asyncio.sleep(0)

    assert len(errors) == 1
    assert errors[0][0] == lead.id
    assert "cleanup exploded" in str(errors[0][1])


async def test_on_error_retrieves_background_failure_outside_specialist(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
    )
    install_model(monkeypatch, lambda *_: fake)
    errors: list[tuple[VanteId, BaseException]] = []
    error_seen = asyncio.Event()

    def _failing_on_finish(_finished: Any) -> None:
        raise RuntimeError("callback blew up")

    def _on_error(lead_id: VanteId, exc: BaseException) -> None:
        errors.append((lead_id, exc))
        error_seen.set()

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            transport=dns_transport(),
            on_finish=_failing_on_finish,
            on_error=_on_error,
        )
        task = dispatcher.start(lead.id)
        await asyncio.wait_for(error_seen.wait(), timeout=5.0)
        assert task.done()

    assert len(errors) == 1
    assert errors[0][0] == lead.id
    assert "callback blew up" in str(errors[0][1])


async def test_concurrent_leads_share_one_decline_and_fail_with_pull_hint(project: Path) -> None:
    containers = FakeContainerCli(missing_images={SUBFINDER_IMAGE})
    specialist = Specialist(
        name="subfinder-only",
        description="Only subfinder",
        accepts=frozenset({EntityType.DOMAIN}),
        adapters=("subfinder",),
        prompt="Run subfinder.",
    )
    questions: list[str] = []

    async def decline(name: str) -> bool:
        questions.append(name)
        await asyncio.sleep(0)
        return False

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        leads = [await create_approved_lead(store, specialist=specialist.name) for _ in range(2)]
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=containers,
            specialists={specialist.name: specialist},
            confirm_pull=decline,
        )
        results = await asyncio.gather(*(dispatcher.run_lead(lead.id) for lead in leads))
        assert questions == ["subfinder"]
        assert not containers.pulls
        for result in results:
            assert result.lead.state is LeadState.FAILED
            assert "vante tools pull subfinder" in (result.lead.error or "")


async def test_failed_pull_finishes_lead_with_retry_hint(project: Path) -> None:
    containers = FakeContainerCli(
        missing_images={SUBFINDER_IMAGE}, pull_errors={SUBFINDER_IMAGE: "registry offline"}
    )

    async def accept(name: str) -> bool:
        return True

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=containers,
            confirm_pull=accept,
        )
        result = await dispatcher.run_lead(lead.id)
        assert result.lead.state is LeadState.FAILED
        assert "registry offline" in (result.lead.error or "")
        assert "vante tools pull subfinder" in (result.lead.error or "")


async def test_finishing_lead_cannot_propose_a_specialist_declined_while_it_ran(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dns_started = asyncio.Event()
    release = asyncio.Event()

    async def delayed_dns(request: httpx2.Request) -> httpx2.Response:
        dns_started.set()
        await release.wait()
        return replay_fixtures(request)

    async def decline(name: str) -> bool:
        assert name == "subfinder"
        return False

    specialists = {
        name: Specialist(
            name=name,
            description=name,
            accepts=frozenset({EntityType.DOMAIN}),
            adapters=(adapter,),
            prompt="Map domains.",
        )
        for name, adapter in (("dns-only", "dns"), ("subfinder-only", "subfinder"))
    }
    model = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e1"]}),)
            ),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Mapped."}),)),
        ]
    )
    install_model(monkeypatch, lambda *_: model)
    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        first = await create_approved_lead(store, specialist="dns-only")
        second = await create_approved_lead(store, specialist="subfinder-only")
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=FakeContainerCli(missing_images={SUBFINDER_IMAGE}),
            specialists=specialists,
            confirm_pull=decline,
            transport=httpx2.MockTransport(delayed_dns),
            auto_approve=lambda: AutoApprovePolicy.PASSIVE,
        )
        running = dispatcher.start(first.id)
        try:
            await asyncio.wait_for(dns_started.wait(), timeout=3)
            declined = await dispatcher.run_lead(second.id)
            assert declined.lead.state is LeadState.FAILED
        finally:
            release.set()
        finished = await running
        assert finished.lead.state is LeadState.DONE
        assert [(p.specialist, p.state) for p in finished.proposals] == [
            ("dns-only", LeadState.APPROVED)
        ]


def allow_active(project: Path, allowed: bool) -> None:
    (project / "investigations" / "acme" / "vante.toml").write_text(
        f"allow_active = {str(allowed).lower()}\n"
    )


def refusing_transport(requests: list[httpx2.Request]) -> httpx2.MockTransport:
    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(500)

    return httpx2.MockTransport(handle)


async def approve(store: Store, lead: Lead) -> Lead:
    async with store.write() as tx:
        return await tx.transition_lead(lead.id, LeadState.APPROVED, actor=Actor.ANALYST)


@pytest.mark.parametrize(
    ("lead_scope", "allowed", "reason"),
    [
        # Approved while the investigation permitted active scope; resumed after it stopped.
        (Scope.ACTIVE, False, "allow_active = true"),
        # Approved as passive; the specialist gained an active adapter since.
        (Scope.PASSIVE, True, "widened"),
    ],
)
async def test_a_lead_outside_its_scope_is_held_for_review_before_any_call(
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lead_scope: Scope,
    allowed: bool,
    reason: str,
) -> None:
    fake = ScriptedChatModel(script=[])
    install_model(monkeypatch, lambda *_: fake)
    allow_active(project, allowed)
    containers = FakeContainerCli(stdout=FOUND_WWW, missing_images={SUBFINDER_IMAGE})
    asked: list[str] = []
    requests: list[httpx2.Request] = []

    async def confirm_pull(name: str) -> bool:
        asked.append(name)
        return True

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        async with store.write() as tx:
            lead = await tx.create_lead(
                "acme",
                specialist="infra-mapper",
                subjects=[E1],
                rationale="map seed",
                scope=lead_scope,
                proposed_by=Actor.ANALYST,
            )
        lead = await approve(store, lead)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            # Simulate a session opened before permission was revoked on disk.
            config=Config(allow_active=True) if not allowed else None,
            registry=active_subfinder_registry(tmp_path),
            containers=containers,
            transport=refusing_transport(requests),
            confirm_pull=confirm_pull,
        )

        with pytest.raises(LeadHeldError, match=reason):
            await dispatcher.run_lead(lead.id)

        held = await store.get_lead(lead.id)
        log = await store.audit_log("acme")

    assert held.state is LeadState.PROPOSED
    assert held.scope is (Scope.ACTIVE if allowed else Scope.PASSIVE)
    assert (log[-1].actor, log[-1].action) == (Actor.SYSTEM, "lead_held")
    assert reason in str(log[-1].details["reason"])
    assert fake.calls == []
    assert containers.runs == []
    assert containers.pulls == []
    assert asked == []
    assert requests == []


async def test_an_active_lead_runs_when_permitted_and_on_approves_its_active_follow_ups(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Found www."}),)),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    allow_active(project, True)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        async with store.write() as tx:
            lead = await tx.create_lead(
                "acme",
                specialist="infra-mapper",
                subjects=[E1],
                rationale="map seed",
                scope=Scope.ACTIVE,
                proposed_by=Actor.ANALYST,
            )
        lead = await approve(store, lead)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=active_subfinder_registry(tmp_path),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
            auto_approve=lambda: AutoApprovePolicy.ON,
        )
        finished = await dispatcher.run_lead(lead.id)

    assert finished.lead.state is LeadState.DONE
    (follow_up,) = finished.proposals
    assert follow_up.scope is Scope.ACTIVE
    assert follow_up.state is LeadState.APPROVED


async def test_a_passive_lead_never_requests_a_pull_for_an_excluded_active_adapter(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
    )
    install_model(monkeypatch, lambda *_: fake)
    asked = []

    async def confirm(name: str) -> bool:
        asked.append(name)
        return False

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            registry=active_subfinder_registry(tmp_path),
            containers=FakeContainerCli(missing_images={SUBFINDER_IMAGE}),
            confirm_pull=confirm,
        )
        finished = await dispatcher.run_lead(lead.id)
    assert finished.lead.state is LeadState.DONE
    assert asked == []


async def test_dispatch_holds_a_passive_url_lead_when_its_host_becomes_a_subject_host(
    project: Path, tmp_path: Path
) -> None:
    registry, reader = per_host_reader(tmp_path)
    allow_active(project, True)
    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        async with store.write() as tx:
            evidence = await tx.record_evidence(AnalystInput("acme", "pages"))
            url = await tx.upsert_entity(
                Entity(type=EntityType.URL, value="https://www.news.org/"), evidence=evidence
            )
        lead = await create_approved_lead(store, specialist="reader", subjects=[url.id])
        async with store.write() as tx:
            await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="news.org"), evidence=evidence
            )
        containers = FakeContainerCli()
        dispatcher = LeadDispatcher(
            project=project,
            store=store,
            checkpointer=checkpointer,
            specialists={"reader": reader},
            registry=registry,
            containers=containers,
        )
        with pytest.raises(LeadHeldError, match=r"news\.org is a subject host"):
            await dispatcher.run_lead(lead.id)
        held = await store.get_lead(lead.id)
    assert (held.state, held.scope) == (LeadState.PROPOSED, Scope.ACTIVE)
    assert not containers.runs
