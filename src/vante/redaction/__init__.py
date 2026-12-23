"""Redact configured and keychain secrets before storage or output (ADR-0014).

Every secret value of at least `MIN_SECRET_LENGTH` characters is replaced with
``[REDACTED:<config key>]``, matching longest values first, also where a URL
percent-encodes it, `repr` or JSON escapes it, or a library shortens it in the middle.
Secrets that overlap in the text are redacted together, as one run.
This package is framework-free (ADR-0005) so the store, runner, logging and LangGraph
checkpoint serializer can all share one `Redactor`.
"""

from vante.redaction._exceptions import RedactedError
from vante.redaction._process import (
    RedactingFilter,
    configure_redactor,
    install_logging_redaction,
    process_redactor,
    redact_exception,
    redacting_errors,
    register_secret,
    sync_redactor,
    using_redactor,
)
from vante.redaction._redactor import MIN_SECRET_LENGTH, Redactor
from vante.redaction._urls import redact_url

__all__ = [
    "MIN_SECRET_LENGTH",
    "RedactedError",
    "RedactingFilter",
    "Redactor",
    "configure_redactor",
    "install_logging_redaction",
    "process_redactor",
    "redact_exception",
    "redact_url",
    "redacting_errors",
    "register_secret",
    "sync_redactor",
    "using_redactor",
]
