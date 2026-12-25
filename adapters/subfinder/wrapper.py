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

import json
import sys
from collections.abc import Iterator, Mapping
from typing import TextIO

from adapters.shared.contract import (
    Artifact,
    Container,
    Record,
    WrapperError,
    adapter_version,
    parse_timeout,
    read_input,
    read_replay,
    run_main,
    write_artifacts,
    write_records,
)
from adapters.shared.proxy import proxy_for_tool
from subfinder import NAME, note
from subfinder.domain_names import is_valid_ascii_name, is_valid_output_host
from subfinder.tool import RAW_OUTPUT, Subfinder, exec_subfinder, run_subfinder

CONTRACT_VERSION = "1.1"
"""The adapter contract version this wrapper writes. vante takes any 1.x minor up to its own."""
DEFAULT_TIMEOUT_SECONDS = 540.0
"""Default subfinder budget, leaving headroom under the 600 s manifest timeout."""
_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})


def run(
    container: Container,
    *,
    subfinder: Subfinder | None = None,
) -> None:
    """One adapter run: read an `AdapterInput` from `container` and write JSONL to it.

    The raw output goes to its run directory, and subfinder's domain list, config and output file
    live in a temporary directory under its `tmp`. From its environment it takes
    `ADAPTER_VERSION` for the header, and, when set, `ADAPTER_PROXY`, the proxy subfinder must
    use, and `ADAPTER_REPLAY`, a file of recorded `-oJ` output to use instead of running subfinder
    (for the image's smoke test). `subfinder` replaces the real binary in tests.

    Raises `WrapperError`, having written no records, when the run can't be done.
    """
    version = adapter_version(container.env)
    inputs, timeout_seconds = _read_input(container.stdin)
    raw = read_replay(container.env)
    if raw is None:
        # subfinder silently ignores a proxy URL it can't parse, so an invalid one fails here.
        proxy = proxy_for_tool(container.env, _PROXY_SCHEMES)
        raw = run_subfinder(
            list(inputs),
            proxy,
            timeout_seconds,
            container.tmp,
            subfinder or exec_subfinder,
        )
    records = list(_records(raw, inputs))
    output = Artifact(RAW_OUTPUT, "application/jsonl", raw)
    write_artifacts(container.artifacts, [output])
    write_records(
        container.stdout,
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
        if not is_valid_ascii_name(name):
            raise WrapperError(f"invalid input domain {entity.value!r}")
        inputs[name] = entity.id
    return inputs, timeout_seconds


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
        if not is_valid_output_host(host, parent):
            note(f"left out {host!r}: vante wouldn't take it as a domain name")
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


def main() -> int:
    """The image's entrypoint: one run on the container's stdio, `/artifacts` and `/tmp`."""
    return run_main(NAME, lambda: run(Container.current()))


if __name__ == "__main__":
    sys.exit(main())
