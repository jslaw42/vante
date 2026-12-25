"""Chat and report turns: what they deliver and how they fail."""

import asyncio
from pathlib import Path
from typing import Any, override

import pytest
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import (
    FOUND_WWW,
    fixture_registry,
)
from fake_terminal import PanelOutput, Script, capture_console
from session_support import scripted_session, setup_project

from vante.agents import Surroundings
from vante.config import ModelRole
from vante.error_log import error_log_path, install_error_log
from vante.schema import (
    VanteId,
)
from vante.session import SessionHost, run_session
from vante.store import Actor, LeadState, LeadTransition, Store

pytestmark = pytest.mark.usefixtures("session_environment")


async def test_a_failed_turn_is_shown_as_a_message_and_logged_with_its_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api_key = "sk-ant-turn-failure-key-66666"
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", api_key)
    install_error_log()
    project = await setup_project(tmp_path)

    async def broken_chat(_session: Any, _text: str) -> None:
        # Only now: `/quit` cancels a turn that hasn't failed yet.
        pipe.send_text("/quit\n")
        raise RuntimeError(f"the turn broke on {api_key}")

    console, buf = capture_console()
    pipe = Script()
    pipe.send_text("a question about the case\n")
    await run_session(
        project,
        "acme",
        surroundings=Surroundings(
            registry=fixture_registry(), containers=FakeContainerCli(), transport=dns_transport()
        ),
        host=SessionHost(driver=pipe.drive(PanelOutput(), console), on_chat=broken_chat),
    )

    out = buf.getvalue()
    assert "the turn broke on [REDACTED:" in out
    assert "Traceback" not in out
    log = error_log_path().read_text()
    assert "in broken_chat" in log
    assert "RuntimeError: the turn broke on [REDACTED:" in log
    assert api_key not in log
    assert "a question about the case" not in log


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
            surroundings=Surroundings(
                registry=fixture_registry(), containers=FakeContainerCli(stdout=FOUND_WWW)
            ),
            host=SessionHost(driver=pipe.drive(output, console)),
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
        await tx.transition_lead(lid, LeadTransition(LeadState.APPROVED, Actor.ANALYST))
        await tx.transition_lead(lid, LeadTransition(LeadState.RUNNING, Actor.SYSTEM))
        await tx.transition_lead(
            lid, LeadTransition(LeadState.FAILED, Actor.SYSTEM, error="timeout")
        )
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


async def test_quit_during_report_commit_still_shows_committed_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import AsyncGenerator
    from contextlib import asynccontextmanager

    from vante.store import Transaction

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
            surroundings=Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
            host=SessionHost(driver=pipe.drive(PanelOutput(), console)),
        )
    async with await Store.open(project) as store:
        assert (await store.get_lead(VanteId.parse("l1"))).reported_at is not None
    assert buf.getvalue().splitlines().count("• Mapping complete.") == 1
