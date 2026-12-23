"""`/leads`, `/approve` and `/dismiss`, and what the backlog says about a lead's scope."""

import asyncio
from pathlib import Path
from typing import Any, override

import pytest
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import (
    E1,
    FOUND_WWW,
    active_subfinder_registry,
    fixture_registry,
)
from fake_terminal import PanelOutput, Script, capture_console
from session_support import set_event, setup_project

from vante.agents import Surroundings
from vante.config import ModelRole
from vante.progress import JobProgress, job_detail, track_step
from vante.project import (
    INVESTIGATIONS_DIR,
)
from vante.schema import (
    Scope,
    VanteId,
)
from vante.session import SessionHost, run_session
from vante.store import Actor, LeadState, Store

pytestmark = pytest.mark.usefixtures("session_environment")


async def test_scripted_session_leads_approve_runs_in_background_and_proposes_followup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance criterion #1: open -> /leads -> /approve l1 -> runs -> /leads shows done + new."""
    project = await setup_project(tmp_path)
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
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("finish", {"report": "Mapped example.com and found www."}),
                )
            ),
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
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
            host=SessionHost(
                driver=pipe.drive(PanelOutput(), console),
                on_lead_finished=lambda _s, _f: set_event(finished_event),
            ),
        )
    )
    pipe.send_text("/leads\n/approve l1\n")
    await asyncio.wait_for(finished_event.wait(), timeout=5.0)
    pipe.send_text("/leads\n/leads proposed\n/leads done\n/jobs l1\n/quit\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "l1" in out
    assert "infra-mapper" in out
    assert "passive" in out
    assert "blackboard" in out
    assert "from new seeds" in out
    assert "⎿ Lead l1 (infra-mapper) done · 1 proposal" in out
    lines = out.splitlines()
    done = lines.index("⎿ Lead l1 (infra-mapper) done · 1 proposal")
    assert lines[done + 1].startswith("  Worked for ")
    assert "✻" not in lines[done + 1]
    assert "l2" in out

    assert "l1 · done · infra-mapper" in out
    assert "Subjects: e1 (example.com)" in out
    assert "Elapsed: " in out
    assert "Evidence: 2" in out
    assert "dns · exit 0 · direct" in out
    assert "subfinder · exit 0 · direct" in out

    # Verify /leads after completion shows l1 done and l2 proposed, and audit records analyst.
    async with await Store.open(project) as store:
        leads = await store.list_leads("acme")
        assert [(lead.id, lead.state) for lead in leads] == [
            (VanteId.parse("l1"), LeadState.DONE),
            (VanteId.parse("l2"), LeadState.PROPOSED),
        ]
        # A new attempt retains the previous runs alongside its own live steps.
        progress = JobProgress()
        with progress.running(leads[0], ()), track_step("lookup"):
            detail = await job_detail(store, leads[0], progress)
        assert "lookup · running" in detail
        assert detail.count("dns · exit 0 · direct") == 1
        assert detail.count("subfinder · exit 0 · direct") == 1
        audit = await store.audit_log("acme")
        assert any(
            e.subject == VanteId.parse("l1")
            and e.action == "lead_approved"
            and e.actor is Actor.ANALYST
            for e in audit
        )


async def test_dismiss_accepts_ranges_and_multiple_ids_and_is_audited_as_analyst(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    # Create l2..l6 in acme, plus l7 in another investigation to verify isolation.
    async with await Store.open(project) as store, store.write() as tx:
        await tx.add_investigation("other")
        for i in range(2, 7):
            await tx.create_lead(
                "acme",
                specialist="infra-mapper",
                subjects=[E1],
                rationale=f"proposed lead {i}",
                proposed_by=Actor.LEAD_AGENT,
            )
        await tx.create_lead(
            "other",
            specialist="infra-mapper",
            subjects=[E1],
            rationale="belongs to other investigation",
            proposed_by=Actor.LEAD_AGENT,
        )

    console, buf = capture_console()
    pipe = Script()
    pipe.send_text("/dismiss l1 l3-l5\n/dismiss l7\n/dismiss l5-l3\n/quit\n")
    await run_session(
        project,
        "acme",
        surroundings=Surroundings(
            registry=fixture_registry(), containers=FakeContainerCli(), transport=dns_transport()
        ),
        host=SessionHost(driver=pipe.drive(PanelOutput(), console)),
    )

    out = buf.getvalue()
    assert "Dismissed" in out
    assert "l7" in out
    assert "invalid" in out.lower() or "range" in out.lower()

    async with await Store.open(project) as store:
        states = {str(lead.id): lead.state for lead in await store.list_leads("acme")}
        assert states == {
            "l1": LeadState.DISMISSED,
            "l2": LeadState.PROPOSED,
            "l3": LeadState.DISMISSED,
            "l4": LeadState.DISMISSED,
            "l5": LeadState.DISMISSED,
            "l6": LeadState.PROPOSED,
        }
        # Lead l7 in the other investigation was NOT touched.
        assert (await store.get_lead(VanteId.parse("l7"))).state is LeadState.PROPOSED

        audit = await store.audit_log("acme")
        dismissed_by_analyst = {
            str(e.subject)
            for e in audit
            if e.action == "lead_dismissed" and e.actor is Actor.ANALYST
        }
        assert dismissed_by_analyst == {"l1", "l3", "l4", "l5"}


async def test_leads_filters_failed_retry_and_chat_seam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    async with await Store.open(project) as store, store.write() as tx:
        await tx.transition_lead(VanteId.parse("l1"), LeadState.APPROVED, actor=Actor.ANALYST)
        await tx.transition_lead(VanteId.parse("l1"), LeadState.RUNNING, actor=Actor.SYSTEM)
        await tx.transition_lead(
            VanteId.parse("l1"), LeadState.FAILED, actor=Actor.SYSTEM, error="transient error"
        )

    fake = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Retry succeeded."}),))]
    )
    agent = ScriptedChatModel(script=["Failed.", "Retry pending.", "Succeeded.", "Complete."])
    install_model(monkeypatch, lambda role, *_: agent if role is ModelRole.LEAD else fake)
    finished = asyncio.Event()
    chats: list[str] = []

    async def capture_chat(_session: Any, message: str) -> None:
        chats.append(message)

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
                on_chat=capture_chat,
                on_lead_finished=lambda _s, _f: set_event(finished),
            ),
        )
    )
    pipe.send_text(
        "/leads proposed\n/leads open\n/leads bogus\n/jobs l1\nwhat happened to l1?\n/approve l1\n"
    )
    await asyncio.wait_for(finished.wait(), timeout=5.0)
    pipe.send_text("/leads done\n/quit\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "No proposed leads." in out
    assert "Unknown lead state 'bogus'" in out
    assert "Error: transient error" in out
    assert chats == ["what happened to l1?"]
    assert "Lead l1 (infra-mapper) done." in out

    async with await Store.open(project) as store:
        lead = await store.get_lead(VanteId.parse("l1"))
        assert lead.state is LeadState.DONE
        assert lead.result_summary == "Retry succeeded."


async def test_dismiss_does_not_kill_lead_that_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    container_started = asyncio.Event()

    class NotifyingCli(FakeContainerCli):
        @override
        async def run(self, args: Any, *, stdin: bytes, env: Any = None) -> Any:
            proc = await super().run(args, stdin=stdin, env=env)
            container_started.set()
            return proc

    containers = NotifyingCli(hangs=True)
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Never reached."}),)),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    console, buf = capture_console()

    pipe = Script()
    session_task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(
                registry=fixture_registry(), containers=containers, transport=dns_transport()
            ),
            host=SessionHost(driver=pipe.drive(PanelOutput(), console)),
        )
    )
    pipe.send_text("/approve l1\n")
    await asyncio.wait_for(container_started.wait(), timeout=5.0)
    # /dismiss on a running lead must refuse without killing the container.
    pipe.send_text("/dismiss l1\n")
    await asyncio.sleep(0.05)
    assert containers.kills == []
    pipe.send_text("/quit\ny\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "l1: cannot dismiss (currently running) (use /cancel first)" in out


async def test_a_passive_investigation_explains_filtered_pairs_in_the_backlog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # l1 was proposed while infra-mapper was passive; subfinder has since become active.
    project = await setup_project(tmp_path)
    model = ScriptedChatModel(script=[])
    install_model(monkeypatch, lambda *_: model)
    containers = FakeContainerCli(stdout=FOUND_WWW)
    toml_before = (project / INVESTIGATIONS_DIR / "acme" / "vante.toml").read_text()
    console, buf = capture_console()

    pipe = Script()
    pipe.send_text("/auto off\n/seed domain:other.example\n/leads\n/status\n/quit\n")
    await run_session(
        project,
        "acme",
        surroundings=Surroundings(
            registry=active_subfinder_registry(tmp_path),
            containers=containers,
            transport=dns_transport(),
        ),
        host=SessionHost(driver=pipe.drive(PanelOutput(), console)),
    )

    out = buf.getvalue()
    assert "Auto-approve policy set to off" in out
    assert "subfinder on e2" in out
    assert "Investigation scope: passive" in out
    assert model.calls == []
    assert containers.runs == []
    assert (project / INVESTIGATIONS_DIR / "acme" / "vante.toml").read_text() == toml_before

    async with await Store.open(project) as store:
        backlog, lead = await store.list_leads("acme")
    assert backlog.state is lead.state is LeadState.PROPOSED
    assert lead.scope is Scope.PASSIVE
    assert "subfinder on e2" in lead.rationale


async def test_a_widened_lead_needs_a_fresh_approval_in_an_active_investigation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    (project / INVESTIGATIONS_DIR / "acme" / "vante.toml").write_text("allow_active = true\n")
    fake = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Scanned."}),))]
    )
    install_model(monkeypatch, lambda role, *_: fake)
    finished = asyncio.Event()
    console, buf = capture_console()

    pipe = Script()
    session_task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(
                registry=active_subfinder_registry(tmp_path),
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
            host=SessionHost(
                driver=pipe.drive(PanelOutput(), console),
                on_lead_finished=lambda _s, _f: set_event(finished),
            ),
        )
    )
    pipe.send_text("/approve l1\n")
    await asyncio.sleep(0.2)
    assert fake.calls == []
    pipe.send_text("/approve l1\n")
    await asyncio.wait_for(finished.wait(), timeout=5.0)
    pipe.send_text("/quit\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    assert "l1: specialist 'infra-mapper' widened from passive to active" in buf.getvalue()
    async with await Store.open(project) as store:
        lead = await store.get_lead(VanteId.parse("l1"))
        audit = await store.audit_log("acme")
    assert lead.scope is Scope.ACTIVE
    assert lead.state is LeadState.DONE
    actions = [e.action for e in audit if e.subject == lead.id]
    assert actions[:3] == ["lead_proposed", "lead_held", "lead_approved"]


@pytest.mark.parametrize("left", [LeadState.APPROVED, LeadState.RUNNING])
async def test_resuming_holds_an_approved_lead_whose_scope_changed_without_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: LeadState
) -> None:
    project = await setup_project(tmp_path)
    (project / INVESTIGATIONS_DIR / "acme" / "vante.toml").write_text("allow_active = true\n")
    async with await Store.open(project) as store, store.write() as tx:
        await tx.transition_lead(VanteId.parse("l1"), LeadState.APPROVED, actor=Actor.ANALYST)
        if left is LeadState.RUNNING:  # a crash left it running
            await tx.transition_lead(VanteId.parse("l1"), left, actor=Actor.SYSTEM)
    model = ScriptedChatModel(script=[])
    install_model(monkeypatch, lambda *_: model)
    containers = FakeContainerCli(stdout=FOUND_WWW)
    console, buf = capture_console()

    pipe = Script()
    session_task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(
                registry=active_subfinder_registry(tmp_path),
                containers=containers,
                transport=dns_transport(),
            ),
            host=SessionHost(driver=pipe.drive(PanelOutput(), console)),
        )
    )
    for _ in range(100):
        if "held for review" in buf.getvalue():
            break
        await asyncio.sleep(0.02)
    pipe.send_text("/quit\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    assert "Lead l1 held for review: specialist 'infra-mapper' widened" in buf.getvalue()
    assert model.calls == []
    assert containers.runs == []
    async with await Store.open(project) as store:
        lead = await store.get_lead(VanteId.parse("l1"))
    assert (lead.state, lead.scope) == (LeadState.PROPOSED, Scope.ACTIVE)
