"""The interactive investigation session: REPL shell, lead backlog and dispatcher lifecycle.

`vante open <investigation>` runs `run_session`, which holds the project lock, recovers any
interrupted leads, shows the investigation header, starts the `LeadDispatcher`, and reads input
in the bottom panel (`vante.panel`, ADR-0036) below the scrolling transcript.

`Session` coordinates the parts: `_turns` queues messages and reports and takes their turns one
by one, `_agent_turns` runs a turn, `_questions` asks the analyst, `_rendering` writes the
transcript and `_commands` lists the slash commands.
"""

from vante.session._opening import run_session
from vante.session._session import Session, SessionHost

__all__ = ["Session", "SessionHost", "run_session"]
