"""Errors and log records are redacted even when they hold objects that have no text."""

import logging
import sys
import traceback
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, NoReturn, override

import pytest

from vante.config import load_config
from vante.redaction import (
    RedactedError,
    Redactor,
    configure_redactor,
    redact_exception,
    redacting_errors,
)

SECRET = "fakesecret-123456"  # noqa: S105 - a fake one
REDACTOR = Redactor({"keys.demo": SECRET})
PLACEHOLDER = "[REDACTED:keys.demo]"


class _NoText:
    """An object neither `str` nor `repr` can show; both fail with `error`."""

    def __init__(self, error: BaseException | None = None) -> None:
        self._error = error or RuntimeError(f"no text for {SECRET}")

    @override
    def __str__(self) -> NoReturn:
        raise self._error

    @override
    def __repr__(self) -> NoReturn:
        raise self._error


class _BrokenList(list[object]):
    @override
    def __iter__(self) -> Iterator[object]:
        raise RuntimeError(f"no items for {SECRET}")


def _cyclic() -> list[object]:
    items: list[object] = [SECRET]
    items += [items, items]
    return items


def _shown(error: BaseException) -> str:
    return "".join(traceback.format_exception(error)) + repr(error)


@pytest.mark.parametrize(
    "held",
    [
        _NoText(),
        [_NoText(), SECRET],
        {"key": (_NoText(), SECRET)},
        {_NoText(): SECRET},
        _BrokenList([SECRET]),
        _cyclic(),
    ],
    ids=["object", "list", "nested", "key", "broken-container", "cycle"],
)
def test_an_error_holding_an_object_without_text_keeps_its_type_and_other_arguments(
    held: object,
) -> None:
    error = ValueError(held, f"saw {SECRET}")
    error.add_note(f"note {SECRET}")

    with pytest.raises(ValueError, match="saw") as raised, redacting_errors(REDACTOR):
        raise error

    assert raised.value is error
    assert error.args[1] == f"saw {PLACEHOLDER}"
    assert error.__context__ is None
    shown = _shown(error)
    assert SECRET not in shown
    assert f"note {PLACEHOLDER}" in shown


def test_an_object_without_text_is_named_by_its_type_beside_the_other_items() -> None:
    error = ValueError([_NoText(), SECRET])

    redact_exception(error, REDACTOR)

    assert error.args == (["<unprintable _NoText object>", PLACEHOLDER],)


def test_notes_without_text_are_redacted() -> None:
    error = ValueError("boom")
    vars(error)["__notes__"] = [_NoText(), [_NoText(), SECRET], f"note {SECRET}"]

    shown = _shown(redact_exception(error, REDACTOR))

    assert SECRET not in shown
    assert f"note {PLACEHOLDER}" in shown


def test_an_error_without_text_of_its_own_is_redacted() -> None:
    class _NoTextError(Exception):
        __str__ = _NoText.__str__
        __repr__ = _NoText.__repr__
        _error = RuntimeError(SECRET)

    error = _NoTextError(SECRET)
    vars(error)["__notes__"] = (f"note {SECRET}", _NoText())

    safe = redact_exception(error, REDACTOR)

    shown = "".join(traceback.format_exception(safe))
    assert SECRET not in shown
    assert "_NoTextError" in shown
    assert f"note {PLACEHOLDER}" in shown


def test_an_error_that_refuses_attribute_changes_is_redacted_and_keeps_its_type() -> None:
    @dataclass(frozen=True)
    class _FrozenError(Exception):
        detail: str

    error = _FrozenError(f"saw {SECRET}")

    safe = redact_exception(error, REDACTOR)

    assert safe is error
    assert error.detail == f"saw {PLACEHOLDER}"
    assert SECRET not in _shown(error)


def test_an_error_that_derives_its_text_as_attributes_are_set_keeps_its_type() -> None:
    class _DerivedError(Exception):
        @override
        def __setattr__(self, name: str, value: object) -> None:
            super().__setattr__(name, value)
            if name == "url":
                super().__setattr__("shown", (value,))

        @override
        def __str__(self) -> str:
            return f"cannot reach {vars(self)['shown'][0]}"

    error = _DerivedError()
    vars(error)["url"], vars(error)["shown"] = SECRET, (SECRET,)

    assert redact_exception(error, REDACTOR) is error
    assert str(error) == f"cannot reach {PLACEHOLDER}"


