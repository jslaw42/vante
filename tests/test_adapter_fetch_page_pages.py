"""The pages the fetch-page wrapper reaches and keeps: redirects, size, time and types."""

import gzip
import itertools
from pathlib import Path

import pytest
from fake_fetch_page import (
    HTML,
    TEAM,
    USER_AGENT,
    Answer,
    FakeNetwork,
    FakeTrafilatura,
    adapter_input,
    artifacts_of,
    exchange,
    page,
    public,
    records_of,
    redirect,
)
from wrapper_support import Clock, entities, outcomes

from adapters.shared.responses import Response
from fetch_page.network import Network


def chain(length: int) -> dict[str, list[Answer]]:
    """A chain of `length` redirects from TEAM, ending in a page."""
    urls = [TEAM, *(f"https://acme.example/{hop}" for hop in range(1, length + 1))]
    script: dict[str, list[Answer]] = {
        url: [redirect(target)] for url, target in itertools.pairwise(urls)
    }
    script[urls[-1]] = [page()]
    return script


def test_five_redirects_are_followed(tmp_path: Path) -> None:
    network = FakeNetwork(chain(5))

    records = records_of(
        adapter_input(TEAM), tmp_path, network=Network(network, public("acme.example"))
    )

    assert outcomes(records) == {}
    assert len(network.urls) == 6
    assert entities(records)[-1].value == "https://acme.example/5"


def test_a_sixth_redirect_fails_the_subject(tmp_path: Path) -> None:
    network = FakeNetwork(chain(6))

    records = records_of(
        adapter_input(TEAM), tmp_path, network=Network(network, public("acme.example"))
    )

    assert outcomes(records) == {"e1": "failed"}
    assert entities(records) == []
    assert len(network.urls) == 6
    assert len(exchange(tmp_path)["hops"]) == 6


def test_a_relative_redirect_is_resolved_against_the_url_and_loses_its_fragment(
    tmp_path: Path,
) -> None:
    network = FakeNetwork(
        {TEAM: [redirect("../about?x=1#top")], "https://acme.example/about?x=1": [page()]}
    )

    records = records_of(
        adapter_input(TEAM), tmp_path, network=Network(network, public("acme.example"))
    )

    assert entities(records)[-1].value == "https://acme.example/about?x=1"


@pytest.mark.parametrize(
    "location", ["ftp://acme.example/team", "file:///etc/passwd", "javascript:alert(1)"]
)
def test_a_redirect_to_anything_but_http_or_https_is_refused(location: str, tmp_path: Path) -> None:
    network = FakeNetwork({TEAM: [redirect(location)]})

    records = records_of(
        adapter_input(TEAM), tmp_path, network=Network(network, public("acme.example"))
    )

    assert outcomes(records) == {"e1": "failed"}
    assert network.urls == [TEAM]
    assert "isn't an http or https URL" in str(exchange(tmp_path)["refused"])


def test_a_url_that_isnt_http_fails_only_that_subject(tmp_path: Path) -> None:
    network = FakeNetwork({TEAM: [page()]})

    records = records_of(
        adapter_input("ftp://acme.example/", TEAM),
        tmp_path,
        network=Network(network, public("acme.example")),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert [e.value for e in entities(records)] == [TEAM]


@pytest.mark.parametrize(
    "answer",
    [
        page(b"x" * (5 * 1024 * 1024 + 1)),
        page(b"", content_length=str(5 * 1024 * 1024 + 1)),
        page(gzip.compress(b"x" * (5 * 1024 * 1024 + 1)), content_encoding="gzip"),
    ],
    ids=["body", "content-length", "decompressed"],
)
def test_a_page_larger_than_5_mb_fails_the_subject(answer: Answer, tmp_path: Path) -> None:
    trafilatura = FakeTrafilatura()

    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        network=Network(FakeNetwork({TEAM: [answer]}), public("acme.example")),
        trafilatura=trafilatura,
    )

    assert outcomes(records) == {"e1": "failed"}
    assert list(artifacts_of(records)) == ["e1-exchange.json"]
    assert trafilatura.calls == []


def test_each_request_gets_what_is_left_of_the_fetchs_30_seconds(tmp_path: Path) -> None:
    clock = Clock()
    network = FakeNetwork(chain(2), clock=clock, takes=10)

    records_of(
        adapter_input(TEAM), tmp_path, network=Network(network, public("acme.example")), clock=clock
    )

    assert [request.timeout for request in network.requests] == [30, 20, 10]


def test_a_fetch_that_takes_longer_than_30_seconds_fails_the_subject(tmp_path: Path) -> None:
    clock = Clock()
    network = FakeNetwork(chain(3), clock=clock, takes=10)

    records = records_of(
        adapter_input(TEAM), tmp_path, network=Network(network, public("acme.example")), clock=clock
    )

    assert outcomes(records) == {"e1": "failed"}
    assert len(network.urls) == 3


