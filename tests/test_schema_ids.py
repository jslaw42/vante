import pytest

from vante.schema import IdKind, VanteId


@pytest.mark.parametrize(
    ("text", "kind", "number"),
    [
        ("e42", IdKind.ENTITY, 42),
        ("v103", IdKind.EVIDENCE, 103),
        ("c7", IdKind.CLAIM, 7),
        ("l12", IdKind.LEAD, 12),
    ],
)
def test_vante_id_parses_kind_prefix_and_number(text: str, kind: IdKind, number: int) -> None:
    vante_id = VanteId.parse(text)

    assert vante_id.kind is kind
    assert vante_id.number == number
    assert str(vante_id) == text


@pytest.mark.parametrize("text", ["", "e", "42", "x42", "e0", "e042", "E42", "e-1", " e42", "e4 2"])
def test_vante_id_rejects_malformed_text(text: str) -> None:
    with pytest.raises(ValueError, match="not a vante ID"):
        VanteId.parse(text)


def test_vante_id_number_must_be_positive() -> None:
    with pytest.raises(ValueError, match="positive"):
        VanteId(IdKind.ENTITY, 0)


@pytest.mark.parametrize("number", [1.5, 2.0, True])
def test_vante_id_number_must_be_an_integer(number: object) -> None:
    with pytest.raises(TypeError):
        VanteId(IdKind.ENTITY, number)  # ty: ignore[invalid-argument-type]
