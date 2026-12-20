"""Tool-call validation before anything runs, with one corrective turn (design.md, "Agent
behaviour").

A reply whose tool calls name an unknown tool, or carry arguments that aren't valid JSON or
don't fit the tool's schema, runs none of its calls, not even the valid ones. Every call gets an
error `ToolMessage` in the same graph update as the reply, so a checkpoint never holds an
unanswered call. The model then gets one corrective turn; a second invalid reply in a row fails
the run. A call without an ID, or with one an earlier call in the reply already used, gets an ID
of its own: some servers omit them, and the model can't correct a protocol detail.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, InvalidToolCall, ToolCall, ToolMessage
from langchain_core.tools import BaseTool
from pydantic import BaseModel, ValidationError

from vante.agents.langchain_tools import invalid_arguments
from vante.redaction import process_redactor

INVALID_TOOL_CALL_ERROR = "invalid tool call"
"""Prefix of the error a run fails with when the corrective turn is invalid too."""

CORRECTIVE_TURNS = 1
"""How many invalid replies in a row the model may correct before the run fails."""

_NOT_RUN = (
    "not run because another tool call in this reply was invalid; call it again if you still "
    "need it"
)


@dataclass(frozen=True, kw_only=True)
class CheckedReply:
    """A model reply after validation, ready to store as one graph update."""

    message: AIMessage
    """The reply, with a unique ID on every tool call so each can be answered."""
    rejections: tuple[ToolMessage, ...] = ()
    """One error reply per tool call when any call is invalid; empty when all may run."""
    problems: tuple[str, ...] = ()

    @property
    def rejected(self) -> bool:
        """Whether no call may run and the model has to correct the reply."""
        return bool(self.problems)

    @property
    def messages(self) -> list[AIMessage | ToolMessage]:
        """The reply followed by its error replies, if any."""
        return [self.message, *self.rejections]

    def failure(self) -> str:
        """The error a run fails with when this reply was the corrective turn."""
        return process_redactor().redact_text(
            f"{INVALID_TOOL_CALL_ERROR} after a corrective turn: {'; '.join(self.problems)}"
        )


def corrective_update(checked: CheckedReply, corrections: int) -> dict[str, Any]:
    """The graph update for `checked` when `corrections` invalid replies came right before it:
    a valid reply resets the count, an invalid one earns a corrective turn, and an invalid
    corrective turn sets ``tool_call_error``. The budget is one per run of invalid replies."""
    if not checked.rejected:
        return {"messages": checked.messages, "corrections": 0}
    if corrections >= CORRECTIVE_TURNS:
        return {"messages": checked.messages, "tool_call_error": checked.failure()}
    return {"messages": checked.messages, "corrections": corrections + 1}


def check_tool_calls(message: AIMessage, tools: Sequence[BaseTool]) -> CheckedReply:
    """Validate every tool call in `message` against `tools` before any of them runs."""
    by_name = {tool.name: tool for tool in tools}
    ids = _IdSource(message)
    calls: list[ToolCall] = []
    invalid_calls: list[InvalidToolCall] = []
    answers: list[tuple[str, str, str | None]] = []  # (call ID, tool name, problem)

    for call in message.tool_calls:
        call_id = ids.claim(call.get("id"))
        calls.append({**call, "id": call_id})
        answers.append((call_id, call["name"], _argument_problem(call, by_name)))

    for invalid in message.invalid_tool_calls:
        call_id = ids.claim(invalid.get("id"))
        name = invalid.get("name") or ""
        invalid_calls.append({**invalid, "id": call_id})
        answers.append(
            (call_id, name, f"{name or 'a tool call'}: the arguments are not valid JSON")
        )

    repaired = message
    if ids.changed:
        repaired = message.model_copy(
            update={"tool_calls": calls, "invalid_tool_calls": invalid_calls}
        )
    problems = tuple(problem for _, _, problem in answers if problem is not None)
    if not problems:
        return CheckedReply(message=repaired)

    redactor = process_redactor()
    rejections = tuple(
        ToolMessage(
            content=redactor.redact_text(
                f"Error: not run: {problem}" if problem is not None else f"Error: {_NOT_RUN}"
            ),
            tool_call_id=call_id,
            name=name or None,
            status="error",
        )
        for call_id, name, problem in answers
    )
    return CheckedReply(message=repaired, rejections=rejections, problems=problems)


def _argument_problem(call: ToolCall, by_name: dict[str, BaseTool]) -> str | None:
    name = call["name"]
    tool = by_name.get(name)
    if tool is None:
        known = ", ".join(sorted(by_name))
        return f"{name!r} is not a tool; use one of: {known}"
    schema = tool.args_schema
    if not isinstance(schema, type) or not issubclass(schema, BaseModel):
        return None
    try:
        schema.model_validate(call["args"])
    except ValidationError as error:
        return f"{name}: {invalid_arguments(error, schema)}"
    return None


class _IdSource:
    """Hands out each call's own ID, or a fresh one when it has none or repeats one."""

    def __init__(self, message: AIMessage) -> None:
        given = [c.get("id") for c in message.tool_calls]
        given += [c.get("id") for c in message.invalid_tool_calls]
        self._taken = {i for i in given if i is not None}
        self._used: set[str] = set()
        self._n = 0
        self.changed = False

    def claim(self, call_id: str | None) -> str:
        if call_id is not None and call_id and call_id not in self._used:
            self._used.add(call_id)
            return call_id
        self.changed = True
        while True:
            self._n += 1
            candidate = f"vante_call_{self._n}"
            if candidate not in self._taken and candidate not in self._used:
                self._used.add(candidate)
                return candidate
