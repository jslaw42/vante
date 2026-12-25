"""The egress of a native adapter run: proxy profiles, pins and what evidence and logs may show."""

import logging
import re
from collections.abc import AsyncIterator
from pathlib import Path

import httpx2
import pytest
from adapter_runs import run_adapter
from config_support import global_config
from fake_dns import replay_fixtures
from fake_proxy import FakeProxy, Tunnel
from fake_registry import E1
from runner_support import TOR, Stalls, refused, replay

from vante.adapters.base import AdapterRunError, RunContext
from vante.adapters.registry import NATIVE_ADAPTERS, NativeAdapter
from vante.export import export_json
from vante.project import init_project, new_investigation
from vante.runner import RunnerError
from vante.schema import ContractRecord, EntityType, RelationType
from vante.store import AdapterRun, Store

pytestmark = pytest.mark.usefixtures("keyed_resolver")


@pytest.fixture
def project(acme_project: Path) -> Path:
    return acme_project


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "http_proxy", "ALL_PROXY"])
async def test_a_proxy_in_the_environment_refuses_a_direct_run_rather_than_bypass_it(
    project: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    # The egress is direct: going around the analyst's proxy would expose their
    # address, so the run refuses instead (ADR-0021).
    monkeypatch.setenv(name, "http://proxy.example:3128")

    message = await refused(project, "dns", E1, "acme")

    assert name in message
    assert "direct" in message


async def test_dns_under_a_proxy_profile_sends_its_doh_through_the_proxy(
    project: Path, tmp_path: Path
) -> None:
    global_config(tmp_path, '[egress]\nprofile = "tor"\n' + TOR)
    proxy = FakeProxy(replay_fixtures)

    result = await run_adapter(project, "dns", E1, "acme", network=proxy)

    assert result.summary.new_entities
    assert {connect for connect in proxy.tcp_connects} == {("127.0.0.1", 9050)}
    assert set(proxy.tunnels) == {Tunnel(host="doh.example", port=443, by_name=True)}
    assert {(r.method, r.url.host, r.url.path) for r in proxy.requests} == {
        ("POST", "doh.example", "/dns-query")
    }


async def test_evidence_of_a_proxied_run_names_the_profile_and_scheme_but_not_the_proxy(
    project: Path, tmp_path: Path
) -> None:
    global_config(
        tmp_path,
        '[egress]\nprofile = "tor"\n'
        '[egress.profiles.tor]\nurl = "socks5h://user:pa55@proxy.example:9050"\n',
    )

    proxy = FakeProxy(replay_fixtures)

    result = await run_adapter(project, "dns", E1, "acme", network=proxy)

    async with await Store.open(project) as store:
        evidence = await store.get_evidence(result.summary.evidence)
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.egress == "tor (socks5h)"
    assert set(proxy.credentials) == {("user", "pa55")}
    exported = await export_json(project)
    for secret in ("proxy.example", "user", "pa55"):
        assert secret not in exported
    # As a number of its own: a timestamp or a hash can contain the digits by chance.
    assert not re.search(r"\b9050\b", exported)


async def test_an_unreachable_proxy_refuses_the_run_with_nothing_stored(
    project: Path, tmp_path: Path
) -> None:
    global_config(tmp_path, '[egress]\nprofile = "tor"\n' + TOR)
    proxy = FakeProxy(replay_fixtures, reachable=False)

    message = await refused(project, "dns", E1, "acme", network=proxy)

    assert proxy.tcp_connects == [("127.0.0.1", 9050)]
    assert message == (
        "the egress profile tor can't reach its proxy socks5h://127.0.0.1:9050 "
        "([Errno 61] Connection refused); the run is refused rather than sent direct"
    )


async def test_an_adapter_without_network_runs_with_no_egress_whatever_the_proxy_settings(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Neither an unreachable proxy profile nor a proxy variable concerns a run that sends
    # nothing, and its evidence says it had no egress.
    global_config(tmp_path, '[egress]\nprofile = "tor"\n' + TOR)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    proxy = FakeProxy(replay_fixtures, reachable=False)
    created = await new_investigation(project, "jane", ["email:jane@acme.com"])
    [email] = created.seeds

    result = await run_adapter(project, "email-domain", email.id, "jane", network=proxy)

    assert proxy.tcp_connects == []
    async with await Store.open(project) as store:
        evidence = await store.get_evidence(result.summary.evidence)
        [domain] = [await store.get_entity(e) for e in result.summary.new_entities]
        relations = await store.relations_of(email.id)
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.egress == "none"
    assert evidence.record.endpoint is None
    assert (domain.type, domain.value) == (EntityType.DOMAIN, "acme.com")
    assert [(r.type, r.source, r.target) for r in relations] == [
        (RelationType.IN_DOMAIN, email.id, domain.id)
    ]


async def test_refusing_an_unreachable_proxy_never_shows_its_credentials(
    project: Path, tmp_path: Path
) -> None:
    url = "socks5h://analyst:s3cret@proxy.example:1080"
    global_config(tmp_path, f'[egress]\nprofile = "corp"\n[egress.profiles.corp]\nurl = "{url}"\n')
    proxy = FakeProxy(replay_fixtures, reachable=False, refusal=f"can't connect to {url}")

    message = await refused(project, "dns", E1, "acme", network=proxy)

    assert "s3cret" not in message
    assert "analyst" not in message
    assert message.startswith("the egress profile corp can't reach its proxy socks5h://***@proxy")


class _NamesTheProxy:
    """An adapter whose failure quotes the proxy URL, credentials and all."""

    manifest = Stalls.manifest

    async def run(self, context: RunContext[None]) -> AsyncIterator[ContractRecord]:
        yield self.manifest.header()
        raise AdapterRunError("refused by socks5h://analyst:s3cret@proxy.example:1080")


async def test_a_failed_proxied_run_never_shows_the_proxy_credentials(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "socks5h://analyst:s3cret@proxy.example:1080"
    global_config(tmp_path, f'[egress]\nprofile = "corp"\n[egress.profiles.corp]\nurl = "{url}"\n')
    names = NativeAdapter(
        adapter=_NamesTheProxy(), settings=lambda _: None, endpoint=lambda _: None
    )
    monkeypatch.setitem(NATIVE_ADAPTERS, "stalls", names)

    with pytest.raises(AdapterRunError) as caught:
        await run_adapter(project, "stalls", E1, "acme", network=FakeProxy(replay_fixtures))

    assert str(caught.value) == "refused by socks5h://***@proxy.example:1080"


async def test_a_proxy_in_the_environment_is_ignored_under_a_proxy_profile(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    global_config(tmp_path, '[egress]\nprofile = "tor"\n' + TOR)
    proxy = FakeProxy(replay_fixtures)

    result = await run_adapter(project, "dns", E1, "acme", network=proxy)

    assert result.summary.new_entities
    assert set(proxy.tcp_connects) == {("127.0.0.1", 9050)}


async def test_an_http_proxy_profile_tunnels_with_connect_and_its_credentials(
    project: Path, tmp_path: Path
) -> None:
    global_config(
        tmp_path,
        '[egress]\nprofile = "corp"\n'
        '[egress.profiles.corp]\nurl = "http://analyst:s3cret@proxy.example:3128"\n',
    )
    proxy = FakeProxy(replay_fixtures, protocol="http")

    result = await run_adapter(project, "dns", E1, "acme", network=proxy)

    assert result.summary.new_entities
    assert set(proxy.tcp_connects) == {("proxy.example", 3128)}
    assert set(proxy.tunnels) == {Tunnel(host="doh.example", port=443, by_name=True)}
    assert set(proxy.authorizations) == {"Basic YW5hbHlzdDpzM2NyZXQ="}


async def test_the_projects_direct_pin_wins_over_the_investigations_proxy(
    project: Path, tmp_path: Path
) -> None:
    global_config(tmp_path, TOR)
    (project / "vante.toml").write_text('[egress.adapters]\ndns = "direct"\n', encoding="utf-8")
    (project / "investigations" / "acme" / "vante.toml").write_text(
        '[egress]\nprofile = "tor"\n', encoding="utf-8"
    )
    proxy = FakeProxy(replay_fixtures)

    result = await run_adapter(project, "dns", E1, "acme", transport=replay(), network=proxy)

    async with await Store.open(project) as store:
        evidence = await store.get_evidence(result.summary.evidence)
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.egress == "direct"
    assert proxy.tcp_connects == []


async def test_debug_logs_of_a_proxied_run_never_show_the_proxy_credentials(
    project: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    global_config(
        tmp_path,
        '[egress]\nprofile = "tor"\n'
        '[egress.profiles.tor]\nurl = "socks5h://analyst:pr0xy-pa55@127.0.0.1:9050"\n',
    )
    caplog.set_level(logging.DEBUG)

    await run_adapter(project, "dns", E1, "acme", network=FakeProxy(replay_fixtures))

    assert "setup_socks5_connection" in caplog.text
    assert "pr0xy-pa55" not in caplog.text
    assert "analyst" not in caplog.text


async def test_a_replacement_transport_is_refused_under_a_proxy_profile(
    project: Path, tmp_path: Path
) -> None:
    # Its traffic would go wherever it sends it, while evidence named the proxy profile.
    global_config(tmp_path, '[egress]\nprofile = "tor"\n' + TOR)

    with pytest.raises(RunnerError, match="replaces the egress"):
        await run_adapter(
            project, "dns", E1, "acme", transport=replay(), network=FakeProxy(replay_fixtures)
        )


async def test_web_search_follows_its_egress_and_keeps_the_instance_out_of_the_evidence(
    tmp_path: Path,
) -> None:
    project = await init_project(tmp_path / "people")
    await new_investigation(project, "jane", ["email:jane@example.com"])
    global_config(
        tmp_path, TOR + '[search]\nurl = "https://user:secretpass@search.example/?key=private"\n'
    )
    (project / "vante.toml").write_text('[egress.adapters]\nweb-search = "tor"\n')
    fixture = Path(__file__).parent / "fixtures/web-search/results.json"
    proxy = FakeProxy(lambda _: httpx2.Response(200, content=fixture.read_bytes()))

    result = await run_adapter(project, "web-search", E1, "jane", network=proxy)

    assert proxy.tunnels == [Tunnel(host="search.example", port=443, by_name=True)]
    assert len(result.summary.new_entities) == 2
    async with await Store.open(project) as store:
        evidence = await store.get_evidence(result.summary.evidence)
        relations = [await store.relations_of(entity) for entity in result.summary.new_entities]
    assert relations == [[], []]
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.endpoint == "https://***@search.example/search?***"
    assert evidence.record.egress == "tor (socks5h)"
