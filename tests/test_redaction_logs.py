"""No configured secret reaches a log, a warning or an uncaught error (ADR-0014)."""

# ruff: noqa: S105 -- all keys in these tests are deliberately fake.

# ruff: noqa: S105 -- all keys in these tests are deliberately fake.

import logging
import traceback
from pathlib import Path
from typing import Any, override

import httpx2
import pytest

from vante.config import load_config
from vante.redaction import RedactingFilter, Redactor, configure_redactor, install_logging_redaction


def test_redacting_filter_redacts_messages_args_urls_tracebacks_and_preserves_numbers() -> None:
    redactor = Redactor(
        {
            "keys.shodan": "shodan-log-secret-42",
            "keys.short": "tiny123",
        }
    )
    records: list[str] = []

    class _Collector(logging.Handler):
        @override
        def emit(self, record: logging.LogRecord) -> None:
            records.append(self.format(record))

    handler = _Collector()
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    handler.addFilter(RedactingFilter(redactor))

    logger = logging.getLogger("vante.test.redacting_filter")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        logger.info(
            "fetched %d items in %.2fs from %s short=%s",
            3,
            1.25,
            httpx2.URL("https://api.shodan.io/host?key=shodan-log-secret-42"),
            "tiny123",
        )
        logger.warning(
            "mapping %(key)s count=%(n)d",
            {"key": "shodan-log-secret-42", "n": 7},
        )
        try:
            raise RuntimeError("upstream rejected shodan-log-secret-42")
        except RuntimeError:
            logger.exception("call failed with shodan-log-secret-42")
    finally:
        logger.removeHandler(handler)

    assert records[0] == (
        "INFO fetched 3 items in 1.25s from "
        "https://api.shodan.io/host?key=[REDACTED:keys.shodan] short=tiny123"
    )
    assert records[1] == "WARNING mapping [REDACTED:keys.shodan] count=7"
    assert "shodan-log-secret-42" not in records[2]
    assert "[REDACTED:keys.shodan]" in records[2]
    assert "RuntimeError: upstream rejected [REDACTED:keys.shodan]" in records[2]


def test_process_logging_redaction_covers_child_loggers_and_is_idempotent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = load_config(
        env={
            "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
            "VANTE_KEYS__SHODAN": "shodan-child-logger-key",
            "VANTE_KEYS__SHORT": "1234567",
        }
    )
    configure_redactor(config)
    install_logging_redaction()
    install_logging_redaction()

    child = logging.getLogger("vante.test.child.deep")
    with caplog.at_level(logging.INFO, logger="vante.test.child.deep"):
        child.info("leaked %s%s and short %s", "shodan-child-", "logger-key", "1234567")

    assert "shodan-child-logger-key" not in caplog.text
    assert "[REDACTED:keys.shodan]" in caplog.text
    assert "1234567" in caplog.text


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
def test_httpx_logging_still_hides_the_entire_query(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, library: str
) -> None:
    from vante.egress import install_log_scrubbing

    # vante doesn't depend on httpx; it is here only as long as a dependency installs it.
    url_type = pytest.importorskip(library).URL
    install_log_scrubbing()
    configure_redactor(
        load_config(env={"XDG_CONFIG_HOME": str(tmp_path), "VANTE_KEYS__TEST": "configured-key"})
    )
    with caplog.at_level(logging.INFO, logger=library):
        logging.getLogger(library).info(
            "GET %s", url_type("https://example.org/?key=configured-key&private=other")
        )
    assert "https://example.org/?***" in caplog.text
    assert "private=other" not in caplog.text


def test_late_child_handler_receives_redacted_structured_fields() -> None:
    from io import StringIO

    # Use only synthetic input and a private logger so even a failed redaction
    # cannot send the test record to application or pytest handlers.
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-marker"}))
    logger = logging.Logger("vante.test.extra")
    logger.propagate = False
    output = StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(logging.Formatter("%(message)s %(label)s %(metadata)s"))
    logger.addHandler(handler)
    logger.warning(
        "echo fixture-marker",
        extra={"label": "fixture-marker", "metadata": {"item": "fixture-marker"}},
    )
    assert output.getvalue() == (
        "echo [REDACTED:keys.demo] [REDACTED:keys.demo] {'item': '[REDACTED:keys.demo]'}\n"
    )


def test_structured_logging_cleans_extra_names_and_unused_arguments() -> None:
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-marker"}))
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        @override
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.Logger("vante.test.records")
    logger.propagate = False
    logger.addHandler(Capture())
    logger.warning(
        "event %(event)s",
        {"event": "ok", "unused": "fixture-marker"},
        extra={"fixture-marker": "value"},
    )
    (record,) = records
    assert record.getMessage() == "event ok"
    assert "fixture-marker" not in repr(record.args)
    assert "fixture-marker" not in vars(record)
    assert vars(record)["[REDACTED:keys.demo]"] == "value"


def test_log_formatters_cannot_expose_logger_names_or_exception_fields() -> None:
    from io import StringIO

    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-marker"}))
    logger = logging.Logger("job.fixture-marker")
    logger.propagate = False
    output = StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(logging.Formatter("%(name)s %(message)s %(failure)s"))
    logger.addHandler(handler)
    logger.warning("echo fixture-marker", extra={"failure": ValueError("fixture-marker")})
    assert (
        output.getvalue()
        == "job.[REDACTED:keys.demo] echo [REDACTED:keys.demo] [REDACTED:keys.demo]\n"
    )


