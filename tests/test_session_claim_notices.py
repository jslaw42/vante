"""Claim activity in the session: new claims in the transcript, outstanding ones in `/status`."""

import asyncio
import io
from pathlib import Path
from typing import Any, override

import pytest
from fake_containers import FakeContainerCli
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn
from fake_terminal import PanelOutput, create_pipe_input
from rich.console import Console
from test_session import (
    capture_console,
    environment,
    fixture_registry,
    install_model,
    scripted_session,
    setup_project,
)
from test_session_claim_decisions import proposed_claims

from vante.session import run_session
from vante.store import ClaimStatus, Store

__all__ = ["environment"]

LONG_NAME = "Acme International Holdings and Subsidiaries of the Greater Metropolitan Area"


def entity(type_: str, value: str) -> ScriptedCall:
    args = {
        "type": type_,
        "value": value,
        "confidence": 0.9,
        "rationale": "the analyst said so",
        "cites_message": True,
    }
    return ScriptedCall("propose_entity", args)


def relation(source: str, type_: str, target: str) -> ScriptedCall:
    args = {
        "source": source,
        "type": type_,
        "target": target,
        "confidence": 0.7,
        "rationale": "the analyst said so",
        "cites_message": True,
    }
    return ScriptedCall("propose_relation", args)


def notices(out: str) -> list[str]:
    return [line.strip() for line in out.splitlines() if line.strip().startswith("Proposed c")]


async def test_new_claims_appear_once_each_and_repeats_stay_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    stated = entity("email", "jane@acme.example")
    model = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    entity("person", "Jane Doe"),
                    entity("organization", "Acme"),
                )
            ),
            ScriptedTurn(tool_calls=(relation("c1", "employed_by", "c2"),)),
            "Proposed c1, c2 and c3.",
            ScriptedTurn(tool_calls=(stated,)),
            ScriptedTurn(tool_calls=(stated,)),
            "Proposed c4.",
        ]
    )
    install_model(monkeypatch, lambda *_: model)

    out = await scripted_session(
        project,
        "Jane Doe works at Acme\n",
        ("Proposed c1, c2 and c3.", "She writes from jane@acme.example\n"),
        ("Proposed c4.", "/status\n"),
        ("Claims:", ""),
    )

    assert notices(out) == [
        "Proposed c1 for review: person: Jane Doe",
        "Proposed c2 for review: organization: Acme",
        "Proposed c3 for review: c1 -[employed_by]-> c2",
        "Proposed c4 for review: email: jane@acme.example",
    ]
    assert "Claims: 4 proposed in this project · /claims to review" in out


async def test_a_claim_notice_stays_on_one_line_in_a_narrow_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    model = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(entity("organization", LONG_NAME),)), "Proposed c1."]
    )
    install_model(monkeypatch, lambda *_: model)
    buf = io.StringIO()

    out = await scripted_session(
        project,
        f"{LONG_NAME} is a client\n",
        ("Proposed c1.", ""),
        capture=(Console(file=buf, width=40, no_color=True), buf),
    )

    (line,) = [line for line in out.splitlines() if "Proposed c1 for review" in line]
    assert len(line) <= 40
    assert line.rstrip().endswith("…")


