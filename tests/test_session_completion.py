"""What the session's input completes."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import (
    FOUND_WWW,
    fixture_registry,
)
from fake_terminal import PanelOutput, Script, capture_console
from session_support import setup_project

from vante.agents import Surroundings
from vante.schema import (
    EntityType,
)
from vante.session import SessionHost, run_session
from vante.store import Store

pytestmark = pytest.mark.usefixtures("session_environment")


def test_session_completer_completes_commands_arguments_and_vante_ids() -> None:
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document

    from vante.session._command_definition import CompletionSnapshot
    from vante.session._commands import VanteCompleter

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

    from vante.session._command_definition import CompletionSnapshot
    from vante.session._commands import VanteCompleter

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
        completer = session.view.completer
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
            surroundings=Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
            host=SessionHost(driver=pipe.drive(PanelOutput(), console), on_lead_finished=on_finish),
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
