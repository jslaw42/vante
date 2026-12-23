"""`/jobs` and `/cancel`, and the footer's job counts."""

import asyncio
from pathlib import Path
from typing import Any, override

import pytest
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import (
    fixture_registry,
)
from fake_terminal import PanelOutput, Script, capture_console
from session_support import HUGE, scripted_session, set_event, setup_project

from vante.agents import Surroundings
from vante.project import (
    new_investigation,
)
from vante.schema import (
    VanteId,
)
from vante.session import SessionHost, run_session
from vante.store import Actor, LeadState, Store

pytestmark = pytest.mark.usefixtures("session_environment")


async def test_jobs_and_cancel_kill_container_return_lead_to_approved_and_audit(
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
    output = PanelOutput()

    pipe = Script()
    session_task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(
                registry=fixture_registry(), containers=containers, transport=dns_transport()
            ),
            host=SessionHost(driver=pipe.drive(output, console)),
        )
    )
    pipe.send_text("/approve l1\n")
    await asyncio.wait_for(container_started.wait(), timeout=5.0)
    await asyncio.wait_for(output.showing("l1 infra-mapper"), timeout=5.0)
    pipe.send_text("/jobs\n/jobs l1\n/cancel l1\n/jobs\n/quit\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "l1" in out
    assert "running" in out
    assert "run_adapter · running" in out
    assert "subfinder · example.com · running · direct" in out
    assert "Evidence: 0" in out
    assert "Cancelled l1" in out
    assert "No jobs running." in out
    assert len(containers.kills) >= 1

    async with await Store.open(project) as store:
        lead = await store.get_lead(VanteId.parse("l1"))
        assert lead.state is LeadState.APPROVED
        audit = await store.audit_log("acme")
        assert any(
            e.subject == VanteId.parse("l1")
            and e.action == "lead_cancelled"
            and e.actor is Actor.ANALYST
            for e in audit
        )


async def test_cancel_on_failed_background_task_keeps_session_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vante.agents.dispatcher import LeadDispatcher

    project = await setup_project(tmp_path)
    started = asyncio.Event()

    async def failing_run_one(_self: LeadDispatcher, _lead_id: VanteId) -> Any:
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            raise RuntimeError("cancel handler boom") from None

    monkeypatch.setattr(LeadDispatcher, "_run_one", failing_run_one)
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
            host=SessionHost(driver=pipe.drive(PanelOutput(), console)),
        )
    )
    pipe.send_text("/approve l1\n")
    await asyncio.wait_for(started.wait(), timeout=5.0)
    pipe.send_text("/cancel l1\n/status\n/quit\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "Lead l1 failed to finish: cancel handler boom" in out
    assert "Active jobs: none" in out


async def test_footer_counts_a_finished_job_as_neither_running_nor_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()

    class GatedModel(ScriptedChatModel):
        @override
        async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
            await gate.wait()
            return await super()._agenerate(*args, **kwargs)

    project = await setup_project(tmp_path)
    fake = GatedModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Nothing new."}),))]
    )
    install_model(monkeypatch, lambda *_: fake)
    finished = asyncio.Event()
    output = PanelOutput()

    pipe = Script()
    session_task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
            host=SessionHost(
                driver=pipe.drive(output, capture_console()[0]),
                on_lead_finished=lambda _s, _f: set_event(finished),
            ),
        )
    )
    pipe.send_text("/approve l1\n")
    await asyncio.wait_for(output.showing("1 running · 0 queued"), timeout=5.0)
    assert "l1 infra-mapper" in output.screen()
    gate.set()
    await asyncio.wait_for(finished.wait(), timeout=5.0)
    await asyncio.wait_for(output.showing("0 running · 0 queued · 0 proposed leads"), 5)
    screen = output.screen()
    pipe.send_text("/quit\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    assert "✓ l1 infra-mapper" in screen


async def test_jobs_detail_of_an_undispatched_lead_help_and_invalid_ids(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    await new_investigation(project, "beta", ["domain:example.org"], purpose="Other case")
    async with await Store.open(project) as store, store.write() as tx:
        other = await tx.create_lead(
            "beta",
            specialist="infra-mapper",
            subjects=[(await store.seeds("beta"))[0].id],
            rationale="map",
            proposed_by=Actor.ANALYST,
        )
    out = await scripted_session(
        project,
        f"/help\n/jobs l1\n/jobs e1\n/jobs l99\n/jobs l{HUGE}\n/jobs {other.id}\n/jobs l1 l2\n",
    )
    assert "List jobs or show progress" in out
    assert "l1 · proposed · infra-mapper" in out
    assert "Subjects: e1 (example.com)" in out
    assert "Elapsed: -" in out
    assert "Evidence: 0" in out
    assert f"{other.id} belongs to investigation 'beta'." in out
    assert "'e1' is not a lead ID" in out
    assert "No lead l99." in out
    assert f"No lead l{HUGE}." in out
    assert "Usage: /jobs [<lead-id>]" in out
