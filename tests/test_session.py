"""The interactive session (`vante.session`): REPL shell, lead backlog commands and lifecycle."""

import asyncio
import io
import os
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, override

import httpx
import pytest
from fake_containers import DAEMON_DOWN, FakeContainerCli, jsonl
from fake_llm import FAKE_LEAD, ScriptedCall, ScriptedChatModel, ScriptedTurn
from fake_registry import active_subfinder_registry
from fake_terminal import PanelOutput, Script
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from rich.console import Console
from test_adapters_dns import RESOLVER, replay_fixtures

from vante import __version__, llm
from vante.adapters.registry import Registry, load_registry
from vante.agents import LeadDispatcher
from vante.blackboard import Blackboard
from vante.config import Config, ModelRole, load_config
from vante.container_runner import Completed
from vante.panel import SessionApp
from vante.progress import JobProgress, job_detail, track_step
from vante.project import (
    INVESTIGATIONS_DIR,
    ProjectLockedError,
    init_project,
    new_investigation,
    project_lock,
)
from vante.schema import (
    AdapterInfo,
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
from vante.session import SAVED_TRANSCRIPT_NAME, run_session
from vante.specialists import Specialist, specialist_capabilities
from vante.store import Actor, AdapterRun, LeadState, Store

E1 = VanteId.parse("e1")
HUGE = 10**30
"""An ID number too large for SQLite's integers."""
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


def fixture_registry() -> Registry:
    return load_registry(
        adapters_dir=REGISTRY_FIXTURES / "adapters",
        lock=REGISTRY_FIXTURES / "images.lock",
    )


def dns_transport() -> httpx.MockTransport:
    return httpx.MockTransport(replay_fixtures)


def install_model(
    monkeypatch: pytest.MonkeyPatch,
    factory: Callable[[ModelRole, Config, str], Any],
) -> None:
    monkeypatch.setattr(llm, "test_chat_model", factory)
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)


def saved_transcript(project: Path, investigation: str = "acme") -> Path:
    return project / INVESTIGATIONS_DIR / investigation / SAVED_TRANSCRIPT_NAME


def capture_console() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=120, no_color=True), buf


async def setup_project(
    tmp_path: Path,
    *,
    name: str = "acme",
    seeds: list[str] | None = None,
    purpose: str = "Map perimeter",
    containers: FakeContainerCli | None = None,
) -> Path:
    directory = await init_project(tmp_path / "case")
    reg = fixture_registry()
    cli = FakeContainerCli(stdout=FOUND_WWW) if containers is None else containers

    async def board() -> Blackboard:
        cfg = load_config(project_dir=directory)
        caps = await specialist_capabilities(cfg, reg, cli)
        return Blackboard.from_config(cfg, caps)

    await new_investigation(
        directory,
        name,
        seeds if seeds is not None else ["domain:example.com"],
        purpose=purpose,
        blackboard=board,
    )
    return directory


async def test_session_opens_with_compact_header_and_keeps_detail_in_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class GraphModel(ScriptedChatModel):
        @override
        async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
            if self.calls:
                pipe.print_transcript()
                assert "Looking up domains." in buf.getvalue()
            return await super()._agenerate(*args, **kwargs)

    model = GraphModel(
        script=[
            ScriptedTurn(
                content="Looking up domains.",
                tool_calls=(ScriptedCall("find_entities", {"type": "domain"}),),
            ),
            "Found one domain.",
        ]
    )
    install_model(monkeypatch, lambda *_: model)
    project = await setup_project(tmp_path, purpose="Check external attack surface")
    console, buf = capture_console()

    pipe = Script()
    output = PanelOutput()
    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
            driver=pipe.drive(output, console),
        )
    )
    try:
        async with asyncio.timeout(5):
            # The footer shows 0 tokens only until the first model call; ask once it's on screen.
            await output.showing("auto: off · 0 tokens")
            pipe.send_text("Which domains are known?\n")
            await output.showing("30 tokens")
            while "Worked for" not in buf.getvalue():
                await asyncio.sleep(0.01)
    finally:
        pipe.send_text("/status\n/quit\n")
        await asyncio.wait_for(task, 5)

    assert f"{FAKE_LEAD} · acme · auto: off · 0 tokens" in output.text
    assert "0 running · 0 queued · 1 proposed lead · ? for shortcuts" in output.text
    out = buf.getvalue()
    header, detail = out.split("› /status")
    assert "|:|  | /\\__\\" in header
    assert f"vante {__version__}" in header
    assert f"{project.name} / acme · {FAKE_LEAD}" in header
    assert "Check external attack surface" in header
    assert "Seeds:" not in header
    assert "Specialists:" not in header
    assert "Leads:" not in header
    assert "Seeds: e1 (domain: example.com)" in detail
    assert "infra-mapper" in detail
    assert "1 proposed" in detail
    assert "  Found one domain." in out.splitlines()
    # The header ends with the logo block; the chat message gets a blank line around it.
    assert "\n\n› Which domains are known?\n\n• Looking up domains." in header
    assert model.calls[-1].messages[-1].type == "tool"
    assert "e1" in model.calls[-1].messages[-1].content

    history_file = project / INVESTIGATIONS_DIR / "acme" / ".history"
    assert history_file.is_file()
    history_text = history_file.read_text(encoding="utf-8")
    assert "Which domains are known?" in history_text
    assert "/quit" in history_text


