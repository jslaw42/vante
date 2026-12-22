"""The one parser for the vante IDs that analysts and agents give."""

import pytest

from vante.schema import (
    IdKind,
    InvalidVanteIdError,
    VanteId,
    is_id_argument,
    parse_id,
    parse_ids,
)


@pytest.mark.parametrize(
    ("text", "kinds", "expected"),
    [
        ("e42", (IdKind.ENTITY,), VanteId(IdKind.ENTITY, 42)),
        ("v103", (IdKind.EVIDENCE,), VanteId(IdKind.EVIDENCE, 103)),
        (" l12\n", (IdKind.LEAD,), VanteId(IdKind.LEAD, 12)),
        ("c7", (IdKind.ENTITY, IdKind.CLAIM), VanteId(IdKind.CLAIM, 7)),
    ],
)
def test_parses_one_id_of_an_expected_kind(
    text: str, kinds: tuple[IdKind, ...], expected: VanteId
) -> None:
    assert parse_id(text, *kinds) == expected


@pytest.mark.parametrize(
    ("text", "kinds", "message"),
    [
        ("e1", (IdKind.LEAD,), "'e1' is not a lead ID; lead IDs look like l12"),
        ("c1", (IdKind.ENTITY,), "'c1' is not an entity ID; entity IDs look like e42"),
        ("e1", (IdKind.EVIDENCE,), "'e1' is not an evidence ID; evidence IDs look like v103"),
        ("jane", (IdKind.CLAIM,), "'jane' is not a claim ID; claim IDs look like c7"),
        ("", (IdKind.LEAD,), "'' is not a lead ID; lead IDs look like l12"),
        ("E1", (IdKind.ENTITY,), "'E1' is not an entity ID; entity IDs look like e42"),
        ("e0", (IdKind.ENTITY,), "'e0' is not an entity ID; entity IDs look like e42"),
        ("e1-e3", (IdKind.ENTITY,), "'e1-e3' is not an entity ID; entity IDs look like e42"),
        (
            "l1",
            (IdKind.ENTITY, IdKind.CLAIM),
            "'l1' is not an entity ID or claim ID; entity IDs look like e42, "
            "claim IDs look like c7",
        ),
    ],
)
def test_names_the_wrong_id_and_what_was_expected(
    text: str, kinds: tuple[IdKind, ...], message: str
) -> None:
    with pytest.raises(InvalidVanteIdError) as raised:
        parse_id(text, *kinds)

    assert str(raised.value) == message


def test_tells_an_id_of_another_kind_from_text_that_is_no_id() -> None:
    with pytest.raises(InvalidVanteIdError) as other_kind:
        parse_id("v1", IdKind.ENTITY)
    with pytest.raises(InvalidVanteIdError) as no_id:
        parse_id("jane", IdKind.ENTITY)

    assert other_kind.value.found == VanteId(IdKind.EVIDENCE, 1)
    assert no_id.value.found is None


@pytest.mark.parametrize("kind", list(IdKind))
@pytest.mark.parametrize(
    ("tokens", "numbers"),
    [
        (["{k}1"], [1]),
        (["{k}2", "{k}1"], [2, 1]),
        (["{k}1,{k}4", "{k}2,"], [1, 4, 2]),
        (["{k}3-{k}5"], [3, 4, 5]),
        (["{k}3-{k}3"], [3]),
        (["{k}1", "{k}3-{k}5", "{k}4,{k}6", "{k}1"], [1, 3, 4, 5, 6]),
    ],
)
def test_parses_lists_and_ranges_of_every_kind_once_in_order(
    kind: IdKind, tokens: list[str], numbers: list[int]
) -> None:
    ids = parse_ids([token.format(k=kind.value) for token in tokens], kind)

    assert ids == [VanteId(kind, number) for number in numbers]


@pytest.mark.parametrize(
    ("tokens", "message"),
    [
        ([], "expected at least one lead ID, e.g. l1 or l3-l7"),
        ([","], "expected at least one lead ID, e.g. l1 or l3-l7"),
        (["l1", "e3"], "'e3' is not a lead ID; lead IDs look like l12"),
        (["l1-e3"], "'e3' is not a lead ID; lead IDs look like l12"),
        (["e1-l3"], "'e1' is not a lead ID; lead IDs look like l12"),
        (["l1-3"], "'3' is not a lead ID; lead IDs look like l12"),
        (["l1-"], "invalid lead range 'l1-'; write ranges like l3-l7"),
        (["-l3"], "invalid lead range '-l3'; write ranges like l3-l7"),
        (["l1-l2-l3"], "invalid lead range 'l1-l2-l3'; write ranges like l3-l7"),
        (["l7-l3"], "invalid lead range 'l7-l3': l7 is greater than l3"),
        (["l1-l10002"], "lead range 'l1-l10002' is too large (at most 10001 IDs at once)"),
    ],
)
def test_explains_an_invalid_list_or_range(tokens: list[str], message: str) -> None:
    with pytest.raises(InvalidVanteIdError) as raised:
        parse_ids(tokens, IdKind.LEAD)

    assert str(raised.value) == message


def test_the_largest_range_is_accepted() -> None:
    assert len(parse_ids(["l1-l10001"], IdKind.LEAD)) == 10_001


@pytest.mark.parametrize("token", ["c1", "l12", "c1,c2", "c1-c3", "c1-", "-c3", "c0", ","])
def test_recognizes_ids_even_when_malformed(token: str) -> None:
    assert is_id_argument(token)


@pytest.mark.parametrize("token", ["all", "confirmed", "c", "c1x", "x7", "--", ""])
def test_leaves_keywords_and_free_text_alone(token: str) -> None:
    assert not is_id_argument(token)
