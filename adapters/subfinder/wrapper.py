"""The subfinder adapter's wrapper: vante's adapter contract around subfinder (ADR-0020).

The image runs `main()`, which reads an `AdapterInput` on stdin, runs subfinder once over
every input domain with its default sources (those that need no API key), keeps the raw
`-oJ` output in `/artifacts` and writes contract records on stdout: the header, the
artifact, a Domain entity per host and `subdomain_of` from each host to the input it was
found under. Which source found a host stays in the raw output.

Stdlib-only, with the shared wrapper code from `adapters.shared` (ADR-0040), so it runs on the
shared Python base as is. Importing it has no side effects: host pytest imports it as
`adapters.subfinder.wrapper` for the golden tests.
"""

import ipaddress
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TextIO

from adapters.shared.contract import (
    ARTIFACTS,
    TMP,
    Artifact,
    Record,
    WrapperError,
    adapter_version,
    note,
    parse_timeout,
    read_input,
    read_replay,
    run_main,
    write_artifacts,
    write_records,
)
from adapters.shared.proxy import proxy_for_tool

CONTRACT_VERSION = "1.1"
"""The adapter contract version this wrapper writes. vante takes any 1.x minor up to its own."""

NAME = "subfinder"
SUBFINDER = "/usr/local/bin/subfinder"
RAW_OUTPUT = "subfinder.jsonl"
"""subfinder's `-oJ` output, as kept in `/artifacts`."""

DEFAULT_TIMEOUT_SECONDS = 540.0
"""Default subfinder budget, leaving headroom under the 600 s manifest timeout."""

_DEFAULT_CONCURRENCY = 10
_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})

type Subfinder = Callable[[Sequence[str], float], subprocess.CompletedProcess[bytes]]
"""Runs subfinder with an argv and timeout (seconds), returning its exit status and stderr."""

# What vante takes as a domain (vante.schema.normalize_domain), checked with the stdlib:
# ASCII labels of letters, digits, `-` and `_`, and A-labels whose decoded U-label satisfies
# RFC 5891 (NFC, hyphen restrictions, no initial combiner), RFC 5892 (allowed categories,
# NFKC/casefold stability, §2.6 PVALID/DISALLOWED exceptions, Appendix A CONTEXTO/CONTEXTJ)
# and RFC 5893 (Bidi rule).
_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
_MAX_NAME_LENGTH = 253
_U_LABEL_CATEGORIES = frozenset({"Ll", "Lm", "Lo", "Mn", "Mc", "Nd"})
_IDNA_PVALID_EXCEPTIONS = frozenset({"\u00df", "\u03c2", "\u06fd", "\u06fe", "\u0f0b", "\u3007"})
# RFC 5892 §2.6 DISALLOWED, Default_Ignorable, Hangul Jamo, variation selectors, and combining
# musical/symbol marks that pass category+NFKC stability in stdlib unicodedata but are
# DISALLOWED by IDNA 2008 (`idna.idnadata`).
_IDNA_DISALLOWED_RANGES: tuple[tuple[int, int], ...] = (
    (0x034F, 0x034F),
    (0x0640, 0x0640),
    (0x07FA, 0x07FA),
    (0x1100, 0x11FF),
    (0x17B4, 0x17B5),
    (0x180B, 0x180D),
    (0x180F, 0x180F),
    (0x20D0, 0x20DC),
    (0x20E1, 0x20E1),
    (0x20E5, 0x20F0),
    (0x302E, 0x302F),
    (0x3031, 0x3035),
    (0x303B, 0x303B),
    (0xA960, 0xA97C),
    (0xD7B0, 0xD7C6),
    (0xD7CB, 0xD7FB),
    (0xFE00, 0xFE0F),
    (0x1D165, 0x1D169),
    (0x1D16D, 0x1D172),
    (0x1D17B, 0x1D182),
    (0x1D185, 0x1D18B),
    (0x1D1AA, 0x1D1AD),
    (0x1D242, 0x1D244),
    (0xE0100, 0xE01EF),
)
_VIRAMA_COMBINING_CLASS = 9
_BIDI_RTL_CATEGORIES = frozenset({"AL", "AN", "R"})
_BIDI_RTL_FIRST = frozenset({"AL", "R"})
_BIDI_RTL_ALLOWED = frozenset({"AL", "AN", "EN", "ET", "R", "CS", "NSM", "BN", "ON", "ES"})
_BIDI_RTL_VALID_ENDING = frozenset({"AL", "AN", "EN", "R"})
_BIDI_LTR_ALLOWED = frozenset({"EN", "L", "ET", "CS", "NSM", "BN", "ON", "ES"})
_BIDI_LTR_VALID_ENDING = frozenset({"L", "EN"})