async def test_recovery_notice_at_start_and_stored_brief_in_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path, purpose="Perimeter audit")
    async with await Store.open(project) as store, store.write() as tx:
        await tx.set_brief("acme", "Stored brief: example.com is the primary domain.")
        await tx.transition_lead(VanteId.parse("l1"), LeadState.APPROVED, actor=Actor.ANALYST)
        await tx.transition_lead(VanteId.parse("l1"), LeadState.RUNNING, actor=Actor.SYSTEM)

    # Deselect infra-mapper in project config and simulate a stopped container daemon.
    (project / "vante.toml").write_text("specialists = []\n", encoding="utf-8")

    finished_event = asyncio.Event()
    install_model(
        monkeypatch,
        lambda *_: ScriptedChatModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
        ),
    )
    console, buf = capture_console()
    stopped = FakeContainerCli(
        results={"info": Completed(exit_status=1, stdout="", stderr=DAEMON_DOWN)}
    )

    pipe = Script()
    session_task = asyncio.create_task(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=stopped,
            transport=dns_transport(),
            driver=pipe.drive(PanelOutput(), console),
            on_lead_finished=lambda _s, _f: _set_event(finished_event),
        )
    )
    # Recovered lead l1 was auto-dispatched and fails immediately (specialist disabled).
    await asyncio.wait_for(finished_event.wait(), timeout=5.0)
    pipe.send_text("/status\n/quit\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    header, detail = out.split("› /status")
    assert "disabled · /status for details" in header
    assert "Disabled specialist: infra-mapper" in detail
    assert "Stored brief: example.com is the primary domain." in detail
    assert "Recovered" in out
    assert "l1" in out
    assert "infra-mapper" in out
    assert "disabled" in out.lower()


async def _set_event(event: asyncio.Event) -> None:
    event.set()


async def test_second_session_on_same_project_fails_with_lock_message(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    console, _ = capture_console()
    async with project_lock(project):
        pipe = Script()
        pipe.send_text("/quit\n")
        with pytest.raises(ProjectLockedError, match="open in another session"):
            await run_session(
                project,
                "acme",
                registry=fixture_registry(),
                containers=FakeContainerCli(),
                transport=dns_transport(),
                driver=pipe.drive(PanelOutput(), console),
            )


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
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
            driver=pipe.drive(PanelOutput(), console),
            on_lead_finished=lambda _s, _f: _set_event(finished_event),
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
        registry=fixture_registry(),
        containers=FakeContainerCli(),
        transport=dns_transport(),
        driver=pipe.drive(PanelOutput(), console),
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
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
            driver=pipe.drive(PanelOutput(), console),
            on_lead_finished=on_finish,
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
        registry=fixture_registry(),
        containers=FakeContainerCli(),
        transport=dns_transport(),
        driver=pipe2.drive(PanelOutput(), console2),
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
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            transport=dns_transport(),
            driver=pipe.drive(PanelOutput(), console),
            on_lead_finished=lambda _s, _f: _set_event(finished_event),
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
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            transport=dns_transport(),
            driver=pipe.drive(PanelOutput(), console),
            on_lead_finished=lambda _s, _f: _set_event(finished),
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
            registry=fixture_registry(),
            containers=containers,
            transport=dns_transport(),
            driver=pipe.drive(output, console),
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
        registry=fixture_registry(),
        containers=FakeContainerCli(),
        transport=dns_transport(),
        driver=pipe.drive(PanelOutput(), console),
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


async def test_status_help_unknown_suggestions_and_future_milestone_commands(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path, purpose="Check status and help")
    console, buf = capture_console()

    pipe = Script()
    pipe.send_text("/status\n/help\n/aprove\n/zzz\n/budget\n/graph\n/report\n/quit\n")
    await run_session(
        project,
        "acme",
        registry=fixture_registry(),
        containers=FakeContainerCli(),
        transport=dns_transport(),
        driver=pipe.drive(PanelOutput(), console),
    )

    out = buf.getvalue()
    assert "Check status and help" in out
    assert "/leads" in out
    assert "/approve" in out
    assert "Did you mean '/approve'" in out
    assert "Unknown command '/zzz'" in out
    # Milestone notices
    assert "/seed <type:value|e-id>" in out
    assert "/seed is not implemented yet" not in out
    assert "M7" in out
    for cmd, milestone in [
        ("/graph", "M7"),
        ("/report", "M7"),
    ]:
        assert any(cmd in line and milestone in line for line in out.splitlines()), (
            f"expected {cmd} to mention {milestone} in:\n{out}"
        )
    # Claim decisions arrived in M4, so they are commands, not placeholders.
    assert "/confirm is not implemented yet" not in out
    assert "/reject is not implemented yet" not in out
    assert "/confirm <c-id>" in out
    assert "/reject <ids> [reason]" in out
    # Billing belongs to gateways and providers, so /budget is gone, not postponed (ADR-0030).
    assert "Unknown command '/budget'" in out
    assert "/budget is not implemented yet" not in out


async def test_find_searches_the_transcript_until_esc(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    console, buf = capture_console()
    output = PanelOutput()
    pipe = Script()
    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            transport=dns_transport(),
            driver=pipe.drive(output, console),
        )
    )
    try:
        async with asyncio.timeout(10):
            pipe.send_text("/help\n/find SHOW AVAILABLE\n")
            await output.showing("match 1 of 1")
            assert "find: SHOW AVAILABLE" in output.current
            # Esc returns to the input, and the next line is a command again.
            pipe.send_text("\x1b/find don't\n")
            await output.showing("no matches")
            assert "Invalid command syntax" not in buf.getvalue()
            pipe.send_text("\x1b")
            await output.showing("? for shortcuts")
    finally:
        pipe.send_text("/quit\n")
        await asyncio.wait_for(task, 10)
    out = buf.getvalue()
    assert "/find <text>" in out
    # The search leaves no entry of its own to match the next one.
    assert "/find" not in out.replace("/find <text>", "")


@pytest.mark.parametrize("confirm", ["y\n", "\x04"], ids=["yes", "ctrl-d"])
async def test_quit_and_ctrl_d_with_running_job_ask_first_and_cancel_on_confirm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    confirm: str,
) -> None:
    """AC #2: /quit (or Ctrl-D) with running job asks, cancels on confirm, lead -> approved."""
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
    output = PanelOutput()
    session_task = asyncio.create_task(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=containers,
            transport=dns_transport(),
            driver=pipe.drive(output, console),
        )
    )
    pipe.send_text("/approve l1\n")
    await asyncio.wait_for(container_started.wait(), timeout=5.0)
    pipe.send_text("/jobs\n")
    # /quit with running job -> say 'n' -> still running; then Ctrl-C cancels input only;
    # then Ctrl-D -> 'y' or Ctrl-D again -> cancels running job and exits!
    pipe.send_text(f"/quit\nn\n/jobs\npartial input\x03\x04{confirm}")
    await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "1 running · 0 queued" in output.text
    assert "15 tokens" in output.text
    assert "Cancel running jobs and quit? [y/N]" in output.text
    assert "running" in out
    assert len(containers.kills) >= 1
    # The summary reads the backlog after the cancelled lead went back to approved.
    assert capsys.readouterr().out == (
        "acme · 15 session tokens · 0 proposed leads · 0 proposed claims in the project\n"
        f"Transcript saved to {saved_transcript(project)}\n"
    )

    # WAL is checkpointed and confirmation answers didn't pollute REPL history.
    wal = project / "vante.db-wal"
    assert not wal.exists() or wal.stat().st_size == 0
    history_text = (project / "investigations" / "acme" / ".history").read_text(encoding="utf-8")
    assert "+/approve l1" in history_text
    assert "+y\n" not in history_text

    # Lock is released (we can acquire it immediately), lead back to approved.
    async with project_lock(project):
        pass
    async with await Store.open(project) as store:
        lead = await store.get_lead(VanteId.parse("l1"))
        assert lead.state is LeadState.APPROVED


