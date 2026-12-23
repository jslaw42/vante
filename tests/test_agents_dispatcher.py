"""The lead dispatcher (`vante.agents.dispatcher`): a job from start to report or error."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from dispatcher_support import create_approved_lead
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import (
    E1,
    FOUND_WWW,
    fixture_registry,
)

from vante.agents import DispatchCallbacks, OpenProject, Surroundings, _lead_run
from vante.agents.checkpoints import open_checkpointer
from vante.agents.dispatcher import LeadDispatcher, LeadDispatchError
from vante.agents.specialist import STEP_LIMIT_ERROR
from vante.config import AutoApprovePolicy
from vante.error_log import error_log_path, install_error_log
from vante.progress import Job
from vante.schema import (
    EntityType,
    VanteId,
)
from vante.specialists import Specialist
from vante.store import Actor, LeadState, Store

pytestmark = pytest.mark.usefixtures("session_environment")


async def test_dispatcher_runs_approved_lead_finishes_atomically_and_proposes_followup(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (acme_project / "vante.toml").write_text('auto_approve = "passive"\n', encoding="utf-8")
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

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(registry=reg, containers=containers, transport=dns_transport()),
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
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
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

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(stdout=FOUND_WWW, exit_status=2),
                transport=dns_transport(),
            ),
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


async def test_dispatcher_refuses_non_approved_lead(acme_project: Path) -> None:
    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        async with store.write() as tx:
            proposed = await tx.create_lead(
                "acme",
                specialist="infra-mapper",
                subjects=[E1],
                rationale="not approved",
                proposed_by=Actor.ANALYST,
            )
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
        )
        with pytest.raises(LeadDispatchError, match="proposed"):
            await dispatcher.run_lead(proposed.id)


async def test_dispatcher_fails_lead_on_step_limit_and_still_proposes_discovered_entities(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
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

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=reg,
                specialists={"infra-mapper": capped},
                containers=containers,
                transport=dns_transport(),
            ),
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
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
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

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(), containers=containers, transport=dns_transport()
            ),
        )
        finished = await dispatcher.run_lead(lead.id)

        assert finished.lead.state is LeadState.FAILED
        assert finished.lead.error == "subfinder crashed; giving up"
        audit = await store.audit_log("acme")
        assert any(e.subject == lead.id and e.action == "lead_failed" for e in audit)


async def test_dispatcher_reads_session_auto_approve_policy_without_changing_config(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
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

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
            callbacks=DispatchCallbacks(auto_approve=lambda: policy),
        )
        policy = AutoApprovePolicy.PASSIVE
        finished = await dispatcher.run_lead(lead.id)

        assert len(finished.proposals) == 1
        assert finished.proposals[0].state is LeadState.APPROVED
        assert 'auto_approve = "passive"' not in (acme_project / "vante.toml").read_text(
            encoding="utf-8"
        )


async def test_a_failed_specialist_is_logged_with_its_traceback_and_without_secrets(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api_key = "sk-ant-lead-failure-key-44444"
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", api_key)
    install_error_log()

    async def broken_specialist(*_: object, **__: Any) -> Any:
        raise RuntimeError(f"the specialist broke on {api_key}")

    monkeypatch.setattr(_lead_run, "run_specialist", broken_specialist)
    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(),
                transport=dns_transport(),
            ),
        )
        finished = await dispatcher.run_lead(lead.id)

    assert finished.lead.state is LeadState.FAILED
    log = error_log_path().read_text()
    assert f"specialist failed on lead {lead.id}\nTraceback" in log
    assert "in broken_specialist" in log
    assert "RuntimeError: the specialist broke on [REDACTED:" in log
    assert api_key not in log


async def test_on_error_retrieves_background_failure_outside_specialist(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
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

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(),
                transport=dns_transport(),
            ),
            callbacks=DispatchCallbacks(on_finish=_failing_on_finish, on_error=_on_error),
        )
        task = dispatcher.start(lead.id)
        await asyncio.wait_for(error_seen.wait(), timeout=5.0)
        assert task.done()

    assert len(errors) == 1
    assert errors[0][0] == lead.id
    assert "callback blew up" in str(errors[0][1])
