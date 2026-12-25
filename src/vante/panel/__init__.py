"""The Textual session and its pinned bottom panel (ADR-0036).

`SessionApp` shows the transcript above the bottom panel, reads the analyst's lines and asks
questions. `run_app` runs a session in it, as a `SessionDriver`.
"""

from vante.panel._app import LeadAgentActivity, SessionApp
from vante.panel._footer import OpenInvestigation, format_tokens
from vante.panel._run import SessionDriver, run_app

__all__ = [
    "LeadAgentActivity",
    "OpenInvestigation",
    "SessionApp",
    "SessionDriver",
    "format_tokens",
    "run_app",
]
