"""The conversation a lead agent turn starts from: trimming, lost checkpoints, cut-short turns."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fake_containers import FakeContainerCli
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import fixture_registry
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from lead_support import turn_setup

from vante.agents import chat_turn, investigation_thread_id, open_checkpointer
from vante.config import load_config
from vante.project import CHECKPOINTS_NAME
from vante.schema import VanteId
from vante.specialists import AdapterEnvironment, specialist_capabilities
from vante.store import Actor, LeadState, LeadTransition, NewLead, Store

pytestmark = pytest.mark.usefixtures("session_environment")


@pytest.fixture
def project(lead_project: Path) -> Path:
    return lead_project


async def test_message_trimming_keeps_system_prompt_and_recent_messages_while_checkpoint_keeps_all(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            "answer-1",
            "answer-2",
            "answer-3",
            "answer-4",
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    containers = FakeContainerCli()
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(AdapterEnvironment(config, reg, containers))

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        for i in range(1, 5):
            await chat_turn(
                turn_setup(store, checkpointer, config, caps, max_messages=4), f"question-{i}"
            )
        stored = await checkpointer.aget_tuple(
            {"configurable": {"thread_id": investigation_thread_id("acme")}}
        )

    # Call 4 had 7 messages in checkpoint (q1,a1,q2,a2,q3,a3,q4); trimmed to recent <= 4
    # starting cleanly at a HumanMessage, with SystemMessage prepended.
    sent = fake.calls[3].messages
    assert isinstance(sent[0], SystemMessage)
    non_system = sent[1:]
    assert len(non_system) <= 4
    assert isinstance(non_system[0], HumanMessage)
    contents = [str(m.content) for m in non_system]
    assert "question-1" not in contents
    assert "question-2" not in contents
    assert contents == ["question-3", "answer-3", "question-4"]

    # Older messages stay in checkpoints.db even though they weren't sent.
    assert stored is not None
    checkpoint_messages = stored.checkpoint["channel_values"]["messages"]
    assert [str(m.content) for m in checkpoint_messages] == [
        "question-1",
        "answer-1",
        "question-2",
        "answer-2",
        "question-3",
        "answer-3",
        "question-4",
        "answer-4",
    ]


async def test_deleting_checkpoints_db_keeps_brief_and_starts_fresh_conversation(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with await Store.open(project) as store:
        async with store.write() as tx:
            l1 = await tx.create_lead(
                "acme", NewLead("infra-mapper", [VanteId.parse("e1")], "map seed", Actor.BLACKBOARD)
            )
            await tx.transition_lead(l1.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST))
            await tx.transition_lead(l1.id, LeadTransition(LeadState.RUNNING, Actor.SYSTEM))
            await tx.transition_lead(
                l1.id,
                LeadTransition(LeadState.DONE, Actor.SYSTEM, result_summary="Mapped example.com."),
            )

        first_fake = ScriptedChatModel(
            script=[
                "Reported l1.",
                "Stored brief: example.com mapped cleanly.",
                "First chat answer.",
            ]
        )
        install_model(monkeypatch, lambda *_: first_fake)
        reg = fixture_registry()
        containers = FakeContainerCli()
        config = load_config(
            project_dir=project, investigation_dir=project / "investigations" / "acme"
        )
        caps = await specialist_capabilities(AdapterEnvironment(config, reg, containers))

        async with open_checkpointer(project) as checkpointer:
            await chat_turn(
                turn_setup(store, checkpointer, config, caps),
                "Remember this secret phrase: alpha-bravo.",
            )

        # Delete checkpoints.db and any WAL/SHM files.
        for path in project.glob(f"{CHECKPOINTS_NAME}*"):
            path.unlink()
        assert not (project / CHECKPOINTS_NAME).exists()

        # Brief is still in vante.db and the next chat starts a fresh conversation from it.
        inv = await store.get_investigation("acme")
        assert inv.brief == "Stored brief: example.com mapped cleanly."

        fresh_fake = ScriptedChatModel(script=["Fresh answer using stored brief."])
        install_model(monkeypatch, lambda *_: fresh_fake)

        async with open_checkpointer(project) as checkpointer:
            result = await chat_turn(turn_setup(store, checkpointer, config, caps), "Where are we?")

    assert result.reply == "Fresh answer using stored brief."
    sent = fresh_fake.calls[0].messages
    assert len(sent) == 2
    assert isinstance(sent[0], SystemMessage)
    assert "Stored brief: example.com mapped cleanly." in str(sent[0].content)
    assert isinstance(sent[1], HumanMessage)
    assert sent[1].content == "Where are we?"
    assert "alpha-bravo" not in "\n".join(str(m.content) for m in sent)


async def test_unanswered_tool_call_continues_from_last_complete_turn_without_dangling_calls(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = fixture_registry()
    containers = FakeContainerCli()
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(AdapterEnvironment(config, reg, containers))

    # Turn 1 completes cleanly.
    fake1 = ScriptedChatModel(script=["First turn complete."])
    install_model(monkeypatch, lambda *_: fake1)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        await chat_turn(turn_setup(store, checkpointer, config, caps), "Turn 1 question")

        # Turn 2 emits a tool call, then is cancelled mid-tool before any ToolMessage is written.
        tool_started = asyncio.Event()
        orig_find_entities = store.list_entities

        async def hanging_list_entities(*args: Any, **kwargs: Any) -> Any:
            tool_started.set()
            await asyncio.sleep(60)
            return await orig_find_entities(*args, **kwargs)

        monkeypatch.setattr(store, "list_entities", hanging_list_entities)
        fake2 = ScriptedChatModel(
            script=[
                ScriptedTurn(
                    tool_calls=(ScriptedCall("find_entities", {}, id="dangling_call_1"),),
                )
            ]
        )
        install_model(monkeypatch, lambda *_: fake2)

        task = asyncio.create_task(
            chat_turn(turn_setup(store, checkpointer, config, caps), "Turn 2 interrupted")
        )
        await tool_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Confirm the latest checkpoint currently ends in an unanswered tool call.
        latest_before = await checkpointer.aget_tuple(
            {"configurable": {"thread_id": investigation_thread_id("acme")}}
        )
        assert latest_before is not None
        msgs_before = latest_before.checkpoint["channel_values"]["messages"]
        assert isinstance(msgs_before[-1], AIMessage)
        assert msgs_before[-1].tool_calls

        # Turn 3 continues from Turn 1's complete checkpoint; fake receives no dangling tool call
        # and no trace of Turn 2.
        monkeypatch.setattr(store, "list_entities", orig_find_entities)
        fake3 = ScriptedChatModel(script=["Turn 3 recovered cleanly."])
        install_model(monkeypatch, lambda *_: fake3)

        recovered = await chat_turn(
            turn_setup(store, checkpointer, config, caps), "Turn 3 question"
        )

    assert recovered.reply == "Turn 3 recovered cleanly."
    sent = fake3.calls[0].messages
    assert isinstance(sent[0], SystemMessage)
    assert [(type(m), str(m.content)) for m in sent[1:]] == [
        (HumanMessage, "Turn 1 question"),
        (AIMessage, "First turn complete."),
        (HumanMessage, "Turn 3 question"),
    ]
    assert not any(isinstance(m, AIMessage) and m.tool_calls for m in sent)


async def test_cut_short_first_turn_deletes_thread_and_starts_empty(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = fixture_registry()
    containers = FakeContainerCli()
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(AdapterEnvironment(config, reg, containers))

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        tool_started = asyncio.Event()
        orig_list = store.list_entities

        async def hanging_list(*args: Any, **kwargs: Any) -> Any:
            tool_started.set()
            await asyncio.sleep(60)
            return await orig_list(*args, **kwargs)

        monkeypatch.setattr(store, "list_entities", hanging_list)
        fake1 = ScriptedChatModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("find_entities", {}),))]
        )
        install_model(monkeypatch, lambda *_: fake1)

        task = asyncio.create_task(
            chat_turn(turn_setup(store, checkpointer, config, caps), "Aborted first turn")
        )
        await tool_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Next turn sees no complete checkpoint, deletes the thread, and starts fresh.
        monkeypatch.setattr(store, "list_entities", orig_list)
        fake2 = ScriptedChatModel(script=["Clean start."])
        install_model(monkeypatch, lambda *_: fake2)

        result = await chat_turn(
            turn_setup(store, checkpointer, config, caps), "Fresh first question"
        )
        # Verify checkpoints.db has only the fresh turn's messages and no trace of the aborted one.
        latest = await checkpointer.aget_tuple(
            {"configurable": {"thread_id": investigation_thread_id("acme")}}
        )

    assert result.reply == "Clean start."
    sent = fake2.calls[0].messages
    assert len(sent) == 2
    assert isinstance(sent[0], SystemMessage)
    assert isinstance(sent[1], HumanMessage)
    assert sent[1].content == "Fresh first question"
    assert latest is not None
    assert [str(m.content) for m in latest.checkpoint["channel_values"]["messages"]] == [
        "Fresh first question",
        "Clean start.",
    ]


async def test_trim_messages_keeps_current_turn_from_human_when_tool_heavy_turn_exceeds_limit(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            # Turn 1 completes cleanly (2 messages).
            "Turn 1 answer.",
            # Turn 2 does 3 sequential tool calls (1 Human + 3*(AI+Tool) = 7 > max_messages=4).
            ScriptedTurn(tool_calls=(ScriptedCall("find_entities", {"type": "domain"}, id="c1"),)),
            ScriptedTurn(tool_calls=(ScriptedCall("find_entities", {"type": "domain"}, id="c2"),)),
            ScriptedTurn(tool_calls=(ScriptedCall("find_entities", {"type": "domain"}, id="c3"),)),
            "Turn 2 final answer.",
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    containers = FakeContainerCli()
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(AdapterEnvironment(config, reg, containers))

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        await chat_turn(turn_setup(store, checkpointer, config, caps, max_messages=4), "Turn 1")
        result = await chat_turn(
            turn_setup(store, checkpointer, config, caps, max_messages=4), "Turn 2 heavy"
        )

    assert result.reply == "Turn 2 final answer."
    # Every model call in Turn 2 (calls 1..4) must start with SystemMessage then HumanMessage
    # and keep every AIMessage tool call paired with its ToolMessage.
    for call in fake.calls[1:]:
        non_system = call.messages[1:]
        assert non_system
        assert isinstance(non_system[0], HumanMessage)
        call_ids = {
            c["id"]
            for m in non_system
            if isinstance(m, AIMessage)
            for c in m.tool_calls
            if c.get("id") is not None
        }
        tool_ids = {m.tool_call_id for m in non_system if isinstance(m, ToolMessage)}
        assert call_ids == tool_ids

    # Once history exceeds max_messages=4 (calls 2..4), Turn 1 is dropped and Turn 2's
    # HumanMessage is kept all the way to the end, even past max_messages=4 (7 messages).
    for call in fake.calls[2:]:
        assert call.messages[1].content == "Turn 2 heavy"
    assert len(fake.calls[4].messages[1:]) == 7


async def test_trim_messages_with_small_limit_and_parallel_tool_calls_never_splits_tool_results(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            "Earlier answer.",
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("find_entities", {"type": "domain"}, id="p1"),
                    ScriptedCall("list_open_leads", {}, id="p2"),
                    ScriptedCall("find_entities", {"type": "ip"}, id="p3"),
                )
            ),
            "All three parallel calls answered.",
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    containers = FakeContainerCli()
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(AdapterEnvironment(config, reg, containers))

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        await chat_turn(
            turn_setup(store, checkpointer, config, caps, max_messages=2), "Earlier question"
        )
        result = await chat_turn(
            turn_setup(store, checkpointer, config, caps, max_messages=2), "Run parallel checks"
        )

    assert result.reply == "All three parallel calls answered."
    # Final call received [Human("Run parallel checks"), AI(p1,p2,p3), Tool(p1), Tool(p2), Tool(p3)]
    final_non_system = fake.calls[2].messages[1:]
    assert isinstance(final_non_system[0], HumanMessage)
    assert final_non_system[0].content == "Run parallel checks"
    assert isinstance(final_non_system[1], AIMessage)
    assert [c["id"] for c in final_non_system[1].tool_calls] == ["p1", "p2", "p3"]
    assert [m.tool_call_id for m in final_non_system[2:] if isinstance(m, ToolMessage)] == [
        "p1",
        "p2",
        "p3",
    ]
