"""`/auto` and `/run`."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import (
    E1,
    FOUND_WWW,
    SUBFINDER_IMAGE,
    fixture_registry,
)
from fake_terminal import PanelOutput, PullAnswer, Script, capture_console
from session_support import set_event, setup_project

from vante.agents import Surroundings
from vante.config import ModelRole
from vante.project import (
    INVESTIGATIONS_DIR,
)
from vante.schema import (
    EntityType,
    VanteId,
)
from vante.session import SessionHost, run_session
from vante.specialists import Specialist
from vante.store import Actor, LeadState, Store

pytestmark = pytest.mark.usefixtures("session_environment")


async def test_auto_passive_changes_session_policy_only_audits_and_dispatches_auto_approved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    project_toml_before = (project / "vante.toml").read_text(encoding="utf-8")
    inv_toml_before = (project / INVESTIGATIONS_DIR / "acme" / "vante.toml").read_text(
        encoding="utf-8"
    )

    scripts = iter(
        [
            ScriptedChatModel(
                script=[
                    ScriptedTurn(
                        tool_calls=(
                            ScriptedCall(
                                "run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}
                            ),
                        )
                    ),
                    ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Found www."}),)),
                ]
            ),
            ScriptedChatModel(
                script=[
                    ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Checked www."}),)),
                ]
            ),
        ]
    )
    agent = ScriptedChatModel(script=["Found www.", "First brief.", "Checked www.", "Done."])
    install_model(monkeypatch, lambda role, *_: agent if role is ModelRole.LEAD else next(scripts))

    finished_leads: list[VanteId] = []
    two_done = asyncio.Event()

    async def on_finish(_session: Any, finished: Any) -> None:
        finished_leads.append(finished.lead.id)
        if len(finished_leads) == 2:
            two_done.set()

    console, buf = capture_console()
    pipe = Script()
    session_task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
            host=SessionHost(driver=pipe.drive(PanelOutput(), console), on_lead_finished=on_finish),
        )
    )
    # /auto passive must not revisit existing proposed l1; we approve l1 manually,
    # and l2 proposed by l1's findings is auto-approved and runs automatically!
    pipe.send_text("/auto\n/auto passive\n/auto bogus\n/leads proposed\n/approve l1\n")
    await asyncio.wait_for(two_done.wait(), timeout=5.0)
    pipe.send_text("/quit\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "Auto-approve policy: off" in out
    assert "Auto-approve policy set to passive" in out
    assert "bogus" in out
    assert finished_leads == [VanteId.parse("l1"), VanteId.parse("l2")]

    # Config files were NOT rewritten.
    assert (project / "vante.toml").read_text(encoding="utf-8") == project_toml_before
    assert (project / INVESTIGATIONS_DIR / "acme" / "vante.toml").read_text(
        encoding="utf-8"
    ) == inv_toml_before

    async with await Store.open(project) as store:
        audit = await store.audit_log("acme")
        assert any(
            e.action == "auto_approve_changed"
            and e.actor is Actor.ANALYST
            and e.details.get("from") == "off"
            and e.details.get("to") == "passive"
            for e in audit
        )

    # Opening a fresh session starts back at off.
    console2, buf2 = capture_console()
    pipe2 = Script()
    pipe2.send_text("/auto\n/quit\n")
    await run_session(
        project,
        "acme",
        surroundings=Surroundings(
            registry=fixture_registry(), containers=FakeContainerCli(), transport=dns_transport()
        ),
        host=SessionHost(driver=pipe2.drive(PanelOutput(), console2)),
    )
    assert "Auto-approve policy: off" in buf2.getvalue()


async def test_run_creates_approved_lead_proposed_by_analyst_and_validates_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path, seeds=["domain:example.com", "email:jane@acme.com"])
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Manual run done."}),)),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    finished_event = asyncio.Event()
    console, buf = capture_console()

    pipe = Script()
    session_task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(),
                transport=dns_transport(),
            ),
            host=SessionHost(
                driver=pipe.drive(PanelOutput(), console),
                on_lead_finished=lambda _s, _f: set_event(finished_event),
            ),
        )
    )
    # Try invalid specialist, wrong entity type (e2 is email), then valid /run.
    pipe.send_text("/run nope e1\n/run infra-mapper e2\n/run infra-mapper e1\n")
    await asyncio.wait_for(finished_event.wait(), timeout=5.0)
    pipe.send_text("/quit\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "nope" in out
    assert "e2" in out
    assert "l2" in out

    async with await Store.open(project) as store:
        lead = await store.get_lead(VanteId.parse("l2"))
        assert lead.specialist == "infra-mapper"
        assert lead.subjects == (E1,)
        assert lead.proposed_by is Actor.ANALYST
        assert lead.state is LeadState.DONE
        assert lead.result_summary == "Manual run done."

        audit = await store.audit_log("acme")
        actions = [(e.action, e.actor) for e in audit if e.subject == lead.id]
        assert ("lead_proposed", Actor.ANALYST) in actions
        assert ("lead_approved", Actor.ANALYST) in actions


async def test_run_takes_the_same_lists_and_ranges_as_the_other_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    async with await Store.open(project) as store, store.write() as tx:
        from vante.schema import Entity
        from vante.store import AnalystInput

        ev = await tx.record_evidence(AnalystInput("acme", "observed domains"))
        added = [
            await tx.upsert_entity(Entity(type=EntityType.DOMAIN, value=value), evidence=ev)
            for value in ("a.example", "b.example", "c.example")
        ]
        first = added[0].id.number
    fake = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
    )
    install_model(monkeypatch, lambda *_: fake)
    finished = asyncio.Event()
    console, buf = capture_console()

    pipe = Script()
    session_task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(),
                transport=dns_transport(),
            ),
            host=SessionHost(
                driver=pipe.drive(PanelOutput(), console),
                on_lead_finished=lambda _s, _f: set_event(finished),
            ),
        )
    )
    pipe.send_text("/run infra-mapper e1-l3\n/run infra-mapper e3-e1\n/run infra-mapper ,\n")
    pipe.send_text(f"/run infra-mapper e{first + 1}-e{first + 2} e1,e{first} e1\n")
    await asyncio.wait_for(finished.wait(), timeout=5.0)
    pipe.send_text("/quit\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "'l3' is not an entity ID; entity IDs look like e42" in out
    assert "invalid entity range 'e3-e1': e3 is greater than e1" in out
    assert "expected at least one entity ID, e.g. e1 or e3-e7" in out
    async with await Store.open(project) as store:
        manual = [
            lead for lead in await store.list_leads("acme") if lead.proposed_by is Actor.ANALYST
        ]
    assert [[s.number for s in lead.subjects] for lead in manual] == [
        [first + 1, first + 2, 1, first]
    ]


async def test_auto_keeps_previous_policy_when_audit_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vante.store import Transaction

    project = await setup_project(tmp_path)
    original_append = Transaction.append_audit

    async def failing_audit(
        self: Transaction, investigation: str | None = None, *, action: str, **entry: Any
    ) -> Any:
        if action == "auto_approve_changed":
            raise RuntimeError("audit disk full")
        return await original_append(self, investigation, action=action, **entry)

    monkeypatch.setattr(Transaction, "append_audit", failing_audit)
    console, buf = capture_console()

    pipe = Script()
    pipe.send_text("/auto passive\n/auto\n/quit\n")
    await run_session(
        project,
        "acme",
        surroundings=Surroundings(
            registry=fixture_registry(), containers=FakeContainerCli(), transport=dns_transport()
        ),
        host=SessionHost(driver=pipe.drive(PanelOutput(), console)),
    )

    out = buf.getvalue()
    assert "error: audit disk full" in out
    assert "Auto-approve policy: off (this session)" in out


async def test_run_rechecks_a_declined_specialists_only_image_after_external_pull(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = FakeContainerCli(missing_images={SUBFINDER_IMAGE}, stdout=FOUND_WWW)
    project = await setup_project(tmp_path, containers=cli)
    specialist = Specialist(
        name="infra-mapper",
        description="Only subfinder",
        accepts=frozenset({EntityType.DOMAIN}),
        adapters=("subfinder",),
        prompt="Map domains.",
    )
    install_model(
        monkeypatch,
        lambda *_: ScriptedChatModel(
            script=[
                ScriptedTurn(
                    tool_calls=(
                        ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                    )
                ),
                ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Mapped."}),)),
            ]
        ),
    )
    console, buf = capture_console()
    pipe = Script()

    async def run_twice(session: Any, text: str) -> None:
        await session.handle_line("/approve l1")
        await session.dispatcher.drain()
        cli.missing_images.clear()
        await session.handle_line("/run infra-mapper e1")
        await session.dispatcher.drain()
        pipe.send_text("/quit\n")

    pipe.send_text("start\n")
    await asyncio.wait_for(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(
                registry=fixture_registry(),
                specialists={specialist.name: specialist},
                containers=cli,
            ),
            host=SessionHost(
                driver=pipe.drive(PullAnswer(pipe.send_text, "n"), console), on_chat=run_twice
            ),
        ),
        timeout=5,
    )

    assert "vante tools pull subfinder" in buf.getvalue()
    assert "⎿ Lead l2 (infra-mapper) done · 1 proposal" in buf.getvalue()
    assert len(cli.runs) == 1
    assert not cli.pulls
