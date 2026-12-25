"""Opening and closing a session: header, recovery, history file, shutdown and summary."""

import asyncio
from pathlib import Path
from typing import Any, override

import pytest
from fake_containers import DAEMON_DOWN, FakeContainerCli
from fake_dns import dns_transport
from fake_llm import FAKE_LEAD, ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import (
    FOUND_WWW,
    fixture_registry,
)
from fake_terminal import PanelOutput, Script, capture_console
from session_support import set_event, setup_project

from vante import __version__
from vante.agents import LeadDispatcher, Surroundings
from vante.container_runner import Completed
from vante.project import (
    INVESTIGATIONS_DIR,
    ProjectLockedError,
    project_lock,
)
from vante.schema import (
    VanteId,
)
from vante.session import SessionHost, run_session
from vante.store import Actor, LeadState, LeadTransition, Store

pytestmark = pytest.mark.usefixtures("session_environment")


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
            surroundings=Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
            host=SessionHost(driver=pipe.drive(output, console)),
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
        await tx.transition_lead(
            VanteId.parse("l1"), LeadTransition(LeadState.APPROVED, Actor.ANALYST)
        )
        await tx.transition_lead(
            VanteId.parse("l1"), LeadTransition(LeadState.RUNNING, Actor.SYSTEM)
        )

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
            surroundings=Surroundings(
                registry=fixture_registry(), containers=stopped, transport=dns_transport()
            ),
            host=SessionHost(
                driver=pipe.drive(PanelOutput(), console),
                on_lead_finished=lambda _s, _f: set_event(finished_event),
            ),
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
                surroundings=Surroundings(
                    registry=fixture_registry(),
                    containers=FakeContainerCli(),
                    transport=dns_transport(),
                ),
                host=SessionHost(driver=pipe.drive(PanelOutput(), console)),
            )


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
        surroundings=Surroundings(
            registry=fixture_registry(), containers=FakeContainerCli(), transport=dns_transport()
        ),
        host=SessionHost(driver=pipe.drive(PanelOutput(), console)),
    )

    history_text = (project / "investigations" / "acme" / ".history").read_text(encoding="utf-8")
    assert api_key not in history_text
    assert "[REDACTED:" in history_text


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
            surroundings=Surroundings(
                registry=fixture_registry(), containers=containers, transport=dns_transport()
            ),
            host=SessionHost(driver=pipe.drive(PanelOutput(), console)),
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
            surroundings=Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
            host=SessionHost(driver=Script().drive(PanelOutput(), console)),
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
            surroundings=Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
            host=SessionHost(driver=fail_to_start),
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
            surroundings=Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
            host=SessionHost(driver=Script().drive(PanelOutput(), console)),
        )
    assert capsys.readouterr().out == ""
