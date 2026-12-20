"""AdapterInput: what a container adapter reads on stdin (ADR-0020)."""

import json
from typing import Any

import pytest
from pydantic import ValidationError

from vante.schema import (
    CONTRACT_VERSION,
    AdapterInput,
    AdapterInputEntity,
    EntityType,
    VanteId,
)


def test_adapter_input_round_trips_through_json() -> None:
    text = (
        '{"contract_version":"1.1",'
        '"inputs":[{"id":"e1","type":"domain","value":"example.com"},'
        '{"id":"e42","type":"email","value":"jane@example.com"}],'
        '"settings":{"all_sources":true,"rate":10}}'
    )

    adapter_input = AdapterInput.model_validate_json(text)

    assert adapter_input.contract_version == "1.1"
    assert adapter_input.inputs == (
        AdapterInputEntity(id=VanteId.parse("e1"), type=EntityType.DOMAIN, value="example.com"),
        AdapterInputEntity(
            id=VanteId.parse("e42"), type=EntityType.EMAIL, value="jane@example.com"
        ),
    )
    assert adapter_input.settings == {"all_sources": True, "rate": 10}
    assert json.loads(adapter_input.model_dump_json()) == json.loads(text)


def test_adapter_input_carries_this_vantes_contract_version_and_no_settings_by_default() -> None:
    adapter_input = AdapterInput(
        inputs=[
            AdapterInputEntity(id=VanteId.parse("e1"), type=EntityType.DOMAIN, value="example.com")
        ]
    )

    assert json.loads(adapter_input.model_dump_json()) == {
        "contract_version": CONTRACT_VERSION,
        "inputs": [{"id": "e1", "type": "domain", "value": "example.com"}],
        "settings": {},
    }


DOMAIN_INPUT = {"id": "e1", "type": "domain", "value": "example.com"}


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ({"inputs": [DOMAIN_INPUT], "secrets": {}}, "Extra inputs are not permitted"),
        ({"inputs": [{**DOMAIN_INPUT, "normalized_key": "example.com"}]}, "Extra inputs"),
        ({"inputs": [{**DOMAIN_INPUT, "type": "hostname"}]}, "Input should be 'person'"),
        ({"inputs": [{**DOMAIN_INPUT, "id": "v1"}]}, "not an entity ID: 'v1'"),
        ({"inputs": [{**DOMAIN_INPUT, "id": "e0"}]}, "not a vante ID: 'e0'"),
        ({"inputs": [{**DOMAIN_INPUT, "id": 1}]}, "an entity ID is a string"),
        ({"contract_version": "1", "inputs": [DOMAIN_INPUT]}, "should match pattern"),
        ({"inputs": []}, "at least 1 item"),
        ({"settings": {}}, "inputs\\n  Field required"),
    ],
    ids=[
        "unknown-key",
        "unknown-input-key",
        "bad-entity-type",
        "evidence-id",
        "zero-id",
        "numeric-id",
        "bad-contract-version",
        "no-inputs",
        "missing-inputs",
    ],
)
def test_adapter_input_rejects_what_the_contract_does_not_allow(
    document: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        AdapterInput.model_validate_json(json.dumps(document))


def test_subject_hosts_can_be_sent_to_a_passive_adapter() -> None:
    document = {"inputs": [DOMAIN_INPUT], "subject_hosts": ["example.com", "192.0.2.1"]}
    assert (
        AdapterInput.model_validate(document).model_dump(mode="json")["subject_hosts"]
        == document["subject_hosts"]
    )