def test_session_completer_completes_commands_arguments_and_vante_ids() -> None:
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document

    from vante.session import CompletionSnapshot, VanteCompleter

    completer = VanteCompleter(
        CompletionSnapshot(
            entity_ids=(("e1", "domain: example.com"), ("e2", "ip: 93.184.216.34")),
            lead_ids=(("l1", "proposed · infra-mapper"), ("l2", "running · infra-mapper")),
            claim_ids=(("c1", "proposed"), ("c2", "rejected"), ("c3", "proposed")),
            active_lead_ids=("l2",),
            specialists=("infra-mapper",),
        )
    )
    event = CompleteEvent()

    def texts(line: str) -> list[str]:
        doc = Document(line, cursor_position=len(line))
        return [c.text for c in completer.get_completions(doc, event)]

    assert "/approve" in texts("/ap")
    assert "proposed" in texts("/leads p")
    assert "passive" in texts("/auto p")
    assert "infra-mapper" in texts("/run in")
    assert "e1" in texts("/run infra-mapper e")
    assert "e2" in texts("/entity e")
    assert "l1" in texts("/approve l")
    assert texts("/jobs l") == ["l1", "l2"]
    assert texts("/jobs l1 ") == []
    assert texts("/cancel l") == ["l2"]
    assert "/usage" in texts("/us")
    assert texts("/usage ") == ["models", "adapters", "l1", "l2"]
    assert texts("/usage a") == ["adapters"]
    assert texts("/usage m") == ["models"]
    assert texts("/usage l") == ["l1", "l2"]
    assert "/claims" in texts("/cl")
    assert texts("/claims l") == ["l1", "l2"]
    assert texts("/claims c") == ["confirmed", "c1", "c2", "c3"]
    assert texts("/reject c1 c") == ["c1", "c3"]
    assert texts("/reject c1 wrong ") == []
    assert texts("/claims r") == ["rejected"]
    assert texts("tell me about @e") == ["e1", "e2"]
    assert texts("/fi") == ["/find"]
    assert texts("/find e") == []


def test_chat_text_completes_entities_after_at_and_leads_after_dollar() -> None:
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document

    from vante.session import CompletionSnapshot, VanteCompleter

    completer = VanteCompleter(
        CompletionSnapshot(
            entity_ids=(("e1", "domain: example.com"), ("e12", "ip: 93.184.216.34")),
            lead_ids=(("l1", "proposed · infra-mapper"), ("l12", "running · infra-mapper")),
        )
    )

    def completions(line: str) -> list[tuple[str, int]]:
        doc = Document(line, cursor_position=len(line))
        return [(c.text, c.start_position) for c in completer.get_completions(doc, CompleteEvent())]

    assert completions("tell me about e") == []
    assert completions("look at l") == []
    assert completions("tell me about @") == [("e1", -1), ("e12", -1)]
    assert completions("tell me about @e1") == [("e1", -3), ("e12", -3)]
    assert completions("why did $l1") == [("l1", -3), ("l12", -3)]
    assert completions("@l") == []
    assert completions("$e") == []
    for text in ("mail bob@e1", "mail bob@e1.com", "costs $100", "@@e", "$$l"):
        assert completions(text) == [], text
    assert completions("about @E1") == [("e1", -3), ("e12", -3)]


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
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            transport=dns_transport(),
            driver=pipe.drive(PanelOutput(), console),
            on_chat=capture_chat,
            on_lead_finished=lambda _s, _f: _set_event(finished),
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


async def test_history_redacts_configured_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_model(monkeypatch, lambda *_: ScriptedChatModel(script=["Noted."]))
    api_key = "sk-ant-top-secret-history-token-987654"
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", api_key)
    project = await setup_project(tmp_path)
    console, _ = capture_console()

    pipe = Script()
    pipe.send_text(f"note with {api_key}\n/quit\n")
    await run_session(
        project,
        "acme",
        registry=fixture_registry(),
        containers=FakeContainerCli(),
        transport=dns_transport(),
        driver=pipe.drive(PanelOutput(), console),
    )

    history_text = (project / "investigations" / "acme" / ".history").read_text(encoding="utf-8")
    assert api_key not in history_text
    assert "[REDACTED:" in history_text


async def test_failing_command_prints_redacted_error_and_keeps_session_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api_key = "sk-ant-command-failure-key-55555"
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", api_key)
    project = await setup_project(tmp_path)
    console, buf = capture_console()

    async def broken_get_entity(self: Store, entity_id: VanteId) -> Any:
        raise RuntimeError(f"store exploded with {api_key}")

    monkeypatch.setattr(Store, "get_entity", broken_get_entity)

    pipe = Script()
    pipe.send_text("/entity e1\n/status\n/quit\n")
    await run_session(
        project,
        "acme",
        registry=fixture_registry(),
        containers=FakeContainerCli(),
        transport=dns_transport(),
        driver=pipe.drive(PanelOutput(), console),
    )

    out = buf.getvalue()
    assert "error: store exploded with [REDACTED:" in out
    assert api_key not in out
    assert "Active jobs: none" in out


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
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            transport=dns_transport(),
            driver=pipe.drive(PanelOutput(), console),
        )
    )
    pipe.send_text("/approve l1\n")
    await asyncio.wait_for(started.wait(), timeout=5.0)
    pipe.send_text("/cancel l1\n/status\n/quit\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "Lead l1 failed to finish: cancel handler boom" in out
    assert "Active jobs: none" in out


async def test_shutdown_shields_cancel_all_from_second_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    container_started = asyncio.Event()
    kill_started = asyncio.Event()
    allow_kill_finish = asyncio.Event()

    class SlowKillCli(FakeContainerCli):
        @override
        async def run(self, args: Any, *, stdin: bytes, env: Any = None) -> Any:
            proc = await super().run(args, stdin=stdin, env=env)
            container_started.set()
            return proc

        @override
        async def kill(self, name: str) -> Any:
            kill_started.set()
            await allow_kill_finish.wait()
            return await super().kill(name)

    containers = SlowKillCli(hangs=True)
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
    console, _ = capture_console()

    pipe = Script()
    session_task = asyncio.create_task(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=containers,
            transport=dns_transport(),
            driver=pipe.drive(PanelOutput(), console),
        )
    )
    pipe.send_text("/approve l1\n")
    await asyncio.wait_for(container_started.wait(), timeout=5.0)
    # First cancel interrupts the session and enters finally -> cancel_all().
    session_task.cancel()
    await asyncio.wait_for(kill_started.wait(), timeout=5.0)
    # Second cancel during teardown must NOT abort cancel_all() before lead resets.
    session_task.cancel()
    await asyncio.sleep(0.02)
    assert not session_task.done()
    allow_kill_finish.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(session_task, timeout=5.0)

    assert len(containers.kills) == 1
    async with await Store.open(project) as store:
        lead = await store.get_lead(VanteId.parse("l1"))
        assert lead.state is LeadState.APPROVED


