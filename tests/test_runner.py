"""The native adapter runner: one adapter run against a stored entity, through ingest."""

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from test_adapters_dns import RESOLVER, replay_fixtures

import vante
from vante.adapters.base import AdapterManifest, AdapterRunError, RunContext, Scope
from vante.adapters.registry import NATIVE_ADAPTERS, NativeAdapter, load_registry
from vante.project import init_project, new_investigation
from vante.runner import RunnerError, run_native_adapter
from vante.schema import ContractRecord, EntityType, VanteId
from vante.store import AdapterRun, Snapshot, Store

E1 = VanteId.parse("e1")


@pytest.fixture(autouse=True)
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No real global config or developer `VANTE_*` variables; the resolver is the fake one."""
    for name in os.environ:
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_DNS__RESOLVER", f"{RESOLVER}?key=s3cret")


@pytest.fixture
async def project(tmp_path: Path) -> Path:
    directory = await init_project(tmp_path / "case")
    await new_investigation(directory, "acme", ["domain:example.com"])
    return directory


def replay() -> httpx.MockTransport:
    return httpx.MockTransport(replay_fixtures)


async def snapshot(project: Path) -> Snapshot:
    async with await Store.open(project) as store:
        return await store.snapshot()


async def refused(project: Path, adapter: str, entity: VanteId, investigation: str) -> str:
    """Run what the runner must refuse; check nothing was stored and return the message."""
    before = await snapshot(project)
    with pytest.raises(RunnerError) as caught:
        await run_native_adapter(project, adapter, entity, investigation, transport=replay())
    assert await snapshot(project) == before
    return str(caught.value)


async def test_a_dns_run_stores_what_it_found_on_adapter_run_evidence(project: Path) -> None:
    result = await run_native_adapter(project, "dns", E1, "acme", transport=replay())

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

    def handler(request: httpx.Request) -> httpx.Response:
        user_agents.add(request.headers["user-agent"])
        return replay_fixtures(request)

    result = await run_native_adapter(
        project, "dns", E1, "acme", transport=httpx.MockTransport(handler)
    )

    assert result.summary.new_entities
    assert user_agents == {f"vante/{vante.__version__}"}


async def test_an_unknown_adapter_is_refused_naming_the_known_ones(project: Path) -> None:
    message = await refused(project, "whois", E1, "acme")

    assert message == "no adapter named 'whois'; known adapters: dns"


REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"


async def refused_with_fixture_registry(project: Path, adapter: str) -> str:
    """Run `adapter` from the fixture registry, which the runner must refuse; the message."""
    registry = load_registry(
        adapters_dir=REGISTRY_FIXTURES / "adapters", lock=REGISTRY_FIXTURES / "images.lock"
    )
    before = await snapshot(project)
    with pytest.raises(RunnerError) as caught:
        await run_native_adapter(
            project, adapter, E1, "acme", transport=replay(), registry=registry
        )
    assert await snapshot(project) == before
    return str(caught.value)


async def test_a_pinned_container_adapter_is_refused_as_not_runnable_yet(project: Path) -> None:
    message = await refused_with_fixture_registry(project, "subfinder")

    assert message == "subfinder is a container adapter, and vante can't run those yet"


async def test_an_unpinned_container_adapter_is_refused_as_not_runnable(project: Path) -> None:
    message = await refused_with_fixture_registry(project, "holehe")

    assert message == (
        "holehe is a container adapter, but images.lock pins no image for it, so it can't run"
    )


async def test_the_fixture_registry_still_runs_native_adapters(project: Path) -> None:
    registry = load_registry(
        adapters_dir=REGISTRY_FIXTURES / "adapters", lock=REGISTRY_FIXTURES / "images.lock"
    )

    result = await run_native_adapter(
        project, "dns", E1, "acme", transport=replay(), registry=registry
    )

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
    def no_requests(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected request to {request.url}")

    before = await snapshot(project)
    with pytest.raises(RunnerError, match=r"^no investigation named 'other'$"):
        await run_native_adapter(
            project, "dns", E1, "other", transport=httpx.MockTransport(no_requests)
        )
    assert await snapshot(project) == before


async def test_a_failed_adapter_run_stores_nothing(project: Path) -> None:
    def unavailable(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    before = await snapshot(project)
    with pytest.raises(AdapterRunError, match="503"):
        await run_native_adapter(
            project, "dns", E1, "acme", transport=httpx.MockTransport(unavailable)
        )
    assert await snapshot(project) == before


async def test_the_resolver_comes_from_the_projects_config(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VANTE_DNS__RESOLVER")
    (project / "vante.toml").write_text(f'[dns]\nresolver = "{RESOLVER}"\n', encoding="utf-8")

    result = await run_native_adapter(project, "dns", E1, "acme", transport=replay())

    async with await Store.open(project) as store:
        evidence = await store.get_evidence(result.summary.evidence)
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.endpoint == RESOLVER


async def test_running_again_merges_into_what_the_first_run_found(project: Path) -> None:
    first = await run_native_adapter(project, "dns", E1, "acme", transport=replay())

    second = await run_native_adapter(project, "dns", E1, "acme", transport=replay())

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
        scope=Scope.PASSIVE,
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
        await run_native_adapter(project, "stalls", E1, "acme", transport=replay())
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
        await run_native_adapter(project, "stalls", E1, "acme", transport=replay())
    assert await snapshot(project) == before


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "http_proxy", "ALL_PROXY"])
async def test_a_proxy_in_the_environment_is_refused_rather_than_bypassed(
    project: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    # vante has no egress setting yet; going direct behind the analyst's back would
    # expose their address, so the run refuses instead.
    monkeypatch.setenv(name, "http://proxy.example:3128")

    message = await refused(project, "dns", E1, "acme")

    assert name in message
    assert "direct" in message


async def test_a_run_under_a_proxy_profile_is_refused_until_proxied_runs_exist(
    project: Path, tmp_path: Path
) -> None:
    # A configured proxy must never be silently bypassed (ADR-0021): refuse, don't go direct.
    config = tmp_path / "xdg" / "vante" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        '[egress]\nprofile = "tor"\n[egress.profiles.tor]\nurl = "socks5h://127.0.0.1:9050"\n'
    )
    before = await snapshot(project)

    message = await refused(project, "dns", E1, "acme")

    assert "egress profile tor" in message
    assert "can't send adapter traffic through a proxy yet" in message
    assert await snapshot(project) == before
