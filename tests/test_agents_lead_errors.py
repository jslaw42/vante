"""Replies and provider errors a chat turn can't act on: one correction, then a clear error."""

from pathlib import Path

import pytest
from fake_containers import FakeContainerCli
from fake_llm import FAKE_LEAD, ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import fixture_registry
from langchain_core.exceptions import ContextOverflowError
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from lead_support import turn_setup

from vante.agents import LeadAgentError, chat_turn, open_checkpointer, report_turn
from vante.agents import lead as lead_module
from vante.config import load_config
from vante.schema import VanteId
from vante.specialists import AdapterEnvironment, specialist_capabilities
from vante.store import Actor, LeadState, LeadTransition, NewLead, Store

pytestmark = pytest.mark.usefixtures("session_environment")


@pytest.fixture
def project(lead_project: Path) -> Path:
    return lead_project


async def test_graph_recursion_error_is_wrapped_in_lead_agent_error(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lead_module, "_DEFAULT_RECURSION_LIMIT", 4)
    reg = fixture_registry()
    containers = FakeContainerCli()
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(AdapterEnvironment(config, reg, containers))

    looping_calls = [
        ScriptedTurn(tool_calls=(ScriptedCall("find_entities", {"type": "domain"}),))
        for _ in range(10)
    ]

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        # 1) chat_turn wraps GraphRecursionError in LeadAgentError.
        install_model(monkeypatch, lambda *_: ScriptedChatModel(script=list(looping_calls)))
        with pytest.raises(LeadAgentError, match="recursion limit"):
            await chat_turn(turn_setup(store, checkpointer, config, caps), "Loop forever")

        # 2) report_turn wraps GraphRecursionError in LeadAgentError and leaves vante.db untouched.
        async with store.write() as tx:
            await tx.set_brief("acme", "Brief before looping report turn.")
            l1 = await tx.create_lead(
                "acme", NewLead("infra-mapper", [VanteId.parse("e1")], "map seed", Actor.BLACKBOARD)
            )
            await tx.transition_lead(l1.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST))
            await tx.transition_lead(l1.id, LeadTransition(LeadState.RUNNING, Actor.SYSTEM))
            await tx.transition_lead(
                l1.id, LeadTransition(LeadState.DONE, Actor.SYSTEM, result_summary="Done.")
            )

        install_model(monkeypatch, lambda *_: ScriptedChatModel(script=list(looping_calls)))
        with pytest.raises(LeadAgentError, match="recursion limit"):
            await report_turn(turn_setup(store, checkpointer, config, caps))

        inv = await store.get_investigation("acme")
        l1_after = await store.get_lead(l1.id)
        audits = [e for e in await store.audit_log("acme") if e.action == "brief_updated"]

    assert inv.brief == "Brief before looping report turn."
    assert l1_after.reported_at is None
    assert audits == []


PROPOSAL = {"specialist": "infra-mapper", "subjects": ["e1"], "rationale": "Map example.com."}


async def test_chat_turn_runs_no_call_from_an_invalid_reply_and_corrects_once(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("propose_lead", PROPOSAL, id="valid"),
                    ScriptedCall("propose_lead", {"specialist": "infra-mapper"}, id="bad"),
                )
            ),
            "Corrected answer.",
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(
        AdapterEnvironment(config, fixture_registry(), FakeContainerCli())
    )

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        result = await chat_turn(
            turn_setup(store, checkpointer, config, caps), "Propose something."
        )
        leads = await store.list_leads("acme")

    assert result.reply == "Corrected answer."
    assert leads == []
    assert result.proposed_leads == ()
    replies = {m.tool_call_id: m for m in fake.calls[1].messages if isinstance(m, ToolMessage)}
    assert set(replies) == {"valid", "bad"}
    assert "missing subjects" in str(replies["bad"].content)
    assert all(reply.status == "error" for reply in replies.values())


async def test_chat_turn_fails_after_a_failed_correction_and_the_next_turn_starts_clean(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unknown = ScriptedTurn(tool_calls=(ScriptedCall("launch_scan", {}),))
    failing = ScriptedChatModel(script=[unknown, unknown, "never reached"])
    install_model(monkeypatch, lambda *_: failing)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(
        AdapterEnvironment(config, fixture_registry(), FakeContainerCli())
    )

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        with pytest.raises(LeadAgentError, match=r"^invalid tool call .*launch_scan"):
            await chat_turn(turn_setup(store, checkpointer, config, caps), "Scan it.")
        assert len(failing.calls) == 2

        recovering = ScriptedChatModel(script=["Fresh start."])
        install_model(monkeypatch, lambda *_: recovering)
        result = await chat_turn(turn_setup(store, checkpointer, config, caps), "Hello again.")

    assert result.reply == "Fresh start."
    sent = recovering.calls[0].messages
    assert [type(m) for m in sent] == [SystemMessage, HumanMessage]


class _ProviderError(Exception):
    """A provider SDK error as servers without a dedicated context-overflow type raise it."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ContextOverflowError("prompt is too long: 210000 tokens"), id="typed"),
        pytest.param(
            _ProviderError(
                "Error code: 400 - This model's maximum context length is 32768 tokens", 400
            ),
            id="local-server-wording",
        ),
        pytest.param(
            _ProviderError(
                "Error code: 422 - Input validation error: `inputs` tokens + `max_new_tokens` "
                "must be <= 8192. Given: 9000 `inputs` tokens and 512 `max_new_tokens`; "
                "too many tokens",
                422,
            ),
            id="unprocessable",
        ),
    ],
)
async def test_chat_turn_turns_a_context_limit_error_into_advice(
    project: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    fake = ScriptedChatModel(script=[error])
    install_model(monkeypatch, lambda *_: fake)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(
        AdapterEnvironment(config, fixture_registry(), FakeContainerCli())
    )

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        with pytest.raises(LeadAgentError) as raised:
            await chat_turn(turn_setup(store, checkpointer, config, caps), "Summarize everything.")

    message = str(raised.value)
    assert FAKE_LEAD in message
    assert "context window" in message
    assert "[models] lead" in message


async def test_chat_turn_leaves_other_provider_errors_alone(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(script=[_ProviderError("Error code: 400 - bad tool schema", 400)])
    install_model(monkeypatch, lambda *_: fake)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await specialist_capabilities(
        AdapterEnvironment(config, fixture_registry(), FakeContainerCli())
    )

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        with pytest.raises(_ProviderError):
            await chat_turn(turn_setup(store, checkpointer, config, caps), "Hi")
