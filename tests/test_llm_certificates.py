"""Who checks a provider's certificate, with and without a proxy (ADR-0021).

Each test runs real TLS handshakes in memory against a provider whose certificate comes from one
of two CAs: one only certifi's bundle holds, and one only the operating system trusts.
"""

import ssl
from dataclasses import dataclass
from pathlib import Path
from typing import override

import httpx2
import pytest
from fake_certificates import FakeCA
from fake_provider import FakeEndpoint, Reply
from fake_proxy import FakeProxy

from vante.config import Config, load_config
from vante.doctor import Status, probe_check
from vante.llm import LlmError, ProbeStatus, chat_model, probe_provider

HOST = "gateway.example"
PROXY = "socks5h://analyst:pr0xy-pa55@127.0.0.1:9050"
STREAMING = pytest.mark.parametrize("streaming", [True, False])


@dataclass(frozen=True)
class CAs:
    certifi: FakeCA
    """In certifi's bundle, unknown to the operating system."""
    system: FakeCA
    """Installed in the operating system, missing from certifi's bundle."""


@pytest.fixture
def cas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CAs:
    cas = CAs(
        certifi=FakeCA(tmp_path / "certifi", "Bundled CA"),
        system=FakeCA(tmp_path / "system", "Installed CA"),
    )

    def system_context(*, trust_env: bool) -> ssl.SSLContext:
        assert not trust_env
        return ssl.create_default_context(cafile=cas.system.bundle)

    monkeypatch.setattr("certifi.where", lambda: str(cas.certifi.bundle))
    # httpx2's default check, which is the operating system's on macOS and Windows.
    monkeypatch.setattr(httpx2, "create_ssl_context", system_context)
    return cas


def _config(tmp_path: Path, *, proxied: bool = False, streaming: bool = True) -> Config:
    toml = (
        f'[providers.gateway]\nbase_url = "https://{HOST}/v1"\nauth = false\n'
        f"streaming = {str(streaming).lower()}\n"
        '[models]\nlead = "gateway:big-model"\n'
    )
    if proxied:
        toml += f'[llm]\negress = "corp"\n[egress.profiles.corp]\nurl = "{PROXY}"\n'
    path = tmp_path / "xdg" / "vante" / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(toml)
    return load_config(env={"XDG_CONFIG_HOME": str(tmp_path / "xdg")})


def _network(server_tls: ssl.SSLContext, *, proxied: bool = False) -> FakeProxy:
    """The provider, reached through a SOCKS5 proxy or directly."""
    handler = FakeEndpoint(replies=[Reply(text="pong")]).handle
    return FakeProxy(handler, protocol="socks5" if proxied else "direct", server_tls=server_tls)


async def test_a_proxied_provider_is_checked_against_certifis_bundle(
    tmp_path: Path, cas: CAs
) -> None:
    config = _config(tmp_path, proxied=True)
    proxy = _network(cas.certifi.server_tls(HOST), proxied=True)
    network = proxy.sync_backend()

    model = chat_model("lead", config, network=network)

    assert model.invoke("ping").content == "pong"
    assert (await model.ainvoke("ping")).content == "pong"
    assert probe_provider("gateway", config, network=network).status is ProbeStatus.CONNECTED
    assert {t.host for t in proxy.tunnels} == {HOST}


async def test_a_direct_provider_keeps_the_operating_systems_check(
    tmp_path: Path, cas: CAs
) -> None:
    config = _config(tmp_path)
    network = _network(cas.system.server_tls(HOST)).sync_backend()

    model = chat_model("lead", config, network=network)

    assert model.invoke("ping").content == "pong"
    assert (await model.ainvoke("ping")).content == "pong"
    assert probe_provider("gateway", config, network=network).status is ProbeStatus.CONNECTED


def test_a_direct_refusal_never_blames_the_proxy_check(tmp_path: Path, cas: CAs) -> None:
    network = _network(cas.certifi.server_tls(HOST)).sync_backend()

    result = probe_provider("gateway", _config(tmp_path), network=network)

    assert result.status is ProbeStatus.UNREACHABLE
    assert "certificate" in result.detail
    assert "llm.egress" not in result.detail


