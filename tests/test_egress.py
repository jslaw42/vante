"""Which egress an adapter run takes, and how evidence names it (ADR-0021)."""

import dataclasses
import logging
from pathlib import Path
from typing import Any

import httpcore
import httpx
import pytest
from fake_proxy import FakeProxy
from pydantic import AnyUrl

from vante.adapters.registry import NATIVE_ADAPTERS
from vante.config import load_config
from vante.egress import (
    Egress,
    EgressError,
    check_reachable,
    egress_transport,
    install_log_scrubbing,
    refuse_unproxyable,
    resolve_egress,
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


def egress_for(
    tmp_path: Path,
    adapter: str = "dns",
    *,
    global_selects: str | None = None,
    project: str = "",
    investigation_selects: str | None = None,
    env_selects: str | None = None,
    cli_selects: str | None = None,
) -> Egress:
    """The egress of a run of `adapter` with each layer selecting the profile it's given."""
    selects = "" if global_selects is None else f'[egress]\nprofile = "{global_selects}"\n'
    files = {
        tmp_path / "xdg" / "vante" / "config.toml": selects + PROFILES,
        tmp_path / "project" / "vante.toml": project,
        tmp_path / "inv" / "vante.toml": (
            ""
            if investigation_selects is None
            else f'[egress]\nprofile = "{investigation_selects}"\n'
        ),
    }
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    env = {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    if env_selects is not None:
        env["VANTE_EGRESS__PROFILE"] = env_selects
    config = load_config(
        project_dir=tmp_path / "project",
        investigation_dir=tmp_path / "inv",
        env=env,
        overrides={"egress.profile": cli_selects},
    )
    return resolve_egress(config, adapter)


def test_with_no_selection_a_run_goes_direct(tmp_path: Path) -> None:
    egress = egress_for(tmp_path)

    assert egress == Egress(profile="direct")
    assert egress.label == "direct"


@pytest.mark.parametrize(
    ("layers", "expected"),
    [
        ({"global_selects": "glob"}, "glob"),
        ({"global_selects": "glob", "project": '[egress]\nprofile = "proj"\n'}, "proj"),
        (
            {
                "global_selects": "glob",
                "project": '[egress]\nprofile = "proj"\n',
                "investigation_selects": "inv",
            },
            "inv",
        ),
        ({"global_selects": "glob", "investigation_selects": "direct"}, "direct"),
        ({"global_selects": "glob", "investigation_selects": "inv", "env_selects": "env"}, "env"),
        ({"investigation_selects": "inv", "env_selects": "env", "cli_selects": "cli"}, "cli"),
    ],
)
def test_a_later_config_layers_selection_wins(
    tmp_path: Path, layers: dict[str, str], expected: str
) -> None:
    assert egress_for(tmp_path, **layers).profile == expected


def test_the_projects_pin_for_an_adapter_wins_over_every_layers_selection(
    tmp_path: Path,
) -> None:
    egress = egress_for(
        tmp_path,
        global_selects="glob",
        project='[egress]\nprofile = "proj"\n[egress.adapters]\ndns = "pin"\n',
        investigation_selects="inv",
        env_selects="env",
        cli_selects="cli",
    )

    assert egress.profile == "pin"
    assert egress.label == "pin (http)"


def test_a_pin_to_direct_wins_over_a_selected_proxy(tmp_path: Path) -> None:
    egress = egress_for(
        tmp_path, project='[egress.adapters]\ndns = "direct"\n', investigation_selects="inv"
    )

    assert egress == Egress(profile="direct")


def test_a_pin_for_another_adapter_does_not_apply(tmp_path: Path) -> None:
    egress = egress_for(
        tmp_path, project='[egress.adapters]\nwhois = "pin"\n', investigation_selects="inv"
    )

    assert egress.profile == "inv"
    assert egress.label == "inv (socks5h)"


def proxied(url: str = "socks5h://dns:pa55@127.0.0.1:9050") -> Egress:
    return Egress(profile="tor", proxy=AnyUrl(url))


@pytest.mark.parametrize(
    ("url", "pool"),
    [
        ("socks5h://127.0.0.1:9050", httpcore.AsyncSOCKSProxy),
        ("http://proxy.example:3128", httpcore.AsyncHTTPProxy),
        ("https://proxy.example:3128", httpcore.AsyncHTTPProxy),
    ],
)
def test_the_real_transport_is_built_by_httpx_for_the_proxy(url: str, pool: type) -> None:
    # Without a test network, nothing private is touched: httpx builds the proxy pool itself.
    transport = egress_transport(proxied(url))

    assert isinstance(transport._pool, pool)


def test_the_test_seam_fails_closed_if_httpx_moves_its_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Moved(httpx.AsyncHTTPTransport):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self._renamed_pool = self.__dict__.pop("_pool")

    monkeypatch.setattr("vante.egress.httpx.AsyncHTTPTransport", Moved)

    with pytest.raises(EgressError, match="can't put the test network under"):
        egress_transport(proxied(), network=FakeProxy(lambda request: httpx.Response(200)))


async def test_an_ipv6_proxy_is_reached_by_its_bare_address() -> None:
    proxy = FakeProxy(lambda request: httpx.Response(200), reachable=False)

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
    manifest = NATIVE_ADAPTERS["dns"].adapter.manifest
    unproxyable = dataclasses.replace(manifest, proxy=False)

    refuse_unproxyable(Egress(profile="direct"), unproxyable)
    refuse_unproxyable(proxied(), manifest)
    with pytest.raises(EgressError) as caught:
        refuse_unproxyable(proxied(), unproxyable)

    assert str(caught.value) == (
        "the dns adapter can't run behind a proxy, but the egress profile tor is selected for it; "
        'pin it to direct in the project config ([egress.adapters] dns = "direct") to run it'
    )


def test_httpx_request_logs_never_show_a_url_query_or_userinfo() -> None:
    install_log_scrubbing()
    record = logging.LogRecord(
        "httpx",
        logging.INFO,
        __file__,
        1,
        'HTTP Request: %s %s "%s %d %s"',
        ("POST", httpx.URL("https://u:p@doh.example/dns-query?key=s3cret"), "HTTP/2", 200, "OK"),
        None,
    )

    assert logging.getLogger("httpx").filter(record)

    assert (
        record.getMessage()
        == 'HTTP Request: POST https://***@doh.example/dns-query?*** "HTTP/2 200 OK"'
    )
    assert logging.getLogger("hpack").getEffectiveLevel() >= logging.WARNING


def test_redacting_hides_the_query_of_any_url_in_a_message() -> None:
    assert proxied().redact("failed at https://h.example/x?token=abc: no") == (
        "failed at https://h.example/x?***: no"
    )


async def test_an_explicit_port_zero_is_used_not_replaced_by_the_default() -> None:
    proxy = FakeProxy(lambda request: httpx.Response(200), reachable=False)

    with pytest.raises(EgressError):
        await check_reachable(proxied("http://127.0.0.1:0"), proxy)

    assert proxy.tcp_connects == [("127.0.0.1", 0)]
