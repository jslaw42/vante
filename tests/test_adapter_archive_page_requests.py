"""The archive-page wrapper's requests: rate limits, retries, the time budget and proxies."""

import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any, override

import pytest
from fake_archive_page import (
    CAPTURE,
    CDX_EMPTY,
    CDX_FOUND,
    PAGE,
    Answer,
    FakeNetwork,
    FakeTrafilatura,
    adapter_input,
    found,
    ok,
    records_of,
)
from wrapper_support import Clock, entities, outcomes, status

from adapters.shared.contract import WrapperError
from adapters.shared.proxy import Proxy, parse_proxy
from archive_page.captures import cdx_url
from archive_page.client import MAX_ATTEMPTS, _connection


def test_a_429_is_retried_after_the_wait_retry_after_asks_for(tmp_path: Path) -> None:
    cdx = cdx_url(PAGE)
    network = FakeNetwork(
        {**found(), cdx: [status(429, retry_after="7"), ok(CDX_FOUND, "application/json")]}
    )
    clock = Clock()

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network, clock=clock)

    assert clock.slept == [7.0]
    assert network.urls == [cdx, cdx, CAPTURE]
    assert outcomes(records) == {}
    assert len(entities(records)) == 1


def test_without_retry_after_a_5xx_is_retried_with_growing_backoff(tmp_path: Path) -> None:
    cdx = cdx_url(PAGE)
    answers: list[Answer] = [
        status(502),
        status(500),
        status(504),
        ok(CDX_FOUND, "application/json"),
    ]
    network = FakeNetwork({**found(), cdx: answers})
    clock = Clock()

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network, clock=clock)

    assert clock.slept == [5.0, 10.0, 20.0]
    assert outcomes(records) == {}


@pytest.mark.parametrize("code", [429, 500, 502, 503, 504, 599])
def test_a_persistent_limit_rate_limits_the_subject_and_every_one_after_it(
    tmp_path: Path,
    code: int,
) -> None:
    other = "https://example.org/"
    network = FakeNetwork(
        {
            cdx_url(PAGE): [status(code)],
            cdx_url(other): [ok(CDX_EMPTY, "application/json")],
        }
    )
    clock = Clock()

    records = records_of(adapter_input(PAGE, other), tmp_path, fetch=network, clock=clock)

    assert outcomes(records) == {"e1": "rate_limited", "e2": "rate_limited"}
    assert network.urls == [cdx_url(PAGE)] * MAX_ATTEMPTS
    assert clock.slept == [5.0, 10.0, 20.0]


def test_subjects_read_before_a_persistent_limit_keep_their_records(tmp_path: Path) -> None:
    other = "https://example.org/"
    network = FakeNetwork({**found(), cdx_url(other): [status(503)]})

    records = records_of(adapter_input(PAGE, other), tmp_path, fetch=network)

    assert outcomes(records) == {"e2": "rate_limited"}
    assert [e.value for e in entities(records)] == [PAGE]


def test_a_retry_after_beyond_two_minutes_is_a_persistent_limit_without_waiting(
    tmp_path: Path,
) -> None:
    network = FakeNetwork({cdx_url(PAGE): [status(429, retry_after="3600")]})
    clock = Clock()

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network, clock=clock)

    assert outcomes(records) == {"e1": "rate_limited"}
    assert clock.slept == []
    assert len(network.requests) == 1


def test_a_limit_on_the_capture_is_a_limit_too(tmp_path: Path) -> None:
    network = FakeNetwork({**found(), CAPTURE: [status(429, retry_after="1")]})

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network)

    assert outcomes(records) == {"e1": "rate_limited"}


def test_network_errors_are_retried_and_then_fail_the_subject(tmp_path: Path) -> None:
    network = FakeNetwork({cdx_url(PAGE): [ConnectionResetError("reset")]})
    clock = Clock()

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network, clock=clock)

    assert outcomes(records) == {"e1": "failed"}
    assert len(network.requests) == MAX_ATTEMPTS


def test_a_4xx_from_the_cdx_api_fails_the_subject_without_retrying(tmp_path: Path) -> None:
    network = FakeNetwork({cdx_url(PAGE): [status(403)]})

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network)

    assert outcomes(records) == {"e1": "failed"}
    assert len(network.requests) == 1


def test_no_wait_runs_past_the_runs_time_budget(tmp_path: Path) -> None:
    network = FakeNetwork({cdx_url(PAGE): [status(429, retry_after="20")]})
    clock = Clock()

    records = records_of(
        adapter_input(PAGE, settings={"timeout_seconds": 30}),
        tmp_path,
        fetch=network,
        clock=clock,
    )

    assert outcomes(records) == {"e1": "rate_limited"}
    assert clock.slept == [20.0]


def test_subjects_left_when_the_time_budget_runs_out_fail(tmp_path: Path) -> None:
    clock = Clock()

    class SlowTrafilatura(FakeTrafilatura):
        @override
        def __call__(
            self, argv: Sequence[str], page: bytes, timeout: float
        ) -> subprocess.CompletedProcess[bytes]:
            clock.now += 100
            return super().__call__(argv, page, timeout)

    network = FakeNetwork(found())

    records = records_of(
        adapter_input(PAGE, "https://example.org/", settings={"timeout_seconds": 50}),
        tmp_path,
        fetch=network,
        trafilatura=SlowTrafilatura(),
        clock=clock,
    )

    assert outcomes(records) == {"e2": "failed"}
    assert network.urls == [cdx_url(PAGE), CAPTURE]


def test_an_http_proxy_tunnels_to_the_archive_with_its_credentials() -> None:
    proxy = parse_proxy("http://us%40er:p%3Ass@10.0.0.2:3128")

    connection: Any = _connection("web.archive.org", 443, proxy, 30)

    assert (connection.host, connection.port) == ("10.0.0.2", 3128)
    assert (connection._tunnel_host, connection._tunnel_port) == ("web.archive.org", 443)
    assert connection._tunnel_headers["Proxy-Authorization"] == "Basic dXNAZXI6cDpzcw=="


def test_a_socks5h_proxy_gets_the_host_name_to_resolve() -> None:
    proxy = parse_proxy("socks5h://10.0.0.2:9050")

    assert proxy == Proxy("socks5h", "10.0.0.2", 9050, None, None)
    connection = _connection("web.archive.org", 443, proxy, 30)
    assert (connection.host, connection.port) == ("web.archive.org", 443)


@pytest.mark.parametrize(
    "value",
    [
        "https://user:hunter2@proxy.example:443",
        "socks5://user:hunter2@proxy.example:1080",
        "user:hunter2@proxy.example",
        "http://user:hunter2@proxy.example:99999",
        "http://user:hunter2@proxy.example\n",
    ],
)
def test_a_proxy_the_wrapper_cant_use_is_refused_without_leaking_credentials(
    value: str, tmp_path: Path
) -> None:
    with pytest.raises(WrapperError) as raised:
        records_of(adapter_input(PAGE), tmp_path, ADAPTER_PROXY=value)

    assert "hunter2" not in str(raised.value)
    assert "proxy.example" not in str(raised.value)