async def test_completions_refresh_after_background_lead_and_redact_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document

    from vante.schema import Entity
    from vante.store import AnalystInput

    api_key = "sk-ant-completion-key-22222"
    project = await setup_project(tmp_path)
    async with await Store.open(project) as store, store.write() as tx:
        ev = await tx.record_evidence(AnalystInput("acme", "analyst note"))
        await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value=f"Jane {api_key}"),
            evidence=ev,
        )
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", api_key)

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
    captured_completions: list[tuple[str, str]] = []
    finished_event = asyncio.Event()

    async def on_finish(session: Any, _finished: Any) -> None:
        completer = session._completer
        assert completer is not None
        event = CompleteEvent()
        for line in ("/approve l", "/entity e"):
            doc = Document(line, cursor_position=len(line))
            for comp in completer.get_completions(doc, event):
                captured_completions.append((comp.text, str(comp.display_meta_text)))
        finished_event.set()

    console, _ = capture_console()
    pipe = Script()
    session_task = asyncio.create_task(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
            driver=pipe.drive(PanelOutput(), console),
            on_lead_finished=on_finish,
        )
    )
    pipe.send_text("/approve l1\n")
    await asyncio.wait_for(finished_event.wait(), timeout=5.0)
    pipe.send_text("/quit\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    texts = {text for text, _meta in captured_completions}
    # Newly proposed lead l2 and newly discovered entity e3 are in completions before next Enter.
    assert "l2" in texts
    assert "e3" in texts
    e2_metas = [meta for text, meta in captured_completions if text == "e2"]
    assert e2_metas
    assert api_key not in e2_metas[0]
    assert "[REDACTED:" in e2_metas[0]


async def test_failed_background_task_is_reported_redacted_in_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api_key = "sk-ant-bg-failure-key-77777"
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", api_key)
    project = await setup_project(tmp_path)
    fake = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
    )
    install_model(monkeypatch, lambda *_: fake)
    callback_failed = asyncio.Event()

    async def exploding_on_finish(_session: Any, _finished: Any) -> None:
        callback_failed.set()
        raise RuntimeError(f"report hook failed with {api_key}")

    console, buf = capture_console()
    pipe = Script()
    session_task = asyncio.create_task(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            transport=dns_transport(),
            driver=pipe.drive(PanelOutput(), console),
            on_lead_finished=exploding_on_finish,
        )
    )
    pipe.send_text("/approve l1\n")
    await asyncio.wait_for(callback_failed.wait(), timeout=5.0)
    await asyncio.sleep(0.05)
    pipe.send_text("/quit\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "⎿ Lead l1 failed to finish: report hook failed with [REDACTED:" in out
    assert api_key not in out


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
        registry=fixture_registry(),
        containers=FakeContainerCli(),
        transport=dns_transport(),
        driver=pipe.drive(PanelOutput(), console),
    )

    out = buf.getvalue()
    bg_pos = out.index("BG_MARKER")
    header_pos = out.index("e1 (domain): example.com")
    evidence_pos = out.index("Evidence")
    assert bg_pos < header_pos < evidence_pos


async def test_auto_keeps_previous_policy_when_audit_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vante.store.store import Transaction

    project = await setup_project(tmp_path)
    original_append = Transaction.append_audit

    async def failing_audit(
        self: Transaction,
        investigation: str | None = None,
        *,
        actor: Actor,
        action: str,
        subject: VanteId | None = None,
        details: Any = None,
    ) -> Any:
        if action == "auto_approve_changed":
            raise RuntimeError("audit disk full")
        return await original_append(
            self, investigation, actor=actor, action=action, subject=subject, details=details
        )

    monkeypatch.setattr(Transaction, "append_audit", failing_audit)
    console, buf = capture_console()

    pipe = Script()
    pipe.send_text("/auto passive\n/auto\n/quit\n")
    await run_session(
        project,
        "acme",
        registry=fixture_registry(),
        containers=FakeContainerCli(),
        transport=dns_transport(),
        driver=pipe.drive(PanelOutput(), console),
    )

    out = buf.getvalue()
    assert "error: audit disk full" in out
    assert "Auto-approve policy: off (this session)" in out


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
            registry=fixture_registry(),
            containers=containers,
            transport=dns_transport(),
            driver=pipe.drive(PanelOutput(), console),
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


async def test_report_holds_proposal_when_policy_changes_and_updates_brief(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await setup_project(tmp_path)
    specialist = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Check again."}),))]
    )
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockedModel(ScriptedChatModel):
        @override
        async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
            started.set()
            await release.wait()
            return await super()._agenerate(*args, **kwargs)

    agent = BlockedModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall(
                        "propose_lead",
                        {
                            "specialist": "infra-mapper",
                            "subjects": ["e1"],
                            "rationale": "Double check.",
                        },
                    ),
                )
            ),
            "Mapping complete.",
            "Check the perimeter again.",
        ]
    )
    install_model(monkeypatch, lambda role, *_: agent if role is ModelRole.LEAD else specialist)
    console, buf = capture_console()
    output = PanelOutput()
    pipe = Script()
    pipe.send_text("/auto passive\n/approve l1\n")
    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            driver=pipe.drive(output, console),
        )
    )
    try:
        async with asyncio.timeout(3):
            await started.wait()
            await output.showing("Reporting on l1…")
            assert "esc to interrupt" not in output.screen()
            pipe.send_text("/auto on\n")
            while "Auto-approve policy set to on" not in buf.getvalue():
                await asyncio.sleep(0.01)
            release.set()
            while "Mapping complete." not in buf.getvalue():
                await asyncio.sleep(0.01)
    finally:
        pipe.send_text("/quit\ny\n")
        await asyncio.wait_for(task, 5)
    assert "Proposed l2 (infra-mapper): Double check." in buf.getvalue()
    async with await Store.open(project) as store:
        assert (await store.get_lead(VanteId.parse("l2"))).state is LeadState.PROPOSED
        assert (await store.get_investigation("acme")).brief == "Check the perimeter again."


async def scripted_session(
    project: Path,
    lines: str,
    *steps: tuple[str, str],
    output: PanelOutput | None = None,
    capture: tuple[Console, io.StringIO] | None = None,
) -> str:
    console, buf = capture or capture_console()
    pipe = Script()
    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            driver=pipe.drive(output or PanelOutput(), console),
        )
    )
    try:
        async with asyncio.timeout(5):
            pipe.send_text(lines)
            for marker, reply in steps:
                while marker not in buf.getvalue():
                    await asyncio.sleep(0.01)
                pipe.send_text(reply)
    finally:
        pipe.send_text("/quit\ny\n")
        await asyncio.wait_for(task, 5)
    return buf.getvalue()


async def test_reopen_delivers_pending_reports_before_commands_and_resumes_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await setup_project(tmp_path)
    agent = ScriptedChatModel(
        script=["First answer.", "**Retry** needed.", "New brief.", "Last answer."]
    )
    install_model(monkeypatch, lambda *_: agent)
    await scripted_session(project, "First question\n", ("Worked for", ""))
    async with await Store.open(project) as store, store.write() as tx:
        lid = VanteId.parse("l1")
        await tx.transition_lead(lid, LeadState.APPROVED, actor=Actor.ANALYST)
        await tx.transition_lead(lid, LeadState.RUNNING, actor=Actor.SYSTEM)
        await tx.transition_lead(lid, LeadState.FAILED, actor=Actor.SYSTEM, error="timeout")
    output = PanelOutput()
    out = await scripted_session(project, "/jobs\nFollow up\n", ("Last answer.", ""), output=output)
    assert "Reporting on l1" in output.text
    assert out.index("• Retry needed.") < out.index("No jobs running.")
    assert "New brief." not in out
    assert "Last answer." in out
    assert "First answer." in [m.content for m in agent.calls[-1].messages]