@STREAMING
async def test_a_proxied_call_says_why_a_certificate_was_refused_and_isnt_retried(
    tmp_path: Path, cas: CAs, streaming: bool
) -> None:
    config = _config(tmp_path, proxied=True, streaming=streaming)
    proxy = _network(cas.system.server_tls(HOST), proxied=True)
    model = chat_model("lead", config, network=proxy.sync_backend())

    with pytest.raises(LlmError) as sync_error:
        model.invoke("ping")
    with pytest.raises(LlmError) as async_error:
        await model.ainvoke("ping")

    assert str(sync_error.value) == str(async_error.value)
    message = str(sync_error.value)
    assert f"the certificate of {HOST} was refused" in message
    assert "through the egress profile corp" in message
    assert "unable to get local issuer certificate" in message
    assert "a CA installed only in the operating system" in message
    assert "full certificate chain" in message
    assert 'llm.egress = "direct"' in message
    assert "pr0xy-pa55" not in message
    assert len(proxy.tunnels) == 2
    assert proxy.requests == []


def test_the_connection_check_says_why_a_certificate_was_refused(tmp_path: Path, cas: CAs) -> None:
    config = _config(tmp_path, proxied=True)
    network = _network(cas.system.server_tls(HOST), proxied=True).sync_backend()

    result = probe_provider("gateway", config, network=network)
    check = probe_check("gateway", result)

    assert result.status is ProbeStatus.UNREACHABLE
    assert check.status is Status.FAILED
    assert "unable to get local issuer certificate" in check.detail
    assert 'llm.egress = "direct"' in check.detail


@pytest.mark.parametrize(
    ("name", "expired", "reason"),
    [(HOST, True, "certificate has expired"), ("other.example", False, "Hostname mismatch")],
)
def test_a_certificate_wrong_in_itself_doesnt_suggest_going_direct(
    tmp_path: Path, cas: CAs, name: str, expired: bool, reason: str
) -> None:
    config = _config(tmp_path, proxied=True)
    server_tls = cas.certifi.server_tls(name, expired=expired)

    result = probe_provider(
        "gateway", config, network=_network(server_tls, proxied=True).sync_backend()
    )

    assert reason in result.detail
    assert "base_url" in result.detail
    assert "llm.egress" not in result.detail


def test_a_missing_intermediate_certificate_is_refused_not_fetched(
    tmp_path: Path, cas: CAs
) -> None:
    config = _config(tmp_path, proxied=True)
    intermediate = FakeCA(tmp_path / "intermediate", "Intermediate CA", issuer=cas.certifi)

    def probe(*, sends_ca: bool) -> tuple[ProbeStatus, str, FakeProxy]:
        proxy = _network(intermediate.server_tls(HOST, sends_ca=sends_ca), proxied=True)
        result = probe_provider("gateway", config, network=proxy.sync_backend())
        return result.status, result.detail, proxy

    complete, _, _ = probe(sends_ca=True)
    incomplete, detail, proxy = probe(sends_ca=False)

    assert complete is ProbeStatus.CONNECTED
    assert incomplete is ProbeStatus.UNREACHABLE
    assert "full certificate chain" in detail
    assert set(proxy.tcp_connects) == {("127.0.0.1", 9050)}


def test_another_connection_failure_keeps_its_own_message(tmp_path: Path, cas: CAs) -> None:
    config = _config(tmp_path, proxied=True)

    class Dropping(FakeProxy):
        @override
        def refuses(self) -> bool:
            return len(self.tcp_connects) > 1  # after the reachability check

    network = Dropping(lambda r: httpx2.Response(200)).sync_backend()

    result = probe_provider("gateway", config, network=network)

    assert result.status is ProbeStatus.UNREACHABLE
    assert "Connection refused" in result.detail
    assert "certificate" not in result.detail
