"""Lead agent turns through vante's real HTTP transport: broken replies, retries and reasoning."""

import json
from pathlib import Path
from typing import Any

import pytest
from fake_containers import FakeContainerCli
from fake_provider import FakeEndpoint, Reply, Status
from fake_provider import ToolCall as ProviderToolCall
from fake_registry import fixture_registry
from gateway_support import configure_gateway
from lead_support import turn_setup

from vante.agents import (
    ChatTurnResult,
    TurnCallbacks,
    chat_turn,
    observe_thinking,
    open_checkpointer,
)
from vante.config import load_config
from vante.project import CHECKPOINTS_NAME
from vante.specialists import AdapterEnvironment, specialist_capabilities
from vante.store import Store

pytestmark = pytest.mark.usefixtures("session_environment")


@pytest.fixture
def project(lead_project: Path) -> Path:
    return lead_project


async def _chat_against(
    project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, endpoint: FakeEndpoint
) -> tuple[ChatTurnResult | BaseException, list[str], list[Any]]:
    configure_gateway(monkeypatch, tmp_path)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(
        AdapterEnvironment(config, fixture_registry(), FakeContainerCli())
    )
    shown: list[str] = []
    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        try:
            result: ChatTurnResult | BaseException = await chat_turn(
                turn_setup(store, checkpointer, config, caps, llm_network=endpoint.network),
                "What do we have?",
                TurnCallbacks(on_text=shown.append),
            )
        except Exception as error:  # noqa: BLE001 - the tests check it
            result = error
        usage = await store.list_usage("acme")
    return result, shown, usage


async def test_a_reply_that_breaks_off_mid_stream_is_never_asked_for_again(
    project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The role event, then "We ", "have" and the connection drops.
    endpoint = FakeEndpoint(replies=[Reply(text="", chunks=["We ", "have", " e1."], drop_after=3)])

    result, shown, usage = await _chat_against(project, monkeypatch, tmp_path, endpoint)

    assert isinstance(result, Exception)
    # At most what arrived is shown, once: the redactor may still hold back its tail.
    assert "We have".startswith("".join(shown))
    assert len(endpoint.chat_requests()) == 1
    assert endpoint.bodies()[0]["stream"] is True
    assert usage == []  # the provider reported no usage for the broken-off reply


async def test_a_rate_limited_chat_turn_recovers_and_records_one_usage_row(
    project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    endpoint = FakeEndpoint(replies=[Status(429), Reply(text="", chunks=["We have e1."])])

    result, shown, usage = await _chat_against(project, monkeypatch, tmp_path, endpoint)

    assert isinstance(result, ChatTurnResult)
    assert result.reply == "We have e1."
    assert "".join(shown) == "We have e1."
    assert len(endpoint.chat_requests()) == 2
    assert [(row.model, row.returned_model, row.input_tokens) for row in usage] == [
        ("gateway:big-model", "big-model", 3)
    ]


# Thinking: reasoning text an endpoint returns


THINKING_KEY = "sk-gw-split-secret-0123456789"


async def _think_against(
    project: Path, endpoint: FakeEndpoint, *, texts: tuple[str, ...] = ("What do we have?",)
) -> tuple[list[tuple[str, str | None, int]], list[str]]:
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(
        AdapterEnvironment(config, fixture_registry(), FakeContainerCli())
    )
    events: list[tuple[str, str | None, int]] = []
    shown: list[str] = []
    with observe_thinking(lambda source, text, seconds: events.append((source, text, seconds))):
        async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
            for text in texts:
                await chat_turn(
                    turn_setup(store, checkpointer, config, caps, llm_network=endpoint.network),
                    text,
                    TurnCallbacks(on_text=shown.append),
                )
    return events, shown


def _thoughts(events: list[tuple[str, str | None, int]]) -> list[str]:
    """The reasoning of each model call, in order: its deltas up to the call's end."""
    calls: list[str] = []
    current = ""
    for source, text, _ in events:
        assert source == "lead"
        if text is None:
            calls.append(current)
            current = ""
        else:
            current += text
    assert current == ""  # every call that thought ended with a timing event
    return calls


async def test_streamed_reasoning_is_redacted_for_the_panel_and_never_sent_back_or_saved(
    project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lookup = ProviderToolCall("find_entities", json.dumps({"type": "domain"}), id="call_find")
    endpoint = FakeEndpoint(
        replies=[
            # The key arrives split across two reasoning deltas.
            Reply(
                text="",
                reasoning=["private sk-gw-split-", "secret-0123456789 notes"],
                tool_calls=[lookup],
            ),
            Reply(text="Answer", reasoning=["more ", "notes"]),
            Reply(text="Follow-up"),
        ]
    )

    configure_gateway(monkeypatch, tmp_path, key=THINKING_KEY)
    monkeypatch.setenv("VANTE_THINKING__LEAD", "medium")
    events, shown = await _think_against(project, endpoint, texts=("What do we have?", "And now?"))

    assert _thoughts(events) == [
        "private [REDACTED:providers.gateway.api_key] notes",
        "more notes",
    ]
    assert all(THINKING_KEY not in (text or "") for _, text, _ in events)
    assert "".join(shown) == "AnswerFollow-up"
    for body in endpoint.bodies()[1:]:
        sent = json.dumps(body["messages"])
        assert "private" not in sent
        assert "more notes" not in sent
        assert "reasoning" not in sent
    saved = (project / CHECKPOINTS_NAME).read_bytes()
    assert b"private" not in saved
    assert b"more notes" not in saved


@pytest.mark.parametrize("streaming", [True, False], ids=["streamed", "complete"])
@pytest.mark.parametrize("field", ["reasoning_content", "reasoning"])
async def test_reasoning_in_either_field_is_shown_whether_or_not_the_endpoint_streams(
    project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, streaming: bool, field: str
) -> None:
    endpoint = FakeEndpoint(
        replies=[Reply(text="Answer", reasoning=["weighing ", "e1"], reasoning_field=field)]
    )

    configure_gateway(monkeypatch, tmp_path, key=THINKING_KEY, streaming=streaming)
    monkeypatch.setenv("VANTE_THINKING__LEAD", "medium")
    events, shown = await _think_against(project, endpoint)

    assert _thoughts(events) == ["weighing e1"]
    assert "".join(shown) == "Answer"
    assert endpoint.bodies()[0]["reasoning_effort"] == "medium"


async def test_with_thinking_off_returned_reasoning_is_neither_shown_nor_saved(
    project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    endpoint = FakeEndpoint(replies=[Reply(text="Answer", reasoning=["private ", "notes"])])

    configure_gateway(monkeypatch, tmp_path, key=THINKING_KEY)
    monkeypatch.setenv("VANTE_THINKING__LEAD", "off")
    events, shown = await _think_against(project, endpoint)

    assert events == []
    assert "".join(shown) == "Answer"
    assert "reasoning_effort" not in endpoint.bodies()[0]
    assert b"private" not in (project / CHECKPOINTS_NAME).read_bytes()