async def test_provider_error_is_redacted_and_commands_still_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", "sensitive-key")
    project = await setup_project(tmp_path)

    def fail(*_: Any) -> None:
        raise RuntimeError("Provider rejected sensitive-key")

    install_model(monkeypatch, fail)
    out = await scripted_session(project, "Hello\n", ("vante setup", "/jobs\n"))
    assert "sensitive-key" not in out
    assert "Provider rejected [REDACTED:" in out
    assert out.index("vante setup") < out.index("No jobs running.")


async def test_reports_wait_for_foreground_chat_and_print_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await setup_project(tmp_path)
    console, buf = capture_console()
    output = PanelOutput()
    finished = asyncio.Event()
    release = asyncio.Event()
    streaming = asyncio.Event()

    class SpecialistModel(ScriptedChatModel):
        @override
        async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
            await streaming.wait()
            await output.showing("1 running")
            return await super()._agenerate(*args, **kwargs)

    class ChatModel(ScriptedChatModel):
        chatted: bool = False

        @override
        async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
            if args[0][-1].content == "Follow up":
                yield ChatGenerationChunk(message=AIMessageChunk(content="Follow-up answer."))
                return
            if self.chatted:  # the report turn: its scripted answer, in one chunk
                result = await self._agenerate(*args, **kwargs)
                yield ChatGenerationChunk(
                    message=AIMessageChunk(content=result.generations[0].message.content)
                )
                return
            self.chatted = True
            yield ChatGenerationChunk(message=AIMessageChunk(content="Chat "))
            streaming.set()
            await release.wait()
            yield ChatGenerationChunk(message=AIMessageChunk(content="complete."))

    specialist = SpecialistModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
    )
    agent = ChatModel(script=["Report delivered.", "Updated brief."])
    install_model(monkeypatch, lambda role, *_: agent if role is ModelRole.LEAD else specialist)

    pipe = Script()
    pipe.send_text("/approve l1\nQuestion\nFollow up\n")
    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            driver=pipe.drive(output, console),
            on_lead_finished=lambda *_: _set_event(finished),
        )
    )
    try:
        async with asyncio.timeout(5):
            await finished.wait()
            await output.showing("0 running · 0 queued")
            assert "Thinking…" in output.screen()
            # The lead agent is still busy with the chat, so it hasn't reported on l1.
            assert "✓ l1 infra-mapper" in output.screen()
            assert "Lead l1" not in buf.getvalue()
            release.set()
            while buf.getvalue().count("Worked for") < 4:
                await asyncio.sleep(0.01)
            while "l1 infra-mapper" in output.screen():
                await asyncio.sleep(0.01)
    finally:
        pipe.send_text("/quit\n")
        await asyncio.wait_for(task, 5)
    out = buf.getvalue()
    assert "Chat complete.\n⎿ Lead l1 (infra-mapper) done.\n" in out
    assert out.index("Chat complete.") < out.index("Report delivered.")
    assert out.count("Report delivered.") == 1
    assert (
        out.index("Report delivered.") < out.index("› Follow up") < out.index("Follow-up answer.")
    )


@pytest.mark.parametrize("passive", [False, True])
async def test_ctrl_c_discards_only_chat_keeps_history_and_proposal(
    tmp_path: Path,
    passive: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await setup_project(tmp_path)

    interrupt = asyncio.Event()
    interrupted = False

    class InterruptingModel(ScriptedChatModel):
        @override
        async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
            nonlocal interrupted
            if len(self.calls) == 2 and not interrupted:
                interrupted = True
                interrupt.set()
                await asyncio.sleep(0.1)
            return await super()._agenerate(*args, **kwargs)

    model = InterruptingModel(
        script=[
            "Saved answer.",
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall(
                        "propose_lead",
                        {
                            "specialist": "infra-mapper",
                            "subjects": ["e1"],
                            "rationale": "Keep this proposal.",
                        },
                    ),
                )
            ),
            "Next answer.",
        ]
    )

    class WaitingSpecialist(ScriptedChatModel):
        @override
        async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
            await asyncio.Event().wait()

    specialist = WaitingSpecialist(script=[])
    install_model(monkeypatch, lambda role, *_: model if role is ModelRole.LEAD else specialist)
    policy = "/auto passive\n" if passive else ""
    console, buf = capture_console()
    pipe = Script()
    async with asyncio.timeout(6):
        task = asyncio.create_task(
            run_session(
                project,
                "acme",
                registry=fixture_registry(),
                containers=FakeContainerCli(),
                driver=pipe.drive(PanelOutput(), console),
            )
        )
        pipe.send_text(policy + "First\nDiscard this\n")
        await interrupt.wait()
        pipe.send_text("\x03")
        while "Chat turn discarded." not in buf.getvalue():
            await asyncio.sleep(0.01)
        pipe.send_text("/jobs\nTry again\n")
        while "Next answer." not in buf.getvalue():
            await asyncio.sleep(0.01)
        pipe.send_text("/quit\ny\n")
        await task
    out = buf.getvalue()
    assert "No jobs running." in out
    assert "discarded" in out.lower()
    assert "Next answer." in out
    messages = [m.content for m in model.calls[-1].messages]
    assert "Saved answer." in messages
    assert "Discard this" not in messages
    assert "Try again" in messages
    assert "Discard this" in (project / INVESTIGATIONS_DIR / "acme" / ".history").read_text()
    async with await Store.open(project) as store:
        proposal = await store.get_lead(VanteId.parse("l2"))
        assert proposal.rationale == "Keep this proposal."
        assert proposal.state is LeadState.PROPOSED


async def test_quit_during_report_commit_still_shows_committed_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import AsyncGenerator
    from contextlib import asynccontextmanager

    from vante.store.store import Transaction

    project = await setup_project(tmp_path)
    specialist = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
    )
    agent = ScriptedChatModel(script=["Mapping complete.", "Updated brief."])
    report_task: asyncio.Task[Any] | None = None

    def model_for(role: ModelRole, *_: Any) -> ScriptedChatModel:
        nonlocal report_task
        if role is ModelRole.LEAD:
            report_task = asyncio.current_task()
            return agent
        return specialist

    install_model(monkeypatch, model_for)
    console, buf = capture_console()
    write = Store.write
    pipe = Script()

    @asynccontextmanager
    async def delayed_commit_return(store: Store) -> AsyncGenerator[Transaction]:
        async with write(store) as tx:
            yield tx
        if (await store.get_investigation("acme")).brief == "Updated brief.":
            # The commit has landed but its caller has not regained control.
            pipe.send_text("/quit\n")
            assert report_task is not None
            while not report_task.cancelling():
                await asyncio.sleep(0)

    monkeypatch.setattr(Store, "write", delayed_commit_return)
    pipe.send_text("/approve l1\n")
    async with asyncio.timeout(5):
        await run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            driver=pipe.drive(PanelOutput(), console),
        )
    async with await Store.open(project) as store:
        assert (await store.get_lead(VanteId.parse("l1"))).reported_at is not None
    assert buf.getvalue().splitlines().count("• Mapping complete.") == 1


