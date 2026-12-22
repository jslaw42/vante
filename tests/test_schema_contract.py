import json

import pytest
from pydantic import ValidationError

from vante.schema import (
    CONTRACT_VERSION,
    ArtifactRecord,
    ClaimRecord,
    EntityRecord,
    EntityType,
    HeaderRecord,
    IdEndpoint,
    IdKind,
    RefEndpoint,
    RelationRecord,
    RelationType,
    VanteId,
    parse_record,
    serialize_record,
)


def test_the_current_contract_version_is_1_3() -> None:
    assert CONTRACT_VERSION == "1.3"


def test_header_record_round_trips_through_jsonl() -> None:
    line = (
        '{"kind":"header","contract_version":"1.0",'
        '"adapter":{"name":"holehe","version":"1.2.3-r1"}}'
    )

    record = parse_record(line)

    assert isinstance(record, HeaderRecord)
    assert record.contract_version == "1.0"
    assert record.adapter.name == "holehe"
    assert record.adapter.version == "1.2.3-r1"
    assert json.loads(serialize_record(record)) == json.loads(line)


@pytest.mark.parametrize("version", ["1", "1.0.0", "v1.0", "01.0", ""])
def test_header_contract_version_is_major_dot_minor(version: str) -> None:
    line = json.dumps(
        {"kind": "header", "contract_version": version, "adapter": {"name": "x", "version": "1"}}
    )

    with pytest.raises(ValidationError):
        parse_record(line)


def test_entity_record_round_trips_and_carries_a_batch_local_ref() -> None:
    line = (
        '{"kind":"entity","ref":"r1","type":"email","value":"Jane@ACME.com",'
        '"attributes":{"breaches":3}}'
    )

    record = parse_record(line)

    assert isinstance(record, EntityRecord)
    assert record.ref == "r1"
    assert record.type is EntityType.EMAIL
    assert record.value == "Jane@ACME.com"
    assert record.normalized_key == "jane@acme.com"
    assert record.attributes == {"breaches": 3}
    assert json.loads(serialize_record(record)) == json.loads(line)


def test_entity_record_writes_kind_first_and_attributes_even_when_empty() -> None:
    record = EntityRecord(ref="r1", type=EntityType.DOMAIN, value="acme.com")

    assert serialize_record(record) == (
        '{"kind":"entity","ref":"r1","type":"domain","value":"acme.com","attributes":{}}'
    )


def test_entity_record_with_an_invalid_hard_identifier_is_rejected() -> None:
    with pytest.raises(ValidationError, match=r"not an E\.164 phone number"):
        parse_record('{"kind":"entity","ref":"r1","type":"phone","value":"555-0123"}')


@pytest.mark.parametrize("ref", ["", " r1", "r 1", "-r1", "r" * 129])
def test_entity_record_ref_is_a_short_token(ref: str) -> None:
    line = json.dumps({"kind": "entity", "ref": ref, "type": "person", "value": "Jane"})

    with pytest.raises(ValidationError):
        parse_record(line)


def test_relation_record_points_at_batch_local_refs_and_input_entity_ids() -> None:
    line = (
        '{"kind":"relation","type":"resolves_to",'
        '"source":{"id":"e42"},"target":{"ref":"r1"},"attributes":{"ttl":300}}'
    )

    record = parse_record(line)

    assert isinstance(record, RelationRecord)
    assert record.type is RelationType.RESOLVES_TO
    assert record.source == IdEndpoint(id=VanteId(IdKind.ENTITY, 42))
    assert record.target == RefEndpoint(ref="r1")
    assert record.attributes == {"ttl": 300}
    assert json.loads(serialize_record(record)) == json.loads(line)


@pytest.mark.parametrize(
    "endpoint",
    [{"id": "v3"}, {"id": "42"}, {"id": 42}, {"ref": "r1", "id": "e1"}, {}, {"name": "r1"}],
)
def test_relation_endpoint_is_a_ref_or_an_entity_id(endpoint: dict[str, object]) -> None:
    line = json.dumps(
        {"kind": "relation", "type": "owns", "source": endpoint, "target": {"ref": "r1"}}
    )

    with pytest.raises(ValidationError):
        parse_record(line)


def test_same_as_is_never_a_relation_record_of_its_own() -> None:
    line = json.dumps(
        {"kind": "relation", "type": "same_as", "source": {"id": "e1"}, "target": {"ref": "r1"}}
    )

    with pytest.raises(ValidationError, match="only inside a claim"):
        parse_record(line)


