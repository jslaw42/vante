"""Agents on LangGraph and LangChain: the one package besides `vante.llm` and `vante.telemetry`
that may import them (ADR-0005)."""

from vante.agents._dispatch_setup import (
    DispatchCallbacks,
    DispatchSettings,
    OpenProject,
    Surroundings,
)
from vante.agents._runtime import is_rejected_request, observe_tokens
from vante.agents.checkpoints import RedactingSerializer, open_checkpointer
from vante.agents.dispatcher import LeadDispatcher, LeadDispatchError, LeadHeldError
from vante.agents.langchain_tools import langchain_tools
from vante.agents.lead import (
    DEFAULT_MAX_MESSAGES,
    ChatTurnResult,
    LeadAgentError,
    OnReport,
    OnText,
    ReportTurnResult,
    TurnCallbacks,
    TurnSetup,
    chat_turn,
    has_pending_reports,
    initial_brief,
    investigation_thread_id,
    report_turn,
)
from vante.agents.specialist import (
    STEP_LIMIT_ERROR,
    SpecialistOutcome,
    SpecialistRequest,
    finish_shielded,
    run_specialist,
    thread_id,
)
from vante.agents.thinking import observe_thinking

__all__ = [
    "DEFAULT_MAX_MESSAGES",
    "STEP_LIMIT_ERROR",
    "ChatTurnResult",
    "DispatchCallbacks",
    "DispatchSettings",
    "LeadAgentError",
    "LeadDispatchError",
    "LeadDispatcher",
    "LeadHeldError",
    "OnReport",
    "OnText",
    "OpenProject",
    "RedactingSerializer",
    "ReportTurnResult",
    "SpecialistOutcome",
    "SpecialistRequest",
    "Surroundings",
    "TurnCallbacks",
    "TurnSetup",
    "chat_turn",
    "finish_shielded",
    "has_pending_reports",
    "initial_brief",
    "investigation_thread_id",
    "is_rejected_request",
    "langchain_tools",
    "observe_thinking",
    "observe_tokens",
    "open_checkpointer",
    "report_turn",
    "run_specialist",
    "thread_id",
]
