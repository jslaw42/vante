"""The process-wide redactor: one owner, replaceable in tests (ADR-0014)."""

import logging
import pickle
import traceback
from typing import override

from vante.config import load_config
from vante.redaction import (
    RedactingFilter,
    Redactor,
    configure_redactor,
    process_redactor,
    redact_exception,
    register_secret,
    using_redactor,
)


def test_a_test_can_put_its_own_redactor_in_the_process_redactors_place() -> None:
    before = process_redactor()
    with using_redactor(Redactor({"keys.demo": "fixture-replaced-1"})) as replaced:
        assert process_redactor() is replaced
        logged = logging.makeLogRecord({"msg": "saw fixture-replaced-1"})
        RedactingFilter().filter(logged)
        assert logged.getMessage() == "saw [REDACTED:keys.demo]"
        # A command under test may configure one of its own.
        configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-replaced-2"}))
        assert process_redactor() is not replaced

    assert process_redactor() is before
    assert before.is_empty


def test_a_pickled_log_record_is_redacted_again_when_it_is_restored() -> None:
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-pickled-1"}))
    logger = logging.getLogger("vante.test.pickled")
    extra = {"label": "fixture-pickled-1", "other": "fixture-pickled-2"}
    record = logger.makeRecord(
        logger.name, logging.INFO, "x.py", 1, "saw %s", ("fixture-pickled-1",), None, extra=extra
    )
    pickled = pickle.dumps(record)
    register_secret("keys.late", "fixture-pickled-2")

    restored = pickle.loads(pickled)  # noqa: S301 - pickled just above

    assert restored.getMessage() == "saw [REDACTED:keys.demo]"
    assert restored.label == "[REDACTED:keys.demo]"
    assert restored.other == "[REDACTED:keys.late]"


def test_a_traceback_names_redacted_error_by_its_public_path() -> None:
    class _Fixed(Exception):
        @override
        def __str__(self) -> str:
            return "fixture-computed-1"

    safe = redact_exception(_Fixed(), Redactor({"keys.demo": "fixture-computed-1"}))

    assert traceback.format_exception_only(safe) == [
        "vante.redaction.RedactedError: _Fixed: [REDACTED:keys.demo]\n"
    ]