def test_claim_record_asserts_an_entity_with_a_confidence_and_rationale() -> None:
    line = (
        '{"kind":"claim","asserts":{"kind":"entity","ref":"p1","type":"person",'
        '"value":"Jane Doe","attributes":{}},"confidence":0.7,'
        '"rationale":"The page footer names Jane Doe as the site owner."}'
    )

    record = parse_record(line)

    assert isinstance(record, ClaimRecord)
    assert record.asserts == EntityRecord(ref="p1", type=EntityType.PERSON, value="Jane Doe")
    assert record.confidence == 0.7
    assert record.rationale == "The page footer names Jane Doe as the site owner."
    assert json.loads(serialize_record(record)) == json.loads(line)


def test_claim_record_may_assert_same_as_between_two_entities() -> None:
    line = json.dumps(
        {
            "kind": "claim",
            "asserts": {
                "kind": "relation",
                "type": "same_as",
                "source": {"id": "e7"},
                "target": {"ref": "p1"},
            },
            "confidence": 0.4,
            "rationale": "Same name and city.",
        }
    )

    record = parse_record(line)

    assert isinstance(record, ClaimRecord)
    assert record.asserts.type is RelationType.SAME_AS


@pytest.mark.parametrize(
    ("confidence", "rationale"), [(-0.1, "why"), (1.1, "why"), (0.5, ""), (0.5, "  ")]
)
def test_claim_needs_a_confidence_from_0_to_1_and_a_rationale(
    confidence: float, rationale: str
) -> None:
    line = json.dumps(
        {
            "kind": "claim",
            "asserts": {"kind": "entity", "ref": "p1", "type": "person", "value": "Jane"},
            "confidence": confidence,
            "rationale": rationale,
        }
    )

    with pytest.raises(ValidationError):
        parse_record(line)


@pytest.mark.parametrize(
    "asserts",
    [
        {"kind": "header", "contract_version": "1.0", "adapter": {"name": "x", "version": "1"}},
        {
            "kind": "claim",
            "asserts": {"kind": "entity", "ref": "p", "type": "person", "value": "J"},
            "confidence": 1,
            "rationale": "nested",
        },
        {"ref": "p1", "type": "person", "value": "Jane"},
    ],
)
def test_claim_asserts_only_an_entity_or_relation_record(asserts: dict[str, object]) -> None:
    line = json.dumps({"kind": "claim", "asserts": asserts, "confidence": 0.5, "rationale": "x"})

    with pytest.raises(ValidationError):
        parse_record(line)


SHA256 = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"


def test_artifact_record_names_a_file_in_the_artifact_directory() -> None:
    line = (
        f'{{"kind":"artifact","sha256":"{SHA256}",'
        '"path":"raw/holehe-output.json","media_type":"application/json"}'
    )

    record = parse_record(line)

    assert isinstance(record, ArtifactRecord)
    assert record.sha256 == SHA256
    assert record.path == "raw/holehe-output.json"
    assert record.media_type == "application/json"
    assert json.loads(serialize_record(record)) == json.loads(line)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("sha256", SHA256.upper()),
        ("sha256", SHA256[:-1]),
        ("path", "/etc/passwd"),
        ("path", "../outside.json"),
        ("path", "raw/../../outside.json"),
        ("path", "raw/./out.json"),
        ("path", "raw//out.json"),
        ("path", "raw\\out.json"),
        ("path", ""),
        ("media_type", "json"),
        ("media_type", "text/html; charset=utf-8"),
        ("media_type", ""),
    ],
)
def test_artifact_record_rejects_bad_hashes_paths_and_media_types(field: str, value: str) -> None:
    fields = {"sha256": SHA256, "path": "out.json", "media_type": "application/json"}
    line = json.dumps({"kind": "artifact", **fields, field: value})

    with pytest.raises(ValidationError):
        parse_record(line)


def test_registry_identifiers_are_normalized_by_scheme() -> None:
    entity = parse_record(
        '{"kind":"entity","ref":"a","type":"organization","value":"Acme",'
        '"identifiers":["lei:5493001kjtiigc8y1r12","gb-coh:123","gb-coh:sc123456",'
        '"gb-coh-officer:Ab_c-3","rir-org:ARIN:abc-1"]}'
    )
    assert isinstance(entity, EntityRecord)
    assert entity.normalized_identifiers == (
        "lei:5493001KJTIIGC8Y1R12",
        "gb-coh:00000123",
        "gb-coh:SC123456",
        "gb-coh-officer:Ab_c-3",
        "rir-org:arin:ABC-1",
    )


