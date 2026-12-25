"""Scanning every input email within the run's budget, with retries for limited modules."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from adapters.shared.budget import Budget
from adapters.shared.contract import SubjectFailed
from user_scanner import note
from user_scanner.allowlist import Module
from user_scanner.answers import Answer, RawResult, read_answer
from user_scanner.tool import UserScanner

RETRY_DELAYS = (10.0, 30.0)
"""Backoff before each new call for modules that hit a rate limit or a server error.

user-scanner hides the response, so `Retry-After` can't be honoured; these delays stand in."""
MIN_CALL_SECONDS = 30.0
"""A retry starts only if this much of the budget would be left after its backoff."""

# user-scanner's own email check (core/helpers.py), so an address it would refuse fails here,
# per subject, instead of failing its call.
_EMAIL_LOCAL = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
_EMAIL_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_EMAIL = re.compile(rf"{_EMAIL_LOCAL}@(?:{_EMAIL_LABEL}\.)+[A-Za-z]{{2,63}}")

# user-scanner expands a target with these into other targets (core/patterns.py).
_PATTERN_SYNTAX = frozenset("[]\\")

type Scans = dict[str, dict[str, Answer]]
"""Each scanned subject's answers, by vante ID and module."""


@dataclass(frozen=True)
class Subject:
    id: str
    email: str


def scan_all(
    subjects: Sequence[Subject],
    allowlist: Mapping[str, Module],
    tool: UserScanner,
    budget: Budget,
) -> tuple[list[RawResult], Scans]:
    """Scan each email in turn: every result user-scanner wrote, and each scanned subject's
    answers. A subject that couldn't be scanned has none."""
    results: list[RawResult] = []
    scans: Scans = {}
    for subject in subjects:
        try:
            scans[subject.id] = _scan(subject, allowlist, tool, results, budget)
        except SubjectFailed as error:
            note(f"{subject.id}: {error}")
    return results, scans


def _scan(
    subject: Subject,
    allowlist: Mapping[str, Module],
    tool: UserScanner,
    results: list[RawResult],
    budget: Budget,
) -> dict[str, Answer]:
    """One email's answers, running again the modules that hit a rate limit or server error.

    Raises `SubjectFailed` when the first call can't be made or fails.
    """
    if any(ch in _PATTERN_SYNTAX for ch in subject.email) or not _is_scannable(subject.email):
        raise SubjectFailed("user-scanner can't take this address as one email target")
    if budget.remaining() <= 0:
        raise SubjectFailed("no time left in the run's budget")
    answers: dict[str, Answer] = {}
    modules = list(allowlist)
    for attempt in range(len(RETRY_DELAYS) + 1):
        if attempt:
            delay = RETRY_DELAYS[attempt - 1]
            if budget.remaining() < delay + MIN_CALL_SECONDS:
                note(f"{subject.id}: no time left to retry {', '.join(modules)}")
                break
            budget.sleep(delay)
        try:
            got = tool.scan(subject.email, modules, budget.remaining())
            parsed = [read_answer(result, allowlist) for result in got]
        except SubjectFailed as error:
            if not attempt:
                raise
            note(f"{subject.id}: retry of {', '.join(modules)} failed: {error}")
            break
        if any(email.lower() != subject.email.lower() for email, _ in parsed):
            raise SubjectFailed("user-scanner reported on another address")
        results.extend(got)
        answers.update((answer.module, answer) for _, answer in parsed)
        modules = [
            module for module in allowlist if module in answers and answers[module].retryable
        ]
        if not modules:
            break
    return answers


def _is_scannable(email: str) -> bool:
    local, _, domain = email.rpartition("@")
    return (
        len(email) <= 254
        and len(local) <= 64
        and len(domain) <= 253
        and _EMAIL.fullmatch(email) is not None
    )