class PullAnswer(PanelOutput):
    """Send one answer on the event loop after the question has been rendered."""

    def __init__(self, send: Callable[[str], None], answer: str):
        self.send = send
        self.answer = answer
        self.text = ""
        self.answered = False

    @override
    def write(self, data: str) -> None:
        if self.answered:
            return
        self.text += data
        if "[Y/n]" in self.text:
            self.answered = True
            self.after_paint = lambda: self.send(self.answer + "\n")


@pytest.mark.parametrize("answer", ["yes", "no", ""])
async def test_auto_approved_lead_asks_before_pulling_and_runs_without_recording_consent(
    answer: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("platform.machine", lambda: "arm64")
    lock = tmp_path / "images.lock"
    lock.write_text(
        (REGISTRY_FIXTURES / "images.lock").read_text()
        + "\n[sizes.subfinder]\namd64 = 12000000\narm64 = 34500000\n"
    )
    registry = load_registry(adapters_dir=REGISTRY_FIXTURES / "adapters", lock=lock)
    cli = FakeContainerCli(stdout=FOUND_WWW, missing_images={SUBFINDER_IMAGE})
    project = await setup_project(tmp_path, containers=cli)
    async with await Store.open(project) as store, store.write() as tx:
        await tx.transition_lead(VanteId.parse("l1"), LeadState.APPROVED, actor=Actor.AUTO_APPROVE)
    model = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Mapped."}),)),
        ]
    )
    models = iter(
        [
            model,
            ScriptedChatModel(
                script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
            ),
        ]
    )
    agent = ScriptedChatModel(script=["Mapped.", "First brief.", "Done.", "Updated brief."])
    install_model(monkeypatch, lambda role, *_: agent if role is ModelRole.LEAD else next(models))
    console, buf = capture_console()
    pipe = Script()

    def answer_after_prompt(data: str) -> None:
        assert not cli.pulls
        pipe.send_text(data)

    output = PullAnswer(answer_after_prompt, answer)
    states: list[tuple[str, ...]] = []

    async def done(session: Any, result: Any) -> None:
        caps = next(c for c in session.capabilities if c.specialist.name == "infra-mapper")
        states.append(tuple(a.name for a in caps.proposing_allowlist))
        if answer == "no" and len(states) == 1:
            cli.missing_images.clear()  # vante tools pull in another terminal
            pipe.send_text("/run infra-mapper e1\n")
            return
        pipe.send_text("/quit\n")

    await asyncio.wait_for(
        run_session(
            project,
            "acme",
            registry=registry,
            containers=cli,
            driver=pipe.drive(output, console),
            on_lead_finished=done,
        ),
        timeout=5,
    )
    assert "subfinder's image isn't pulled (≈34.5 MB). Pull it now? [Y/n]" in output.text
    if answer == "no":
        assert states == [("dns", "crtsh", "rdap"), ("dns", "subfinder", "crtsh", "rdap")]
        assert not cli.pulls
        assert not cli.runs
    else:
        assert cli.pulls == [SUBFINDER_IMAGE]
        assert len(cli.runs) == 1
        args = cli.runs[0].args
        assert args[args.index("--pull") + 1] == "never"
    assert "⎿ Lead l1 (infra-mapper) done" in buf.getvalue()
    assert (
        f"+{answer}"
        not in (project / INVESTIGATIONS_DIR / "acme" / ".history").read_text().splitlines()
    )


async def test_questions_that_arrive_together_each_wait_for_their_own_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_model(monkeypatch, lambda *_: ScriptedChatModel(script=[]))
    project = await setup_project(tmp_path)
    pipe = Script()
    output = PanelOutput()
    answers: list[bool] = []

    async def start(session: Any, text: str) -> None:
        answers.extend(
            await asyncio.gather(
                session._ask("First? [y/N] ", default=False),
                session._ask("Second? [y/N] ", default=False),
            )
        )

    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            driver=pipe.drive(output, capture_console()[0]),
            on_chat=start,
        )
    )
    pipe.send_text("start\n")
    async with asyncio.timeout(5):
        for question in ("First?", "Second?"):
            await output.drawn(question)
            await output.showing(question)
            pipe.send_text("y\n")
        while not answers:
            await asyncio.sleep(0.01)
        pipe.send_text("/quit\n")
        await task

    assert answers == [True, True]


@pytest.mark.parametrize("during_render", [False, True])
async def test_extra_enter_after_quit_confirmation_cannot_consent_to_pull(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_render: bool
) -> None:
    install_model(
        monkeypatch,
        lambda *_: ScriptedChatModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
        ),
    )
    cli = FakeContainerCli(missing_images={SUBFINDER_IMAGE})
    project = await setup_project(tmp_path, containers=cli)
    console, buf = capture_console()
    pipe = Script()

    class QuitThenPull(PullAnswer):
        @override
        def write(self, data: str) -> None:
            before = self.text
            super().write(data)
            if "[y/N]" in self.text and "[y/N]" not in before:
                pipe.send_text("n\n" if during_render else "n\n\n")

    output = QuitThenPull(pipe.send_text, "n")
    if during_render:
        ask = SessionApp.ask

        async def ask_with_enter_during_render(
            app: SessionApp, question: str, *, default: bool, drop_typeahead: bool = False
        ) -> bool:
            if "isn't pulled" in question:
                after_refresh = app.call_after_refresh

                def enter_then_refresh(callback: Callable[[], None]) -> bool:
                    # ask() has set the question but not painted it: press Enter now, before the
                    # refresh, rather than whenever the driver next polls the screen.
                    monkeypatch.setattr(app, "call_after_refresh", after_refresh)
                    pipe.send_text("\n")
                    return after_refresh(callback)

                monkeypatch.setattr(app, "call_after_refresh", enter_then_refresh)
            return await ask(app, question, default=default, drop_typeahead=drop_typeahead)

        monkeypatch.setattr(SessionApp, "ask", ask_with_enter_during_render)

    async def start(session: Any, text: str) -> None:
        await session.dispatch_command("/approve l1")
        await session.dispatch_command("/quit")
        await session.dispatcher.drain()
        pipe.send_text("/quit\n")

    pipe.send_text("start\n")
    await asyncio.wait_for(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=cli,
            driver=pipe.drive(output, console),
            on_chat=start,
        ),
        timeout=5,
    )

    assert "Staying in session." in buf.getvalue()
    assert output.answered
    assert not cli.pulls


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
        await session.dispatch_command("/approve l1")
        await session.dispatcher.drain()
        cli.missing_images.clear()
        await session.dispatch_command("/run infra-mapper e1")
        await session.dispatcher.drain()
        pipe.send_text("/quit\n")

    pipe.send_text("start\n")
    await asyncio.wait_for(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=cli,
            specialists={specialist.name: specialist},
            driver=pipe.drive(PullAnswer(pipe.send_text, "n"), console),
            on_chat=run_twice,
        ),
        timeout=5,
    )

    assert "vante tools pull subfinder" in buf.getvalue()
    assert "⎿ Lead l2 (infra-mapper) done · 1 proposal" in buf.getvalue()
    assert len(cli.runs) == 1
    assert not cli.pulls


