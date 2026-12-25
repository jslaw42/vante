"""The fetch-page wrapper's destination check: addresses, proxies and subject hosts (ADR-0033)."""

from pathlib import Path

import pytest
from fake_fetch_page import (
    PUBLIC,
    TEAM,
    FakeNetwork,
    FakeResolver,
    adapter_input,
    artifacts_of,
    exchange,
    page,
    public,
    records_of,
    redirect,
)
from wrapper_support import entities, outcomes

from fetch_page.destination import forbidden_kind
from fetch_page.network import Network


@pytest.mark.parametrize(
    ("address", "kind"),
    [
        ("127.0.0.1", "loopback"),
        ("::1", "loopback"),
        ("10.1.2.3", "private"),
        ("172.16.0.1", "private"),
        ("192.168.1.1", "private"),
        ("fc00::1", "private"),
        ("169.254.169.254", "link-local"),
        ("fe80::1", "link-local"),
        ("224.0.0.251", "multicast"),
        ("ff02::1", "multicast"),
        ("0.0.0.0", "private"),  # noqa: S104 - the address under test
        ("100.64.0.1", "non-global"),
        ("::ffff:10.0.0.1", "private"),
        ("64:ff9b::7f00:1", "loopback"),
        ("2002:a00:1::", "private"),
    ],
)
def test_under_direct_a_host_resolving_to_a_forbidden_address_is_refused(
    address: str, kind: str, tmp_path: Path
) -> None:
    network = FakeNetwork({})

    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        network=Network(network, FakeResolver({"acme.example": [address]})),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert network.requests == []
    assert exchange(tmp_path)["refused"] == f"acme.example ({address}) is a {kind} address"


def test_under_direct_one_forbidden_address_among_public_ones_refuses_the_host(
    tmp_path: Path,
) -> None:
    network = FakeNetwork({})

    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        network=Network(network, FakeResolver({"acme.example": [PUBLIC, "10.0.0.1"]})),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert network.requests == []


def test_under_direct_every_hop_is_checked(tmp_path: Path) -> None:
    internal = "http://intranet.acme.example/admin"
    network = FakeNetwork({TEAM: [redirect(internal)]})
    resolver = FakeResolver({"acme.example": [PUBLIC], "intranet.acme.example": ["10.0.0.5"]})

    records = records_of(adapter_input(TEAM), tmp_path, network=Network(network, resolver))

    assert outcomes(records) == {"e1": "failed"}
    assert network.urls == [TEAM]
    assert resolver.lookups == ["acme.example", "intranet.acme.example"]
    assert exchange(tmp_path)["refused"] == (
        "intranet.acme.example (10.0.0.5) is a private address"
    )


def test_under_direct_the_request_connects_only_to_the_checked_addresses(tmp_path: Path) -> None:
    network = FakeNetwork({TEAM: [page()]})

    records_of(
        adapter_input(TEAM),
        tmp_path,
        network=Network(
            network, FakeResolver({"acme.example": [PUBLIC, "2606:2800:220:1::1", PUBLIC]})
        ),
    )

    [request] = network.requests
    assert request.addresses == (PUBLIC, "2606:2800:220:1::1")


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://[::1]:8080/",
        "http://169.254.169.254/latest/meta-data/",
        "http://2130706433/",
        "http://0x7f.1/",
        "http://127.1/",
    ],
)
@pytest.mark.parametrize("proxied", [False, True], ids=["direct", "proxy"])
def test_a_forbidden_ip_literal_is_refused_without_a_lookup(
    url: str, proxied: bool, tmp_path: Path
) -> None:
    network = FakeNetwork({})
    resolver = FakeResolver()
    proxy = "socks5h://10.0.0.2:1080" if proxied else ""

    records = records_of(
        adapter_input(url), tmp_path, network=Network(network, resolver), ADAPTER_PROXY=proxy
    )

    assert outcomes(records) == {"e1": "failed"}
    assert network.requests == []
    assert resolver.lookups == []


def test_under_direct_a_host_that_doesnt_resolve_fails_the_subject(tmp_path: Path) -> None:
    records = records_of(
        adapter_input(TEAM), tmp_path, network=Network(FakeNetwork({}), FakeResolver())
    )

    assert outcomes(records) == {"e1": "failed"}
    assert artifacts_of(records) == {}


