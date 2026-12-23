"""Leads the lead dispatcher holds for review, or runs in active scope (ADR-0031, ADR-0033)."""

from pathlib import Path

import httpx2
import pytest
from dispatcher_support import create_approved_lead
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import (
    FOUND_WWW,
    SUBFINDER_IMAGE,
    active_subfinder_registry,
)
from fake_scope import per_host_reader

from vante.agents import DispatchCallbacks, DispatchSettings, OpenProject, Surroundings
from vante.agents.checkpoints import open_checkpointer
from vante.agents.dispatcher import LeadDispatcher, LeadHeldError
from vante.config import AutoApprovePolicy, Config
from vante.schema import (
    Entity,
    EntityType,
    Scope,
)
from vante.store import Actor, AnalystInput, LeadState, Store

pytestmark = pytest.mark.usefixtures("session_environment")


def allow_active(acme_project: Path, allowed: bool) -> None:
    (acme_project / "investigations" / "acme" / "vante.toml").write_text(
        f"allow_active = {str(allowed).lower()}\n"
    )


def refusing_transport(requests: list[httpx2.Request]) -> httpx2.MockTransport:
    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(500)

    return httpx2.MockTransport(handle)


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
    acme_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    lead_scope: Scope,
    allowed: bool,
    reason: str,
) -> None:
    fake = ScriptedChatModel(script=[])
    install_model(monkeypatch, lambda *_: fake)
    allow_active(acme_project, allowed)
    containers = FakeContainerCli(stdout=FOUND_WWW, missing_images={SUBFINDER_IMAGE})
    asked: list[str] = []
    requests: list[httpx2.Request] = []

    async def confirm_pull(name: str) -> bool:
        asked.append(name)
        return True

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await create_approved_lead(store, scope=lead_scope)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=active_subfinder_registry(acme_project),
                containers=containers,
                transport=refusing_transport(requests),
            ),
            settings=DispatchSettings(
                # Simulate a session opened before permission was revoked on disk.
                config=Config(allow_active=True) if not allowed else None
            ),
            callbacks=DispatchCallbacks(confirm_pull=confirm_pull),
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
    acme_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
    allow_active(acme_project, True)

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await create_approved_lead(store, scope=Scope.ACTIVE)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=active_subfinder_registry(tmp_path),
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
            callbacks=DispatchCallbacks(auto_approve=lambda: AutoApprovePolicy.ON),
        )
        finished = await dispatcher.run_lead(lead.id)

    assert finished.lead.state is LeadState.DONE
    (follow_up,) = finished.proposals
    assert follow_up.scope is Scope.ACTIVE
    assert follow_up.state is LeadState.APPROVED


async def test_dispatch_holds_a_passive_url_lead_when_its_host_becomes_a_subject_host(
    acme_project: Path, tmp_path: Path
) -> None:
    registry, reader = per_host_reader(tmp_path)
    allow_active(acme_project, True)
    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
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
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(registry=registry, specialists={"reader": reader}, containers=containers),
        )
        with pytest.raises(LeadHeldError, match=r"news\.org is a subject host"):
            await dispatcher.run_lead(lead.id)
        held = await store.get_lead(lead.id)
    assert (held.state, held.scope) == (LeadState.PROPOSED, Scope.ACTIVE)
    assert not containers.runs
