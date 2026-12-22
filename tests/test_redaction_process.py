"""The process-wide redactor: one owner, replaceable in tests (ADR-0014)."""

import logging

from vante.config import load_config
from vante.redaction import (
    RedactingFilter,
    Redactor,
    configure_redactor,
    process_redactor,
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


def test_redacted_log_records_survive_pickling() -> None:
    import pickle

    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-pickled-1"}))
    record = logging.getLogger("vante.test.pickled").makeRecord(
        "vante.test.pickled", logging.INFO, "x.py", 1, "saw %s", ("fixture-pickled-1",), None,
        extra={"label": "fixture-pickled-1"},
    )  # fmt: skip

    copied = pickle.loads(pickle.dumps(record))  # noqa: S301 - pickled just above

    assert copied.getMessage() == "saw [REDACTED:keys.demo]"
    assert copied.label == "[REDACTED:keys.demo]"