async def test_status_counts_outstanding_project_claims_after_decisions_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claims from another investigation count; deciding them there takes them off, offline."""
    monkeypatch.delenv("VANTE_MODELS__LEAD")
    project = await setup_project(tmp_path)
    claims = await proposed_claims(project)

    before = await scripted_session(project, "/status\n")
    async with await Store.open(project) as store:
        async with store.write() as tx:
            await tx.confirm_claim(claims.jane, investigation="beta")
        async with store.write() as tx:
            await tx.reject_claim(claims.acme_corp, investigation="beta")
        assert await store.count_claims(ClaimStatus.PROPOSED) == 1
    after = await scripted_session(project, "/status\n")
    async with await Store.open(project) as store, store.write() as tx:
        await tx.reject_claim(claims.employed_by, investigation="beta")
    none_left = await scripted_session(project, "/status\n")

    assert "no lead model" in before
    assert "Claims: 3 proposed in this project · /claims to review" in before
    # The relation stays proposed, though rejecting its endpoint blocks it.
    assert "Claims: 1 proposed in this project · /claims to review" in after
    assert "Claims: none awaiting review" in none_left
    for out in (before, after, none_left):
        assert out.index("LLM usage:") < out.index("Claims:")


async def test_claims_can_be_reviewed_while_a_background_job_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()

    class GatedModel(ScriptedChatModel):
        @override
        async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
            await gate.wait()
            return await super()._agenerate(*args, **kwargs)

    project = await setup_project(tmp_path)
    claims = await proposed_claims(project)
    specialist = GatedModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Nothing new."}),))]
    )
    install_model(monkeypatch, lambda *_: specialist)
    console, buf = capture_console()
    output = PanelOutput()

    with create_pipe_input() as pipe:
        task = asyncio.create_task(
            run_session(
                project,
                "acme",
                registry=fixture_registry(),
                containers=FakeContainerCli(),
                prompt_input=pipe,
                prompt_output=output,
                console=console,
            )
        )
        try:
            async with asyncio.timeout(5):
                pipe.send_text("/approve l1\n")
                await output.showing("1 running · 0 queued")
                pipe.send_text(f"/confirm {claims.jane}\n/status\n")
                while "Claims:" not in buf.getvalue():
                    await asyncio.sleep(0.01)
                screen = output.screen()
        finally:
            gate.set()
            pipe.send_text("/quit\ny\n")
            await asyncio.wait_for(task, 5)
    async with await Store.open(project) as store:
        jane = await store.get_claim(claims.jane)

    out = buf.getvalue()
    assert jane.status is ClaimStatus.CONFIRMED
    assert f"Confirmed {claims.jane}" in out
    assert "Claims: 2 proposed in this project · /claims to review" in out
    assert "Active jobs: 1 (l1)" in out
    # Claims get no panel of their own: the footer keeps to jobs and leads.
    assert "claim" not in screen.lower()


async def test_claim_after_streamed_text_keeps_its_id_in_a_tiny_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    model = ScriptedChatModel(
        script=[
            ScriptedTurn(content="Checking", tool_calls=(entity("person", "Jane Doe"),)),
            "Recorded",
        ]
    )
    install_model(monkeypatch, lambda *_: model)
    buf = io.StringIO()
    out = await scripted_session(
        project,
        "Jane Doe\n",
        ("Recorded", ""),
        capture=(Console(file=buf, width=12, no_color=True), buf),
    )
    assert out.count("c1") == 1
    assert out.index("Checking") < out.index("Recorded") < out.index("c1")


async def test_specialist_claims_appear_once_at_finish_and_name_the_lead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    citation = {"evidence": ["v1"], "confidence": 0.8, "rationale": "From the domain"}
    company = ScriptedCall("propose_entity", dict(citation, type="organization", value="Acme"))
    owns = ScriptedCall("propose_relation", dict(citation, source="c1", type="owns", target="e1"))
    model = ScriptedChatModel(
        script=[
            ScriptedTurn(tool_calls=(entity("person", "Invented analyst"),)),
            ScriptedTurn(tool_calls=(company,)),
            ScriptedTurn(tool_calls=(owns,)),
            ScriptedTurn(tool_calls=(owns,)),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Check c2."}),)),
            "Report received.",
            "New brief.",
        ]
    )
    install_model(monkeypatch, lambda *_: model)
    out = await scripted_session(
        project, "/approve l1\n", ("Lead l1 (infra-mapper) done", "/claims c2\n"), ("Origin:", "")
    )
    assert notices(out) == [
        "Proposed c1 for review: organization: Acme",
        "Proposed c2 for review: c1 -[owns]-> e1",
    ]
    assert out.index("Lead l1 (infra-mapper) done") < out.index("Proposed c1 for review")
    assert "Origin: acme · lead l1" in out
