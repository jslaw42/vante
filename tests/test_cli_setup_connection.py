"""The connection check `vante setup` offers, and what it does with a refused key (ADR-0028).

The container CLI is a fake that never runs Docker, the OS keychain is an in-memory keyring,
and the LLM provider is the real client over a fake transport.
"""

import logging
from pathlib import Path
from typing import Any

import keyring
import pytest
from cli_support import ACCOUNT, GLOBAL, KEY, lines, runner
from fake_containers import FakeContainerCli
from fake_provider import FakeEndpoint
from fake_proxy import FakeProxy, Tunnel
from setup_support import CONNECTED

from vante import llm_transport
from vante.cli import app

pytestmark = pytest.mark.usefixtures("setup_environment")


def test_a_key_the_provider_refuses_is_not_stored(
    containers: FakeContainerCli, provider: FakeEndpoint, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    provider.models_status = 401

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n\n")

    assert result.exit_code == 1, result.output
    assert "Keep the key anyway? [y/N]:" in result.output
    shown = lines(result.output)
    assert (
        "✗ gateway key not stored: the endpoint refused it; run `vante setup` again to enter "
        "another"
    ) in shown
    assert (
        "✗ gateway https://gateway.example/v1/models refused the credentials with HTTP 401"
    ) in shown
    assert keyring.get_password("vante", ACCOUNT) is None
    assert KEY not in result.output
    assert KEY not in caplog.text


def test_a_key_the_provider_refuses_can_be_kept_anyway(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    provider.models_status = 401

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\ny\n")

    assert result.exit_code == 1, result.output
    assert (
        "! gateway key stored in the OS keychain (service vante, account "
        f"{ACCOUNT}) although the endpoint refused it"
    ) in lines(result.output)
    assert keyring.get_password("vante", ACCOUNT) == KEY
    assert KEY not in result.output


@pytest.fixture
def llm_proxy(monkeypatch: pytest.MonkeyPatch, global_config: Path) -> FakeProxy:
    """A SOCKS proxy `llm.egress` names, which every LLM client vante builds connects to.

    The probe stays real: key resolution, the reachability check and the proxied transport all
    run, only the network under them is this fake.
    """
    global_config.write_text(
        GLOBAL + '[llm]\negress = "tor"\n'
        '[egress.profiles.tor]\nurl = "socks5h://analyst:pr0xy-pa55@127.0.0.1:9050"\n'
    )
    proxy = FakeProxy(FakeEndpoint().handle, protocol="socks5")
    monkeypatch.setattr(llm_transport, "test_network", proxy.sync_backend)
    return proxy


def test_the_connection_check_goes_through_the_llm_egress_proxy(
    containers: FakeContainerCli, llm_proxy: FakeProxy
) -> None:
    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert CONNECTED in lines(result.output)
    assert set(llm_proxy.tcp_connects) == {("127.0.0.1", 9050)}
    assert llm_proxy.tunnels == [Tunnel(host="gateway.example", port=443, by_name=True)]
    assert llm_proxy.credentials == [("analyst", "pr0xy-pa55")]
    assert [(r.url.host, r.url.path) for r in llm_proxy.requests] == [
        ("gateway.example", "/v1/models")
    ]
    assert llm_proxy.requests[0].headers["authorization"] == f"Bearer {KEY}"
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_the_connection_check_fails_closed_when_the_llm_egress_proxy_is_down_but_saves(
    containers: FakeContainerCli, llm_proxy: FakeProxy
) -> None:
    llm_proxy.reachable = False

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    shown = lines(result.output)
    assert any(
        line.startswith("✗ gateway the egress profile tor can't reach its proxy")
        and line.endswith("refused rather than sent direct; setup saved the settings anyway")
        for line in shown
    ), shown
    assert llm_proxy.tcp_connects == [("127.0.0.1", 9050)]
    assert llm_proxy.requests == []
    assert keyring.get_password("vante", ACCOUNT) == KEY
    assert KEY not in result.output
    assert "pr0xy-pa55" not in result.output


def test_the_connection_check_names_the_llm_egress_when_the_proxy_drops_after_the_check(
    containers: FakeContainerCli, llm_proxy: FakeProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    network = llm_proxy.sync_backend()
    real_connect = network.connect_tcp

    def then_the_proxy_drops(*args: Any, **kwargs: Any) -> Any:
        stream = real_connect(*args, **kwargs)
        llm_proxy.reachable = False  # after the reachability check
        return stream

    monkeypatch.setattr(network, "connect_tcp", then_the_proxy_drops)
    monkeypatch.setattr(llm_transport, "test_network", lambda: network)

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n")

    # An endpoint that can't be reached yet doesn't stop setup saving its settings.
    assert result.exit_code == 0, result.output
    [shown] = [line for line in lines(result.output) if line.startswith("! gateway")]
    assert shown.startswith(
        "! gateway couldn't reach https://gateway.example/v1/models through the egress profile "
        "tor: "
    ), shown
    assert shown.endswith(
        "; setup saved the settings anyway; run `vante doctor --test-llm` once the endpoint is up"
    ), shown
    assert set(llm_proxy.tcp_connects) == {("127.0.0.1", 9050)}
    assert llm_proxy.requests == []
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_without_opting_in_setup_stores_the_key_and_sends_nothing(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 0, result.output
    assert (
        "Check the connection now? Setup sends each provider one GET of its models list, never "
        "a prompt. [y/N]:"
    ) in result.output
    stored = f"✓ gateway key stored in the OS keychain (service vante, account {ACCOUNT})"
    assert stored in lines(result.output)
    assert "Connection check" not in result.output
    assert provider.requests == []
    assert provider.connects == []
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_a_proxy_variable_under_direct_llm_egress_stops_the_connection_check(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp.example:3128")

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    assert (
        "✗ gateway HTTPS_PROXY is set, but the egress is direct: the run would bypass that "
        "proxy and expose your address. Unset it, or define an egress profile for the proxy "
        "and select it.; setup saved the settings anyway"
    ) in lines(result.output)
    assert provider.requests == []
    assert provider.connects == []


def test_setup_warns_that_openai_proxy_is_ignored(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_PROXY", "http://proxy.corp.example:3128")

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 0, result.output
    assert (
        "! OPENAI_PROXY is set, but vante ignores it: LLM calls to a remote provider go out "
        "through the egress profile llm.egress names in the global config"
    ) in lines(result.output)
    assert keyring.get_password("vante", ACCOUNT) == KEY


@pytest.mark.parametrize("status", [404, 429, 500])
def test_an_answer_that_doesnt_judge_the_key_warns_and_stores_it(
    containers: FakeContainerCli, provider: FakeEndpoint, status: int
) -> None:
    provider.models_status = status

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert (
        f"! gateway https://gateway.example/v1/models answered HTTP {status}; it may not offer "
        "a models list, which says nothing about inference"
    ) in lines(result.output)
    assert keyring.get_password("vante", ACCOUNT) == KEY
    assert provider.chat_requests() == []
