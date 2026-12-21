"""The north-star eval's ground truth: its format and how entities match it (evals/README.md)."""

from pathlib import Path

import pytest

from evals.north_star.ground_truth import GroundTruth, GroundTruthError, load_ground_truth
from vante.schema import EntityType, RelationType

PERSONA = """
purpose = "Who is behind jane@acme.example?"
seeds = ["email:Jane@Acme.example"]

[[entities]]
type = "domain"
value = "acme.example"

[[entities]]
type = "platform"
value = "github"

[[entities]]
type = "person"
value = "Jane Doe"
aliases = ["DOE, Jane"]

[[entities]]
type = "organization"
value = "Acme Corp"
aliases = ["ACME CORP LIMITED"]
identifiers = ["lei:529900acmecorp000042", "gb-coh:1234567"]

[[entities]]
type = "url"
value = "https://acme.example/team"
required = false

[[relations]]
source = "email:jane@acme.example"
type = "in_domain"
target = "domain:acme.example"

[[relations]]
source = "email:jane@acme.example"
type = "has_account_on"
target = "platform:github"

[[relations]]
source = "person:DOE, Jane"
type = "employed_by"
target = "organization:Acme Corp"
required = false
"""


def persona(tmp_path: Path, text: str = PERSONA) -> GroundTruth:
    path = tmp_path / "persona.toml"
    path.write_text(text)
    return load_ground_truth(path)


def test_seeds_are_entities_of_the_ground_truth_but_not_scored(tmp_path: Path) -> None:
    truth = persona(tmp_path)

    [seed] = truth.seeds
    assert (seed.type, seed.value) == (EntityType.EMAIL, "Jane@Acme.example")
    assert seed not in truth.scored_entities
    assert [e.ref for e in truth.scored_entities] == [
        "domain:acme.example",
        "platform:github",
        "person:Jane Doe",
        "organization:Acme Corp",
        "url:https://acme.example/team",
    ]
    assert truth.purpose == "Who is behind jane@acme.example?"


def test_hard_identifiers_match_by_their_normalized_key(tmp_path: Path) -> None:
    truth = persona(tmp_path)

    [seed] = truth.match(EntityType.EMAIL, "jane@ACME.example")
    assert seed.seed
    assert truth.match(EntityType.DOMAIN, "ACME.example.") == truth.match(
        EntityType.DOMAIN, "acme.example"
    )
    assert truth.match(EntityType.DOMAIN, "www.acme.example") == ()
    assert truth.match(EntityType.URL, "not a url") == ()


def test_soft_entities_match_by_name_or_alias_ignoring_case_and_spacing(tmp_path: Path) -> None:
    truth = persona(tmp_path)

    [jane] = truth.match(EntityType.PERSON, "jane  doe")
    assert truth.match(EntityType.PERSON, "Doe, JANE") == (jane,)
    assert truth.match(EntityType.ORGANIZATION, "Jane Doe") == ()


def test_a_registry_identifier_decides_over_the_name(tmp_path: Path) -> None:
    truth = persona(tmp_path)
    [acme] = truth.match(EntityType.ORGANIZATION, "Acme Corp")

    assert truth.match(EntityType.ORGANIZATION, "Acme Holdings", ["gb-coh:01234567"]) == (acme,)
    # Another company with the same name but its own LEI is another company.
    assert (
        truth.match(EntityType.ORGANIZATION, "ACME CORP LIMITED", ["lei:529900OTHERCORP00017"])
        == ()
    )
    # An identifier in a scheme the ground truth doesn't give leaves the name to decide.
    assert truth.match(EntityType.ORGANIZATION, "ACME CORP LIMITED", ["rir-org:arin:ACME"]) == (
        acme,
    )


def test_relations_join_entities_named_by_value_or_alias(tmp_path: Path) -> None:
    truth = persona(tmp_path)
    [jane] = truth.match(EntityType.PERSON, "Jane Doe")
    [acme] = truth.match(EntityType.ORGANIZATION, "Acme Corp")
    [email] = truth.seeds

    employed = truth.relation(RelationType.EMPLOYED_BY, jane, acme)
    assert employed is not None
    assert not employed.required
    assert employed.ref == "person:Jane Doe employed_by organization:Acme Corp"
    assert truth.relation(RelationType.OWNS, acme, email) is None


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("seeds = []", "seeds"),
        ('seeds = ["jane@acme.example"]', "type:value"),
        (
            'seeds = ["email:x@y.example"]\n[[entities]]\ntype = "domain"\nvalue = "not a domain!"',
            "domain",
        ),
        ('seeds = ["email:x@y.example"]\nsurprise = 1', "surprise"),
        (
            'seeds = ["email:x@y.example"]\n[[entities]]\ntype = "domain"\nvalue = "y.example"\n'
            'identifiers = ["lei:529900ACMECORP000042"]',
            "registry identifiers",
        ),
        (
            'seeds = ["email:x@y.example"]\n[[relations]]\nsource = "email:x@y.example"\n'
            'type = "in_domain"\ntarget = "domain:y.example"',
            "neither a seed nor an entity",
        ),
        (
            'seeds = ["email:x@y.example"]\n[[entities]]\ntype = "domain"\nvalue = "y.example"\n'
            '[[relations]]\nsource = "domain:y.example"\ntype = "in_domain"\n'
            'target = "email:x@y.example"',
            "doesn't allow",
        ),
        (
            'seeds = ["email:x@y.example"]\n[[entities]]\ntype = "person"\nvalue = "A"\n'
            '[[entities]]\ntype = "person"\nvalue = "B"\naliases = ["a"]',
            "name the same entity",
        ),
        (
            'seeds = ["email:x@y.example"]\n[[entities]]\ntype = "person"\nvalue = "A"\n'
            '[[entities]]\ntype = "person"\nvalue = "B"\n[[relations]]\nsource = "person:A"\n'
            'type = "same_as"\ntarget = "person:B"',
            "aliases or identifiers",
        ),
        ("seeds = [", "can't read"),
    ],
)
def test_a_malformed_ground_truth_is_refused_with_its_problem(
    tmp_path: Path, text: str, problem: str
) -> None:
    with pytest.raises(GroundTruthError, match=problem):
        persona(tmp_path, text)


def test_duplicate_listings_of_a_seed_are_refused(tmp_path: Path) -> None:
    with pytest.raises(GroundTruthError, match="name the same entity"):
        persona(
            tmp_path,
            'seeds = ["person:Jane"]\n' + '[[entities]]\ntype = "person"\nvalue = "Jane"\n' * 2,
        )
