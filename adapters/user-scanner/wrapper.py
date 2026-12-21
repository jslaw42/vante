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

Stdlib-only, so it runs on the shared Python base as is, and importing it has no side
effects: host pytest imports it as `adapters.user-scanner.wrapper` for the golden tests.
"""

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO
from urllib.parse import urlsplit

CONTRACT_VERSION = "1.2"
"""The adapter contract version this wrapper writes. vante takes any 1.x minor up to its own."""

NAME = "user-scanner"
USER_SCANNER = "/opt/user-scanner/bin/user-scanner"
ALLOWLIST = Path(__file__).with_name("allowlist.toml")
RAW_OUTPUT = "user-scanner.json"
"""Every JSON result user-scanner wrote in the run, in order, as kept in `/artifacts`.

A run makes one call per email and more for retries, each writing its own JSON list, so the
artifact is those lists joined into one, each result unchanged."""

DEFAULT_TIMEOUT_SECONDS = 540.0
"""Default budget for the whole run, leaving headroom under the 600 s manifest timeout."""

RETRY_DELAYS = (10.0, 30.0)
"""Backoff before each new call for modules that hit a rate limit or a server error.

user-scanner hides the response, so `Retry-After` can't be honoured; these delays stand in."""

MIN_CALL_SECONDS = 30.0
"""A retry starts only if this much of the budget would be left after its backoff."""

TOOL_CONFIG = {
    "auto_update_status": False,  # no PyPI check and no update prompt
    # True keeps the prompt before a Hudson Rock lookup; False would run it unasked. Only
    # `--hudson` starts one, which the wrapper never passes, so this is a second guard.
    "auto_hudson_prompt": True,
    # True keeps user-scanner's guard: a loud module is skipped when nobody can be asked.
    "auto_loud_single_module_prompt": True,
}
"""user-scanner's config file, which it reads from `USER_SCANNER_CONFIG`."""

_PROXY_SCHEMES = frozenset({"http", "https", "socks5h"})
_STATUSES = frozenset({"Registered", "Not Registered", "Error", "Skipped"})
_MODULE = re.compile(r"[a-z0-9_]+")
_PLATFORM = re.compile(r"[a-z0-9][a-z0-9._-]*")
_ATTRIBUTE = re.compile(r"[a-z][a-z0-9_]*")
_RATE_LIMITED = re.compile(r"\b429\b|rate[ -]?limit", re.IGNORECASE)
_SERVER_ERROR = re.compile(r"\b5[0-9]{2}\b")
_MAX_HINT_LENGTH = 64
# A masked hint hides part of its value behind one of these, and shows no long run of digits.
_MASKS = frozenset("*xX\u2022\u25cf")
_UNMASKED_DIGITS = re.compile(r"[0-9]{5}")

# user-scanner's own email check (core/helpers.py), so an address it would refuse fails here,
# per subject, instead of failing its call.
_EMAIL_LOCAL = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
_EMAIL_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_EMAIL = re.compile(rf"{_EMAIL_LOCAL}@(?:{_EMAIL_LABEL}\.)+[A-Za-z]{{2,63}}")
# user-scanner expands a target with these into other targets (core/patterns.py).
_PATTERN_SYNTAX = frozenset("[]\\")

type Record = dict[str, object]
type RawResult = dict[str, object]

type Scanner = Callable[
    [Sequence[str], Mapping[str, str], float], subprocess.CompletedProcess[bytes]
]
"""Runs user-scanner with an argv, environment and timeout (seconds), returning its exit
status and output."""


class WrapperError(Exception):
    """The adapter run failed. `main()` reports it on stderr and exits non-zero."""


class _SubjectFailed(Exception):
    """One email's scan failed; the other emails go on."""


@dataclass(frozen=True)
class Module:
    """One module on the module allowlist: the platform it checks and what of its `extra`
    vante keeps."""

    platform: str
    account_id: str | None = None
    hints: Mapping[str, str] = field(default_factory=dict)
    flags: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _Subject:
    id: str
    email: str


@dataclass(frozen=True)
class _Answer:
    """One module's final answer for one email."""

    module: str
    status: str
    reason: str
    extra: Mapping[str, object]

    @property
    def definitive(self) -> bool:
        return self.status in ("Registered", "Not Registered")

    @property
    def rate_limited(self) -> bool:
        return self.status == "Error" and _RATE_LIMITED.search(self.reason) is not None

    @property
    def retryable(self) -> bool:
        return self.rate_limited or (
            self.status == "Error" and _SERVER_ERROR.search(self.reason) is not None
        )


