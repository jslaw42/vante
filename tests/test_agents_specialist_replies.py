"""Replies that need care before a specialist acts on them, provider errors, and interrupted
threads."""

import asyncio
from pathlib import Path
from typing import Any, override

import pytest
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_llm import RecordedCall, ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import FOUND_WWW, fixture_registry
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
from langchain_core.exceptions import ContextOverflowError
from langchain_core.messages import AIMessage, BaseMessage, InvalidToolCall, ToolMessage
from langchain_core.outputs import ChatResult
from specialist_support import capabilities_for, create_running_lead

from vante.agents.checkpoints import open_checkpointer
from vante.agents.specialist import SpecialistRequest, run_specialist, thread_id
from vante.config import load_config
from vante.runner import AdapterRunner
from vante.schema import EntityType
from vante.specialists import Specialist
from vante.store import Lead, Store

pytestmark = pytest.mark.usefixtures("session_environment")


@pytest.fixture
def project(acme_project: Path) -> Path:
    return acme_project


async def test_interrupted_thread_resumes_from_newest_checkpoint_without_dangling_tool_calls(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Attempt 1: step 1 succeeds (find_entities), step 2 calls subfinder which hangs
    # and is cancelled mid-run.
    first_model = ScriptedChatModel(
        script=[
            ScriptedTurn(tool_calls=(ScriptedCall("find_entities", {}),)),
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
        ]
    )
    install_model(monkeypatch, lambda *_: first_model)
    reg = fixture_registry()
    hanging_containers = FakeContainerCli(stdout=FOUND_WWW, hangs=True)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await capabilities_for("infra-mapper", config, reg, hanging_containers)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        task = asyncio.create_task(
            run_specialist(
                SpecialistRequest(lead=lead, capabilities=caps, config=config),
                runner=AdapterRunner(
                    project=project,
                    store=store,
                    registry=reg,
                    containers=hanging_containers,
                    transport=dns_transport(),
                ),
                checkpointer=checkpointer,
            )
        )
        while not hanging_containers.runs and not task.done():
            await asyncio.sleep(0.01)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Confirm the container was killed and the checkpoint head has the dangling tool call.
        assert len(hanging_containers.kills) == 1
        latest = await checkpointer.aget_tuple({"configurable": {"thread_id": thread_id(lead.id)}})
        assert latest is not None
        latest_messages: list[Any] = latest.checkpoint["channel_values"]["messages"]
        assert isinstance(latest_messages[-1], AIMessage)
        assert latest_messages[-1].tool_calls

        # Attempt 2: resumes from the newest clean checkpoint (after find_entities,
        # without the dangling subfinder call).
        second_model = ScriptedChatModel(
            script=[
                ScriptedTurn(
                    tool_calls=(ScriptedCall("finish", {"report": "Resumed and finished."}),)
                )
            ]
        )
        install_model(monkeypatch, lambda *_: second_model)
        healthy_containers = FakeContainerCli(stdout=FOUND_WWW)
        caps2 = await capabilities_for("infra-mapper", config, reg, healthy_containers)

        outcome = await run_specialist(
            SpecialistRequest(lead=lead, capabilities=caps2, config=config),
            runner=AdapterRunner(
                project=project,
                store=store,
                registry=reg,
                containers=healthy_containers,
                transport=dns_transport(),
            ),
            checkpointer=checkpointer,
        )

    assert outcome.succeeded
    assert outcome.report == "Resumed and finished."
    # Check messages seen by the resumed model: no AIMessage with an unanswered tool call!
    resumed_messages = second_model.calls[0].messages
    tool_ids = {m.tool_call_id for m in resumed_messages if isinstance(m, ToolMessage)}
    for msg in resumed_messages:
        if isinstance(msg, AIMessage):
            for tc in msg.tool_calls:
                assert tc["id"] in tool_ids
    # Step 1's find_entities result is still present in the resumed conversation!
    assert any(isinstance(m, ToolMessage) and m.name == "find_entities" for m in resumed_messages)


async def _run_with(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake: ScriptedChatModel,
    *,
    max_steps: int | None = None,
) -> tuple[Any, Lead, FakeContainerCli, list[Any]]:
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    containers = FakeContainerCli(stdout=FOUND_WWW)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    specialists = None
    if max_steps is not None:
        specialists = {
            "infra-mapper": Specialist(
                name="infra-mapper",
                description="Short leash",
                accepts=frozenset({EntityType.DOMAIN}),
                adapters=("dns",),
                max_steps=max_steps,
                prompt="Short leash.",
            )
        }
    caps = await capabilities_for("infra-mapper", config, reg, containers, specialists)
    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        outcome = await run_specialist(
            SpecialistRequest(lead=lead, capabilities=caps, config=config),
            runner=AdapterRunner(
                project=project,
                store=store,
                registry=reg,
                containers=containers,
                transport=dns_transport(),
            ),
            checkpointer=checkpointer,
        )
        lead = await store.get_lead(lead.id)
        usage = await store.list_usage("acme")
    return outcome, lead, containers, usage


async def test_invalid_tool_call_runs_nothing_and_gets_one_corrective_turn(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e1"]}, id="ok"),
                    ScriptedCall("launch_scan", {"target": "e1"}, id="unknown"),
                )
            ),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Corrected."}),)),
        ]
    )

    outcome, lead, containers, usage = await _run_with(project, monkeypatch, fake)

    assert outcome.report == "Corrected."
    # Neither the unknown tool nor its valid sibling ran.
    assert containers.runs == []
    assert lead.runs == ()
    replies = {m.tool_call_id: m for m in fake.calls[1].messages if isinstance(m, ToolMessage)}
    assert set(replies) == {"ok", "unknown"}
    assert all(reply.status == "error" for reply in replies.values())
    assert "launch_scan" in str(replies["unknown"].content)
    assert "run_adapter" in str(replies["unknown"].content)  # names the real tools
    assert "not run" in str(replies["ok"].content)
    assert len(usage) == 2