_STATS_HEADER = re.compile(r"\bSource\s+Duration\s+Results\s+Requests\s+Errors\b")
_STATS_ROW = re.compile(
    r"^\s*(?P<source>[A-Za-z0-9_-]+)\s+\S+\s+(?P<results>\d+)\s+(?P<requests>\d+)\s+(?P<errors>\d+)\s*$"
)
_FINISHED_DOMAIN = re.compile(
    r"\[INF\]\s+(?:Found \d+ subdomains for|Printing source statistics for)\s+(\S+)"
)


def run(
    stdin: TextIO,
    stdout: TextIO,
    *,
    env: Mapping[str, str],
    artifacts: Path,
    tmp: Path,
    subfinder: Subfinder | None = None,
) -> None:
    """One adapter run: read an `AdapterInput` from `stdin` and write JSONL to `stdout`.

    The raw output goes to `artifacts` (the container's `/artifacts` run directory), and
    subfinder's domain list, config and output file live in a temporary directory under `tmp`.
    From `env` it takes `ADAPTER_VERSION` for the header, and, when set, `ADAPTER_PROXY`, the
    proxy subfinder must use, and `ADAPTER_REPLAY`, a file of recorded `-oJ` output to use
    instead of running subfinder (for the image's smoke test). `subfinder` replaces the real
    binary in tests.

    Raises `WrapperError`, having written no records, when the run can't be done.
    """
    version = adapter_version(env)
    inputs, timeout_seconds = _read_input(stdin)
    raw = read_replay(env)
    if raw is None:
        # subfinder silently ignores a proxy URL it can't parse, so an invalid one fails here.
        proxy = proxy_for_tool(env, _PROXY_SCHEMES)
        raw = _run_subfinder(
            list(inputs),
            proxy,
            timeout_seconds,
            tmp,
            subfinder or _exec_subfinder,
        )
    records = list(_records(raw, inputs))
    output = Artifact(RAW_OUTPUT, "application/jsonl", raw)
    write_artifacts(artifacts, [output])
    write_records(
        stdout,
        [output.record(), *records],
        name=NAME,
        version=version,
        contract_version=CONTRACT_VERSION,
    )


def _read_input(stdin: TextIO) -> tuple[dict[str, str], float]:
    """The input domains as subfinder gets them (with vante IDs) and the run timeout."""
    given = read_input(stdin, CONTRACT_VERSION)
    timeout_seconds = parse_timeout(given.settings, DEFAULT_TIMEOUT_SECONDS)
    inputs: dict[str, str] = {}
    given.require_type("domain", f"{NAME} takes domains")
    for entity in given.entities:
        # Vante sends stored normalized ASCII domain values (A-labels for IDNs); refuse
        # anything that isn't a valid ASCII domain without re-running hand-rolled Unicode
        # checks on IDNs vante already accepted.
        name = entity.value.lower().removesuffix(".")
        if not _is_valid_ascii_name(name):
            raise WrapperError(f"invalid input domain {entity.value!r}")
        inputs[name] = entity.id
    return inputs, timeout_seconds