def run(
    stdin: TextIO,
    stdout: TextIO,
    *,
    env: Mapping[str, str],
    artifacts: Path,
    tmp: Path,
    scanner: Scanner | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """One adapter run: read an `AdapterInput` from `stdin` and write JSONL to `stdout`.

    The raw output goes to `artifacts` (the container's `/artifacts` run directory), and
    user-scanner's config, proxy list and output live in a temporary directory under `tmp`.
    From `env` it takes `ADAPTER_VERSION` for the header, and, when set, `ADAPTER_PROXY`, the
    proxy user-scanner must use, and `ADAPTER_REPLAY`, a file of recorded results to use
    instead of running user-scanner (for the image's smoke test). `scanner` replaces the real
    CLI, and `clock` and `sleep` the real time, in tests.

    Raises `WrapperError`, having written no records, when the run can't be done.
    """
    version = env.get("ADAPTER_VERSION", "")
    if not version:
        raise WrapperError("ADAPTER_VERSION isn't set")
    subjects, timeout_seconds = _read_input(stdin)
    allowlist = read_allowlist(ALLOWLIST)
    replay = env.get("ADAPTER_REPLAY")
    if replay is not None:
        try:
            raw = Path(replay).read_bytes()
        except OSError as error:
            raise WrapperError(f"could not read ADAPTER_REPLAY {replay!r}: {error}") from None
        scans = _replayed(raw, subjects, allowlist)
    else:
        proxy = env.get("ADAPTER_PROXY", "")
        if proxy:
            _validate_proxy(proxy)
        results, scans = _scan_all(
            subjects,
            allowlist,
            proxy,
            deadline=clock() + timeout_seconds,
            tmp=tmp,
            scanner=scanner or _exec_user_scanner,
            clock=clock,
            sleep=sleep,
        )
        raw = (json.dumps(results, indent=2, ensure_ascii=False) + "\n").encode()
    records = list(_records(subjects, scans, allowlist))
    try:
        (artifacts / RAW_OUTPUT).write_bytes(raw)
    except OSError as error:
        raise WrapperError(f"could not write {RAW_OUTPUT} to /artifacts: {error}") from None
    header: Record = {
        "kind": "header",
        "contract_version": CONTRACT_VERSION,
        "adapter": {"name": NAME, "version": version},
    }
    artifact: Record = {
        "kind": "artifact",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "path": RAW_OUTPUT,
        "media_type": "application/json",
    }
    for record in [header, artifact, *records]:
        stdout.write(json.dumps(record, separators=(",", ":")) + "\n")


def read_allowlist(path: Path) -> dict[str, Module]:
    """The modules on the allowlist at `path`, in file order, by user-scanner module name."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise WrapperError(f"{path}: not a readable TOML module allowlist: {error}") from None
    modules: dict[str, Module] = {}
    for name, entry in data.items():
        if not _MODULE.fullmatch(name) or not isinstance(entry, dict):
            raise WrapperError(f"{path}: {name!r} isn't a module table")
        unknown = sorted(set(entry) - {"platform", "account_id", "hints", "flags"})
        if unknown:
            raise WrapperError(f"{path}: [{name}] has unknown keys: {', '.join(unknown)}")
        platform = entry.get("platform")
        if not isinstance(platform, str) or not _PLATFORM.fullmatch(platform):
            raise WrapperError(f"{path}: [{name}] needs a platform name like 'github'")
        account_id = entry.get("account_id")
        if account_id is not None and (not isinstance(account_id, str) or not account_id):
            raise WrapperError(f"{path}: [{name}] account_id must name an extra key")
        hints = _attribute_map(path, name, entry, "hints")
        flags = _attribute_map(path, name, entry, "flags")
        modules[name] = Module(platform, account_id, hints, flags)
    if not modules:
        raise WrapperError(f"{path}: the module allowlist names no module")
    return modules


def _attribute_map(path: Path, name: str, entry: Mapping[str, object], key: str) -> dict[str, str]:
    """An entry's map of `extra` keys to the attribute names they get on `has_account_on`."""
    value = entry.get(key, {})
    if not isinstance(value, dict) or not all(
        isinstance(extra, str) and isinstance(attribute, str) and _ATTRIBUTE.fullmatch(attribute)
        for extra, attribute in value.items()
    ):
        raise WrapperError(f"{path}: [{name}] {key} must map extra keys to attribute names")
    return dict(value)


def site_name(module: str) -> str:
    """The `site_name` user-scanner reports for an email module (core/email_orchestrator.py)."""
    if module == "x":
        return "X (twitter)"
    return module.capitalize().replace("_", ".").capitalize()


def _read_input(stdin: TextIO) -> tuple[list[_Subject], float]:
    """The input emails with their vante IDs, and the run's time budget."""
    try:
        data = json.load(stdin)
    except ValueError as error:
        raise WrapperError(f"stdin is not an AdapterInput: {error}") from None
    version = data.get("contract_version") if isinstance(data, dict) else None
    entities = data.get("inputs") if isinstance(data, dict) else None
    settings = data.get("settings", {}) if isinstance(data, dict) else None
    if (
        not isinstance(version, str)
        or not isinstance(entities, list)
        or not isinstance(settings, dict)
        or not all(_is_input_entity(entity) for entity in entities)
    ):
        raise WrapperError("stdin is not an AdapterInput")
    if version.partition(".")[0] != CONTRACT_VERSION.partition(".")[0]:
        raise WrapperError(
            f"contract version {version} isn't supported; this wrapper speaks {CONTRACT_VERSION}"
        )
    timeout_seconds = _parse_timeout(settings)
    subjects: list[_Subject] = []
    seen: set[str] = set()
    for entity in entities:
        if entity["type"] != "email":
            raise WrapperError(f"user-scanner takes emails, not {entity['type']}")
        if entity["value"].lower() in seen:
            raise WrapperError(f"{entity['value']!r} is an input twice")
        seen.add(entity["value"].lower())
        subjects.append(_Subject(entity["id"], entity["value"]))
    return subjects, timeout_seconds


def _is_input_entity(entity: object) -> bool:
    return isinstance(entity, dict) and all(
        isinstance(entity.get(key), str) for key in ("id", "type", "value")
    )


def _parse_timeout(settings: Mapping[str, object]) -> float:
    if "timeout_seconds" not in settings:
        return DEFAULT_TIMEOUT_SECONDS
    raw = settings["timeout_seconds"]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise WrapperError("settings.timeout_seconds must be a positive number")
    try:
        value = float(raw)
    except OverflowError:
        raise WrapperError("settings.timeout_seconds must be a positive number") from None
    if not math.isfinite(value) or value <= 0:
        raise WrapperError("settings.timeout_seconds must be a positive number")
    return value


def _validate_proxy(proxy: str) -> None:
    """Validate `ADAPTER_PROXY` before writing it to user-scanner's proxy list.

    The list is one proxy per line, and user-scanner skips lines starting with `#`, so a
    value it would split or skip must fail here, without echoing credentials.
    """
    if any(ch.isspace() or not ch.isprintable() for ch in proxy):
        raise WrapperError("ADAPTER_PROXY is not a valid proxy URL")
    try:
        parts = urlsplit(proxy)
        _ = parts.port
    except ValueError:
        raise WrapperError("ADAPTER_PROXY is not a valid proxy URL") from None
    if parts.scheme not in _PROXY_SCHEMES or parts.hostname in (None, ""):
        raise WrapperError("ADAPTER_PROXY is not a valid proxy URL")


def _replayed(
    raw: bytes, subjects: Sequence[_Subject], allowlist: Mapping[str, Module]
) -> dict[str, dict[str, _Answer]]:
    """Each subject's answers from recorded results; a subject without any isn't there."""
    by_email = {subject.email.lower(): subject.id for subject in subjects}
    scans: dict[str, dict[str, _Answer]] = {}
    try:
        for result in _results(raw):
            email, answer = _answer(result, allowlist)
            if email.lower() not in by_email:
                raise WrapperError(f"recorded output for {email!r}, which isn't an input")
            scans.setdefault(by_email[email.lower()], {})[answer.module] = answer
    except _SubjectFailed as error:
        raise WrapperError(f"unexpected recorded output: {error}") from None
    return scans


def _scan_all(
    subjects: Sequence[_Subject],
    allowlist: Mapping[str, Module],
    proxy: str,
    *,
    deadline: float,
    tmp: Path,
    scanner: Scanner,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> tuple[list[RawResult], dict[str, dict[str, _Answer]]]:
    """Scan each email in turn: every result user-scanner wrote, and each scanned subject's
    answers. A subject that couldn't be scanned has none."""
    results: list[RawResult] = []
    scans: dict[str, dict[str, _Answer]] = {}
    try:
        with tempfile.TemporaryDirectory(dir=tmp) as work:
            work_dir = Path(work)
            config = work_dir / "config.json"
            config.write_text(json.dumps(TOOL_CONFIG))
            proxies = None
            if proxy:
                # The proxy URL may carry credentials, so it goes in user-scanner's proxy
                # list, not argv, which the host's process list shows (ADR-0020).
                proxies = work_dir / "proxies.txt"
                proxies.write_text(f"{proxy}\n")
            env = {
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "HOME": str(work_dir),
                "LANG": "C.UTF-8",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONIOENCODING": "utf-8",
                "NO_COLOR": "1",
                "USER_SCANNER_CONFIG": str(config),
            }

            def call(subject: _Subject, modules: Sequence[str], timeout: float) -> list[RawResult]:
                return _call(subject, modules, timeout, work_dir, env, proxies, scanner)

            for subject in subjects:
                try:
                    scans[subject.id] = _scan(
                        subject, allowlist, call, results, deadline, clock, sleep
                    )
                except _SubjectFailed as error:
                    _note(f"{subject.id}: {error}")
    except OSError as error:
        raise WrapperError(f"user-scanner execution failed: {error}") from None
    return results, scans


def _scan(
    subject: _Subject,
    allowlist: Mapping[str, Module],
    call: Callable[[_Subject, Sequence[str], float], list[RawResult]],
    results: list[RawResult],
    deadline: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> dict[str, _Answer]:
    """One email's answers, running again the modules that hit a rate limit or server error.

    Raises `_SubjectFailed` when the first call can't be made or fails.
    """
    if any(ch in _PATTERN_SYNTAX for ch in subject.email) or not _is_scannable(subject.email):
        raise _SubjectFailed("user-scanner can't take this address as one email target")
    if deadline - clock() <= 0:
        raise _SubjectFailed("no time left in the run's budget")
    answers: dict[str, _Answer] = {}
    modules = list(allowlist)
    for attempt in range(len(RETRY_DELAYS) + 1):
        if attempt:
            delay = RETRY_DELAYS[attempt - 1]
            if deadline - clock() < delay + MIN_CALL_SECONDS:
                _note(f"{subject.id}: no time left to retry {', '.join(modules)}")
                break
            sleep(delay)
        try:
            got = call(subject, modules, deadline - clock())
            parsed = [_answer(result, allowlist) for result in got]
        except _SubjectFailed as error:
            if not attempt:
                raise
            _note(f"{subject.id}: retry of {', '.join(modules)} failed: {error}")
            break
        if any(email.lower() != subject.email.lower() for email, _ in parsed):
            raise _SubjectFailed("user-scanner reported on another address")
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


def _call(
    subject: _Subject,
    modules: Sequence[str],
    timeout: float,
    work: Path,
    env: Mapping[str, str],
    proxies: Path | None,
    scanner: Scanner,
) -> list[RawResult]:
    """One user-scanner email scan of `modules`, returning the results it wrote."""
    output = work / "results.json"
    # user-scanner appends to an existing JSON file.
    output.unlink(missing_ok=True)
    # `--email=` keeps an address that starts with `-` from reading as a flag.
    argv = [
        USER_SCANNER,
        f"--email={subject.email}",
        "-m",
        ",".join(modules),
        "-f",
        "json",
        "-o",
        str(output),
    ]
    if proxies is not None:
        argv += ["-P", str(proxies)]
    try:
        completed = scanner(argv, env, timeout)
    except subprocess.TimeoutExpired as error:
        _relay(error.stderr)
        raise _SubjectFailed(f"user-scanner timed out after {timeout:g}s") from None
    _relay(completed.stderr)
    if completed.returncode != 0:
        _relay(completed.stdout)
        raise _SubjectFailed(f"user-scanner exited with status {completed.returncode}")
    try:
        return _results(output.read_bytes())
    except OSError as error:
        raise _SubjectFailed(f"user-scanner wrote no results: {error}") from None


def _exec_user_scanner(
    argv: Sequence[str], env: Mapping[str, str], timeout: float
) -> subprocess.CompletedProcess[bytes]:
    # No stdin, so any prompt user-scanner might show ends instead of waiting. Its stdout is
    # progress and results, kept only to explain a failure; the JSON file is the output.
    return subprocess.run(  # noqa: S603
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=dict(env),
        cwd=env["HOME"],
        timeout=timeout,
        check=False,
    )


def _relay(output: bytes | str | None) -> None:
    text = output.decode(errors="replace") if isinstance(output, bytes) else output or ""
    if text:
        sys.stderr.write(text if text.endswith("\n") else f"{text}\n")


def _results(raw: bytes) -> list[RawResult]:
    try:
        results = json.loads(raw)
    except ValueError as error:
        raise _SubjectFailed(f"output isn't JSON: {error}") from None
    if not isinstance(results, list):
        raise _SubjectFailed("output isn't a list of results")
    checked: list[RawResult] = []
    for result in results:
        if not isinstance(result, dict):
            raise _SubjectFailed("output isn't a list of results")
        checked.append(result)
    return checked


def _answer(result: RawResult, allowlist: Mapping[str, Module]) -> tuple[str, _Answer]:
    """The address and the answer in one of user-scanner's JSON results."""
    status, site, email = result.get("status"), result.get("site_name"), result.get("email")
    reason, extra = result.get("reason", ""), result.get("extra", {})
    if (
        status not in _STATUSES
        or not isinstance(site, str)
        or not isinstance(email, str)
        or not isinstance(reason, str)
        or not isinstance(extra, dict)
    ):
        raise _SubjectFailed(f"not a result: {json.dumps(result)[:200]}")
    modules = {site_name(module): module for module in allowlist}
    if site not in modules:
        raise _SubjectFailed(f"a result from {site!r}, which isn't on the module allowlist")
    return email, _Answer(modules[site], str(status), reason, extra)


def _records(
    subjects: Sequence[_Subject],
    scans: Mapping[str, Mapping[str, _Answer]],
    allowlist: Mapping[str, Module],
) -> Iterator[Record]:
    platforms: dict[str, str] = {}
    accounts: dict[str, str] = {}
    for subject in subjects:
        answers = scans.get(subject.id)
        # A subject that wasn't scanned, or whose scan reported nothing, has no answers.
        if answers is None or len(answers) == 0:
            yield {"kind": "outcome", "subject": subject.id, "status": "failed"}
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
            yield {"kind": "outcome", "subject": subject.id, "status": "rate_limited"}
        elif not any(answer.definitive for answer in answers.values()):
            yield {"kind": "outcome", "subject": subject.id, "status": "failed"}


def _hints(answer: _Answer, module: Module) -> dict[str, object]:
    """The masked recovery hints in a registered answer, by their attribute names."""
    hints: dict[str, object] = {}
    for key, attribute in module.hints.items():
        value = answer.extra.get(key)
        if value is None:
            continue
        if isinstance(value, str) and _is_masked(value.strip()):
            hints[attribute] = value.strip()
        else:
            _note(f"left out {answer.module}'s {key!r}: not a masked hint vante keeps")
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


def _flags(answer: _Answer, module: Module) -> dict[str, object]:
    """The flags a registered answer sets, by their attribute names; an unset one is left out."""
    return {
        attribute: True for key, attribute in module.flags.items() if answer.extra.get(key) is True
    }


def _account(answer: _Answer, module: Module) -> str | None:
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
        _note(f"left out {answer.module}'s account ID {value!r}: vante wouldn't take it")
        return None
    return f"{module.platform}:{value}"


def _note(message: str) -> None:
    print(f"user-scanner adapter: {message}", file=sys.stderr)


def main() -> int:
    """The image's entrypoint: one run on the container's stdio, `/artifacts` and `/tmp`."""
    try:
        run(
            sys.stdin,
            sys.stdout,
            env=os.environ,
            artifacts=Path("/artifacts"),
            tmp=Path("/tmp"),  # noqa: S108 - the container's own tmpfs
        )
    except WrapperError as error:
        _note(str(error))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
