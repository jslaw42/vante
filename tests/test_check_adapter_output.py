"""Tests for `.github/scripts/check_adapter_output.py` (the smoke-test validator)."""

import hashlib
import importlib.util
import json
from pathlib import Path
from typing import Protocol, cast

import pytest

SCRIPT = Path(__file__).parents[1] / ".github" / "scripts" / "check_adapter_output.py"
SCHEMA_PATH = Path(__file__).parents[1] / "src" / "vante" / "schema" / "contract.schema.json"


class _CheckerModule(Protocol):
    def problems(
        self,
        schema: dict[str, object],
        stdin: object,
        lines: list[str],
        artifacts: Path,
        name: str,
        version: str,
    ) -> list[str]: ...

    def main(self, argv: list[str]) -> int: ...


def _load_checker() -> _CheckerModule:
    spec = importlib.util.spec_from_file_location("check_adapter_output", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast(_CheckerModule, module)


def _load_schema() -> dict[str, object]:
    loaded: object = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return {str(key): value for key, value in loaded.items()}


checker = _load_checker()
SCHEMA = _load_schema()
VALID_INPUT: dict[str, object] = {
    "contract_version": "1.1",
    "inputs": [{"id": "e1", "type": "domain", "value": "example.com"}],
    "settings": {},
}


def _valid_run(
    tmp_path: Path,
    *,
    contract_version: str = "1.1",
    artifact_bytes: bytes = b'{"host":"www.example.com"}\n',
) -> tuple[list[str], Path]:
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "raw.jsonl").write_bytes(artifact_bytes)
    lines = [
        json.dumps(
            {
                "kind": "header",
                "contract_version": contract_version,
                "adapter": {"name": "subfinder", "version": "v2.17.0"},
            }
        ),
        json.dumps(
            {
                "kind": "artifact",
                "sha256": hashlib.sha256(artifact_bytes).hexdigest(),
                "path": "raw.jsonl",
                "media_type": "application/jsonl",
            }
        ),
        json.dumps(
            {
                "kind": "entity",
                "ref": "d1",
                "type": "domain",
                "value": "www.example.com",
            }
        ),
    ]
    return lines, artifacts


def test_valid_output_has_no_problems(tmp_path: Path) -> None:
    lines, artifacts = _valid_run(tmp_path)

    found = checker.problems(SCHEMA, VALID_INPUT, lines, artifacts, "subfinder", "v2.17.0")

    assert found == []


def test_higher_minor_contract_version_is_accepted(tmp_path: Path) -> None:
    lines, artifacts = _valid_run(tmp_path, contract_version="1.9")

    found = checker.problems(SCHEMA, VALID_INPUT, lines, artifacts, "subfinder", "v2.17.0")

    assert found == []


@pytest.mark.parametrize("bad_version", ["0.1", "2.0", "99.0"])
def test_unsupported_major_contract_version_is_rejected(tmp_path: Path, bad_version: str) -> None:
    lines, artifacts = _valid_run(tmp_path, contract_version=bad_version)

    found = checker.problems(SCHEMA, VALID_INPUT, lines, artifacts, "subfinder", "v2.17.0")

    assert any("contract version" in problem for problem in found)


@pytest.mark.parametrize("bad_version", ["0.1", "2.0", "99.0"])
def test_unsupported_major_input_contract_version_is_rejected(
    tmp_path: Path, bad_version: str
) -> None:
    lines, artifacts = _valid_run(tmp_path)
    bad_input = {**VALID_INPUT, "contract_version": bad_version}

    found = checker.problems(SCHEMA, bad_input, lines, artifacts, "subfinder", "v2.17.0")

    assert any("contract version" in problem for problem in found)


def test_second_header_record_is_rejected(tmp_path: Path) -> None:
    lines, artifacts = _valid_run(tmp_path)
    lines.append(
        json.dumps(
            {
                "kind": "header",
                "contract_version": "1.1",
                "adapter": {"name": "subfinder", "version": "v2.17.0"},
            }
        )
    )

    found = checker.problems(SCHEMA, VALID_INPUT, lines, artifacts, "subfinder", "v2.17.0")

    assert any("header" in problem for problem in found)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_non_standard_json_constants_are_rejected(tmp_path: Path, constant: str) -> None:
    lines, artifacts = _valid_run(tmp_path)
    lines.append(
        '{"kind":"entity","ref":"d2","type":"domain","value":"api.example.com",'
        f'"attributes":{{"score":{constant}}}}}'
    )

    found = checker.problems(SCHEMA, VALID_INPUT, lines, artifacts, "subfinder", "v2.17.0")

    assert any("line 4: not JSON:" in problem for problem in found)


def test_symlink_escaping_artifacts_directory_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"secret\n")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "escape.jsonl").symlink_to(outside)
    lines = [
        json.dumps(
            {
                "kind": "header",
                "contract_version": "1.1",
                "adapter": {"name": "subfinder", "version": "v2.17.0"},
            }
        ),
        json.dumps(
            {
                "kind": "artifact",
                "sha256": hashlib.sha256(b"secret\n").hexdigest(),
                "path": "escape.jsonl",
                "media_type": "application/jsonl",
            }
        ),
        json.dumps({"kind": "entity", "ref": "d1", "type": "domain", "value": "www.example.com"}),
    ]

    found = checker.problems(SCHEMA, VALID_INPUT, lines, artifacts, "subfinder", "v2.17.0")

    assert any("escape.jsonl" in problem for problem in found)


def test_missing_or_corrupt_artifact_is_rejected(tmp_path: Path) -> None:
    lines, artifacts = _valid_run(tmp_path)
    (artifacts / "raw.jsonl").write_bytes(b"tampered\n")

    corrupt = checker.problems(SCHEMA, VALID_INPUT, lines, artifacts, "subfinder", "v2.17.0")
    assert any("raw.jsonl" in problem for problem in corrupt)

    (artifacts / "raw.jsonl").unlink()
    missing = checker.problems(SCHEMA, VALID_INPUT, lines, artifacts, "subfinder", "v2.17.0")
    assert any("raw.jsonl" in problem for problem in missing)


def test_main_rejects_non_standard_json_in_input(tmp_path: Path) -> None:
    lines, artifacts = _valid_run(tmp_path)
    input_path = tmp_path / "input.json"
    input_path.write_text(
        '{"contract_version":"1.1",'
        '"inputs":[{"id":"e1","type":"domain","value":"example.com"}],'
        '"settings":{"x":NaN}}',
        encoding="utf-8",
    )
    records_path = tmp_path / "records.jsonl"
    records_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    exit_code = checker.main(
        [
            str(SCHEMA_PATH),
            str(input_path),
            str(records_path),
            str(artifacts),
            "subfinder",
            "v2.17.0",
        ]
    )

    assert exit_code == 1
