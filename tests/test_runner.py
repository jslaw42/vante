"""The native adapter runner: one adapter run against a stored entity, through ingest."""

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, cast, override

import httpx2
import pytest
from adapter_runs import run_adapter
from config_support import global_config
from fake_dns import RESOLVER, replay_fixtures
from fake_proxy import FakeProxy, Tunnel
from fake_registry import E1, KNOWN_ADAPTERS, REGISTRY_FIXTURES
from pydantic import AnyUrl

import vante
from vante.adapters.base import AdapterManifest, AdapterRunError, AdapterScope, RunContext
from vante.adapters.registry import NATIVE_ADAPTERS, NativeAdapter, load_registry
from vante.adapters.run import AdapterRunRequest
from vante.adapters.web_search import NO_SEARCH_INSTANCE
from vante.egress import Egress
from vante.error_log import error_log_path, install_error_log
from vante.export import export_json
from vante.project import init_project, new_investigation
from vante.runner import AdapterRunner, RunnerError, _collect
from vante.schema import ContractRecord, EntityType, RelationType, VanteId
from vante.store import AdapterRun, Snapshot, Store

pytestmark = pytest.mark.usefixtures("keyed_resolver")


@pytest.fixture
def project(acme_project: Path) -> Path:
    return acme_project


def replay() -> httpx2.MockTransport:
    return httpx2.MockTransport(replay_fixtures)


async def snapshot(project: Path) -> Snapshot:
    async with await Store.open(project) as store:
        return await store.snapshot()


async def refused(
    project: Path,
    adapter: str,
    entity: VanteId,
    investigation: str,
    *,
    network: FakeProxy | None = None,
) -> str:
    """Run what the runner must refuse; check nothing was stored and return the message.

    Without a fake `network`, the run gets the replayed DoH answers as its transport.
    """
    transport = replay() if network is None else None
    before = await snapshot(project)
    with pytest.raises(RunnerError) as caught:
        await run_adapter(
            project, adapter, entity, investigation, transport=transport, network=network
        )
    assert await snapshot(project) == before
    return str(caught.value)


async def test_a_dns_run_stores_what_it_found_on_adapter_run_evidence(project: Path) -> None:
    result = await run_adapter(project, "dns", E1, "acme", transport=replay())

    async with await Store.open(project) as store:
        new = [await store.get_entity(entity) for entity in result.summary.new_entities]
        evidence = await store.get_evidence(result.summary.evidence)
    assert [(e.type, e.value) for e in new] == [
        (EntityType.IP, "192.0.2.1"),
        (EntityType.IP, "2001:db8::1"),
        (EntityType.DOMAIN, "mail.example.com"),
        (EntityType.DOMAIN, "ns1.example.com"),
        (EntityType.DOMAIN, "ns2.example.com"),
    ]
    assert all(e.evidence == (result.summary.evidence,) for e in new)
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.investigation == "acme"
    assert evidence.record.adapter == "dns"
    assert evidence.record.egress == "direct"
    assert evidence.record.endpoint == f"{RESOLVER}?***"
    assert evidence.record.image_digest is None
    assert evidence.record.exit_status == 0


async def test_requests_name_only_vante_and_its_version(project: Path) -> None:
    user_agents: set[str] = set()

    def handler(request: httpx2.Request) -> httpx2.Response:
        user_agents.add(request.headers["user-agent"])
        return replay_fixtures(request)

    result = await run_adapter(project, "dns", E1, "acme", transport=httpx2.MockTransport(handler))

    assert result.summary.new_entities
    assert user_agents == {f"vante/{vante.__version__}"}


async def test_an_unknown_adapter_is_refused_naming_the_known_ones(project: Path) -> None:
    message = await refused_with_fixture_registry(project, "whois")

    assert message == f"no adapter named 'whois'; known adapters: {KNOWN_ADAPTERS}"


async def refused_with_fixture_registry(project: Path, adapter: str) -> str:
    """Run `adapter` from the fixture registry, which the runner must refuse; the message."""
    registry = load_registry(
        adapters_dir=REGISTRY_FIXTURES / "adapters", lock=REGISTRY_FIXTURES / "images.lock"
    )
    before = await snapshot(project)
    with pytest.raises(RunnerError) as caught:
        await run_adapter(project, adapter, E1, "acme", transport=replay(), registry=registry)
    assert await snapshot(project) == before
    return str(caught.value)


async def test_an_unpinned_container_adapter_is_refused_as_not_runnable(project: Path) -> None:
    message = await refused_with_fixture_registry(project, "holehe")

    assert message == (
        "holehe is a container adapter, but images.lock pins no image for it, so it can't run"
    )