async def test_pull_question_waits_for_streamed_chat_to_finish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await setup_project(tmp_path)
    streaming = asyncio.Event()
    checked = asyncio.Event()

    class DelayedImageCheck(FakeContainerCli):
        @override
        async def has_image(self, reference: str) -> bool:
            # Let startup inspect the image. Hold the lead's check until mid-reply.
            if reference == SUBFINDER_IMAGE and reference in self.inspected:
                await streaming.wait()
                checked.set()
            return await super().has_image(reference)

    class ChatModel(ScriptedChatModel):
        @override
        async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
            yield ChatGenerationChunk(message=AIMessageChunk(content="First "))
            streaming.set()
            await checked.wait()
            # Give an unguarded prompt time to render before the final chunk.
            await asyncio.sleep(0.1)
            yield ChatGenerationChunk(message=AIMessageChunk(content="second."))

    cli = DelayedImageCheck(missing_images={SUBFINDER_IMAGE})
    agent = ChatModel(script=["Reported.", "Brief."])
    specialist = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
    )
    install_model(monkeypatch, lambda role, *_: agent if role is ModelRole.LEAD else specialist)
    console, buf = capture_console()
    at_question: list[str] = []
    pipe = Script()

    def decline(data: str) -> None:
        at_question.append(buf.getvalue())
        pipe.send_text(data)

    async def done(*_: Any) -> None:
        pipe.send_text("/quit\n")

    pipe.send_text("/approve l1\nQuestion\n")
    async with asyncio.timeout(5):
        await run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=cli,
            driver=pipe.drive(PullAnswer(decline, "n"), console),
            on_lead_finished=done,
        )
    assert len(at_question) == 1
    assert "• First second." in at_question[0].splitlines()
    assert not cli.pulls


async def test_question_mark_on_empty_input_shows_shortcuts_until_the_next_key(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    output = PanelOutput()
    messages: list[str] = []

    async def record(session: Any, text: str) -> None:
        messages.append(text)

    pipe = Script()
    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            driver=pipe.drive(output, capture_console()[0]),
            on_chat=record,
        )
    )
    try:
        async with asyncio.timeout(4):
            mark = await output.drawn("? for shortcuts")
            pipe.send_text("?")
            mark = await output.drawn("ctrl+d to quit", after=mark)
            pipe.send_text("\x1b")
            mark = await output.drawn("? for shortcuts", after=mark)
            pipe.send_text("?")
            mark = await output.drawn("ctrl+d to quit", after=mark)
            pipe.send_text("?")
            mark = await output.drawn("? for shortcuts", after=mark)
            pipe.send_text("?")
            mark = await output.drawn("ctrl+d to quit", after=mark)
            pipe.send_text("w")
            await output.drawn("? for shortcuts", after=mark)
    finally:
        pipe.send_text("hy?\n/quit\n")
        await asyncio.wait_for(task, 5)
    assert messages == ["why?"]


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
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            driver=pipe.drive(output, capture_console()[0]),
            on_lead_finished=lambda _s, _f: _set_event(finished),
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


async def test_live_commands_and_queued_chat_preserve_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", "sensitive-key")
    project = await setup_project(tmp_path)
    output = PanelOutput()
    console, buf = capture_console()
    release = asyncio.Event()
    messages: list[str] = []

    async def chat(_: Any, message: str) -> None:
        messages.append(message)
        await release.wait()

    async with asyncio.timeout(5):
        pipe = Script()
        task = asyncio.create_task(
            run_session(
                project,
                "acme",
                registry=fixture_registry(),
                containers=FakeContainerCli(),
                driver=pipe.drive(output, console),
                on_chat=chat,
            )
        )
        try:
            pipe.send_text("first\n")
            await output.showing("Thinking…")
            pipe.send_text("second sensitive-key\nthird\n/jobs\ndraft")
            await output.showing("queued: second [REDACTED:")
            await output.showing("❯ draft")
            assert "sensitive-key" not in output.screen()
            assert "No jobs running." in buf.getvalue()
            assert messages == ["first"]
            release.set()
            while buf.getvalue().count("Worked for") < 3:
                await asyncio.sleep(0.01)
            assert messages == ["first", "second sensitive-key", "third"]
            await output.showing("❯ draft")
        finally:
            release.set()
            pipe.send_text("\x03/quit\n")
            await task


@pytest.mark.parametrize("interrupt", ["\x1b", "\x03"], ids=["esc", "ctrl-c"])
async def test_interrupt_chat_with_queued_followup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt: str
) -> None:
    project = await setup_project(tmp_path)
    output = PanelOutput()
    console, buf = capture_console()
    started = asyncio.Event()

    class BlockOnce(ScriptedChatModel):
        @override
        async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
            if not started.is_set():
                yield ChatGenerationChunk(message=AIMessageChunk(content="Partial reply. " * 32))
                started.set()
                await asyncio.Event().wait()
            result = await super()._agenerate(*args, **kwargs)
            yield ChatGenerationChunk(message=AIMessageChunk(content=result.generations[0].text))

    model = BlockOnce(script=["Kept."])
    install_model(monkeypatch, lambda *_: model)
    pipe = Script()
    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            driver=pipe.drive(output, console),
        )
    )
    try:
        async with asyncio.timeout(5):
            pipe.send_text("discard me\n")
            await started.wait()
            pipe.send_text("keep me\n/jobs\ndraft\x1b")
            await output.showing("Thinking… 1s")
            assert "❯ draft" in output.screen()
            assert "No jobs running." in buf.getvalue()
            pipe.send_text("\x15" + interrupt)
            while "Worked for" not in buf.getvalue():
                await asyncio.sleep(0.01)
    finally:
        pipe.send_text("/quit\n")
        await asyncio.wait_for(task, 5)
    assert "Kept." in buf.getvalue()
    assert buf.getvalue().count("Chat turn discarded.") == 1
    assert buf.getvalue().count("Worked for") == 1
    assert "discard me" not in [m.content for m in model.calls[-1].messages]


async def test_quit_cancels_chat_and_drops_unsent_messages(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    output = PanelOutput()
    console, buf = capture_console()
    messages: list[str] = []
    stopped = asyncio.Event()

    async def chat(_: Any, text: str) -> None:
        messages.append(text)
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    pipe = Script()
    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            driver=pipe.drive(output, console),
            on_chat=chat,
        )
    )
    try:
        pipe.send_text("first\nsecond\n")
        await asyncio.wait_for(output.showing("queued: second"), 5)
    finally:
        pipe.send_text("/quit\n")
        await asyncio.wait_for(task, 5)
    assert stopped.is_set()
    assert messages == ["first"]
    assert "Worked for" not in buf.getvalue()