def test_an_error_that_overrides_its_arguments_is_redacted_in_place() -> None:
    class _FixedArgsError(Exception):
        @property
        @override
        def args(self) -> tuple[object, ...]:  # ty: ignore[incompatible-property-override]
            return (SECRET,)

    error = _FixedArgsError(_NoText(), SECRET)
    error.add_note(f"note {SECRET}")
    outer = ValueError("outer")
    outer.__cause__ = _FixedArgsError(SECRET)

    safe = redact_exception(error, REDACTOR)

    assert safe is error
    assert SECRET not in _shown(safe)
    assert SECRET not in _shown(redact_exception(outer, REDACTOR))


def test_an_error_no_traceback_can_show_is_replaced() -> None:
    error = SyntaxError("bad syntax")
    error.filename, error.lineno, error.text = SECRET, _NoText(), SECRET  # ty: ignore[invalid-assignment]
    with pytest.raises(RuntimeError):
        traceback.format_exception(error)

    outer = ValueError("outer")
    outer.__cause__ = error

    assert redact_exception(outer, REDACTOR) is outer
    assert SECRET not in _shown(outer)
    safe = redact_exception(error, REDACTOR)
    assert isinstance(safe, RedactedError)
    assert SECRET not in _shown(safe)
    assert "SyntaxError" in str(safe)


@pytest.mark.parametrize("link", ["__cause__", "__context__"])
def test_chained_errors_holding_objects_without_text_are_redacted(link: str) -> None:
    inner = LookupError(_NoText(), f"inner {SECRET}")
    outer = ValueError(_NoText(), f"outer {SECRET}")
    setattr(outer, link, inner)

    assert redact_exception(outer, REDACTOR) is outer

    assert SECRET not in _shown(outer)
    assert inner.args[1] == f"inner {PLACEHOLDER}"


def test_group_members_holding_objects_without_text_are_redacted() -> None:
    nested = ExceptionGroup("nested", [LookupError(_NoText(), SECRET)])
    group = ExceptionGroup("tasks failed", [ValueError(_NoText(), f"member {SECRET}"), nested])

    safe = redact_exception(group, REDACTOR)

    assert safe is group
    assert SECRET not in _shown(safe)
    assert group.exceptions[0].args[1] == f"member {PLACEHOLDER}"


def test_a_group_that_cannot_be_copied_is_replaced() -> None:
    class _Computed(Exception):
        @override
        def __str__(self) -> str:
            return SECRET

    class _FixedGroup(ExceptionGroup[Exception]):
        @override
        def derive(self, excs: object, /) -> NoReturn:
            raise RuntimeError(f"cannot derive {SECRET}")

    safe = redact_exception(_FixedGroup("tasks failed", [_Computed()]), REDACTOR)

    shown = _shown(safe)
    assert SECRET not in shown
    assert "_FixedGroup" in shown


@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit])
def test_an_interrupt_while_an_error_is_redacted_passes_through(kind: type[BaseException]) -> None:
    with pytest.raises(kind), redacting_errors(REDACTOR):
        raise ValueError(_NoText(kind()))


@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit])
def test_redacting_errors_lets_an_interrupt_through(kind: type[BaseException]) -> None:
    interrupt = kind(_NoText())
    with pytest.raises(kind) as raised, redacting_errors(REDACTOR):
        raise interrupt
    assert raised.value is interrupt


def test_log_records_holding_objects_without_text_are_redacted() -> None:
    marker = "fixture-unprintable-7"
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": marker}))
    no_text = _NoText(RuntimeError(f"no text for {marker}"))
    seen: list[logging.LogRecord] = []

    class _Seen(logging.Handler):
        @override
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record)

    logger = logging.getLogger("vante.test.unprintable")
    logger.addHandler(handler := _Seen())
    unformattable = SyntaxError("bad syntax")
    unformattable.lineno, unformattable.text = no_text, marker  # ty: ignore[invalid-assignment]
    try:
        logger.error("saw %s %s", no_text, marker)
        logger.error(no_text)
        logger.error("extra", extra={"held": [no_text, marker]})
        logger.error("error", exc_info=ValueError(no_text, marker))
        logger.error("error", exc_info=unformattable)
    finally:
        logger.removeHandler(handler)

    assert len(seen) == 5
    for record in seen:
        assert marker not in logging.Formatter().format(record)
        assert marker not in repr(vars(record))
    assert vars(seen[2])["held"] == ["<unprintable _NoText object>", PLACEHOLDER]
    assert "SyntaxError" in str(seen[4].exc_text)


def test_uncaught_errors_holding_objects_without_text_reach_the_excepthook_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(sys, "excepthook", lambda _kind, value, _tb: seen.append(value))
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": SECRET}))
    error = ValueError(_NoText(), SECRET)

    sys.excepthook(ValueError, error, None)

    assert seen == [error]
    assert SECRET not in _shown(error)
