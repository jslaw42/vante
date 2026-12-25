"""The user-scanner adapter's wrapper: vante's adapter contract around user-scanner (ADR-0020).

The image runs `main()`, which reads an `AdapterInput` on stdin and runs user-scanner's email
scan once per input email, with JSON output and only the modules on `allowlist.toml`. It never
asks for breach lookups (`--hudson`), user-scanner's own pivoting (`--cross-scan`) or modules
that may notify the account holder (`--allow-loud`). Modules that answered with a rate limit or
a server error are run again, alone, after a backoff.

It keeps every JSON result in `/artifacts` and writes contract records on stdout: the header,
the artifact, a Platform entity per registered platform with `has_account_on` from the email,
keeping masked recovery hints as its attributes, and, where a module exposes the platform's
account ID, the Account with `registered` from the email. An email it couldn't scan, or that
stayed rate limited, gets a subject outcome; the other emails still count. Everything else a
module reports, such as profile names and bios, stays in the artifact.

Stdlib-only, with the shared wrapper code from `adapters.shared` (ADR-0040), so it runs on the
shared Python base as is. Importing it has no side effects: host pytest imports it as
`adapters.user-scanner.wrapper` for the golden tests.
"""

import json
import re
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import TextIO

from adapters.shared.budget import Budget, Clock
from adapters.shared.contract import (
    Artifact,
    Container,
    Record,
    SubjectFailed,
    WrapperError,
    adapter_version,
    outcome,
    parse_timeout,
    read_input,
    read_replay,
    run_main,
    write_artifacts,
    write_records,
)
from adapters.shared.proxy import proxy_for_tool
from user_scanner import NAME, note
from user_scanner.allowlist import Module, read_allowlist
from user_scanner.answers import Answer, read_answer, read_results
from user_scanner.scanning import Scans, Subject, scan_all
from user_scanner.tool import Scanner, UserScanner, exec_user_scanner

CONTRACT_VERSION = "1.2"
"""The adapter contract version this wrapper writes. vante takes any 1.x minor up to its own."""
ALLOWLIST = Path(__file__).with_name("allowlist.toml")
RAW_OUTPUT = "user-scanner.json"
"""Every JSON result user-scanner wrote in the run, in order, as kept in `/artifacts`.

A run makes one call per email and more for retries, each writing its own JSON list, so the
artifact is those lists joined into one, each result unchanged."""
DEFAULT_TIMEOUT_SECONDS = 540.0
"""Default budget for the whole run, leaving headroom under the 600 s manifest timeout."""
_PROXY_SCHEMES = frozenset({"http", "https", "socks5h"})
_MAX_HINT_LENGTH = 64

# A masked hint hides part of its value behind one of these, and shows no long run of digits.
_MASKS = frozenset("*xX\u2022\u25cf")
_UNMASKED_DIGITS = re.compile(r"[0-9]{5}")


def run(
    container: Container,
    *,
    scanner: Scanner | None = None,
    clock: Clock | None = None,
) -> None:
    """One adapter run: read an `AdapterInput` from `container` and write JSONL to it.

    The raw output goes to its run directory, and user-scanner's config, proxy list and output
    live in a temporary directory under its `tmp`. From its environment it takes
    `ADAPTER_VERSION` for the header, and, when set, `ADAPTER_PROXY`, the proxy user-scanner must
    use, and `ADAPTER_REPLAY`, a file of recorded results to use instead of running user-scanner
    (for the image's smoke test). `scanner` replaces the real CLI, and `clock` the real time, in
    tests.

    Raises `WrapperError`, having written no records, when the run can't be done.
    """
    version = adapter_version(container.env)
    subjects, timeout_seconds = _read_input(container.stdin)
    allowlist = read_allowlist(ALLOWLIST)
    raw = read_replay(container.env)
    if raw is not None:
        scans = _replayed(raw, subjects, allowlist)
    else:
        # user-scanner's proxy list has one proxy per line and skips lines starting with `#`, so a
        # value it would split or skip fails here.
        proxy = proxy_for_tool(container.env, _PROXY_SCHEMES)
        budget = Budget(timeout_seconds, clock or Clock())
        try:
            with tempfile.TemporaryDirectory(dir=container.tmp) as work:
                tool = UserScanner(Path(work), proxy, scanner or exec_user_scanner)
                results, scans = scan_all(subjects, allowlist, tool, budget)
        except OSError as error:
            raise WrapperError(f"user-scanner execution failed: {error}") from None
        raw = (json.dumps(results, indent=2, ensure_ascii=False) + "\n").encode()
    records = list(_records(subjects, scans, allowlist))
    output = Artifact(RAW_OUTPUT, "application/json", raw)
    write_artifacts(container.artifacts, [output])
    write_records(
        container.stdout,
        [output.record(), *records],
        name=NAME,
        version=version,
        contract_version=CONTRACT_VERSION,
    )


