"""The interactive session (`vante.session`): REPL shell, lead backlog commands and lifecycle."""

import asyncio
import io
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, override

import httpx
import pytest
from fake_containers import DAEMON_DOWN, FakeContainerCli, jsonl
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console
from test_adapters_dns import RESOLVER, replay_fixtures

from vante import llm
from vante.adapters.registry import Registry, load_registry
from vante.blackboard import Blackboard
from vante.config import Config, ModelRole, load_config
from vante.container_runner import Completed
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
    VanteId,
)
from vante.session import run_session
from vante.specialists import specialist_capabilities
from vante.store import Actor, LeadState, Store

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


async def test_session_start_shows_purpose_brief_specialists_lead_counts_and_writes_history(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path, purpose="Check external attack surface")
    console, buf = capture_console()

    with create_pipe_input() as pipe:
        pipe.send_text("hello lead agent\n/quit\n")
        await run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(stdout=FOUND_WWW),
            transport=dns_transport(),
            prompt_input=pipe,
            prompt_output=DummyOutput(),
            console=console,
        )

    out = buf.getvalue()
    assert "acme" in out
    assert "Check external attack surface" in out
    assert "Seeds: e1 (domain: example.com)" in out
    assert "infra-mapper" in out
    assert "1 proposed" in out
    assert "next ticket" in out.lower()

    history_file = project / INVESTIGATIONS_DIR / "acme" / ".history"
    assert history_file.is_file()
    history_text = history_file.read_text(encoding="utf-8")
    assert "hello lead agent" in history_text
    assert "/quit" in history_text


