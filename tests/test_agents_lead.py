"""Lead agent (`vante.agents.lead`): chat turns, their streamed text and redaction."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, override

import pytest
from fake_containers import FakeContainerCli
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, graph_result, install_model
from fake_registry import SUBFINDER_IMAGE, fixture_registry
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGenerationChunk
from lead_support import turn_setup

from vante.agents import (
    DEFAULT_MAX_MESSAGES,
    ChatTurnResult,
    TurnCallbacks,
    chat_turn,
    initial_brief,
    investigation_thread_id,
    open_checkpointer,
)
from vante.config import Config, ModelRole, load_config
from vante.schema import EntityType, VanteId
from vante.specialists import AdapterEnvironment, Specialist, specialist_capabilities
from vante.store import Actor, LeadState, LeadTransition, NewLead, Store

pytestmark = pytest.mark.usefixtures("session_environment")


@pytest.fixture
def project(lead_project: Path) -> Path:
    return lead_project


async def test_chat_turn_calls_graph_tool_streams_reply_records_usage_and_builds_system_prompt(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(ScriptedCall("find_entities", {"type": "domain"}),),
                input_tokens=120,
                output_tokens=15,
            ),
            ScriptedTurn(
                content="We currently have e1 (example.com) in the knowledge base.",
                input_tokens=180,
                output_tokens=22,
            ),
        ]
    )
    seen_roles: list[tuple[ModelRole, str]] = []

    def factory(role: ModelRole, cfg: Config, model_reference: str) -> ScriptedChatModel:
        seen_roles.append((role, model_reference))
        return fake

    install_model(monkeypatch, factory)
    reg = fixture_registry()
    # Mark subfinder image missing so it is pullable (not pulled yet), and add a second
    # specialist that is disabled by config to verify only enabled specialists appear.
    containers = FakeContainerCli(missing_images={SUBFINDER_IMAGE})
    base_config = load_config(
        project_dir=project, investigation_dir=project / "investigations" / "acme"
    )
    config = base_config.model_copy(update={"specialists": ("infra-mapper",)})
    catalog = {
        "infra-mapper": Specialist(
            name="infra-mapper",
            description="Maps a domain's infrastructure",
            accepts=frozenset({EntityType.DOMAIN}),
            adapters=("dns", "subfinder"),
            prompt="Map infrastructure.",
        ),
        "disabled-recon": Specialist(
            name="disabled-recon",
            description="Disabled specialist that must not appear in prompt",
            accepts=frozenset({EntityType.DOMAIN}),
            adapters=("dns",),
            prompt="Disabled.",
        ),
    }
    caps = await specialist_capabilities(
        AdapterEnvironment(config, reg, containers), specialists=catalog
    )
    streamed: list[str] = []

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        inv = await store.get_investigation("acme")
        seeds = await store.seeds("acme")
        expected_brief = initial_brief(inv, seeds)
        assert "Map Acme's external perimeter" in expected_brief
        assert "- e1 (domain: example.com)" in expected_brief

        result = await chat_turn(
            turn_setup(store, checkpointer, config, caps),
            "What domains do we have?",
            TurnCallbacks(on_text=streamed.append),
        )
        usage = await store.list_usage("acme")
        inv_after = await store.get_investigation("acme")

    assert isinstance(result, ChatTurnResult)
    assert DEFAULT_MAX_MESSAGES == 40
    assert investigation_thread_id("acme") == "inv-acme"
    assert result.reply == "We currently have e1 (example.com) in the knowledge base."
    assert "".join(streamed) == result.reply
    assert result.delivered_report is None
    assert inv_after.brief is None

    # Every LLM call used the lead role and recorded usage with lead=None.
    assert seen_roles == [(ModelRole.LEAD, config.models.lead)]
    assert len(usage) == 2
    assert [(u.role, u.lead, u.input_tokens, u.output_tokens) for u in usage] == [
        ("lead", None, 120, 15),
        ("lead", None, 180, 22),
    ]
    # The configured model and the one the provider reported are both kept.
    assert {(u.model, u.returned_model) for u in usage} == {(config.models.lead, "fake-chat-model")}

    # System prompt contains role, purpose, initial brief, only enabled specialists (with
    # pullable adapter marked not pulled yet) and lead backlog counts.
    assert len(fake.calls) == 2
    first_msg = fake.calls[0].messages[0]
    assert isinstance(first_msg, SystemMessage)
    system = str(first_msg.content)
    assert "Map Acme's external perimeter" in system
    assert expected_brief in system
    assert "infra-mapper" in system
    assert "dns" in system
    assert "subfinder" in system
    assert "not pulled" in system.lower()
    assert "disabled-recon" not in system
    assert "proposed" in system.lower()

    # The graph tool call succeeded and returned the entity record in a ToolMessage.
    tool_msgs = [m for m in fake.calls[1].messages if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1
    tool_payload = graph_result(tool_msgs[0])
    assert tool_payload["entities"][0]["id"] == "e1"
    assert tool_payload["entities"][0]["type"] == "domain"
    assert tool_payload["entities"][0]["value"] == "example.com"


class _StreamingFakeModel(ScriptedChatModel):
    """Fake model that streams each scripted reply in multiple `AIMessageChunk` deltas."""

    chunk_size: int = 5

    @override
    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        result = self._next_result(messages, kwargs)
        msg = result.generations[0].message
        assert isinstance(msg, AIMessage)
        text = str(msg.content)
        pieces = [text[i : i + self.chunk_size] for i in range(0, len(text), self.chunk_size)] or [
            ""
        ]
        for idx, piece in enumerate(pieces):
            is_last = idx == len(pieces) - 1
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content=piece,
                    tool_calls=msg.tool_calls if is_last else [],
                    usage_metadata=msg.usage_metadata if is_last else None,
                )
            )


async def test_chat_turn_streams_multiple_chunks_incrementally(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _StreamingFakeModel(
        script=[ScriptedTurn(content="Hello analyst!", input_tokens=40, output_tokens=8)],
        chunk_size=4,
    )
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    containers = FakeContainerCli()
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(AdapterEnvironment(config, reg, containers))
    chunks: list[str] = []

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        result = await chat_turn(
            turn_setup(store, checkpointer, config, caps),
            "Hi",
            TurnCallbacks(on_text=chunks.append),
        )
        usage = await store.list_usage("acme")

    assert chunks == ["Hell", "o an", "alys", "t!"]
    assert result.reply == "Hello analyst!"
    assert [(u.input_tokens, u.output_tokens) for u in usage] == [(40, 8)]
    # The streamed chunks carry no model name, so the returned model is unknown.
    assert [u.returned_model for u in usage] == [None]


async def test_lead_agent_redacts_secrets_in_chat_and_brief(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api_key = "sk-ant-fixture-value-9876543210"
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", api_key)
    reg = fixture_registry()
    containers = FakeContainerCli()
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(AdapterEnvironment(config, reg, containers))

    async with await Store.open(project) as store:
        async with store.write() as tx:
            l1 = await tx.create_lead(
                "acme", NewLead("infra-mapper", [VanteId.parse("e1")], "map seed", Actor.BLACKBOARD)
            )
            await tx.transition_lead(l1.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST))
            await tx.transition_lead(l1.id, LeadTransition(LeadState.RUNNING, Actor.SYSTEM))
            await tx.transition_lead(
                l1.id, LeadTransition(LeadState.DONE, Actor.SYSTEM, result_summary="Done.")
            )

        fake = ScriptedChatModel(
            script=[
                f"Summary leaked {api_key}",
                f"Brief leaked {api_key}",
                f"Reply leaked {api_key}",
            ]
        )
        install_model(monkeypatch, lambda *_: fake)
        streamed: list[str] = []

        async with open_checkpointer(project) as checkpointer:
            result = await chat_turn(
                turn_setup(store, checkpointer, config, caps),
                "Status?",
                TurnCallbacks(on_text=streamed.append),
            )
        inv = await store.get_investigation("acme")

    assert api_key not in result.reply
    assert "[REDACTED:" in result.reply
    assert api_key not in "".join(streamed)
    assert result.delivered_report is not None
    assert api_key not in result.delivered_report.summary
    assert api_key not in result.delivered_report.brief
    assert inv.brief is not None
    assert api_key not in inv.brief


async def test_streaming_redacts_secret_split_across_four_char_chunks(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api_key = "sk-ant-split-secret-9876543210"
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", api_key)
    reg = fixture_registry()
    containers = FakeContainerCli()
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(AdapterEnvironment(config, reg, containers))

    fake = _StreamingFakeModel(
        script=[ScriptedTurn(content=f"Found key {api_key} in output.")],
        chunk_size=4,
    )
    install_model(monkeypatch, lambda *_: fake)
    emitted: list[str] = []

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        result = await chat_turn(
            turn_setup(store, checkpointer, config, caps),
            "Check status",
            TurnCallbacks(on_text=emitted.append),
        )

    assert all(api_key not in chunk for chunk in emitted)
    joined = "".join(emitted)
    assert api_key not in joined
    assert joined == "Found key [REDACTED:providers.gateway.api_key] in output."
    assert result.reply == joined


async def test_chat_turn_redacts_analyst_input_and_propose_lead_tool_errors_before_llm(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api_key = "sk-ant-prompt-secret-9876543210"
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", api_key)
    reg = fixture_registry()
    containers = FakeContainerCli()
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(AdapterEnvironment(config, reg, containers))

    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall(
                        "propose_lead",
                        {
                            "specialist": f"bad-{api_key}",
                            "subjects": ["e1"],
                            "rationale": "try bad specialist",
                        },
                        id="bad_spec",
                    ),
                    ScriptedCall(
                        "propose_lead",
                        {
                            "specialist": "infra-mapper",
                            "subjects": [f"e-{api_key}"],
                            "rationale": "try bad entity",
                        },
                        id="bad_entity",
                    ),
                )
            ),
            "Handled errors cleanly.",
        ]
    )
    install_model(monkeypatch, lambda *_: fake)

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        result = await chat_turn(
            turn_setup(store, checkpointer, config, caps),
            f"Please do not send {api_key} to the model.",
        )

    assert result.reply == "Handled errors cleanly."
    # HumanMessage sent to the LLM must already be redacted.
    first_human = fake.calls[0].messages[1]
    assert isinstance(first_human, HumanMessage)
    assert api_key not in str(first_human.content)
    assert "[REDACTED:providers.gateway.api_key]" in str(first_human.content)

    # ToolException messages echoed back from propose_lead must also be redacted.
    tool_msgs = [m for m in fake.calls[1].messages if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 2
    for msg in tool_msgs:
        content = str(msg.content)
        assert api_key not in content
        assert "[REDACTED:providers.gateway.api_key]" in content


async def test_streaming_inserts_newline_between_model_calls_in_one_turn(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _StreamingFakeModel(
        script=[
            ScriptedTurn(
                content="Checking entities...",
                tool_calls=(ScriptedCall("find_entities", {"type": "domain"}),),
            ),
            ScriptedTurn(content="Found e1."),
        ],
        chunk_size=6,
    )
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    containers = FakeContainerCli()
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(AdapterEnvironment(config, reg, containers))
    streamed: list[str] = []

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        result = await chat_turn(
            turn_setup(store, checkpointer, config, caps),
            "Check domains",
            TurnCallbacks(on_text=streamed.append),
        )

    assert "".join(streamed) == "Checking entities...\nFound e1."
    assert result.reply == "Found e1."
