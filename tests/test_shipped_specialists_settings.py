"""The shipped specialists with a setting, an image or the runtime missing, and under a proxy.

Model replies are scripted and the adapters are fake: an `httpx2.MockTransport` stands in for
every source a native adapter asks, and a fake container CLI for every adapter image.
pytest-socket blocks the network, so a call that slips past a fake fails loudly instead of
leaving the machine.
"""

import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from adapter_runs import run_adapter
from config_support import global_config
from end_to_end_support import IMAGES, LeadModel, SpecialistModel, World, asked_with, session
from fake_llm import models
from fake_proxy import FakeProxy
from shipped_sources import ACME_IP, EMAIL, NEWS, image_of, image_output, sources

from vante.adapters.base import RunnerError
from vante.config import load_config
from vante.doctor import EffectiveConfig, Machine, Status, diagnose
from vante.project import INVESTIGATIONS_DIR, init_project, new_investigation
from vante.schema import EntityType
from vante.store import AdapterRun, Store

pytestmark = pytest.mark.usefixtures("shipped_environment")

NOT_PULLED = "(not pulled yet; analyst will be asked)"


def enabled_specialists(prompt: str) -> dict[str, str]:
    """The lead agent's "Enabled specialists" section: each specialist's adapters by name."""
    section = prompt.split("## Enabled specialists\n")[1].split("\n\n")[0]
    return dict(re.findall(r"^- ([a-z-]+): .*; adapters: (.*)\]$", section, re.M))


def without_key(monkeypatch: pytest.MonkeyPatch, world: World) -> None:
    monkeypatch.delenv("VANTE_KEYS__COMPANIES_HOUSE")


def without_search_url(monkeypatch: pytest.MonkeyPatch, world: World) -> None:
    monkeypatch.delenv("VANTE_SEARCH__URL")


def without_image(monkeypatch: pytest.MonkeyPatch, world: World) -> None:
    world.containers.missing_images = {world.registry.images["user-scanner"].by_digest}


def without_runtime(monkeypatch: pytest.MonkeyPatch, world: World) -> None:
    world.containers.not_installed = True


@dataclass(frozen=True)
class Removal:
    """One thing taken away, and what is then said about it."""

    name: str
    remove: Callable[[pytest.MonkeyPatch, World], None]
    told: dict[str, str]
    """What the lead agent is told each enabled specialist can run."""
    adapter: tuple[str, str]
    """An adapter it affects, and what `vante doctor` says about that adapter."""
    disabled: tuple[str, ...] = ()


ALL_ADAPTERS = {
    "email-recon": "user-scanner, email-domain, web-search, xposedornot, gravatar",
    "infra-mapper": "dns, subfinder, crtsh, rdap, shodan",
    "org-profiler": "gleif, companies-house, recherche-entreprises, web-search",
    "page-reader": "archive-page, fetch-page",
    "person-profiler": "companies-house, recherche-entreprises",
    "username-hunter": "maigret, web-search",
}

REMOVALS = [
    Removal(
        "key",
        without_key,
        ALL_ADAPTERS
        | {
            "org-profiler": "gleif, recherche-entreprises, web-search",
            "person-profiler": "recherche-entreprises",
        },
        ("companies-house", "it needs the companies_house key"),
    ),
    Removal(
        "search URL",
        without_search_url,
        ALL_ADAPTERS
        | {
            "email-recon": "user-scanner, email-domain, xposedornot, gravatar",
            "org-profiler": "gleif, companies-house, recherche-entreprises",
            "username-hunter": "maigret",
        },
        ("web-search", "web-search needs a search instance"),
    ),
    Removal(
        "image",
        without_image,
        ALL_ADAPTERS
        | {
            "email-recon": (
                f"user-scanner {NOT_PULLED}, email-domain, web-search, xposedornot, gravatar"
            ),
        },
        ("user-scanner", "its image isn't pulled; run `vante tools pull user-scanner`"),
    ),
    Removal(
        "container runtime",
        without_runtime,
        {
            "email-recon": "email-domain, web-search, xposedornot, gravatar",
            "infra-mapper": "dns, crtsh, rdap, shodan",
            "org-profiler": "gleif, companies-house, recherche-entreprises, web-search",
            "person-profiler": "companies-house, recherche-entreprises",
            "username-hunter": "web-search",
        },
        ("user-scanner", "the container CLI docker isn't usable"),
        disabled=("page-reader",),
    ),
]


