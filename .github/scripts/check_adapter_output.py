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
from typing import NoReturn

from jsonschema import Draft202012Validator

SUPPORTED_CONTRACT_MAJOR = "1"
"""The adapter contract major version vante supports (ADR-0016)."""


def _reject_constant(constant: str) -> NoReturn:
    raise ValueError(f"non-standard JSON constant {constant!r}")


def _loads_strict(text: str) -> object:
    return json.loads(text, parse_constant=_reject_constant)


def problems(
    schema: dict[str, object],
    stdin: object,
    lines: list[str],
    artifacts: Path,
    name: str,
    version: str,
) -> list[str]:
    found: list[str] = []
    adapter_input = Draft202012Validator({"$defs": schema["$defs"], "$ref": "#/$defs/AdapterInput"})
    input_errors = [f"input: {error.message}" for error in adapter_input.iter_errors(stdin)]
    found += input_errors
    if not input_errors and isinstance(stdin, dict):
        input_version = str(stdin.get("contract_version", ""))
        if input_version.partition(".")[0] != SUPPORTED_CONTRACT_MAJOR:
            found.append(
                f"input: contract version {input_version!r} isn't supported; "
                f"expected {SUPPORTED_CONTRACT_MAJOR}.x"
            )
    record = Draft202012Validator(schema)
    records: list[dict[str, object]] = []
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
    header = {"name": name, "version": version}
    if not records or records[0].get("kind") != "header" or records[0].get("adapter") != header:
        found.append(f"the first record must be a header for {header}")
    else:
        contract_version = str(records[0].get("contract_version", ""))
        if contract_version.partition(".")[0] != SUPPORTED_CONTRACT_MAJOR:
            found.append(
                f"contract version {contract_version!r} isn't supported; "
                f"expected {SUPPORTED_CONTRACT_MAJOR}.x"
            )
    if any(r.get("kind") == "header" for r in records[1:]):
        found.append("a second header record; a run has exactly one")
    if not any(r.get("kind") == "entity" for r in records):
        found.append("no entity records")
    root = artifacts.resolve()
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
        name,
        version,
    )
    for problem in found:
        print(f"::error::{problem}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
