"""Check an adapter image's smoke-test output against the committed contract JSON Schema.

    check_adapter_output.py <schema> <input> <records> <artifact dir> <name> <version>

The input must be an `AdapterInput`, every record a valid contract record, the first one a
header naming the adapter and its version, at least one an entity, and every artifact record
must match its file. Used by .github/workflows/images.yml; exits non-zero naming each problem.
"""

import hashlib
import json
import sys
from pathlib import Path
from typing import NamedTuple, NoReturn

from jsonschema import Draft202012Validator

SUPPORTED_CONTRACT_MAJOR = "1"
"""The adapter contract major version vante supports (ADR-0016)."""


def _reject_constant(constant: str) -> NoReturn:
    raise ValueError(f"non-standard JSON constant {constant!r}")


def _loads_strict(text: str) -> object:
    return json.loads(text, parse_constant=_reject_constant)


class Adapter(NamedTuple):
    """The adapter an image must name in its header."""

    name: str
    version: str


def problems(
    schema: dict[str, object], stdin: object, lines: list[str], artifacts: Path, adapter: Adapter
) -> list[str]:
    records, found = _read_records(schema, lines)
    return [
        *_input_problems(schema, stdin),
        *found,
        *_header_problems(records, adapter),
        *([] if any(r.get("kind") == "entity" for r in records) else ["no entity records"]),
        *_artifact_problems(records, artifacts),
    ]


def _input_problems(schema: dict[str, object], stdin: object) -> list[str]:
    adapter_input = Draft202012Validator({"$defs": schema["$defs"], "$ref": "#/$defs/AdapterInput"})
    errors = [f"input: {error.message}" for error in adapter_input.iter_errors(stdin)]
    if errors or not isinstance(stdin, dict):
        return errors
    return [f"input: {problem}" for problem in _version_problems(stdin)]


def _version_problems(message: dict[str, object]) -> list[str]:
    """What is wrong with the contract version an input or a header states."""
    version = str(message.get("contract_version", ""))
    if version.partition(".")[0] == SUPPORTED_CONTRACT_MAJOR:
        return []
    return [f"contract version {version!r} isn't supported; expected {SUPPORTED_CONTRACT_MAJOR}.x"]


def _read_records(
    schema: dict[str, object], lines: list[str]
) -> tuple[list[dict[str, object]], list[str]]:
    """The valid records, and what is wrong with the other lines."""
    record = Draft202012Validator(schema)
    records: list[dict[str, object]] = []
    found: list[str] = []
    for number, line in enumerate(lines, start=1):
        try:
            value = _loads_strict(line)
        except ValueError as error:
            found.append(f"line {number}: not JSON: {error}")
            continue
        errors = [error.message for error in record.iter_errors(value)]
        found += [f"line {number}: {error}" for error in errors]
        if not errors and isinstance(value, dict):
            records.append(value)
    return records, found


def _header_problems(records: list[dict[str, object]], adapter: Adapter) -> list[str]:
    header = adapter._asdict()
    if not records or records[0].get("kind") != "header" or records[0].get("adapter") != header:
        found = [f"the first record must be a header for {header}"]
    else:
        found = _version_problems(records[0])
    if any(r.get("kind") == "header" for r in records[1:]):
        found.append("a second header record; a run has exactly one")
    return found


def _artifact_problems(records: list[dict[str, object]], artifacts: Path) -> list[str]:
    root = artifacts.resolve()
    found: list[str] = []
    for r in records:
        if r.get("kind") == "artifact":
            file = (root / str(r["path"])).resolve()
            if (
                not file.is_relative_to(root)
                or not file.is_file()
                or hashlib.sha256(file.read_bytes()).hexdigest() != r["sha256"]
            ):
                found.append(f"artifact {r['path']} is missing or doesn't match its sha256")
    return found


def main(argv: list[str]) -> int:
    schema_path, input_path, records_path, artifacts, name, version = argv
    try:
        stdin = _loads_strict(Path(input_path).read_text())
    except ValueError as error:
        print(f"::error::input: not JSON: {error}")
        return 1
    found = problems(
        json.loads(Path(schema_path).read_text()),
        stdin,
        Path(records_path).read_text().splitlines(),
        Path(artifacts),
        Adapter(name, version),
    )
    for problem in found:
        print(f"::error::{problem}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
