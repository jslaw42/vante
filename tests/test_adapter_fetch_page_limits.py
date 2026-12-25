"""The fetch-page wrapper under rate limits and a time budget."""

from pathlib import Path

import pytest
from fake_fetch_page import TEAM, FakeNetwork, adapter_input, page, public, records_of, redirect
from wrapper_support import Clock, entities, outcomes, status

from adapters.shared.contract import WrapperError
from fetch_page.network import Network


def test_a_429_is_retried_after_the_wait_retry_after_asks_for(tmp_path: Path) -> None:
    clock = Clock()
    network = FakeNetwork({TEAM: [status(429, retry_after="7"), page()]})

    records = records_of(
        adapter_input(TEAM), tmp_path, network=Network(network, public("acme.example")), clock=clock
    )

    assert outcomes(records) == {}
    assert clock.slept == [7]
    assert len(network.urls) == 2


def test_without_retry_after_a_5xx_is_retried_with_growing_backoff(tmp_path: Path) -> None:
    clock = Clock()
    network = FakeNetwork({TEAM: [status(503), status(502), page()]})

    records = records_of(
        adapter_input(TEAM), tmp_path, network=Network(network, public("acme.example")), clock=clock
    )

    assert outcomes(records) == {}
    assert clock.slept == [5, 15]


def test_a_persistent_limit_rate_limits_every_url_on_that_host_without_asking_again(
    tmp_path: Path,
) -> None:
    clock = Clock()
    other = "https://example.org/"
    network = FakeNetwork({TEAM: [status(429)], other: [page()]})

    records = records_of(
        adapter_input(TEAM, "https://acme.example/about", other),
        tmp_path,
        network=Network(network, public("acme.example", "example.org")),
        clock=clock,
    )

    assert outcomes(records) == {"e1": "rate_limited", "e2": "rate_limited"}
    assert network.urls == [TEAM, TEAM, TEAM, other]
    assert [e.value for e in entities(records)] == [other]


def test_a_limit_from_a_redirect_target_limits_only_that_host(tmp_path: Path) -> None:
    cdn = "https://cdn.example/team"
    about = "https://acme.example/about"
    network = FakeNetwork({TEAM: [redirect(cdn)], cdn: [status(503)], about: [page()]})

    records = records_of(
        adapter_input(TEAM, about),
        tmp_path,
        network=Network(network, public("acme.example", "cdn.example")),
    )

    assert outcomes(records) == {"e1": "rate_limited"}
    assert network.urls[-1] == about


def test_a_retry_after_beyond_a_minute_is_a_persistent_limit_without_waiting(
    tmp_path: Path,
) -> None:
    clock = Clock()
    network = FakeNetwork({TEAM: [status(429, retry_after="3600")]})

    records = records_of(
        adapter_input(TEAM), tmp_path, network=Network(network, public("acme.example")), clock=clock
    )

    assert outcomes(records) == {"e1": "rate_limited"}
    assert clock.slept == []


def test_subjects_left_when_the_time_budget_runs_out_fail(tmp_path: Path) -> None:
    clock = Clock()
    other = "https://example.org/"
    network = FakeNetwork({TEAM: [page()], other: [page()]}, clock=clock, takes=60)

    records = records_of(
        adapter_input(TEAM, other, settings={"timeout_seconds": 50}),
        tmp_path,
        network=Network(network, public("acme.example", "example.org")),
        clock=clock,
    )

    assert outcomes(records) == {"e1": "failed", "e2": "failed"}
    assert network.urls == [TEAM]


@pytest.mark.parametrize("value", [0, -1, "60", True, float("inf")])
def test_an_invalid_timeout_setting_fails_the_run(value: object, tmp_path: Path) -> None:
    with pytest.raises(WrapperError, match="timeout_seconds"):
        records_of(
            adapter_input(TEAM, settings={"timeout_seconds": value}),
            tmp_path,
            network=Network(FakeNetwork({})),
        )