@pytest.mark.parametrize(
    "bad_turn",
    [
        pytest.param(
            ScriptedTurn(tool_calls=(ScriptedCall("run_adapter", {"name": "dns"}),)),
            id="missing-argument",
        ),
        pytest.param(
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e1"], "x": 1}),
                )
            ),
            id="unknown-argument",
        ),
        pytest.param(
            ScriptedTurn(
                invalid_tool_calls=(
                    InvalidToolCall(
                        type="invalid_tool_call",
                        name="run_adapter",
                        args='{"name": "dns", "entity_ids": ["e1"',
                        id="truncated",
                        error="Expecting ',' delimiter",
                    ),
                )
            ),
            id="malformed-json",
        ),
    ],
)
async def test_second_invalid_tool_call_fails_the_lead_explicitly(
    project: Path, monkeypatch: pytest.MonkeyPatch, bad_turn: ScriptedTurn
) -> None:
    fake = ScriptedChatModel(
        script=[
            bad_turn,
            bad_turn,
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "never"}),)),
        ]
    )

    outcome, _lead, containers, usage = await _run_with(project, monkeypatch, fake)

    assert not outcome.succeeded
    assert outcome.error is not None
    assert outcome.error.startswith("invalid tool call")
    assert len(fake.calls) == 2
    assert containers.runs == []
    assert len(usage) == 2
    # Every call the model made got an error reply, so the transcript stays valid.
    second = fake.calls[1].messages
    answered = {m.tool_call_id for m in second if isinstance(m, ToolMessage)}
    asked = [m for m in second if isinstance(m, AIMessage)]
    assert asked
    for message in asked:
        ids = [c["id"] for c in message.tool_calls] + [c["id"] for c in message.invalid_tool_calls]
        assert len(ids) == len(set(ids))
        assert set(ids) <= answered


async def test_corrective_turn_counts_toward_the_step_limit(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(tool_calls=(ScriptedCall("launch_scan", {}),)),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "too late"}),)),
        ]
    )

    outcome, _lead, _containers, usage = await _run_with(project, monkeypatch, fake, max_steps=1)

    assert outcome.error == "step limit"
    assert len(fake.calls) == 1
    assert len(usage) == 1


class _HangsAfterScript(ScriptedChatModel):
    """Serves its script, then blocks until cancelled, like a provider that never answers."""

    @override
    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self.exhausted:
            self.calls.append(RecordedCall(messages=tuple(messages)))
            await asyncio.Event().wait()
        return await super()._agenerate(messages, stop, run_manager, **kwargs)


async def test_interrupted_corrective_turn_resumes_with_the_rejected_reply_answered(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _HangsAfterScript(script=[ScriptedTurn(tool_calls=(ScriptedCall("launch_scan", {}),))])
    install_model(monkeypatch, lambda *_: first)
    reg = fixture_registry()
    containers = FakeContainerCli(stdout=FOUND_WWW)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await capabilities_for("infra-mapper", config, reg, containers)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)

        def run() -> Any:
            return run_specialist(
                SpecialistRequest(lead=lead, capabilities=caps, config=config),
                runner=AdapterRunner(
                    project=project,
                    store=store,
                    registry=reg,
                    containers=containers,
                    transport=dns_transport(),
                ),
                checkpointer=checkpointer,
            )

        task = asyncio.create_task(run())
        while len(first.calls) < 2:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # The corrective turn on resume is invalid too, so the correction budget survived.
        second = ScriptedChatModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("launch_scan", {}),))]
        )
        install_model(monkeypatch, lambda *_: second)
        outcome = await run()

    resumed = second.calls[0].messages
    [rejected] = [m for m in resumed if isinstance(m, AIMessage)]
    [reply] = [m for m in resumed if isinstance(m, ToolMessage)]
    assert reply.tool_call_id == rejected.tool_calls[0]["id"]
    assert reply.status == "error"
    assert outcome.error is not None
    assert outcome.error.startswith("invalid tool call")


async def test_context_limit_error_fails_the_lead_with_advice(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[ContextOverflowError("This model's maximum context length is 8192 tokens.")]
    )

    outcome, _lead, _containers, _usage = await _run_with(project, monkeypatch, fake)

    assert outcome.error is not None
    assert "context window" in outcome.error
    assert "larger context window" in outcome.error
    assert "[models] specialist" in outcome.error


async def test_tool_calls_without_unique_ids_get_their_own_ids_and_run(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Some servers omit tool call IDs or repeat them; the calls themselves are fine.
    unnamed = AIMessage(
        content="",
        tool_calls=[
            {"name": "find_entities", "args": {}, "id": None, "type": "tool_call"},
            {"name": "find_entities", "args": {"type": "domain"}, "id": "dup", "type": "tool_call"},
            {"name": "find_entities", "args": {"type": "ip"}, "id": "dup", "type": "tool_call"},
        ],
        usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    )
    fake = ScriptedChatModel(
        script=[unnamed, ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Ok."}),))]
    )

    outcome, _lead, _containers, _usage = await _run_with(project, monkeypatch, fake)

    assert outcome.report == "Ok."
    sent = fake.calls[1].messages
    [asked] = [m for m in sent if isinstance(m, AIMessage)]
    ids = [call["id"] for call in asked.tool_calls]
    replies = [m for m in sent if isinstance(m, ToolMessage)]
    assert len(set(ids)) == 3
    assert None not in ids
    assert sorted(r.tool_call_id for r in replies) == sorted(i for i in ids if i is not None)
    assert all(r.status == "success" for r in replies)
