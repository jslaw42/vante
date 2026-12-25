"""Probing a provider without asking it for inference."""

from pathlib import Path

import httpx2
import pytest
from fake_provider import FakeEndpoint
from fake_proxy import FakeProxy, Tunnel
from llm_support import GATEWAY, GATEWAY_KEY, LEAD, TOR, llm_config, local_config

from vante.llm import ProbeStatus, probe_provider

# Verification probe


def test_the_probe_gets_the_models_resource_with_the_key_and_requests_no_inference(
    tmp_path: Path,
) -> None:
    endpoint = FakeEndpoint()

    result = probe_provider("gateway", llm_config(tmp_path), network=endpoint.network)

    assert result.status is ProbeStatus.CONNECTED
    assert result.http_status == 200
    assert [(r.method, str(r.url)) for r in endpoint.requests] == [
        ("GET", "https://gateway.example/api/v1/models")
    ]
    assert endpoint.authorizations() == [f"Bearer {GATEWAY_KEY}"]
    assert endpoint.chat_requests() == []
    assert "fake-model" not in result.detail  # the body is discarded, availability unclaimed


def test_the_probe_of_a_loopback_server_without_auth_sends_no_authorization(
    tmp_path: Path,
) -> None:
    endpoint = FakeEndpoint()

    result = probe_provider("local", local_config(tmp_path), network=endpoint.network)

    assert result.status is ProbeStatus.CONNECTED
    assert [str(r.url) for r in endpoint.requests] == ["http://localhost:11434/v1/models"]
    assert endpoint.authorizations() == [None]


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (401, ProbeStatus.AUTH_REJECTED),
        (403, ProbeStatus.AUTH_REJECTED),
        (404, ProbeStatus.INCONCLUSIVE),
        (405, ProbeStatus.INCONCLUSIVE),
        (500, ProbeStatus.INCONCLUSIVE),
    ],
)
def test_the_probe_tells_auth_errors_from_inconclusive_answers(
    tmp_path: Path, status: int, outcome: ProbeStatus
) -> None:
    endpoint = FakeEndpoint(models_status=status)

    result = probe_provider("gateway", llm_config(tmp_path), network=endpoint.network)

    assert result.status is outcome
    assert result.http_status == status
    assert str(status) in result.detail


def test_the_probe_never_follows_a_redirect(tmp_path: Path) -> None:
    endpoint = FakeEndpoint(redirect_to="https://elsewhere.example/v1/models")

    result = probe_provider("gateway", llm_config(tmp_path), network=endpoint.network)

    assert result.status is ProbeStatus.INCONCLUSIVE
    assert result.http_status == 307
    assert "redirect" in result.detail
    assert len(endpoint.requests) == 1


def test_the_probe_can_check_a_key_that_isnt_stored_yet(tmp_path: Path) -> None:
    endpoint = FakeEndpoint()

    probe_provider(
        "gateway", llm_config(tmp_path, key=None), key="sk-typed-in-setup", network=endpoint.network
    )

    assert endpoint.authorizations() == ["Bearer sk-typed-in-setup"]


def test_the_probe_reports_an_unreachable_endpoint(tmp_path: Path) -> None:
    endpoint = FakeEndpoint()
    endpoint.proxy.reachable = False

    result = probe_provider("gateway", llm_config(tmp_path), network=endpoint.network)

    assert result.status is ProbeStatus.UNREACHABLE
    assert "gateway.example" in result.detail


def test_the_probe_takes_the_llm_egress_proxy(tmp_path: Path) -> None:
    proxy = FakeProxy(lambda r: httpx2.Response(200, json={"data": []}), protocol="socks5")

    result = probe_provider(
        "gateway", llm_config(tmp_path, GATEWAY + LEAD + TOR), network=proxy.sync_backend()
    )

    assert result.status is ProbeStatus.CONNECTED
    assert proxy.tunnels == [Tunnel(host="gateway.example", port=443, by_name=True)]


def test_the_probe_refuses_a_provider_it_cannot_use(tmp_path: Path) -> None:
    endpoint = FakeEndpoint()

    missing_key = probe_provider(
        "gateway", llm_config(tmp_path, key=None), network=endpoint.network
    )
    undefined = probe_provider("nowhere", llm_config(tmp_path), network=endpoint.network)

    assert missing_key.status is ProbeStatus.REFUSED
    assert "no API key" in missing_key.detail
    assert undefined.status is ProbeStatus.REFUSED
    assert "nowhere" in undefined.detail
    assert endpoint.requests == []


def test_the_probe_never_shows_the_key(tmp_path: Path) -> None:
    key = "sk-probe-secret-123456"
    endpoint = FakeEndpoint()
    endpoint.handle = lambda request: httpx2.Response(  # type: ignore[method-assign]
        401, json={"error": {"message": f"bad key {key}"}}
    )
    endpoint.proxy.handler = endpoint.handle

    result = probe_provider("gateway", llm_config(tmp_path, key=key), network=endpoint.network)

    assert result.status is ProbeStatus.AUTH_REJECTED
    assert key not in result.detail