@pytest.mark.parametrize(
    ("identifier", "normalized"),
    [
        ("fr-siren:732829320", "fr-siren:732829320"),
        ("fr-siren:732 829 320", "fr-siren:732829320"),
        (
            "fr-officer:732829320:HÉLÈNE  Lefèvre :1961-04",
            "fr-officer:732829320:helene lefevre:1961-04",
        ),
        (
            "fr-officer:732 829 320:He\u0301le\u0300ne Lefe\u0300vre:1961-04",
            "fr-officer:732829320:helene lefevre:1961-04",
        ),
        (
            "fr-officer:732829320:Jean-Noël D'Arc:1961-12",
            "fr-officer:732829320:jean-noel d'arc:1961-12",
        ),
        ("de-register:HRB-F1103-267645", "de-register:HRB-F1103-267645"),
        ("de-register:hrb-f1103r-0267645 b", "de-register:HRB-F1103-267645"),
        ("de-register:gnr-D2601V-12", "de-register:GnR-D2601-12"),
        ("de-register:HRB-B8534-721630", "de-register:HRB-B2609-721630"),
        ("de-register:HRB-X1112-18394 fl", "de-register:HRB-X1112-18394FL"),
        ("de-register:HRB-X1112-18394HU", "de-register:HRB-X1112-18394HU"),
        ("de-register:VR-F1103-123 Nz", "de-register:VR-F1103-123NZ"),
        ("de-register:VR-F1103-123B", "de-register:VR-F1103-123B"),
        ("fr-officer:732829320:\u2122X:1961-04", "fr-officer:732829320:tmx:1961-04"),
        ("de-register:VR-V1123-12", "de-register:VR-V1111-12"),  # St. Ingbert's associations
    ],
)
def test_french_and_german_identifiers_are_normalized(identifier: str, normalized: str) -> None:
    entity = EntityRecord(ref="a", type=EntityType.PERSON, value="A", identifiers=(identifier,))
    assert entity.normalized_identifiers == (normalized,)


@pytest.mark.parametrize(
    "identifier",
    [
        "unknown:1",
        "lei:abc",
        "gb-coh:!",
        "rir-org:abc",
        "gb-coh-officer: ",
        "fr-siren:73282932",
        "fr-siren:732829321",  # wrong check digit
        "fr-siren:73282932000074",  # a SIRET names an establishment
        "fr-officer:732829320:Hélène Lefèvre",
        "fr-officer:732829320:Hélène Lefèvre:",
        "fr-officer:732829320:Hélène Lefèvre:1961",
        "fr-officer:732829320:Hélène Lefèvre:1961-13",
        "fr-officer:732829320:Hélène Lefèvre:1961-04-02",
        "fr-officer:732829320: :1961-04",
        "fr-officer:732829320:\u0301:1961-04",
        "fr-officer:732829321:Hélène Lefèvre:1961-04",
        "de-register:HRB-267645",
        "de-register:HRB-Berlin-267645",
        "de-register:XYZ-F1103-267645",
        "de-register:HRB-F1103-0",
        "de-register:HRB-F1103-B",
        "fr-siren:000000000",
        "fr-officer:732829320:A\uff1aB:1961-04",  # a fullwidth colon
        "de-register:G\u017fR-R3306-1",  # a long s
        "de-register:VR-F1103-123",  # Berlin's associations are unique only with a suffix
        "de-register:HRB-X1112-11984",  # Flensburg's numbers are unique only with a suffix
        "de-register:HRB-M1202-20687FF",  # Bad Homburg with Frankfurt (Oder)'s suffix
        "de-register:HRB-G1309-77P",  # Neuruppin with Potsdam's suffix
    ],
)
def test_bad_registry_identifier_is_refused(identifier: str) -> None:
    with pytest.raises(ValidationError):
        EntityRecord(ref="a", type=EntityType.PERSON, value="Jane", identifiers=(identifier,))


def test_an_outcome_carries_the_sources_total_only_when_there_is_one() -> None:
    more = '{"kind":"outcome","subject":"e1","status":"incomplete","total":137}'
    failed = '{"kind":"outcome","subject":"e1","status":"failed"}'

    assert serialize_record(parse_record(more)) == more
    assert serialize_record(parse_record(failed)) == failed


def test_an_incomplete_outcome_needs_the_sources_total() -> None:
    with pytest.raises(ValidationError, match="total"):
        parse_record('{"kind":"outcome","subject":"e1","status":"incomplete"}')