@pytest.mark.parametrize("no_color", ["", "1"])
async def test_analyst_message_redacts_input_and_reply_drops_theme_colours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_color: str
) -> None:
    monkeypatch.setenv("NO_COLOR", no_color)
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", "sensitive-key")
    project = await setup_project(tmp_path)
    buf = io.StringIO()
    console = Console(file=buf, width=64, force_terminal=True, color_system="standard")
    install_model(monkeypatch, lambda *_: ScriptedChatModel(script=["## Findings"]))
    await scripted_session(
        project, "check sensitive-key\n", ("Worked for", ""), capture=(console, buf)
    )
    out = buf.getvalue()
    assert "sensitive-key" not in out
    line = next(line for line in out.splitlines() if "check " in line)
    assert "[REDACTED:" in line
    heading = next(line for line in out.splitlines() if "Findings" in line)
    if no_color:
        assert "\x1b[" not in line
    # Rich's Markdown theme draws this heading in magenta.
    assert "35m" not in heading


async def test_reply_appends_complete_markdown_blocks_once_after_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", "sensitive-key")
    project = await setup_project(tmp_path)
    console, buf = capture_console()
    midway: list[str] = []

    class ChatModel(ScriptedChatModel):
        @override
        async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
            for chunk in (
                "**First",
                " block**\n",
                "\n```text\nliteral **stars**\n\nmore sensitive-",
            ):
                yield ChatGenerationChunk(message=AIMessageChunk(content=chunk))
            async with asyncio.timeout(2):
                while "First block" not in buf.getvalue():
                    await asyncio.sleep(0.01)
            midway.append(buf.getvalue())
            yield ChatGenerationChunk(message=AIMessageChunk(content="key\n```\n\n**Done**"))

    install_model(monkeypatch, lambda *_: ChatModel(script=[]))
    await scripted_session(project, "Question\n", ("Worked for", ""), capture=(console, buf))
    assert "• First block" in midway[0]
    assert "literal" not in midway[0]
    out = buf.getvalue()
    assert out.startswith(midway[0])
    assert out.count("First block") == out.count("•") == 1
    assert "literal **stars**" in out
    assert "sensitive-key" not in out
    assert "[REDACTED:" in out
    assert "Done\n\n  Worked for " in out
    assert "**Done**" not in out


@pytest.mark.parametrize("end", ["answer", "error", "interrupt"])
async def test_thinking_disappears_from_the_transcript_after_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    monkeypatch.setenv("VANTE_THINKING__LEAD", "medium")
    project = await setup_project(tmp_path)
    output = PanelOutput(columns=32)
    console, buf = capture_console()
    release = asyncio.Event()

    class ThinkingModel(ScriptedChatModel):
        """Streams reasoning the way vante's provider model keeps it (`llm.REASONING`)."""

        @override
        async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="", additional_kwargs={llm.REASONING: "temporary notes"}
                )
            )
            await release.wait()
            if end == "error":
                raise RuntimeError("model failed")
            yield ChatGenerationChunk(message=AIMessageChunk(content="**Answer**"))

    install_model(monkeypatch, lambda *_: ThinkingModel(script=[]))
    pipe = Script()
    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            driver=pipe.drive(output, console),
        )
    )
    try:
        async with asyncio.timeout(5):
            pipe.send_text("Question\n")
            await output.showing("temporary notes")
            if end == "interrupt":
                pipe.send_text("\x03")
            else:
                release.set()
            marker = {
                "answer": "• Answer",
                "error": "model failed",
                "interrupt": "Chat turn discarded",
            }[end]
            while marker not in buf.getvalue() or "temporary notes" in output.screen():
                await asyncio.sleep(0.01)
    finally:
        release.set()
        pipe.send_text("/quit\n")
        await asyncio.wait_for(task, 5)
    assert "temporary notes" not in buf.getvalue()
    assert buf.getvalue().count("✻ Thought for") == 1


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
        registry=active_subfinder_registry(tmp_path),
        containers=containers,
        transport=dns_transport(),
        driver=pipe.drive(PanelOutput(), console),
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
            registry=active_subfinder_registry(tmp_path),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
            driver=pipe.drive(PanelOutput(), console),
            on_lead_finished=lambda _s, _f: _set_event(finished),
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
            registry=active_subfinder_registry(tmp_path),
            containers=containers,
            transport=dns_transport(),
            driver=pipe.drive(PanelOutput(), console),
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
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
            driver=pipe.drive(PanelOutput(), console),
            on_lead_finished=on_finish,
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
    assert "Usage: /seed <type:value> or /seed <entity-id>" in out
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


async def test_an_error_after_startup_still_prints_the_redacted_session_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The investigation's name doubles as the provider key, so the summary must redact it.
    api_key = "casekey-7f3a9c2e51"
    project = await setup_project(tmp_path, name=api_key)
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", api_key)

    async def fail(self: LeadDispatcher, investigation: str) -> None:
        raise RuntimeError("dispatch failed")

    monkeypatch.setattr(LeadDispatcher, "dispatch_approved", fail)
    console, _ = capture_console()
    with pytest.raises(RuntimeError, match="dispatch failed"):
        await run_session(
            project,
            api_key,
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            driver=Script().drive(PanelOutput(), console),
        )

    summary, saved = capsys.readouterr().out.splitlines()
    assert api_key not in summary + saved
    assert summary.startswith("[REDACTED:")
    assert summary.endswith(
        " · 0 session tokens · 1 proposed lead · 0 proposed claims in the project"
    )
    assert saved.startswith("Transcript saved to ")
    assert saved.endswith("/transcript.txt")
    assert f"/{INVESTIGATIONS_DIR}/[REDACTED:" in saved


async def test_no_session_summary_when_the_session_never_started(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = await setup_project(tmp_path)

    async def fail_to_start(app: Any, start: Any) -> None:
        raise RuntimeError("no terminal")

    with pytest.raises(RuntimeError, match="no terminal"):
        await run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            driver=fail_to_start,
        )
    assert capsys.readouterr().out == ""


async def test_a_failing_session_summary_never_hides_the_session_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = await setup_project(tmp_path)

    async def fail(self: LeadDispatcher, investigation: str) -> None:
        raise RuntimeError("dispatch failed")

    async def broken_count(self: Store, status: Any) -> int:
        raise RuntimeError("store gone")

    monkeypatch.setattr(LeadDispatcher, "dispatch_approved", fail)
    monkeypatch.setattr(Store, "count_claims", broken_count)
    console, _ = capture_console()
    with pytest.raises(RuntimeError, match="dispatch failed"):
        await run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            driver=Script().drive(PanelOutput(), console),
        )
    assert capsys.readouterr().out == ""
