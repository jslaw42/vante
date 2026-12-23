"""`/entity` and `/seed`."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import (
    E1,
    FOUND_WWW,
    fixture_registry,
)
from fake_terminal import PanelOutput, Script, capture_console
from session_support import HUGE, setup_project

from vante.agents import Surroundings
from vante.config import ModelRole
from vante.project import (
    new_investigation,
)
from vante.schema import (
    EntityType,
    RelationType,
    VanteId,
)
from vante.session import SessionHost, run_session
from vante.store import Actor, AdapterRun, LeadState, Store

pytestmark = pytest.mark.usefixtures("session_environment")


async def test_entity_shows_details_relations_and_evidence(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    async with await Store.open(project) as store, store.write() as tx:
        from vante.schema import Entity
        from vante.store import AnalystInput, Relation

        ev = await tx.record_evidence(AnalystInput("acme", "observed subdomain"))
        www = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="www.example.com"), evidence=ev
        )
        await tx.upsert_relation(
            Relation(type=RelationType.SUBDOMAIN_OF, source=www.id, target=E1), evidence=ev
        )
        looked_up = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
        run = await tx.record_evidence(
            AdapterRun(
                investigation="acme",
                adapter="scanner",
                adapter_version="1.0",
                contract_version="1.2",
                image_digest=None,
                command="scanner lookup",
                started_at=looked_up,
                ended_at=looked_up,
                egress="direct",
                endpoint=None,
                exit_status=0,
            )
        )
        await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="www.example.com", attributes={"ports": [22]}),
            evidence=run,
            snapshot_attributes={"ports", "tags"},
        )

    console, buf = capture_console()
    pipe = Script()
    pipe.send_text(f"/entity e1\n/entity e2\n/entity e99\n/entity e{HUGE}\n/entity l1\n/quit\n")
    await run_session(
        project,
        "acme",
        surroundings=Surroundings(
            registry=fixture_registry(), containers=FakeContainerCli(), transport=dns_transport()
        ),
        host=SessionHost(driver=pipe.drive(PanelOutput(), console)),
    )

    out = buf.getvalue()
    assert "e1" in out
    assert "domain" in out
    assert "e1 (domain): example.com" in out
    assert "subdomain_of" in out
    assert "e2 (domain: www.example.com)" in out
    assert "v1" in out
    assert "seed" in out
    assert "observed subdomain" in out
    assert "No entity e99." in out
    assert f"No entity e{HUGE}." in out
    assert "ports: [22]" in out
    assert "Observed by scanner at 2026-12-14T09:00:00Z (v3): ports, tags" in out
    assert "not an entity ID" in out


async def test_entity_loads_all_data_before_printing_so_background_output_never_interleaves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    console, buf = capture_console()
    original_evidence_for = Store.evidence_for

    async def slow_evidence_for(self: Store, item: Any) -> list[Any]:
        # Simulate a background lead line arriving while /entity is still awaiting the store.
        console.print("BG_MARKER")
        return await original_evidence_for(self, item)

    monkeypatch.setattr(Store, "evidence_for", slow_evidence_for)

    pipe = Script()
    pipe.send_text("/entity e1\n/quit\n")
    await run_session(
        project,
        "acme",
        surroundings=Surroundings(
            registry=fixture_registry(), containers=FakeContainerCli(), transport=dns_transport()
        ),
        host=SessionHost(driver=pipe.drive(PanelOutput(), console)),
    )

    out = buf.getvalue()
    bg_pos = out.index("BG_MARKER")
    header_pos = out.index("e1 (domain): example.com")
    evidence_pos = out.index("Evidence")
    assert bg_pos < header_pos < evidence_pos


async def test_seed_adds_a_fact_once_per_investigation_under_the_session_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    await new_investigation(project, "beta", [])
    specialist = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Nothing new."}),))]
    )
    agent = ScriptedChatModel(script=["Noted.", "Brief."])
    install_model(monkeypatch, lambda role, *_: agent if role is ModelRole.LEAD else specialist)
    finished = asyncio.Event()

    async def on_finish(_session: Any, _finished: Any) -> None:
        finished.set()

    console, buf = capture_console()
    pipe = Script()
    task = asyncio.create_task(
        run_session(
            project,
            "beta",
            surroundings=Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
            host=SessionHost(driver=pipe.drive(PanelOutput(), console), on_lead_finished=on_finish),
        )
    )
    pipe.send_text(
        "/seed e1\n/seed e1\n/seed domain:EXAMPLE.com\n/seed c1\n/seed v1\n/seed\n\n"
        "/seed person:Jane Doe\n/auto passive\n/seed domain:example.org\n"
    )
    await asyncio.wait_for(finished.wait(), timeout=5.0)
    pipe.send_text("/quit\n")
    await asyncio.wait_for(task, timeout=5.0)

    out = buf.getvalue()
    assert "Seeded e1 (domain: example.com)." in out
    assert "Proposed l2 (infra-mapper)" in out
    assert out.count("e1 (domain: example.com) is already a seed of beta; nothing added.") == 2
    assert "no claim c1" in out
    assert "v1 is not an entity ID" in out
    assert "Usage: /seed <type:value|entity-id>" in out
    assert "Seeded e2 (person: Jane Doe)." in out
    assert "Auto-approved l3 (infra-mapper)" in out

    async with await Store.open(project) as store:
        assert [s.value for s in await store.seeds("beta")] == [
            "example.com",
            "Jane Doe",
            "example.org",
        ]
        assert [s.value for s in await store.seeds("acme")] == ["example.com"]
        (example,) = await store.find_entities(EntityType.DOMAIN, "example.com")
        assert len(example.evidence) == 2  # acme's seed and beta's, never the repeats
        beta = await store.list_leads("beta")
        assert [(lead.id, lead.depth) for lead in beta] == [
            (VanteId.parse("l2"), 0),
            (VanteId.parse("l3"), 0),
        ]
        assert beta[0].state is LeadState.PROPOSED
        audit = await store.audit_log("beta")
        assert [e.subject for e in audit if e.action == "seed_added"] == [
            VanteId.parse("e1"),
            VanteId.parse("e2"),
            VanteId.parse("e3"),
        ]
        assert any(
            e.subject == VanteId.parse("l3")
            and e.actor is Actor.AUTO_APPROVE
            and e.details.get("policy") == "passive"
            for e in audit
        )