async def test_session_start_shows_stored_brief_and_disabled_specialists_and_recovered_leads(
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

    with create_pipe_input() as pipe:
        session_task = asyncio.create_task(
            run_session(
                project,
                "acme",
                registry=fixture_registry(),
                containers=stopped,
                transport=dns_transport(),
                prompt_input=pipe,
                prompt_output=DummyOutput(),
                console=console,
                on_lead_finished=lambda _s, _f: _set_event(finished_event),
            )
        )
        # Recovered lead l1 was auto-dispatched and fails immediately (specialist disabled).
        await asyncio.wait_for(finished_event.wait(), timeout=5.0)
        pipe.send_text("/quit\n")
        await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "Stored brief: example.com is the primary domain." in out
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
        with create_pipe_input() as pipe:
            pipe.send_text("/quit\n")
            with pytest.raises(ProjectLockedError, match="open in another session"):
                await run_session(
                    project,
                    "acme",
                    registry=fixture_registry(),
                    containers=FakeContainerCli(),
                    transport=dns_transport(),
                    prompt_input=pipe,
                    prompt_output=DummyOutput(),
                    console=console,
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

    with create_pipe_input() as pipe:
        session_task = asyncio.create_task(
            run_session(
                project,
                "acme",
                registry=fixture_registry(),
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
                prompt_input=pipe,
                prompt_output=DummyOutput(),
                console=console,
                on_lead_finished=lambda _s, _f: _set_event(finished_event),
            )
        )
        pipe.send_text("/leads\n/approve l1\n")
        await asyncio.wait_for(finished_event.wait(), timeout=5.0)
        pipe.send_text("/leads\n/leads proposed\n/leads done\n/quit\n")
        await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "l1" in out
    assert "infra-mapper" in out
    assert "passive" in out
    assert "blackboard" in out
    assert "from new seeds" in out
    assert "Lead l1 (infra-mapper) done." in out
    assert "l2" in out

    # Verify /leads after completion shows l1 done and l2 proposed, and audit records analyst.
    async with await Store.open(project) as store:
        leads = await store.list_leads("acme")
        assert [(lead.id, lead.state) for lead in leads] == [
            (VanteId.parse("l1"), LeadState.DONE),
            (VanteId.parse("l2"), LeadState.PROPOSED),
        ]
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
    with create_pipe_input() as pipe:
        pipe.send_text("/dismiss l1 l3-l5\n/dismiss l7\n/dismiss l5-l3\n/quit\n")
        await run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            transport=dns_transport(),
            prompt_input=pipe,
            prompt_output=DummyOutput(),
            console=console,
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
    install_model(monkeypatch, lambda *_: next(scripts))

    finished_leads: list[VanteId] = []
    two_done = asyncio.Event()

    async def on_finish(_session: Any, finished: Any) -> None:
        finished_leads.append(finished.lead.id)
        if len(finished_leads) == 2:
            two_done.set()

    console, buf = capture_console()
    with create_pipe_input() as pipe:
        session_task = asyncio.create_task(
            run_session(
                project,
                "acme",
                registry=fixture_registry(),
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
                prompt_input=pipe,
                prompt_output=DummyOutput(),
                console=console,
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
    with create_pipe_input() as pipe2:
        pipe2.send_text("/auto\n/quit\n")
        await run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            transport=dns_transport(),
            prompt_input=pipe2,
            prompt_output=DummyOutput(),
            console=console2,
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

    with create_pipe_input() as pipe:
        session_task = asyncio.create_task(
            run_session(
                project,
                "acme",
                registry=fixture_registry(),
                containers=FakeContainerCli(),
                transport=dns_transport(),
                prompt_input=pipe,
                prompt_output=DummyOutput(),
                console=console,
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

    with create_pipe_input() as pipe:
        session_task = asyncio.create_task(
            run_session(
                project,
                "acme",
                registry=fixture_registry(),
                containers=containers,
                transport=dns_transport(),
                prompt_input=pipe,
                prompt_output=DummyOutput(),
                console=console,
            )
        )
        pipe.send_text("/approve l1\n")
        await asyncio.wait_for(container_started.wait(), timeout=5.0)
        pipe.send_text("/jobs\n/cancel l1\n/jobs\n/quit\n")
        await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "l1" in out
    assert "running" in out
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

    console, buf = capture_console()
    with create_pipe_input() as pipe:
        pipe.send_text("/entity e1\n/entity e2\n/entity e99\n/entity l1\n/quit\n")
        await run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            transport=dns_transport(),
            prompt_input=pipe,
            prompt_output=DummyOutput(),
            console=console,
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
    assert "e99" in out
    assert "not an entity ID" in out


async def test_status_help_unknown_suggestions_and_future_milestone_commands(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path, purpose="Check status and help")
    console, buf = capture_console()

    with create_pipe_input() as pipe:
        pipe.send_text(
            "/status\n/help\n/aprove\n/zzz\n"
            "/claims\n/seed domain:foo.com\n/budget\n/graph\n/report\n/quit\n"
        )
        await run_session(
            project,
            "acme",
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            transport=dns_transport(),
            prompt_input=pipe,
            prompt_output=DummyOutput(),
            console=console,
        )

    out = buf.getvalue()
    assert "Check status and help" in out
    assert "/leads" in out
    assert "/approve" in out
    assert "Did you mean '/approve'" in out
    assert "Unknown command '/zzz'" in out
    # Milestone notices
    assert "M4" in out
    assert "M5" in out
    for cmd, milestone in [
        ("/claims", "M4"),
        ("/seed", "M4"),
        ("/budget", "M4"),
        ("/graph", "M5"),
        ("/report", "M5"),
    ]:
        assert any(cmd in line and milestone in line for line in out.splitlines()), (
            f"expected {cmd} to mention {milestone} in:\n{out}"
        )


async def test_quit_and_ctrl_d_with_running_job_ask_first_and_cancel_on_confirm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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

    with create_pipe_input() as pipe:
        session_task = asyncio.create_task(
            run_session(
                project,
                "acme",
                registry=fixture_registry(),
                containers=containers,
                transport=dns_transport(),
                prompt_input=pipe,
                prompt_output=DummyOutput(),
                console=console,
            )
        )
        pipe.send_text("/approve l1\n")
        await asyncio.wait_for(container_started.wait(), timeout=5.0)
        # /quit with running job -> say 'n' -> still running; then Ctrl-C cancels input only;
        # then Ctrl-D -> say 'y' -> cancels running job and exits!
        pipe.send_text("/quit\nn\n/jobs\npartial input\x03\x04y\n")
        await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "Cancel" in out or "cancel" in out
    assert "running" in out
    assert len(containers.kills) >= 1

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
    assert texts("/cancel l") == ["l2"]
    assert "e1" in texts("tell me about e")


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
    install_model(monkeypatch, lambda *_: fake)
    finished = asyncio.Event()
    chats: list[str] = []

    async def capture_chat(_session: Any, message: str) -> None:
        chats.append(message)

    console, buf = capture_console()
    with create_pipe_input() as pipe:
        session_task = asyncio.create_task(
            run_session(
                project,
                "acme",
                registry=fixture_registry(),
                containers=FakeContainerCli(),
                transport=dns_transport(),
                prompt_input=pipe,
                prompt_output=DummyOutput(),
                console=console,
                on_chat=capture_chat,
                on_lead_finished=lambda _s, _f: _set_event(finished),
            )
        )
        pipe.send_text(
            "/leads proposed\n/leads open\n/leads bogus\nwhat happened to l1?\n/approve l1\n"
        )
        await asyncio.wait_for(finished.wait(), timeout=5.0)
        pipe.send_text("/leads done\n/quit\n")
        await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "No proposed leads." in out
    assert "Unknown lead state 'bogus'" in out
    assert chats == ["what happened to l1?"]
    assert "Lead l1 (infra-mapper) done." in out

    async with await Store.open(project) as store:
        lead = await store.get_lead(VanteId.parse("l1"))
        assert lead.state is LeadState.DONE
        assert lead.result_summary == "Retry succeeded."