def test_log_handlers_receive_formatted_tracebacks_without_raw_exception_objects() -> None:
    from io import StringIO

    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-marker"}))
    logger = logging.Logger("vante.test.decode")
    logger.propagate = False
    output = StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(logging.Formatter("%(message)s %(exc_info)s"))
    logger.addHandler(handler)
    payload = b"\xfffixture-marker"
    try:
        payload.decode()
    except UnicodeDecodeError:
        logger.exception("decode failed")
    rendered = output.getvalue()
    assert "fixture-marker" not in rendered
    assert "decode failed None" in rendered
    assert "UnicodeDecodeError" in rendered


def test_structured_logging_redacts_path_objects_and_preserves_numeric_fields() -> None:
    from io import StringIO

    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-marker"}))
    logger = logging.Logger("vante.test.paths")
    logger.propagate = False
    output = StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(logging.Formatter("%(message)s %(path)s %(nested)r %(count)03d"))
    logger.addHandler(handler)
    path = Path("folder/fixture-marker")
    logger.warning("read", extra={"path": path, "nested": [path], "count": 2})
    assert output.getvalue() == (
        "read folder/[REDACTED:keys.demo] ['folder/[REDACTED:keys.demo]'] 002\n"
    )


def test_warnings_are_formatted_redacted() -> None:
    import warnings

    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-warning-3"}))

    shown = warnings.formatwarning(
        "deprecated fixture-warning-3", UserWarning, "fixture-warning-3.py", 7
    )

    assert "fixture-warning-3" not in shown
    assert "deprecated [REDACTED:keys.demo]" in shown


def test_uncaught_errors_reach_the_excepthook_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    seen: list[BaseException] = []
    monkeypatch.setattr(sys, "excepthook", lambda _t, value, _tb: seen.append(value))
    secret = "fixture-uncaught-5"
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": secret}))

    try:
        raise ValueError(f"boom {secret}")
    except ValueError as error:
        sys.excepthook(type(error), error, error.__traceback__)

    [shown] = seen
    assert secret not in "".join(traceback.format_exception(shown))
    assert "boom [REDACTED:keys.demo]" in str(shown)


def test_uncaught_thread_errors_reach_the_thread_excepthook_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    seen: list[BaseException | None] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: seen.append(args.exc_value))
    secret = "fixture-uncaught-6"
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": secret}))

    def explode() -> None:
        raise ValueError(f"thread {secret}")

    thread = threading.Thread(target=explode)
    thread.start()
    thread.join()

    [shown] = seen
    assert shown is not None
    assert secret not in "".join(traceback.format_exception(shown))
    assert "thread [REDACTED:keys.demo]" in str(shown)


def test_a_malformed_log_call_is_reported_by_logging_not_raised_into_the_caller(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-malformed-4"}))
    logger = logging.getLogger("vante.test.malformed")
    logger.addHandler(handler := logging.StreamHandler())
    try:
        logger.error("bad %d from fixture-malformed-4", "not-a-number")
    finally:
        logger.removeHandler(handler)

    shown = capsys.readouterr().err
    assert "fixture-malformed-4" not in shown
    assert "bad %d from [REDACTED:keys.demo]" in shown


def test_an_exception_group_is_redacted_with_its_members() -> None:
    import subprocess
    import sys

    from vante.redaction import redact_exception

    secret = "fixture-group-secret-7"
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": secret}))
    member = subprocess.CalledProcessError(3, [sys.executable, "-c", "pass", secret])
    group = ExceptionGroup("tasks failed", [member, ValueError(f"plain {secret}")])

    shown = "".join(traceback.format_exception(redact_exception(group)))

    assert secret not in shown
    assert "[REDACTED:keys.demo]" in shown


def test_an_error_redacted_by_replacement_names_its_type_once() -> None:
    import subprocess

    from vante.redaction import redact_exception

    secret = "fixture-replaced-secret-8"
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": secret}))

    shown = str(redact_exception(subprocess.CalledProcessError(3, ["tool", secret])))

    # Python versions word the message differently; the stdlib's own wording is the reference.
    redacted = subprocess.CalledProcessError(3, ["tool", "[REDACTED:keys.demo]"])
    assert shown == f"CalledProcessError: {redacted}"


def test_unraisable_errors_reach_the_unraisablehook_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gc
    import sys

    seen: list[Any] = []
    monkeypatch.setattr(sys, "unraisablehook", seen.append)
    secret = "fixture-unraisable-9"
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": secret}))

    class _Named:
        @override
        def __repr__(self) -> str:
            return f"<leaky {secret}>"

    class _Leaky:
        def __del__(self) -> None:
            raise ValueError(f"boom {secret}")

    _Leaky()
    gc.collect()
    [args] = seen
    assert secret not in "".join(traceback.format_exception(args.exc_value))
    assert "boom [REDACTED:keys.demo]" in str(args.exc_value)

    # The object an unraisable error is reported for is named by its redacted repr.
    sys.unraisablehook(type(args)((None, None, None, f"failed {secret}", _Named())))
    reported = seen[-1]
    assert reported.object is None
    assert reported.err_msg == "failed [REDACTED:keys.demo]: <leaky [REDACTED:keys.demo]>"
