"""The subfinder adapter's wrapper: vante's adapter contract around subfinder (ADR-0020).

The image runs `main()`, which reads an `AdapterInput` on stdin, runs subfinder once over
every input domain with its default sources (those that need no API key), keeps the raw
`-oJ` output in `/artifacts` and writes contract records on stdout: the header, the
artifact, a Domain entity per host and `subdomain_of` from each host to the input it was
found under. Which source found a host stays in the raw output.

Stdlib-only, so it runs on the shared Python base as is, and importing it has no side
effects: host pytest imports it as `adapters.subfinder.wrapper` for the golden tests.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TextIO

CONTRACT_VERSION = "1.1"
"""The adapter contract version this wrapper writes. vante takes any 1.x minor up to its own."""

NAME = "subfinder"
SUBFINDER = "/usr/local/bin/subfinder"
RAW_OUTPUT = "subfinder.jsonl"
"""subfinder's `-oJ` output, as kept in the artifact directory."""

type Record = dict[str, object]

type Subfinder = Callable[[Sequence[str]], subprocess.CompletedProcess[bytes]]
"""Runs subfinder with an argv and returns its exit status and stdout."""

# What vante takes as a domain (vante.schema.normalize_domain), as near as the stdlib can
# tell: ASCII labels of letters, digits, `-` and `_`, and A-labels whose Unicode form uses
# the character categories IDNA 2008 allows, roughly lowercase and other letters, combining
# marks and digits. On subfinder's output for example.com (25,315 hosts) the two agree.
_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
_MAX_NAME_LENGTH = 253
_U_LABEL_CATEGORIES = frozenset({"Ll", "Lm", "Lo", "Mn", "Mc", "Nd"})
_COMBINING_MARKS = frozenset({"Mn", "Mc"})
# What IDNA 2003, Python's codec, maps away and IDNA 2008 keeps: ß, final sigma, ZWNJ, ZWJ.
_IDNA_DEVIATIONS = frozenset("ßς‌‍")