def _read_input(stdin: TextIO) -> tuple[list[Subject], float]:
    """The input emails with their vante IDs, and the run's time budget."""
    given = read_input(stdin, CONTRACT_VERSION)
    timeout_seconds = parse_timeout(given.settings, DEFAULT_TIMEOUT_SECONDS)
    subjects: list[Subject] = []
    seen: set[str] = set()
    given.require_type("email", f"{NAME} takes emails")
    for entity in given.entities:
        if entity.value.lower() in seen:
            raise WrapperError(f"{entity.value!r} is an input twice")
        seen.add(entity.value.lower())
        subjects.append(Subject(entity.id, entity.value))
    return subjects, timeout_seconds


def _replayed(raw: bytes, subjects: Sequence[Subject], allowlist: Mapping[str, Module]) -> Scans:
    """Each subject's answers from recorded results; a subject without any isn't there."""
    by_email = {subject.email.lower(): subject.id for subject in subjects}
    scans: Scans = {}
    try:
        for result in read_results(raw):
            email, answer = read_answer(result, allowlist)
            if email.lower() not in by_email:
                raise WrapperError(f"recorded output for {email!r}, which isn't an input")
            scans.setdefault(by_email[email.lower()], {})[answer.module] = answer
    except SubjectFailed as error:
        raise WrapperError(f"unexpected recorded output: {error}") from None
    return scans


def _records(
    subjects: Sequence[Subject],
    scans: Mapping[str, Mapping[str, Answer]],
    allowlist: Mapping[str, Module],
) -> Iterator[Record]:
    platforms: dict[str, str] = {}
    accounts: dict[str, str] = {}
    for subject in subjects:
        answers = scans.get(subject.id)
        # A subject that wasn't scanned, or whose scan reported nothing, has no answers.
        if answers is None or len(answers) == 0:
            yield outcome(subject.id, "failed")
            continue
        for name, module in allowlist.items():
            answer = answers.get(name)
            if answer is None or answer.status != "Registered":
                continue
            if module.platform not in platforms:
                platforms[module.platform] = f"p{len(platforms) + 1}"
                yield {
                    "kind": "entity",
                    "ref": platforms[module.platform],
                    "type": "platform",
                    "value": module.platform,
                }
            yield {
                "kind": "relation",
                "type": "has_account_on",
                "source": {"id": subject.id},
                "target": {"ref": platforms[module.platform]},
                "attributes": _hints(answer, module) | _flags(answer, module),
            }
            account = _account(answer, module)
            if account is None:
                continue
            if account not in accounts:
                accounts[account] = f"a{len(accounts) + 1}"
                yield {
                    "kind": "entity",
                    "ref": accounts[account],
                    "type": "account",
                    "value": account,
                }
            yield {
                "kind": "relation",
                "type": "registered",
                "source": {"id": subject.id},
                "target": {"ref": accounts[account]},
            }
        if any(answer.rate_limited for answer in answers.values()):
            yield outcome(subject.id, "rate_limited")
        elif not any(answer.definitive for answer in answers.values()):
            yield outcome(subject.id, "failed")


def _hints(answer: Answer, module: Module) -> dict[str, object]:
    """The masked recovery hints in a registered answer, by their attribute names."""
    hints: dict[str, object] = {}
    for key, attribute in module.hints.items():
        value = answer.extra.get(key)
        if value is None:
            continue
        if isinstance(value, str) and _is_masked(value.strip()):
            hints[attribute] = value.strip()
        else:
            note(f"left out {answer.module}'s {key!r}: not a masked hint vante keeps")
    return hints


def _is_masked(hint: str) -> bool:
    """Whether `hint` looks masked: short, printable, and hiding part of its value.

    A module whose hint turns out to be the full value, such as a whole phone number, must not
    have it recorded as a masked one."""
    return (
        0 < len(hint) <= _MAX_HINT_LENGTH
        and hint.isprintable()
        and any(ch in _MASKS for ch in hint)
        and _UNMASKED_DIGITS.search(hint) is None
    )


def _flags(answer: Answer, module: Module) -> dict[str, object]:
    """The flags a registered answer sets, by their attribute names; an unset one is left out."""
    return {
        attribute: True for key, attribute in module.flags.items() if answer.extra.get(key) is True
    }


def _account(answer: Answer, module: Module) -> str | None:
    """The Account value `<platform>:<ID>` when the answer exposes the account ID."""
    if module.account_id is None or module.account_id not in answer.extra:
        return None
    value = answer.extra[module.account_id]
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if (
        not isinstance(value, str)
        or not value
        or any(ch.isspace() or not ch.isprintable() for ch in value)
    ):
        note(f"left out {answer.module}'s account ID {value!r}: vante wouldn't take it")
        return None
    return f"{module.platform}:{value}"


def main() -> int:
    """The image's entrypoint: one run on the container's stdio, `/artifacts` and `/tmp`."""
    return run_main(NAME, lambda: run(Container.current()))


if __name__ == "__main__":
    sys.exit(main())
