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

from jsonschema import Draft202012Validator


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
    found += [f"input: {error.message}" for error in adapter_input.iter_errors(stdin)]
    record = Draft202012Validator(schema)
    records: list[dict[str, object]] = []
    for number, line in enumerate(lines, start=1):
        try:
            value = json.loads(line)
        except ValueError as error:
            found.append(f"line {number}: not JSON: {error}")
            continue
        errors = [error.message for error in record.iter_errors(value)]
        found += [f"line {number}: {error}" for error in errors]
        if not errors:
            records.append(value)
    header = {"name": name, "version": version}
    if not records or records[0].get("kind") != "header" or records[0].get("adapter") != header:
        found.append(f"the first record must be a header for {header}")
    if not any(r.get("kind") == "entity" for r in records):
        found.append("no entity records")
    for r in records:
        if r.get("kind") == "artifact":
            file = artifacts / str(r["path"])
            if not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != r["sha256"]:
                found.append(f"artifact {r['path']} is missing or doesn't match its sha256")
    return found


def main(argv: list[str]) -> int:
    schema_path, input_path, records_path, artifacts, name, version = argv
    found = problems(
        json.loads(Path(schema_path).read_text()),
        json.loads(Path(input_path).read_text()),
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
