"""Tool-call validation before anything runs, with one corrective turn (design.md, "Agent
behaviour").

A reply whose tool calls name an unknown tool, carry arguments that aren't valid JSON or don't
fit the tool's schema, or lack a unique call ID runs none of its calls, not even the valid ones.
Every call gets an error `ToolMessage` in the same graph update as the reply, so a checkpoint
never holds an unanswered call. The model then gets one corrective turn; a second invalid reply
in a row fails the run.
"""

from collections.abc import Sequence
from dataclasses import dataclass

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
class RejectedReply:
    """An invalid reply, ready to store: the reply and one error reply per tool call."""

    message: AIMessage
    """The model's reply, with a unique ID on every tool call so each can be answered."""
    replies: tuple[ToolMessage, ...]
    problems: tuple[str, ...]

    @property
    def messages(self) -> list[AIMessage | ToolMessage]:
        """The reply followed by its error replies, for one graph update."""
        return [self.message, *self.replies]

    def failure(self) -> str:
        """The error a run fails with when this reply was the corrective turn."""
        return process_redactor().redact_text(
            f"{INVALID_TOOL_CALL_ERROR} after a corrective turn: {'; '.join(self.problems)}"
        )


def check_tool_calls(message: AIMessage, tools: Sequence[BaseTool]) -> RejectedReply | None:
    """`None` if every tool call in `message` may run; otherwise the rejected reply."""
    by_name = {tool.name: tool for tool in tools}
    seen_ids: set[str] = set()
    fresh = _fresh_ids(message)
    problems: list[str] = []
    call_problems: list[str | None] = []
    calls: list[ToolCall] = []
    invalid_calls: list[InvalidToolCall] = []

    for call in message.tool_calls:
        call_id, id_problem = _unique_id(call.get("id"), seen_ids, fresh)
        problem = id_problem or _argument_problem(call["name"], call["args"], by_name)
        calls.append({**call, "id": call_id})
        call_problems.append(problem)
        if problem is not None:
            problems.append(problem)

    for invalid in message.invalid_tool_calls:
        call_id, _ = _unique_id(invalid.get("id"), seen_ids, fresh)
        name = invalid.get("name") or "a tool call"
        problem = f"{name}: the arguments are not valid JSON"
        invalid_calls.append({**invalid, "id": call_id})
        call_problems.append(problem)
        problems.append(problem)

    if not problems:
        return None

    redactor = process_redactor()
    replies: list[ToolMessage] = []
    names = [c["name"] for c in calls] + [c.get("name") or "" for c in invalid_calls]
    ids = [c["id"] for c in calls] + [c["id"] for c in invalid_calls]
    for call_id, name, problem in zip(ids, names, call_problems, strict=True):
        text = f"Error: not run: {problem}" if problem is not None else f"Error: {_NOT_RUN}"
        replies.append(
            ToolMessage(
                content=redactor.redact_text(text),
                tool_call_id=call_id,
                name=name or None,
                status="error",
            )
        )
    repaired = message.model_copy(update={"tool_calls": calls, "invalid_tool_calls": invalid_calls})
    return RejectedReply(message=repaired, replies=tuple(replies), problems=tuple(problems))


def _argument_problem(name: str, args: object, by_name: dict[str, BaseTool]) -> str | None:
    tool = by_name.get(name)
    if tool is None:
        known = ", ".join(sorted(by_name))
        return f"{name!r} is not a tool; use one of: {known}"
    schema = tool.args_schema
    if not isinstance(schema, type) or not issubclass(schema, BaseModel):
        return None
    try:
        schema.model_validate(args)
    except ValidationError as error:
        return f"{name}: {invalid_arguments(error, schema)}"
    return None


def _unique_id(call_id: str | None, seen: set[str], fresh: "_IdSource") -> tuple[str, str | None]:
    if call_id is None or not call_id:
        new_id = fresh.next()
        seen.add(new_id)
        return new_id, "a tool call has no ID"
    if call_id in seen:
        new_id = fresh.next()
        seen.add(new_id)
        return new_id, f"the tool call ID {call_id!r} is used more than once"
    seen.add(call_id)
    return call_id, None


class _IdSource:
    def __init__(self, taken: set[str]) -> None:
        self._taken = taken
        self._n = 0

    def next(self) -> str:
        while True:
            self._n += 1
            candidate = f"vante_rejected_{self._n}"
            if candidate not in self._taken:
                self._taken.add(candidate)
                return candidate


def _fresh_ids(message: AIMessage) -> _IdSource:
    ids = [c.get("id") for c in message.tool_calls]
    ids += [c.get("id") for c in message.invalid_tool_calls]
    return _IdSource({i for i in ids if i is not None})