@pytest.mark.parametrize("content_type", ["image/png", "application/pdf", "application/json", ""])
def test_a_page_that_isnt_html_xhtml_or_plain_text_fails_the_subject(
    content_type: str, tmp_path: Path
) -> None:
    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        network=Network(
            FakeNetwork({TEAM: [page(b"\x89PNG", content_type)]}), public("acme.example")
        ),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert entities(records) == []


def test_an_xhtml_page_is_kept_as_xhtml(tmp_path: Path) -> None:
    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        network=Network(
            FakeNetwork({TEAM: [page(HTML, "application/xhtml+xml")]}), public("acme.example")
        ),
    )

    assert artifacts_of(records)["e1-page.xhtml"] == "application/xhtml+xml"
    assert entities(records)[0].attributes["fetch_content_type"] == "application/xhtml+xml"


def test_a_utf_8_plain_text_page_is_its_own_text(tmp_path: Path) -> None:
    trafilatura = FakeTrafilatura()
    text = "Jane Doe — Acme\n".encode()

    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        network=Network(
            FakeNetwork({TEAM: [page(text, "text/plain; charset=utf-8")]}), public("acme.example")
        ),
        trafilatura=trafilatura,
    )

    assert artifacts_of(records) == {
        "e1-exchange.json": "application/json",
        "e1-page.txt": "text/plain",
    }
    assert (tmp_path / "artifacts" / "e1-page.txt").read_bytes() == text
    assert trafilatura.calls == []
    [entity] = entities(records)
    assert entity.attributes["fetch_content_type"] == "text/plain"
    assert "fetch_title" not in entity.attributes


def test_a_plain_text_page_in_another_charset_gets_its_text_as_utf_8(tmp_path: Path) -> None:
    raw = "Jürgen\n".encode("latin-1")

    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        network=Network(
            FakeNetwork({TEAM: [page(raw, "text/plain; charset=ISO-8859-1")]}),
            public("acme.example"),
        ),
    )

    assert artifacts_of(records) == {
        "e1-exchange.json": "application/json",
        "e1-page.txt": "application/octet-stream",
        "e1-text.txt": "text/plain",
    }
    assert (tmp_path / "artifacts" / "e1-page.txt").read_bytes() == raw
    assert (tmp_path / "artifacts" / "e1-text.txt").read_text() == "Jürgen\n"


@pytest.mark.parametrize("charset", ["idna", "undefined", "no-such-charset", "punycode"])
def test_a_plain_text_page_in_a_charset_that_cant_decode_text_is_read_as_utf_8(
    charset: str, tmp_path: Path
) -> None:
    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        network=Network(
            FakeNetwork({TEAM: [page(b"Jane\n", f"text/plain; charset={charset}")]}),
            public("acme.example"),
        ),
    )

    assert outcomes(records) == {}
    assert (tmp_path / "artifacts" / "e1-page.txt").read_bytes() == b"Jane\n"


def test_an_error_page_is_recorded_with_its_status(tmp_path: Path) -> None:
    missing = Response(404, {"content-type": "text/html"}, HTML)

    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        network=Network(FakeNetwork({TEAM: [missing]}), public("acme.example")),
    )

    assert outcomes(records) == {}
    assert entities(records)[0].attributes["fetch_status"] == 404


def test_a_page_trafilatura_finds_no_text_in_is_recorded_without_text_or_title(
    tmp_path: Path,
) -> None:
    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        network=Network(FakeNetwork({TEAM: [page()]}), public("acme.example")),
        trafilatura=FakeTrafilatura(b""),
    )

    assert list(artifacts_of(records)) == ["e1-exchange.json", "e1-page.html"]
    [entity] = entities(records)
    assert "fetch_title" not in entity.attributes


def test_a_trafilatura_failure_fails_the_subject(tmp_path: Path) -> None:
    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        network=Network(FakeNetwork({TEAM: [page()]}), public("acme.example")),
        trafilatura=FakeTrafilatura(returncode=1),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert entities(records) == []


def test_a_network_error_fails_only_that_subject(tmp_path: Path) -> None:
    other = "https://example.org/"
    network = FakeNetwork({TEAM: [ConnectionRefusedError()], other: [page()]})

    records = records_of(
        adapter_input(TEAM, other),
        tmp_path,
        network=Network(network, public("acme.example", "example.org")),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert [e.value for e in entities(records)] == [other]


def test_a_final_url_vante_wouldnt_take_is_left_out_and_its_page_recorded_on_the_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    final = "https://xn--zz.example/"
    network = FakeNetwork({TEAM: [redirect(final)], final: [page()]})

    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        network=Network(network, public("acme.example", "xn--zz.example")),
    )

    [asked] = entities(records)
    assert asked.attributes == {
        "fetch_redirected_to": final,
        "fetch_status": 200,
        "fetch_content_type": "text/html",
        "fetch_title": "Example Domain",
        "fetch_user_agent": USER_AGENT,
    }
    assert "vante wouldn't take it as a URL" in capsys.readouterr().err