@pytest.mark.parametrize("host", ["localhost", "LOCALHOST.", "api.localhost"])
def test_behind_a_proxy_localhost_is_refused(host: str, tmp_path: Path) -> None:
    network = FakeNetwork({})

    records = records_of(
        adapter_input(f"http://{host}:8080/"),
        tmp_path,
        network=Network(network),
        ADAPTER_PROXY="http://10.0.0.2:3128",
    )

    assert outcomes(records) == {"e1": "failed"}
    assert network.requests == []


def test_behind_a_proxy_names_are_left_to_the_proxy_to_resolve(tmp_path: Path) -> None:
    network = FakeNetwork({TEAM: [page()], f"http://{PUBLIC}/": [page()]})
    resolver = FakeResolver()

    records = records_of(
        adapter_input(TEAM, f"http://{PUBLIC}/"),
        tmp_path,
        network=Network(network, resolver),
        ADAPTER_PROXY="socks5h://10.0.0.2:1080",
    )

    assert outcomes(records) == {}
    assert resolver.lookups == []
    assert [r.addresses for r in network.requests] == [None, None]


@pytest.mark.parametrize(
    "location",
    [
        "https://acme.com/team",
        "https://www.acme.com/team",
        "http://WWW.ACME.COM./team",
        "http://192.0.2.10/",
        "http://3221225994/",
        "http://[::ffff:192.0.2.10]/",
        "http://[64:ff9b::c000:20a]/",
        "http://[2002:c000:20a::]/",
    ],
)
def test_a_passive_run_refuses_and_reports_a_redirect_into_a_subject_host(
    location: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    news = "https://news.example/story"
    network = FakeNetwork({news: [redirect(location)]})

    records = records_of(
        adapter_input(news, subject_hosts=["acme.com", "192.0.2.10"]),
        tmp_path,
        network=Network(
            network,
            FakeResolver(
                {"news.example": [PUBLIC], "acme.com": ["192.0.2.10"], "www.acme.com": [PUBLIC]}
            ),
        ),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert entities(records) == []
    assert network.urls == [news]
    refused = str(exchange(tmp_path)["refused"])
    assert "is on the subject host" in refused
    assert "this run is passive" in refused
    assert f"{news}: refused: " in capsys.readouterr().err


def test_a_passive_run_refuses_a_url_on_a_subject_host(tmp_path: Path) -> None:
    network = FakeNetwork({})

    records = records_of(
        adapter_input("https://acme.com/", subject_hosts=["acme.com"]),
        tmp_path,
        network=Network(network, public("acme.com")),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert network.requests == []


def test_a_passive_run_follows_redirects_to_hosts_that_arent_subject_hosts(
    tmp_path: Path,
) -> None:
    network = FakeNetwork(
        {
            "https://news.example/a": [redirect("https://notacme.com/a")],
            "https://notacme.com/a": [page()],
        }
    )

    records = records_of(
        adapter_input("https://news.example/a", subject_hosts=["acme.com"]),
        tmp_path,
        network=Network(network, public("news.example", "notacme.com")),
    )

    assert outcomes(records) == {}


def test_an_active_run_gets_no_subject_hosts_and_follows_a_redirect_into_one(
    tmp_path: Path,
) -> None:
    network = FakeNetwork(
        {
            "https://acme.com/": [redirect("https://www.acme.com/")],
            "https://www.acme.com/": [page()],
        }
    )

    records = records_of(
        adapter_input("https://acme.com/"),
        tmp_path,
        network=Network(network, public("acme.com", "www.acme.com")),
    )

    assert outcomes(records) == {}
    assert network.urls == ["https://acme.com/", "https://www.acme.com/"]


@pytest.mark.parametrize(
    ("address", "kind"),
    [
        ("93.184.215.14", None),
        ("8.8.8.8", None),
        ("2606:4700::1111", None),
        ("10.0.0.1", "private"),
        ("::ffff:127.0.0.1", "loopback"),
        ("::7f00:1", "loopback"),
        ("::", "private"),
    ],
)
def test_forbidden_kind_names_why_an_address_is_never_fetched(
    address: str, kind: str | None
) -> None:
    import ipaddress

    assert forbidden_kind(ipaddress.ip_address(address)) == kind
