"""The scripted fake chat model replays tool calls and text, binds tools and reports usage."""

from pathlib import Path

import pytest
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool

from vante import llm
from vante.config import load_config


@tool
def lookup_dns(domain: str) -> str:
    """Resolve a domain name."""
    return f"{domain} -> 192.0.2.1"


def test_scripted_fake_drives_a_bind_tools_round_trip_and_reports_usage() -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                content="Checking DNS.",
                tool_calls=(ScriptedCall(name="lookup_dns", args={"domain": "example.com"}),),
                input_tokens=42,
                output_tokens=18,
            ),
            ScriptedTurn(
                content="example.com resolves to 192.0.2.1.",
                input_tokens=95,
                output_tokens=12,
            ),
        ]
    )

    bound = fake.bind_tools([lookup_dns], tool_choice="auto")
    history: list[HumanMessage | AIMessage | ToolMessage] = [
        HumanMessage(content="Resolve example.com")
    ]

    first = bound.invoke(history)
    assert isinstance(first, AIMessage)
    assert first.content == "Checking DNS."
    assert len(first.tool_calls) == 1
    call = first.tool_calls[0]
    assert call["name"] == "lookup_dns"
    assert call["args"] == {"domain": "example.com"}
    assert call["id"] is not None
    assert call["id"] != ""
    assert first.usage_metadata == {
        "input_tokens": 42,
        "output_tokens": 18,
        "total_tokens": 60,
    }

    tool_output = lookup_dns.invoke(call["args"])
    history.extend([first, ToolMessage(content=tool_output, tool_call_id=call["id"])])

    second = bound.invoke(history)
    assert isinstance(second, AIMessage)
    assert second.content == "example.com resolves to 192.0.2.1."
    assert second.tool_calls == []
    assert second.usage_metadata == {
        "input_tokens": 95,
        "output_tokens": 12,
        "total_tokens": 107,
    }

    assert fake.exhausted
    assert len(fake.calls) == 2
    assert fake.calls[0].tool_names == ("lookup_dns",)
    assert fake.calls[0].tool_choice == "auto"
    assert isinstance(fake.calls[1].messages[-1], ToolMessage)
    assert fake.calls[1].messages[-1].content == "example.com -> 192.0.2.1"


async def test_scripted_fake_works_async_and_injects_through_llm_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall(name="lookup_dns", args={"domain": "acme.test"}, id="c1"),
                ),
                input_tokens=20,
                output_tokens=10,
            ),
            "Done: acme.test -> 192.0.2.1",
        ]
    )
    monkeypatch.setattr(llm, "test_chat_model", lambda role, cfg, model: fake)
    config = load_config(
        env={"XDG_CONFIG_HOME": str(tmp_path / "xdg"), "VANTE_MODELS__LEAD": "fake:model"}
    )

    model = llm.chat_model("specialist", config)
    bound = model.bind_tools([lookup_dns])

    first = await bound.ainvoke([HumanMessage(content="Check acme.test")])
    assert first.tool_calls == [
        {"name": "lookup_dns", "args": {"domain": "acme.test"}, "id": "c1", "type": "tool_call"}
    ]
    assert first.usage_metadata == {
        "input_tokens": 20,
        "output_tokens": 10,
        "total_tokens": 30,
    }

    second = await bound.ainvoke(
        [
            HumanMessage(content="Check acme.test"),
            first,
            ToolMessage(content="acme.test -> 192.0.2.1", tool_call_id="c1"),
        ]
    )
    assert second.content == "Done: acme.test -> 192.0.2.1"
    assert second.usage_metadata is not None
    assert second.usage_metadata["total_tokens"] == (
        second.usage_metadata["input_tokens"] + second.usage_metadata["output_tokens"]
    )
    assert fake.exhausted


def test_scripted_fake_fails_loudly_when_script_runs_out() -> None:
    fake = ScriptedChatModel(script=["only one reply"])

    assert fake.invoke("first").content == "only one reply"

    with pytest.raises(AssertionError, match="no more scripted turns"):
        fake.invoke("second")


def test_generated_call_ids_never_collide_with_explicit_ids() -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall(name="lookup_dns", args={"domain": "a.test"}),
                    ScriptedCall(name="lookup_dns", args={"domain": "b.test"}, id="call_1"),
                    ScriptedCall(name="lookup_dns", args={"domain": "c.test"}, id="call_2"),
                )
            ),
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall(name="lookup_dns", args={"domain": "d.test"}),
                    ScriptedCall(name="lookup_dns", args={"domain": "e.test"}, id="call_4"),
                )
            ),
        ]
    )

    first = fake.invoke("turn 1")
    second = fake.invoke("turn 2")

    ids = [call["id"] for call in (*first.tool_calls, *second.tool_calls)]
    assert len(ids) == len(set(ids))
    assert first.tool_calls[1]["id"] == "call_1"
    assert first.tool_calls[2]["id"] == "call_2"
    assert second.tool_calls[1]["id"] == "call_4"
