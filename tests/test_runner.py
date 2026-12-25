"""The native adapter runner: one adapter run against a stored entity, through ingest."""

from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, cast, override

import httpx2
import pytest
from adapter_runs import run_adapter
from fake_dns import RESOLVER, replay_fixtures
from fake_registry import E1, KNOWN_ADAPTERS, REGISTRY_FIXTURES
from pydantic import AnyUrl
from runner_support import Stalls, refused, replay, snapshot

import vante
from vante.adapters.base import AdapterManifest, AdapterRunError, AdapterScope, RunContext
from vante.adapters.registry import NATIVE_ADAPTERS, NativeAdapter, load_registry
from vante.adapters.run import AdapterRunRequest
from vante.adapters.web_search import NO_SEARCH_INSTANCE
from vante.egress import Egress
from vante.error_log import error_log_path, install_error_log
from vante.project import init_project, new_investigation
from vante.runner import AdapterRunner, RunnerError, _collect
from vante.schema import ContractRecord, EntityType, VanteId
from vante.store import AdapterRun, NewLead, Store

pytestmark = pytest.mark.usefixtures("keyed_resolver")


@pytest.fixture
def project(acme_project: Path) -> Path:
    return acme_project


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


async def test_a_run_that_outlasts_its_manifest_timeout_is_stopped_and_stores_nothing(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stalls = NativeAdapter(adapter=Stalls(), settings=lambda _: None, endpoint=lambda _: None)
    monkeypatch.setitem(NATIVE_ADAPTERS, "stalls", stalls)

    before = await snapshot(project)
    with pytest.raises(AdapterRunError, match=r"^the stalls adapter run timed out after 0\.05 s$"):
        await run_adapter(project, "stalls", E1, "acme", transport=replay())
    assert await snapshot(project) == before


class _Breaks:
    """An adapter with a bug: its run raises something other than `AdapterRunError`."""

    manifest = Stalls.manifest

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
                "acme", NewLead("infra-mapper", [E1], "seed", Actor.ANALYST)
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
    monkeypatch.setattr(Stalls, "manifest", replace(Stalls.manifest, scope=AdapterScope.ACTIVE))
    adapter = NativeAdapter(adapter=Stalls(), settings=lambda _: None, endpoint=lambda _: None)
    monkeypatch.setitem(NATIVE_ADAPTERS, "stalls", adapter)
    assert "active scope" in await refused(project, "stalls", E1, "acme")


async def test_web_search_is_refused_without_a_search_instance(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "people")
    await new_investigation(project, "jane", ["email:jane@example.com"])

    assert await refused(project, "web-search", E1, "jane") == NO_SEARCH_INSTANCE