async def test_the_fixture_registry_still_runs_native_adapters(project: Path) -> None:
    registry = load_registry(
        adapters_dir=REGISTRY_FIXTURES / "adapters", lock=REGISTRY_FIXTURES / "images.lock"
    )

    result = await run_adapter(project, "dns", E1, "acme", transport=replay(), registry=registry)

    assert result.summary.new_entities


async def test_an_unknown_entity_is_refused(project: Path) -> None:
    message = await refused(project, "dns", VanteId.parse("e99"), "acme")

    assert message == "no entity e99"


async def test_an_entity_of_a_type_the_adapter_does_not_accept_is_refused(tmp_path: Path) -> None:
    directory = await init_project(tmp_path / "people")
    await new_investigation(directory, "jane", ["email:jane@example.com"])

    message = await refused(directory, "dns", E1, "jane")

    assert message == "the dns adapter accepts domain entities, not email (e1)"


async def test_an_unknown_investigation_is_refused_before_any_request(project: Path) -> None:
    def no_requests(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError(f"unexpected request to {request.url}")

    before = await snapshot(project)
    with pytest.raises(RunnerError, match=r"^no investigation named 'other'$"):
        await run_adapter(project, "dns", E1, "other", transport=httpx2.MockTransport(no_requests))
    assert await snapshot(project) == before


async def test_a_failed_adapter_run_stores_nothing(project: Path) -> None:
    def unavailable(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503)

    before = await snapshot(project)
    with pytest.raises(AdapterRunError, match="503"):
        await run_adapter(project, "dns", E1, "acme", transport=httpx2.MockTransport(unavailable))
    assert await snapshot(project) == before


async def test_the_resolver_comes_from_the_projects_config(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VANTE_DNS__RESOLVER")
    (project / "vante.toml").write_text(f'[dns]\nresolver = "{RESOLVER}"\n', encoding="utf-8")

    result = await run_adapter(project, "dns", E1, "acme", transport=replay())

    async with await Store.open(project) as store:
        evidence = await store.get_evidence(result.summary.evidence)
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.endpoint == RESOLVER


async def test_running_again_merges_into_what_the_first_run_found(project: Path) -> None:
    first = await run_adapter(project, "dns", E1, "acme", transport=replay())

    second = await run_adapter(project, "dns", E1, "acme", transport=replay())

    assert second.new_entities == ()
    assert [e.id for e in second.merged_entities] == list(first.summary.new_entities)
    assert all(
        e.evidence == (first.summary.evidence, second.summary.evidence)
        for e in second.merged_entities
    )


class _Stalls:
    """An adapter that starts its output and then never finishes."""

    manifest = AdapterManifest(
        name="stalls",
        version="0.0.1",
        accepts=frozenset({EntityType.DOMAIN}),
        produces=frozenset({EntityType.DOMAIN}),
        scope=AdapterScope.PASSIVE,
        batch=False,
        timeout=timedelta(milliseconds=50),
        proxy=True,
        required_keys=frozenset(),
    )

    async def run(self, context: RunContext[None]) -> AsyncIterator[ContractRecord]:
        yield self.manifest.header()
        await asyncio.sleep(60)


async def test_a_run_that_outlasts_its_manifest_timeout_is_stopped_and_stores_nothing(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stalls = NativeAdapter(adapter=_Stalls(), settings=lambda _: None, endpoint=lambda _: None)
    monkeypatch.setitem(NATIVE_ADAPTERS, "stalls", stalls)

    before = await snapshot(project)
    with pytest.raises(AdapterRunError, match=r"^the stalls adapter run timed out after 0\.05 s$"):
        await run_adapter(project, "stalls", E1, "acme", transport=replay())
    assert await snapshot(project) == before


class _Breaks:
    """An adapter with a bug: its run raises something other than `AdapterRunError`."""

    manifest = _Stalls.manifest

    async def run(self, context: RunContext[None]) -> AsyncIterator[ContractRecord]:
        yield self.manifest.header()
        raise ValueError("bad answer")


async def test_an_adapter_that_raises_unexpectedly_is_reported_as_a_failed_run(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    breaks = NativeAdapter(adapter=_Breaks(), settings=lambda _: None, endpoint=lambda _: None)
    monkeypatch.setitem(NATIVE_ADAPTERS, "stalls", breaks)

    before = await snapshot(project)
    with pytest.raises(AdapterRunError, match=r"^the stalls adapter run failed: bad answer$"):
        await run_adapter(project, "stalls", E1, "acme", transport=replay())
    assert await snapshot(project) == before


async def test_an_adapter_bug_is_logged_with_its_traceback_but_not_the_proxys_credentials() -> None:
    class Leaks(_Breaks):
        @override
        async def run(self, context: RunContext[None]) -> AsyncIterator[ContractRecord]:
            yield self.manifest.header()
            raise ValueError("no route via socks5h://dns:pa55@127.0.0.1:9050")

    install_error_log()
    egress = Egress(profile="tor", proxy=AnyUrl("socks5h://dns:pa55@127.0.0.1:9050"))

    with pytest.raises(AdapterRunError):
        await _collect(Leaks(), cast(Any, None), Leaks.manifest, egress)

    log = error_log_path().read_text()
    assert "The stalls adapter run failed\nTraceback" in log
    assert "ValueError: no route via socks5h://***@127.0.0.1:9050" in log
    assert "pa55" not in log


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


TOR = '[egress.profiles.tor]\nurl = "socks5h://127.0.0.1:9050"\n'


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

    manifest = _Stalls.manifest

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


async def test_run_adapter_accepts_a_batch_of_entities_and_deduplicates(project: Path) -> None:
    from vante.schema import Entity
    from vante.store import AnalystInput

    async with await Store.open(project) as store, store.write() as tx:
        ev = await tx.record_evidence(AnalystInput(investigation="acme", description="extra"))
        e2 = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="www.example.com"), evidence=ev
        )

    result = await run_adapter(project, "dns", [E1, e2.id, E1], "acme", transport=replay())

    assert [e.id for e in result.inputs] == [E1, e2.id]
    assert result.input.id == E1
    async with await Store.open(project) as store:
        evidence = await store.get_evidence(result.summary.evidence)
    assert isinstance(evidence.record, AdapterRun)
    assert str(E1) in evidence.record.command
    assert str(e2.id) in evidence.record.command


async def test_run_adapter_refuses_an_empty_entity_batch(project: Path) -> None:
    with pytest.raises(RunnerError, match="at least one"):
        await run_adapter(project, "dns", [], "acme", transport=replay())


async def test_run_adapter_refuses_batch_for_a_non_batch_adapter(project: Path) -> None:
    from vante.adapters.registry import Registry
    from vante.schema import Entity
    from vante.store import AnalystInput

    class SingleOnly:
        manifest = AdapterManifest(
            name="single",
            version="0.1",
            scope=AdapterScope.PASSIVE,
            accepts=frozenset({EntityType.DOMAIN}),
            produces=frozenset({EntityType.DOMAIN}),
            batch=False,
            proxy=True,
            required_keys=frozenset(),
            timeout=timedelta(seconds=5),
        )

        async def run(self, context: RunContext[None]) -> AsyncIterator[ContractRecord]:
            if False:
                yield  # pragma: no cover

    async with await Store.open(project) as store, store.write() as tx:
        ev = await tx.record_evidence(AnalystInput(investigation="acme", description="extra"))
        e2 = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="www.example.com"), evidence=ev
        )

    custom_registry = Registry(
        adapters={
            **NATIVE_ADAPTERS,
            "single": NativeAdapter(
                adapter=SingleOnly(), settings=lambda _c: None, endpoint=lambda _s: None
            ),
        }
    )
    with pytest.raises(RunnerError, match="batch"):
        await run_adapter(
            project,
            "single",
            [E1, e2.id],
            "acme",
            transport=replay(),
            registry=custom_registry,
        )


