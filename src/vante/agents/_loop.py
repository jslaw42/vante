"""The loop the lead agent and the specialists share: a model reply, its tool calls, the next reply.

Both keep the thread's messages and the correction of an invalid reply in the same state
fields, answer and route a reply the same way, and look for a checkpoint to continue from in
the same history. What differs stays with each agent: when its loop ends (a brief to write, a
step limit, `finish`) and which checkpoint it can continue from.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, cast

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.graph import END
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langgraph.types import StateSnapshot

from vante.agents._tool_calls import check_tool_calls, corrective_update
from vante.agents.claims import ClaimProposals


@dataclass
class LoopState:
    """The graph state both agents share.

    Checkpoints store the state under these field names and the subclass's module and name, so
    renaming or moving any of them breaks existing threads.
    """

    messages: Annotated[list[BaseMessage], add_messages]
    corrections: int = 0
    """Invalid replies in a row so far; one corrective turn is allowed."""
    tool_call_error: str | None = None
    """Why the run fails: its corrective turn was invalid too."""


def accept_reply(state: LoopState, reply: AIMessage, tools: Sequence[BaseTool]) -> dict[str, Any]:
    """The graph update for the model's `reply`: checked against `tools`, with every call
    answered by an error if any is invalid."""
    return corrective_update(check_tool_calls(reply, tools), state.corrections)


def after_reply(state: LoopState) -> str:
    """Where the loop goes after a model reply: to its tool calls, back to the model for a
    corrective turn, or to the end."""
    if state.tool_call_error is not None:
        return END
    last = state.messages[-1]
    if isinstance(last, ToolMessage):
        return "model"  # the corrective turn after a rejected reply
    if isinstance(last, AIMessage) and last.tool_calls:
        return "tools"
    return END


async def run_tool_calls(
    state: LoopState, tools: ToolNode, claims: ClaimProposals | None
) -> list[BaseMessage]:
    """Run the last reply's tool calls and return their results. `claims` are the proposal
    tools among them, which need the thread they are called from."""
    if claims is not None:
        claims.follow(state.messages)
    result = await tools.ainvoke({"messages": state.messages})
    return list(result.get("messages", ()))


async def find_checkpoint(
    graph: Any, thread: RunnableConfig, usable: Callable[[StateSnapshot], bool]
) -> tuple[StateSnapshot | None, StateSnapshot | None]:
    """The newest checkpoint of `thread`, and the newest one that is `usable`."""
    newest: StateSnapshot | None = None
    async for found in graph.aget_state_history(thread):
        snapshot = cast(StateSnapshot, found)
        if newest is None:
            newest = snapshot
        if usable(snapshot):
            return newest, snapshot
    return newest, None
