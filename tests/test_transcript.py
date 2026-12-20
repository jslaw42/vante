"""Rendering the same reply with different provider chunk boundaries."""

import io

import pytest
from rich.console import Console

from vante.transcript import Reply


def render(*chunks: str) -> str:
    output = io.StringIO()
    reply = Reply(Console(file=output, width=80))
    for chunk in chunks:
        reply.feed(chunk)
    reply.flush()
    return output.getvalue()


@pytest.mark.parametrize("definition_first", [False, True])
def test_reference_links_can_cross_blocks(definition_first: bool) -> None:
    parts = ["[source][1]\n\n", "[1]: https://example.org\n\n"]
    if definition_first:
        parts.reverse()
    assert render(*parts) == "● source (https://example.org)\n"


def test_paragraph_spacing_is_independent_of_chunk_boundaries() -> None:
    text = "first\n\nsecond\n\nthird"
    assert render(text) == render(*text) == "● first\n  \n  second\n  \n  third\n"


def test_invisible_response_does_not_consume_the_marker() -> None:
    output = io.StringIO()
    reply = Reply(Console(file=output))
    reply.feed("[1]: https://example.org\n")
    reply.flush()
    reply.feed("Visible")
    reply.flush()
    assert output.getvalue() == "● Visible\n"
