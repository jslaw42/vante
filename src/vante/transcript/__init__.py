"""Append-only session transcript. Callers redact text before showing it.

`Transcript` is what the session writes to. `TranscriptView` shows it on screen, where
`TranscriptSearch` searches it, `SavedTranscript` appends it to a file, and `Transcripts` feeds
both. `Reply` streams a reply into one.
"""

from vante.transcript._entries import INPUT_GRAY, ClaimNotice
from vante.transcript._header import SessionHeader
from vante.transcript._reply import Reply, reply_markdown
from vante.transcript._saved import SavedTranscript
from vante.transcript._search import TranscriptSearch
from vante.transcript._transcripts import Transcript, Transcripts
from vante.transcript._view import BusyIndicator, FollowingScroll, TranscriptView

__all__ = [
    "INPUT_GRAY",
    "BusyIndicator",
    "ClaimNotice",
    "FollowingScroll",
    "Reply",
    "SavedTranscript",
    "SessionHeader",
    "Transcript",
    "TranscriptSearch",
    "TranscriptView",
    "Transcripts",
    "reply_markdown",
]
