"""Agent tools: the framework-free operations agents use to reach the knowledge base.

This package holds the graph queries. `AgentTools` is bound to one store and one
investigation. It imports nothing from LangChain or LangGraph; `vante.agents` wraps its methods
as LangChain tools (ADR-0005). Agents get structured knowledge through these graph queries
rather than retrieval (ADR-0012).
"""

from vante.agent_tools._answers import MAX_CITED_IDS
from vante.agent_tools._paging import ToolResult
from vante.agent_tools._requests import AgentToolError
from vante.agent_tools._tools import (
    ARTIFACT_PAGE_SIZE,
    DEFAULT_MAX_RESULTS,
    OPEN_LEAD_STATES,
    AgentTools,
)

__all__ = [
    "ARTIFACT_PAGE_SIZE",
    "DEFAULT_MAX_RESULTS",
    "MAX_CITED_IDS",
    "OPEN_LEAD_STATES",
    "AgentToolError",
    "AgentTools",
    "ToolResult",
]