def _run_subfinder(
    domains: list[str],
    proxy: str,
    timeout_seconds: float,
    tmp: Path,
    subfinder: Subfinder,
) -> bytes:
    """Run subfinder for `domains` into a temp `-oJ` file, enforcing `timeout_seconds`."""
    if not domains:
        return b""
    waves = math.ceil(len(domains) / _DEFAULT_CONCURRENCY)
    max_time_minutes = max(1, int(timeout_seconds // (60 * waves)))
    try:
        with tempfile.TemporaryDirectory(dir=tmp) as work:
            work_dir = Path(work)
            domain_list = work_dir / "domains.txt"
            output_file = work_dir / RAW_OUTPUT
            domain_list.write_text("".join(f"{domain}\n" for domain in domains))
            # -duc: no update check, which would call ProjectDiscovery from the subject's run.
            # -stats: prints per-source request/error tables to stderr (without leaking proxy
            # credentials) so we can distinguish "every source failed" from a real empty result.
            # -o <file>: persists JSONL as it streams so partial results survive a timeout.
            argv = [
                SUBFINDER,
                "-dL",
                str(domain_list),
                "-oJ",
                "-o",
                str(output_file),
                "-stats",
                "-nc",
                "-duc",
                "-max-time",
                str(max_time_minutes),
            ]
            if proxy:
                # The proxy URL may carry credentials, so it goes in subfinder's flag config
                # file, not argv, which the host's process list shows (ADR-0020). A JSON string
                # is a YAML string too.
                # Note: subfinder's `crtsh` source tries a direct Postgres connection before
                # falling back to HTTP through the proxy — safe because ADR-0021 isolates
                # proxied containers on `--network internal` with `--dns 127.0.0.1`. Also note
                # that upstream subfinder sets `InsecureSkipVerify: true` on its HTTP client.
                config = work_dir / "config.yaml"
                config.write_text(f"proxy: {json.dumps(proxy)}\n")
                argv += ["-config", str(config)]
            try:
                result = subfinder(argv, timeout_seconds)
            except subprocess.TimeoutExpired as exc:
                stderr_text = _decode_stderr(exc.stderr)
                if stderr_text:
                    sys.stderr.write(stderr_text)
                partial = _complete_lines(output_file.read_bytes() if output_file.exists() else b"")
                if not partial.strip():
                    raise WrapperError(
                        f"subfinder timed out after {timeout_seconds:g}s with no results"
                    ) from None
                unfinished = _unfinished_domains(domains, stderr_text)
                if unfinished:
                    _note(
                        f"subfinder timed out after {timeout_seconds:g}s; keeping partial output; "
                        f"unfinished domains: {', '.join(unfinished)}"
                    )
                else:
                    _note(f"subfinder timed out after {timeout_seconds:g}s; keeping partial output")
                return partial
            stderr_text = _decode_stderr(result.stderr)
            if stderr_text:
                sys.stderr.write(stderr_text)
            if result.returncode != 0:
                raise WrapperError(f"subfinder exited with status {result.returncode}")
            raw = output_file.read_bytes() if output_file.exists() else b""
    except OSError as error:
        raise WrapperError(f"subfinder execution failed: {error}") from None
    if not raw.strip() and _all_sources_failed(stderr_text):
        raise WrapperError("subfinder returned no results and every source failed")
    return raw


def _exec_subfinder(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
    # Capture stderr so we can relay it to the wrapper's stderr (which vante stores as an
    # artifact) and inspect `-stats` tables; discard stdout so subfinder never pollutes our
    # JSONL contract stream.
    return subprocess.run(  # noqa: S603
        argv,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )


def _decode_stderr(stderr: bytes | str | None) -> str:
    if isinstance(stderr, bytes):
        return stderr.decode(errors="replace")
    return stderr or ""


def _complete_lines(raw: bytes) -> bytes:
    """Keep only complete newline-terminated lines, dropping a truncated trailing fragment."""
    if not raw or raw.endswith(b"\n"):
        return raw
    last_newline = raw.rfind(b"\n")
    return b"" if last_newline == -1 else raw[: last_newline + 1]


def _unfinished_domains(domains: Sequence[str], stderr: str) -> list[str]:
    finished = {
        match.group(1).lower().removesuffix(".") for match in _FINISHED_DOMAIN.finditer(stderr)
    }
    return [domain for domain in domains if domain not in finished]


def _all_sources_failed(stderr: str) -> bool:
    """True when subfinder's `-stats` tables show every active source errored."""
    attempted = 0
    failed = 0
    in_table = False
    for line in stderr.splitlines():
        if _STATS_HEADER.search(line):
            in_table = True
            continue
        if not in_table:
            continue
        stripped = line.strip()
        if not stripped:
            in_table = False
            continue
        if set(stripped) <= {"─", "-"}:
            continue
        match = _STATS_ROW.match(line)
        if match is None:
            in_table = False
            continue
        requests = int(match["requests"])
        errors = int(match["errors"])
        if requests > 0 or errors > 0:
            attempted += 1
            if errors >= requests:
                failed += 1
    return attempted > 0 and failed == attempted


def _records(raw: bytes, inputs: Mapping[str, str]) -> Iterator[Record]:
    """A Domain entity per host and `subdomain_of` to each input it was found under.

    vante refuses a whole run for one entity it can't take, so a host that isn't a valid
    name strictly under its input is left out here; it stays in the raw output.
    """
    refs: dict[str, str] = {}
    related: set[tuple[str, str]] = set()
    for number, line in enumerate(raw.decode(errors="replace").splitlines(), start=1):
        host, parent = _result(line, number)
        if parent not in inputs:
            raise WrapperError(
                f"unexpected subfinder output on line {number}: {parent!r} isn't an input"
            )
        if (host, parent) in related or not host.endswith(f".{parent}"):
            continue
        related.add((host, parent))
        if not _is_valid_output_host(host, parent):
            _note(f"left out {host!r}: vante wouldn't take it as a domain name")
            continue
        if host not in refs:
            refs[host] = f"d{len(refs) + 1}"
            yield {"kind": "entity", "ref": refs[host], "type": "domain", "value": host}
        yield {
            "kind": "relation",
            "type": "subdomain_of",
            "source": {"ref": refs[host]},
            "target": {"id": inputs[parent]},
        }


def _result(line: str, number: int) -> tuple[str, str]:
    """The host and input on one line of `-oJ` output, lowercase and without a final dot."""
    try:
        result: object = json.loads(line)
    except ValueError:
        result = None
    host: object = result.get("host") if isinstance(result, dict) else None
    parent: object = result.get("input") if isinstance(result, dict) else None
    if not isinstance(host, str) or not isinstance(parent, str):
        raise WrapperError(f"unexpected subfinder output on line {number}: {line[:200]!r}")
    return host.lower().removesuffix("."), parent.lower().removesuffix(".")


def _is_valid_ascii_name(name: str) -> bool:
    """Syntactic ASCII DNS domain check (no Unicode decoding of `xn--` labels)."""
    if not name or not name.isascii() or len(name) > _MAX_NAME_LENGTH:
        return False
    if not all(_LABEL.fullmatch(label) for label in name.split(".")):
        return False
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return True
    return False


def _is_valid_name(name: str) -> bool:
    return _is_valid_ascii_name(name) and all(_is_valid_label(label) for label in name.split("."))


def _is_valid_output_host(host: str, parent: str) -> bool:
    """Validate a discovered subdomain; `parent` was already normalized by vante."""
    if not _is_valid_ascii_name(host):
        return False
    prefix = host.removesuffix(f".{parent}")
    return all(_is_valid_label(label) for label in prefix.split("."))


def _is_valid_label(label: str) -> bool:
    if not _LABEL.fullmatch(label):
        return False
    if not label.startswith("xn--"):
        return True
    try:
        decoded = label[4:].encode("ascii").decode("punycode")
    except UnicodeError:
        return False
    if (
        not decoded
        or decoded.isascii()
        or unicodedata.normalize("NFC", decoded) != decoded
        or decoded.startswith("-")
        or decoded.endswith("-")
        or decoded[2:4] == "--"
        or unicodedata.category(decoded[0]).startswith("M")
        or not all(
            _is_valid_u_label_char(ch) or _is_valid_context_char(decoded, index)
            for index, ch in enumerate(decoded)
        )
        or not _check_arabic_indic_digits(decoded)
        or not _check_bidi(decoded)
    ):
        return False
    return decoded.encode("punycode").decode("ascii") == label[4:]


def _is_valid_u_label_char(ch: str) -> bool:
    if ch == "-" or ch in _IDNA_PVALID_EXCEPTIONS:
        return True
    cp = ord(ch)
    if any(lo <= cp <= hi for lo, hi in _IDNA_DISALLOWED_RANGES):
        return False
    if unicodedata.category(ch) not in _U_LABEL_CATEGORIES:
        return False
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", ch).casefold()) == ch


def _is_valid_context_char(label: str, index: int) -> bool:
    """RFC 5892 Appendix A CONTEXTO and virama-based CONTEXTJ rules."""
    ch = label[index]
    if ch == "\u00b7":  # MIDDLE DOT (Appendix A.3)
        return 0 < index < len(label) - 1 and label[index - 1] == "l" and label[index + 1] == "l"
    if ch == "\u0375":  # GREEK LOWER NUMERAL SIGN (Appendix A.4)
        return index + 1 < len(label) and _is_greek(label[index + 1])
    if ch in {"\u05f3", "\u05f4"}:  # HEBREW GERESH / GERSHAYIM (Appendix A.5/A.6)
        return index > 0 and _is_hebrew(label[index - 1])
    if ch == "\u30fb":  # KATAKANA MIDDLE DOT (Appendix A.7)
        return any(_is_hiragana_katakana_han(other) for other in label)
    if ch in {"\u200c", "\u200d"}:  # ZWNJ / ZWJ after Virama (Appendix A.1/A.2)
        return index > 0 and unicodedata.combining(label[index - 1]) == _VIRAMA_COMBINING_CLASS
    return False


def _is_greek(ch: str) -> bool:
    if ch == "\u0375":
        return True
    cp = ord(ch)
    return (
        cp >= 0x0370
        and cp != 0x0374
        and "GREEK" in unicodedata.name(ch, "")
        and unicodedata.category(ch) in {"Ll", "Lm", "Lo", "Lu", "Mn"}
    )


def _is_hebrew(ch: str) -> bool:
    return 0x0591 <= ord(ch) <= 0x05F4 and unicodedata.category(ch) in {"Lo", "Mn", "Po"}


def _is_hiragana_katakana_han(ch: str) -> bool:
    if ch in {"\u3005", "\u3007"}:
        return True
    if ch in {"\u30fb", "\u30fc"}:
        return False
    name = unicodedata.name(ch, "")
    if "HALFWIDTH" in name:
        return False
    return (
        "HIRAGANA" in name
        or "KATAKANA" in name
        or "CJK UNIFIED IDEOGRAPH" in name
        or "CJK COMPATIBILITY IDEOGRAPH" in name
    ) and unicodedata.category(ch) in {"Lo", "Lm", "Nl"}


def _check_arabic_indic_digits(label: str) -> bool:
    """RFC 5892 Appendix A.8/A.9: Arabic-Indic and Extended Arabic-Indic digits cannot mix."""
    has_arabic_indic = any(0x0660 <= ord(ch) <= 0x0669 for ch in label)
    has_extended = any(0x06F0 <= ord(ch) <= 0x06F9 for ch in label)
    return not (has_arabic_indic and has_extended)


def _check_bidi(label: str) -> bool:
    """RFC 5893 Bidi rule for a decoded U-label."""
    directions = [unicodedata.bidirectional(ch) for ch in label]
    if any(direction == "" for direction in directions):
        return False
    if not any(direction in _BIDI_RTL_CATEGORIES for direction in directions):
        return True
    # Rule 1: first character must be L, R or AL.
    first = directions[0]
    if first in _BIDI_RTL_FIRST:
        # Rules 2, 3, 4 for RTL labels.
        if not all(direction in _BIDI_RTL_ALLOWED for direction in directions):
            return False
        if "EN" in directions and "AN" in directions:
            return False
        last_non_nsm = next((d for d in reversed(directions) if d != "NSM"), "")
        return last_non_nsm in _BIDI_RTL_VALID_ENDING
    if first == "L":
        # Rules 5, 6 for LTR labels in a Bidi context.
        if not all(direction in _BIDI_LTR_ALLOWED for direction in directions):
            return False
        last_non_nsm = next((d for d in reversed(directions) if d != "NSM"), "")
        return last_non_nsm in _BIDI_LTR_VALID_ENDING
    return False


def _note(message: str) -> None:
    note(NAME, message)


def main() -> int:
    """The image's entrypoint: one run on the container's stdio, `/artifacts` and `/tmp`."""
    return run_main(
        NAME, lambda: run(sys.stdin, sys.stdout, env=os.environ, artifacts=ARTIFACTS, tmp=TMP)
    )


if __name__ == "__main__":
    sys.exit(main())
