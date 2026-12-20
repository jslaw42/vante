import json
import re
from importlib.resources import files
from pathlib import Path

from vante.schema import contract_json_schema
from vante.schema.__main__ import main

COMMITTED_SCHEMA = files("vante.schema").joinpath("contract.schema.json")


def test_committed_contract_schema_is_up_to_date() -> None:
    committed = COMMITTED_SCHEMA.read_text(encoding="utf-8")

    assert committed == contract_json_schema(), (
        "src/vante/schema/contract.schema.json is stale: run `uv run python -m vante.schema`"
    )


def test_contract_schema_is_json_schema_2020_12_naming_the_contract_version() -> None:
    schema = json.loads(contract_json_schema())

    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert "contract version 1.2." in schema["description"]


def test_contract_schema_definitions_keep_their_model_names() -> None:
    # Pydantic renames a definition to Foo-Input / Foo-Output when a model
    # differs between validation and serialization; wrappers' $refs would break.
    schema = json.loads(contract_json_schema())

    assert [name for name in schema["$defs"] if "-" in name] == []


def test_every_record_in_the_contract_schema_requires_its_kind() -> None:
    schema = json.loads(contract_json_schema())
    records = [schema["$defs"][ref["$ref"].rsplit("/", 1)[1]] for ref in schema["oneOf"]]

    assert len(records) == 6
    for record in records:
        assert "kind" in record["required"], record["title"]


def test_module_entry_point_writes_the_schema_to_the_given_path(tmp_path: Path) -> None:
    output = tmp_path / "contract.schema.json"

    main([str(output)])

    assert output.read_text(encoding="utf-8") == contract_json_schema()


def test_contract_schema_rejects_a_blank_claim_rationale() -> None:
    schema = json.loads(contract_json_schema())
    rationale = schema["$defs"]["ClaimRecord"]["properties"]["rationale"]

    assert re.search(rationale["pattern"], "Same name and city.")
    assert not re.search(rationale["pattern"], " \t\n")


def test_contract_schema_says_ingest_also_checks_entity_values() -> None:
    description = json.loads(contract_json_schema())["description"]

    assert "structure" in description
    assert "normaliz" in description


def test_contract_schema_defines_the_adapter_input_with_every_field_vante_writes() -> None:
    schema = json.loads(contract_json_schema())
    adapter_input = schema["$defs"]["AdapterInput"]
    entity = schema["$defs"]["AdapterInputEntity"]

    assert set(adapter_input["required"]) == {"contract_version", "inputs", "settings"}
    assert adapter_input["additionalProperties"] is False
    assert adapter_input["properties"]["inputs"]["minItems"] == 1
    assert adapter_input["properties"]["inputs"]["items"] == {"$ref": "#/$defs/AdapterInputEntity"}
    assert set(entity["required"]) == {"id", "type", "value"}
    assert entity["properties"]["id"]["pattern"] == "^e[1-9][0-9]*$"
    assert "#/$defs/AdapterInput" in schema["description"]
