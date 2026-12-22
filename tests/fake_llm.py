"""A scripted fake chat model for agent and CLI tests.

`ScriptedChatModel` replays a predetermined sequence of tool calls and text replies, supports
`bind_tools`, records every call's messages and bound tools, and reports token usage and its
model name on every reply unless a turn or the model says the provider reports none. CLI and
integration tests inject it through ``vante.llm.test_chat_model``.
"""

import asyncio
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, override

import pytest
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models.base import LanguageModelInput
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    InvalidToolCall,
    ToolCall,
    UsageMetadata,
)
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import PrivateAttr, SkipValidation, field_validator

from vante import llm
from vante.config import Config, ModelRole

FAKE_LEAD = "fake:scripted-model"
"""The lead model tests that inject a fake chat model configure: vante ships no default, and
the injected fake stands in for whatever the model names."""


def graph_result(message: BaseMessage) -> dict[str, Any]:
    """Decode a JSON tool result as shown to the lead agent or a specialist."""
    text = message.text
    assert text.startswith("<untrusted_data>")
    assert text.endswith("</untrusted_data>")
    return json.loads(text.removeprefix("<untrusted_data>").removesuffix("</untrusted_data>"))


@dataclass(frozen=True)
class ScriptedCall:
    """One tool call a scripted turn emits."""

    name: str
    args: dict[str, Any] = field(default_factory=dict)
    id: str | None = None
    """Tool call ID; generated sequentially (``call_1``, ``call_2``, ...) when omitted."""


@dataclass(frozen=True)
class ScriptedTurn:
    """One scripted reply: text, tool calls, or both, with token usage."""

    content: str = ""
    tool_calls: tuple[ScriptedCall, ...] = ()
    input_tokens: int | None = 10
    output_tokens: int | None = 5
    """Set either count to `None` for a provider that reports no usage on this reply."""
    invalid_tool_calls: tuple[InvalidToolCall, ...] = ()
    """Tool calls the provider sent but LangChain couldn't parse (e.g. malformed JSON)."""


@dataclass(frozen=True)
class RecordedCall:
    """What `ScriptedChatModel` received on one invocation."""

    messages: tuple[BaseMessage, ...]
    tool_names: tuple[str, ...] = ()
    tool_choice: str | None = None


class ScriptedChatModel(BaseChatModel):
    """A `BaseChatModel` that replays scripted turns and records every invocation."""

    script: SkipValidation[Sequence[ScriptedTurn | AIMessage | str | Exception]]
    """Replies in order; an `Exception` is raised from that call, like a provider error."""
    model_name: str | None = "fake-chat-model"
    """The model ID the fake provider reports on each reply; `None` for a provider that omits it."""

    _cursor: int = PrivateAttr(default=0)
    _call_seq: int = PrivateAttr(default=0)
    _used_call_ids: set[str] = PrivateAttr(default_factory=set)
    _calls: list[RecordedCall] = PrivateAttr(default_factory=list)

    @field_validator("script", mode="before")
    @classmethod
    def _coerce_strings(cls, value: object) -> object:
        if isinstance(value, Sequence) and not isinstance(value, str | bytes):
            return [ScriptedTurn(content=item) if isinstance(item, str) else item for item in value]
        return value

    @property
    @override
    def _llm_type(self) -> str:
        return "vante-scripted-fake"

    @property
    def calls(self) -> list[RecordedCall]:
        """Every invocation this model has served, oldest first."""
        return self._calls

    @property
    def remaining(self) -> int:
        """How many scripted turns have not been consumed yet."""
        return len(self.script) - self._cursor

    @property
    def exhausted(self) -> bool:
        """Whether every scripted turn has been consumed."""
        return self._cursor >= len(self.script)

    @override
    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable[..., Any] | BaseTool],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, AIMessage]:
        formatted = [convert_to_openai_tool(t) for t in tools]
        return self.bind(tools=formatted, tool_choice=tool_choice, **kwargs)

    @override
    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return self._next_result(messages, kwargs)

    @override
    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return self._next_result(messages, kwargs)

    def _next_result(self, messages: list[BaseMessage], kwargs: dict[str, Any]) -> ChatResult:
        bound_tools = kwargs.get("tools") or ()
        tool_names = tuple(_tool_name(t) for t in bound_tools)
        tool_choice = kwargs.get("tool_choice")
        self._calls.append(
            RecordedCall(
                messages=tuple(messages),
                tool_names=tool_names,
                tool_choice=tool_choice if isinstance(tool_choice, str) else None,
            )
        )
        if self._cursor >= len(self.script):
            raise AssertionError(
                f"ScriptedChatModel has no more scripted turns (consumed {self._cursor})"
            )
        raw = self.script[self._cursor]
        self._cursor += 1
        if isinstance(raw, Exception):
            raise raw
        message = self._to_ai_message(raw)
        llm_output: dict[str, Any] = {}
        if self.model_name is not None:
            llm_output["model_name"] = self.model_name
        if message.usage_metadata is not None:
            llm_output["token_usage"] = dict(message.usage_metadata)
        return ChatResult(generations=[ChatGeneration(message=message)], llm_output=llm_output)

    def _to_ai_message(self, item: ScriptedTurn | AIMessage | str) -> AIMessage:
        if isinstance(item, AIMessage):
            return item
        turn = ScriptedTurn(content=item) if isinstance(item, str) else item
        for call in turn.tool_calls:
            if call.id is not None:
                self._used_call_ids.add(call.id)
        tool_calls: list[ToolCall] = []
        for call in turn.tool_calls:
            call_id = call.id
            if call_id is None:
                call_id = self._next_call_id()
            tool_calls.append(
                ToolCall(name=call.name, args=dict(call.args), id=call_id, type="tool_call")
            )
        usage: UsageMetadata | None = None
        if turn.input_tokens is not None and turn.output_tokens is not None:
            usage = {
                "input_tokens": turn.input_tokens,
                "output_tokens": turn.output_tokens,
                "total_tokens": turn.input_tokens + turn.output_tokens,
            }
        return AIMessage(
            content=turn.content,
            tool_calls=tool_calls,
            invalid_tool_calls=list(turn.invalid_tool_calls),
            usage_metadata=usage,
            response_metadata={} if self.model_name is None else {"model_name": self.model_name},
        )

    def _next_call_id(self) -> str:
        while True:
            self._call_seq += 1
            candidate = f"call_{self._call_seq}"
            if candidate not in self._used_call_ids:
                self._used_call_ids.add(candidate)
                return candidate


def _tool_name(tool: Any) -> str:
    if isinstance(tool, dict):
        function = tool.get("function")
        if isinstance(function, dict):
            fn_name = function.get("name")
            if isinstance(fn_name, str):
                return fn_name
        name = tool.get("name")
        if isinstance(name, str):
            return name
    return str(getattr(tool, "name", tool))


def install_model(
    monkeypatch: pytest.MonkeyPatch,
    factory: Callable[[ModelRole, Config, str], Any],
) -> None:
    monkeypatch.setattr(llm, "test_chat_model", factory)
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)


def models(
    monkeypatch: pytest.MonkeyPatch, specialist: ScriptedChatModel, lead: ScriptedChatModel
) -> None:
    """Install one model for specialists and one for the lead agent."""
    install_model(
        monkeypatch, lambda role, *_: specialist if role is ModelRole.SPECIALIST else lead
    )


class GatedModel(ScriptedChatModel):
    """A specialist that never answers, so its lead stays running until the session quits."""

    started: asyncio.Event

    @override
    async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")
