"""Which egress an adapter run takes, and how evidence names it (ADR-0021)."""

import logging
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, override

import httpcore2
import httpx2
import pytest
from fake_proxy import FakeProxy
from pydantic import AnyUrl

from vante.config import load_config
from vante.egress import (
    NO_EGRESS,
    Egress,
    EgressError,
    async_transport,
    check_reachable,
    check_reachable_sync,
    egress_transport,
    install_log_scrubbing,
    refuse_environment_proxy,
    refuse_unproxyable,
    resolve_egress,
    resolve_llm_egress,
    sync_transport,
)

PROFILES = (
    "".join(
        f'[egress.profiles.{name}]\nurl = "socks5h://127.0.0.1:{port}"\n'
        for name, port in [
            ("glob", 9001),
            ("proj", 9002),
            ("inv", 9003),
            ("env", 9004),
            ("cli", 9005),
        ]
    )
    + '[egress.profiles.pin]\nurl = "http://proxy.example:3128"\n'
)


@dataclass(frozen=True, kw_only=True)
class Selected:
    """The profile each config layer selects, `None` for a layer that selects none."""

    global_config: str | None = None
    investigation: str | None = None
    env: str | None = None
    cli: str | None = None


def egress_for(
    tmp_path: Path,
    adapter: str = "dns",
    *,
    selected: Selected = Selected(),
    project: str = "",
    network: bool = True,
) -> Egress:
    """The egress of a run of `adapter` with the layers' `selected` profiles and the `project`
    config."""

    def selects(profile: str | None) -> str:
        return "" if profile is None else f'[egress]\nprofile = "{profile}"\n'

    files = {
        tmp_path / "xdg" / "vante" / "config.toml": selects(selected.global_config) + PROFILES,
        tmp_path / "project" / "vante.toml": project,
        tmp_path / "inv" / "vante.toml": selects(selected.investigation),
    }
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    env = {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    if selected.env is not None:
        env["VANTE_EGRESS__PROFILE"] = selected.env
    config = load_config(
        project_dir=tmp_path / "project",
        investigation_dir=tmp_path / "inv",
        env=env,
        overrides={"egress.profile": selected.cli},
    )
    return resolve_egress(config, adapter, network=network)


def test_with_no_selection_a_run_goes_direct(tmp_path: Path) -> None:
    egress = egress_for(tmp_path)

    assert egress == Egress(profile="direct")
    assert egress.label == "direct"


@pytest.mark.parametrize(
    ("layers", "expected"),
    [
        ({"selected": Selected(global_config="glob")}, "glob"),
        (
            {"selected": Selected(global_config="glob"), "project": '[egress]\nprofile = "proj"\n'},
            "proj",
        ),
        (
            {
                "selected": Selected(global_config="glob", investigation="inv"),
                "project": '[egress]\nprofile = "proj"\n',
            },
            "inv",
        ),
        ({"selected": Selected(global_config="glob", investigation="direct")}, "direct"),
        ({"selected": Selected(global_config="glob", investigation="inv", env="env")}, "env"),
        ({"selected": Selected(investigation="inv", env="env", cli="cli")}, "cli"),
    ],
)
def test_a_later_config_layers_selection_wins(
    tmp_path: Path, layers: dict[str, Any], expected: str
) -> None:
    assert egress_for(tmp_path, **layers).profile == expected


def test_the_projects_pin_for_an_adapter_wins_over_every_layers_selection(
    tmp_path: Path,
) -> None:
    egress = egress_for(
        tmp_path,
        project='[egress]\nprofile = "proj"\n[egress.adapters]\ndns = "pin"\n',
        selected=Selected(global_config="glob", investigation="inv", env="env", cli="cli"),
    )

    assert egress.profile == "pin"
    assert egress.label == "pin (http)"


def test_a_pin_to_direct_wins_over_a_selected_proxy(tmp_path: Path) -> None:
    egress = egress_for(
        tmp_path,
        project='[egress.adapters]\ndns = "direct"\n',
        selected=Selected(investigation="inv"),
    )

    assert egress == Egress(profile="direct")


def test_an_adapter_without_network_takes_no_egress_whatever_is_selected_or_pinned(
    tmp_path: Path,
) -> None:
    egress = egress_for(
        tmp_path,
        "email-domain",
        project='[egress.adapters]\nemail-domain = "pin"\n',
        network=False,
        selected=Selected(investigation="inv"),
    )

    assert egress == NO_EGRESS
    assert egress.label == "none"
    assert egress.proxy is None
    assert not egress.network


def test_a_proxy_named_none_still_routes_network_adapters(tmp_path: Path) -> None:
    config = load_config(
        env={
            "XDG_CONFIG_HOME": str(tmp_path),
            "VANTE_EGRESS__PROFILE": "none",
            "VANTE_EGRESS__PROFILES__NONE__URL": "http://proxy.example:3128",
        }
    )

    route = resolve_egress(config, "dns")
    assert route.network
    assert route.label == "none (http)"
    assert resolve_egress(config, "email-domain", network=False) == NO_EGRESS


def test_no_egress_ignores_proxy_variables_in_the_environment() -> None:
    refuse_environment_proxy(NO_EGRESS, {"HTTPS_PROXY": "http://corp-proxy:3128"})

    with pytest.raises(EgressError):
        refuse_environment_proxy(Egress(profile="direct"), {"HTTPS_PROXY": "http://corp:3128"})


async def test_the_transport_of_no_egress_refuses_every_request() -> None:
    async with httpx2.AsyncClient(transport=egress_transport(NO_EGRESS)) as http:
        with pytest.raises(httpx2.ConnectError, match="egress none sends no traffic"):
            await http.get("https://example.com/")


def test_a_pin_for_another_adapter_does_not_apply(tmp_path: Path) -> None:
    egress = egress_for(
        tmp_path,
        project='[egress.adapters]\nwhois = "pin"\n',
        selected=Selected(investigation="inv"),
    )

    assert egress.profile == "inv"
    assert egress.label == "inv (socks5h)"


def proxied(url: str = "socks5h://dns:pa55@127.0.0.1:9050") -> Egress:
    return Egress(profile="tor", proxy=AnyUrl(url))


@pytest.mark.parametrize(
    ("url", "pool"),
    [
        ("socks5h://127.0.0.1:9050", httpcore2.AsyncSOCKSProxy),
        ("http://proxy.example:3128", httpcore2.AsyncHTTPProxy),
        ("https://proxy.example:3128", httpcore2.AsyncHTTPProxy),
    ],
)
def test_the_real_transport_is_built_by_httpx2_for_the_proxy(url: str, pool: type) -> None:
    # Without a test network, nothing private is touched: httpx2 builds the proxy pool itself.
    transport = egress_transport(proxied(url))

    assert isinstance(transport, httpx2.AsyncHTTPTransport)
    assert isinstance(transport._pool, pool)


@pytest.mark.parametrize("url", [None, "socks5h://127.0.0.1:9050", "https://proxy.example:3128"])
def test_the_os_never_checks_an_adapters_certificates(
    url: str | None,
) -> None:
    # macOS fetches a missing intermediate certificate over a connection of its own, which would
    # bypass the proxy. httpx2 and httpcore2 leave the check to macOS and Windows by default.
    egress = Egress(profile="direct") if url is None else proxied(url)
    transport = egress_transport(egress)

    assert isinstance(transport, httpx2.AsyncHTTPTransport)
    pool: Any = transport._pool
    contexts = [pool._ssl_context]
    if url is not None and url.startswith("https:"):
        contexts.append(pool._proxy_ssl_context)
    for context in contexts:
        assert type(context) is ssl.SSLContext
        assert context.verify_mode is ssl.CERT_REQUIRED
        assert context.check_hostname
        assert context.cert_store_stats()["x509_ca"] > 0


def test_a_transport_that_sends_traffic_refuses_no_egress() -> None:
    context = ssl.create_default_context()

    with pytest.raises(EgressError, match="sends no traffic"):
        async_transport(NO_EGRESS, context)
    with pytest.raises(EgressError, match="sends no traffic"):
        sync_transport(NO_EGRESS, context)


def test_the_test_seam_fails_closed_if_httpx2_moves_its_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Moved(httpx2.AsyncHTTPTransport):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self._renamed_pool = self.__dict__.pop("_pool")

    monkeypatch.setattr("vante.egress.httpx2.AsyncHTTPTransport", Moved)

    with pytest.raises(EgressError, match="can't put the test network under"):
        egress_transport(proxied(), network=FakeProxy(lambda request: httpx2.Response(200)))


async def test_an_ipv6_proxy_is_reached_by_its_bare_address() -> None:
    proxy = FakeProxy(lambda request: httpx2.Response(200), reachable=False)

    with pytest.raises(EgressError):
        await check_reachable(proxied("socks5h://[::1]:9050"), proxy)

    assert proxy.tcp_connects == [("::1", 9050)]


def test_redacting_hides_the_password_everywhere_but_the_username_only_in_urls() -> None:
    egress = proxied("socks5h://dns:pa55@127.0.0.1:9050")

    assert egress.redact("the dns adapter run failed: pa55 rejected") == (
        "the dns adapter run failed: *** rejected"
    )
    assert (
        egress.redact("via socks5h://dns:pa55@127.0.0.1:9050") == "via socks5h://***@127.0.0.1:9050"
    )


def test_an_adapter_that_cant_use_a_proxy_is_refused_under_a_proxy_profile() -> None:
    refuse_unproxyable(Egress(profile="direct"), "dns", proxy=False)
    refuse_unproxyable(proxied(), "dns", proxy=True)
    with pytest.raises(EgressError) as caught:
        refuse_unproxyable(proxied(), "dns", proxy=False)

    assert str(caught.value) == (
        "the dns adapter can't run behind a proxy, but the egress profile tor is selected for it; "
        'pin it to direct in the project config ([egress.adapters] dns = "direct") to run it'
    )


def test_redacting_hides_the_query_of_any_url_in_a_message() -> None:
    assert proxied().redact("failed at https://h.example/x?token=abc: no") == (
        "failed at https://h.example/x?***: no"
    )


async def test_an_explicit_port_zero_is_used_not_replaced_by_the_default() -> None:
    proxy = FakeProxy(lambda request: httpx2.Response(200), reachable=False)

    with pytest.raises(EgressError):
        await check_reachable(proxied("http://127.0.0.1:0"), proxy)

    assert proxy.tcp_connects == [("127.0.0.1", 0)]


def test_resolve_llm_egress_ignores_adapter_project_and_investigation_egress(
    tmp_path: Path,
) -> None:
    xdg = tmp_path / "xdg" / "vante" / "config.toml"
    xdg.parent.mkdir(parents=True, exist_ok=True)
    xdg.write_text('[egress]\nprofile = "glob"\n' + PROFILES, encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    (project / "vante.toml").write_text(
        '[egress]\nprofile = "proj"\n[egress.adapters]\ndns = "pin"\n', encoding="utf-8"
    )
    inv = tmp_path / "inv"
    inv.mkdir()
    (inv / "vante.toml").write_text('[egress]\nprofile = "inv"\n', encoding="utf-8")

    config = load_config(
        project_dir=project,
        investigation_dir=inv,
        env={"XDG_CONFIG_HOME": str(tmp_path / "xdg"), "VANTE_EGRESS__PROFILE": "env"},
        overrides={"egress.profile": "cli"},
    )

    assert resolve_llm_egress(config) == Egress(profile="direct")

    xdg.write_text('[llm]\negress = "glob"\n' + PROFILES, encoding="utf-8")
    proxied_config = load_config(
        project_dir=project,
        investigation_dir=inv,
        env={"XDG_CONFIG_HOME": str(tmp_path / "xdg")},
    )
    llm_egress = resolve_llm_egress(proxied_config)
    assert llm_egress.profile == "glob"
    assert llm_egress.label == "glob (socks5h)"


class _SyncStream(httpcore2.NetworkStream):
    def __init__(self) -> None:
        self.closed = False

    @override
    def close(self) -> None:
        self.closed = True


class _SyncNetwork(httpcore2.NetworkBackend):
    def __init__(self, *, reachable: bool = True, refusal: str = "Connection refused") -> None:
        self.reachable = reachable
        self.refusal = refusal
        self.connects: list[tuple[str, int]] = []
        self.streams: list[_SyncStream] = []

    @override
    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore2.NetworkStream:
        self.connects.append((host, port))
        if not self.reachable:
            raise httpcore2.ConnectError(self.refusal)
        stream = _SyncStream()
        self.streams.append(stream)
        return stream


def test_check_reachable_sync_passes_direct_and_reachable_proxy_and_refuses_down_proxy() -> None:
    net = _SyncNetwork()
    check_reachable_sync(Egress(profile="direct"), net)
    assert net.connects == []

    check_reachable_sync(proxied("socks5h://[::1]:9050"), net)
    assert net.connects == [("::1", 9050)]
    assert net.streams[0].closed

    down = _SyncNetwork(
        reachable=False, refusal="can't connect to socks5h://analyst:s3cret@proxy.example:1080"
    )
    with pytest.raises(EgressError) as caught:
        check_reachable_sync(proxied("socks5h://analyst:s3cret@proxy.example:1080"), down)

    assert "s3cret" not in str(caught.value)
    assert "analyst" not in str(caught.value)
    assert "socks5h://***@proxy.example:1080" in str(caught.value)
    assert down.connects == [("proxy.example", 1080)]


def _foreign_httpx_url(url: str) -> object:
    """A URL as httpx, which only vante's dependencies use, passes it to its logger."""
    return type("URL", (), {"__module__": "httpx", "__str__": lambda self: url})()


@pytest.mark.parametrize(
    ("library", "url"), [("httpx2", httpx2.URL), ("httpx", _foreign_httpx_url)]
)
def test_request_logs_never_show_a_url_query_or_userinfo(
    library: str, url: Callable[[str], object]
) -> None:
    install_log_scrubbing()
    record = logging.LogRecord(
        library,
        logging.INFO,
        __file__,
        1,
        'HTTP Request: %s %s "%s %d %s"',
        ("POST", url("https://u:p@doh.example/dns-query?key=s3cret"), "HTTP/2", 200, "OK"),
        None,
    )

    assert logging.getLogger(library).filter(record)

    assert (
        record.getMessage()
        == 'HTTP Request: POST https://***@doh.example/dns-query?*** "HTTP/2 200 OK"'
    )
    assert logging.getLogger("hpack").getEffectiveLevel() >= logging.WARNING


@pytest.mark.parametrize("library", ["httpcore2", "httpcore"])
@pytest.mark.parametrize("after", ["", " timeouts={'connect': 10.0, 'read': 30.0}"])
def test_socks_handshake_logs_never_show_the_proxys_credentials(library: str, after: str) -> None:
    install_log_scrubbing()
    logger = logging.getLogger(f"{library}.socks")

    def logged(auth: str) -> str:
        message = f"setup_socks5_connection.started host=b'api.example' auth={auth}{after}"
        record = logging.LogRecord(logger.name, logging.DEBUG, __file__, 1, message, (), None)
        assert logger.filter(record)
        return record.getMessage()

    assert logged("(b'u', b's3cret')") == (
        "setup_socks5_connection.started host=b'api.example' auth=***"
    )
    assert f"auth=None{after}" in logged("None")


async def test_httpcore2s_own_socks_trace_hides_the_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    install_log_scrubbing()
    proxy = FakeProxy(lambda request: httpx2.Response(200))

    with caplog.at_level(logging.DEBUG, logger="httpcore2.socks"):
        async with httpx2.AsyncClient(transport=egress_transport(proxied(), proxy)) as http:
            await http.get("https://example.com/")

    assert proxy.credentials == [("dns", "pa55")]
    assert "setup_socks5_connection.started" in caplog.text
    assert "auth=***" in caplog.text
    assert "pa55" not in caplog.text