class WrapperError(Exception):
    """The adapter run failed. `main()` reports it on stderr and exits non-zero."""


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

    The raw output goes to `artifacts`, subfinder's domain list and config to a scratch
    directory in `tmp`. From `env` it takes `ADAPTER_VERSION` for the header, and, when set,
    `ADAPTER_PROXY`, the proxy subfinder must use, and `ADAPTER_REPLAY`, a file of recorded
    `-oJ` output to use instead of running subfinder (for the image's smoke test).
    `subfinder` replaces the real binary in tests.

    Raises `WrapperError`, having written no records, when the run can't be done.
    """
    version = env.get("ADAPTER_VERSION", "")
    if not version:
        raise WrapperError("ADAPTER_VERSION isn't set")
    inputs = _read_input(stdin)
    replay = env.get("ADAPTER_REPLAY")
    if replay is not None:
        raw = Path(replay).read_bytes()
    else:
        proxy = env.get("ADAPTER_PROXY", "")
        raw = _enumerate(list(inputs), proxy, tmp, subfinder or _subfinder)
    records = list(_records(raw, inputs))
    (artifacts / RAW_OUTPUT).write_bytes(raw)
    header: Record = {
        "kind": "header",
        "contract_version": CONTRACT_VERSION,
        "adapter": {"name": NAME, "version": version},
    }
    artifact: Record = {
        "kind": "artifact",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "path": RAW_OUTPUT,
        "media_type": "application/jsonl",
    }
    for record in [header, artifact, *records]:
        stdout.write(json.dumps(record, separators=(",", ":")) + "\n")


def _read_input(stdin: TextIO) -> dict[str, str]:
    """The input domains as subfinder gets them, each with its vante ID."""
    try:
        data = json.load(stdin)
    except ValueError as error:
        raise WrapperError(f"stdin is not an AdapterInput: {error}") from None
    version = data.get("contract_version") if isinstance(data, dict) else None
    entities = data.get("inputs") if isinstance(data, dict) else None
    if (
        not isinstance(version, str)
        or not isinstance(entities, list)
        or not all(_is_input_entity(entity) for entity in entities)
    ):
        raise WrapperError("stdin is not an AdapterInput")
    if version.partition(".")[0] != CONTRACT_VERSION.partition(".")[0]:
        raise WrapperError(
            f"contract version {version} isn't supported; this wrapper speaks {CONTRACT_VERSION}"
        )
    inputs: dict[str, str] = {}
    for entity in entities:
        if entity["type"] != "domain":
            raise WrapperError(f"subfinder takes domains, not {entity['type']}")
        name = _a_labels(entity["value"])
        if name is None:
            _note(f"left out {entity['value']!r}: Python can't encode it the way vante does")
        else:
            inputs[name] = entity["id"]
    return inputs


def _is_input_entity(entity: object) -> bool:
    return isinstance(entity, dict) and all(
        isinstance(entity.get(key), str) for key in ("id", "type", "value")
    )


def _a_labels(value: str) -> str | None:
    """`value` in lowercase ASCII as vante normalizes it, or `None` if the stdlib can't tell.

    Python's codec is IDNA 2003 and vante's IDNA 2008. They agree on a name that encodes
    without an error and has none of the characters IDNA 2008 maps differently.
    """
    name = value.lower().removesuffix(".")
    if name.isascii():
        return name
    if _IDNA_DEVIATIONS & set(name):
        return None
    try:
        return name.encode("idna").decode("ascii")
    except UnicodeError:
        return None


def _enumerate(domains: list[str], proxy: str, tmp: Path, subfinder: Subfinder) -> bytes:
    """subfinder's `-oJ` output for `domains`, all in one run, through `proxy` unless empty."""
    if not domains:
        return b""
    with tempfile.TemporaryDirectory(dir=tmp) as work:
        domain_list = Path(work) / "domains.txt"
        domain_list.write_text("".join(f"{domain}\n" for domain in domains))
        # -duc: no update check, which would call ProjectDiscovery from the subject's run.
        argv = [SUBFINDER, "-dL", str(domain_list), "-oJ", "-silent", "-nc", "-duc"]
        if proxy:
            # The proxy URL may carry credentials, so it goes in subfinder's flag config
            # file, not argv, which the host's process list shows (ADR-0020). A JSON string
            # is a YAML string too.
            config = Path(work) / "config.yaml"
            config.write_text(f"proxy: {json.dumps(proxy)}\n")
            argv += ["-config", str(config)]
        result = subfinder(argv)
    if result.returncode != 0:
        raise WrapperError(f"subfinder exited with status {result.returncode}")
    return result.stdout


def _subfinder(argv: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    # stderr goes to the wrapper's, which vante keeps as an artifact.
    return subprocess.run(argv, stdout=subprocess.PIPE, check=False)  # noqa: S603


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
        if not _is_valid_name(host):
            _note(f"left out {host}: vante wouldn't take it as a domain name")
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


def _is_valid_name(name: str) -> bool:
    return (
        name.isascii()
        and len(name) <= _MAX_NAME_LENGTH
        and all(_is_valid_label(label) for label in name.split("."))
    )


def _is_valid_label(label: str) -> bool:
    if not _LABEL.fullmatch(label):
        return False
    if not label.startswith("xn--"):
        return True
    try:
        decoded = label[4:].encode("ascii").decode("punycode")
    except UnicodeError:
        return False
    return (
        not decoded.isascii()
        and unicodedata.normalize("NFC", decoded) == decoded
        and unicodedata.category(decoded[0]) not in _COMBINING_MARKS
        and all(c == "-" or unicodedata.category(c) in _U_LABEL_CATEGORIES for c in decoded)
        and decoded.encode("punycode").decode("ascii") == label[4:]
    )


def _note(message: str) -> None:
    print(f"subfinder adapter: {message}", file=sys.stderr)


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