@pytest.mark.parametrize("removal", REMOVALS, ids=lambda r: r.name)
async def test_removing_a_key_the_search_url_an_image_or_the_runtime_leaves_the_rest_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, removal: Removal
) -> None:
    """What `vante doctor`, the lead agent and the session each say."""
    world = World.shipped(tmp_path, sources, image_output())
    removal.remove(monkeypatch, world)
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "acme", [f"email:{EMAIL}"])
    config = load_config(
        project_dir=project, investigation_dir=project / INVESTIGATIONS_DIR / "acme"
    )

    machine = Machine(containers=world.containers)
    effective = EffectiveConfig(config=config, project=project)
    report = await diagnose(world.registry, machine, effective, specialists=world.specialists)
    doctor = {check.name: check.detail for check in report.specialists}
    told_by_doctor = {
        name: found[1]
        for name, detail in doctor.items()
        if (found := re.match(r"enabled \(adapters: (.*?)(?:; unavailable: .*)?\)$", detail))
    }
    assert told_by_doctor == {
        name: adapters.replace(NOT_PULLED, "(not pulled)")
        for name, adapters in removal.told.items()
    }
    for name in removal.disabled:
        assert doctor[name].startswith("disabled, proposes nothing: "), doctor[name]
    adapter, detail = removal.adapter
    [check] = [check for check in report.adapters if check.name == adapter]
    assert detail in check.detail
    assert check.status is not Status.OK

    lead_agent = LeadModel(script=[])
    models(monkeypatch, SpecialistModel.of(world.specialists), lead_agent)
    out = await session(project, "acme", world, "/status\nWhat can you run?\n", ("• Noted.", ""))
    asked = asked_with(lead_agent, "What can you run?")
    assert enabled_specialists(str(asked.messages[0].content)) == removal.told
    disabled = re.findall(r"Disabled specialists?: ([a-z-]+)", out)
    assert disabled == list(removal.disabled)
    assert not world.containers.runs


PROXY = "socks5h://proxy.example:1080"
SEEDS = {
    EntityType.EMAIL: f"email:{EMAIL}",
    EntityType.DOMAIN: "domain:acme.com",
    EntityType.USERNAME: "username:jane",
    EntityType.URL: f"url:{NEWS}",
    EntityType.ORGANIZATION: "organization:Acme Corp",
    EntityType.IP: f"ip:{ACME_IP}",
}
REACHED = {
    "dns": {"doh.example"},
    "crtsh": {"crt.sh"},
    "rdap": {"data.iana.org", "rdap.verisign.com"},
    "shodan": {"internetdb.shodan.io"},
    "web-search": {"search.example"},
    "gleif": {"api.gleif.org"},
    "gravatar": {"api.gravatar.com"},
    "xposedornot": {"api.xposedornot.com"},
    "companies-house": {"api.company-information.service.gov.uk"},
    "recherche-entreprises": {"recherche-entreprises.api.gouv.fr"},
    "email-domain": set(),  # It needs no network, so it has no egress either.
}


async def test_each_adapter_runs_under_a_proxy_profile_or_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every adapter vante ships behind a SOCKS proxy, then two routes vante refuses."""
    monkeypatch.setattr(sys, "platform", "darwin")  # The forwarder's setup differs on Linux.
    global_config(
        tmp_path, f'[egress]\nprofile = "corp"\n[egress.profiles.corp]\nurl = "{PROXY}"\n'
    )
    world = World.shipped(tmp_path, sources, image_output())
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "acme", list(SEEDS.values()))
    async with await Store.open(project) as store:
        seeds = {entity.type: entity.id for entity in await store.seeds("acme")}

    ran: set[str] = set()
    for adapter in world.registry:
        subject = seeds[next(t for t in SEEDS if t in adapter.accepts)]
        proxy = FakeProxy(sources)
        runs_before = len(world.containers.runs)
        result = await run_adapter(
            project,
            adapter.name,
            subject,
            "acme",
            network=proxy,
            registry=world.registry,
            containers=world.containers,
        )
        async with await Store.open(project) as store:
            evidence = (await store.get_evidence(result.summary.evidence)).record
        assert isinstance(evidence, AdapterRun)
        if adapter.name in REACHED:
            assert {tunnel.host for tunnel in proxy.tunnels} == REACHED[adapter.name]
            assert evidence.egress == (
                "none" if adapter.name == "email-domain" else "corp (socks5h)"
            )
        else:
            [container] = world.containers.runs[runs_before:]
            assert image_of(container) == adapter.name
            assert set(container.env) == {"ADAPTER_PROXY"}
            assert proxy.tunnels == []  # The egress forwarder relays it, not vante.
            assert evidence.egress == "corp (socks5h)"
        ran.add(adapter.name)
    assert ran == set(REACHED) | {n for n in IMAGES if n != "egress-forwarder"}
    forwarders = [c for c in world.containers.calls if c.args[:2] == ("run", "-d")]
    assert len(forwarders) == len(ran - set(REACHED))

    # A search instance on the loopback can't be reached through the proxy...
    monkeypatch.setenv("VANTE_SEARCH__URL", "http://127.0.0.1:8888/")
    proxy = FakeProxy(sources)
    with pytest.raises(RunnerError, match=r"pin it to direct: \[egress\.adapters\] web-search"):
        await run_adapter(project, "web-search", seeds[EntityType.EMAIL], "acme", network=proxy)
    # ...and a container adapter can't use an https:// proxy yet.
    global_config(
        tmp_path,
        '[egress]\nprofile = "tls"\n[egress.profiles.tls]\nurl = "https://proxy.example"\n',
    )
    runs = len(world.containers.runs)
    with pytest.raises(RunnerError, match="https:// proxy"):
        await run_adapter(
            project,
            "maigret",
            seeds[EntityType.USERNAME],
            "acme",
            registry=world.registry,
            containers=world.containers,
        )
    assert len(world.containers.runs) == runs