async def test_run_adapter_links_evidence_to_lead_and_refuses_lead_with_blackboard(
    project: Path,
) -> None:
    from vante.blackboard import Blackboard
    from vante.config import AutoApprovePolicy
    from vante.store import Actor

    async with await Store.open(project) as store:
        async with store.write() as tx:
            lead = await tx.create_lead(
                "acme",
                specialist="infra-mapper",
                subjects=[E1],
                rationale="seed",
                proposed_by=Actor.ANALYST,
            )

        result = await AdapterRunner(project=project, store=store, transport=replay()).run(
            AdapterRunRequest(adapter="dns", entities=(E1,), investigation="acme", lead=lead.id)
        )

        updated = await store.get_lead(lead.id)
        assert result.summary.evidence in updated.runs

        bb = Blackboard(specialists=(), policy=AutoApprovePolicy.OFF, max_depth=2)
        with pytest.raises(RunnerError, match="blackboard"):
            await AdapterRunner(
                project=project, store=store, transport=replay(), blackboard=bb
            ).run(
                AdapterRunRequest(adapter="dns", entities=(E1,), investigation="acme", lead=lead.id)
            )


async def test_standalone_run_enforces_investigation_scope(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_Stalls, "manifest", replace(_Stalls.manifest, scope=AdapterScope.ACTIVE))
    adapter = NativeAdapter(adapter=_Stalls(), settings=lambda _: None, endpoint=lambda _: None)
    monkeypatch.setitem(NATIVE_ADAPTERS, "stalls", adapter)
    assert "active scope" in await refused(project, "stalls", E1, "acme")


async def test_web_search_is_refused_without_a_search_instance(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "people")
    await new_investigation(project, "jane", ["email:jane@example.com"])

    assert await refused(project, "web-search", E1, "jane") == NO_SEARCH_INSTANCE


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
