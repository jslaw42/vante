"""The container runner: a container adapter run through `run_adapter`, with a fake container CLI.

pytest never runs Docker (ADR-0020): `FakeContainerCli` records the argv and replays a canned
run. The fixture registry pins `subfinder` (version 2.6.7) and has `holehe` unpinned.
"""

import os
from pathlib import Path

import pytest
from fake_containers import FakeContainerCli, jsonl

from vante.adapters.registry import Registry, load_registry
from vante.project import init_project, new_investigation
from vante.runner import run_adapter
from vante.schema import (
    AdapterInfo,
    EntityRecord,
    EntityType,
    HeaderRecord,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    VanteId,
)
from vante.store import AdapterRun, Snapshot, Store

E1 = VanteId.parse("e1")
REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"
DIGEST = "sha256:" + "ab" * 32
IMAGE = f"ghcr.io/jslaw42/vante-adapter-subfinder@{DIGEST}"

HEADER = HeaderRecord(
    contract_version="1.1", adapter=AdapterInfo(name="subfinder", version="2.6.7")
)
WWW = EntityRecord(ref="www", type=EntityType.DOMAIN, value="www.example.com")
WWW_UNDER_INPUT = RelationRecord(
    type=RelationType.SUBDOMAIN_OF, source=RefEndpoint(ref="www"), target=IdEndpoint(id=E1)
)
FOUND_WWW = jsonl(HEADER, WWW, WWW_UNDER_INPUT)


@pytest.fixture(autouse=True)
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No real global config or developer `VANTE_*` variables."""
    for name in os.environ:
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


@pytest.fixture
async def project(tmp_path: Path) -> Path:
    directory = await init_project(tmp_path / "case")
    await new_investigation(directory, "acme", ["domain:example.com"])
    return directory


def registry() -> Registry:
    return load_registry(
        adapters_dir=REGISTRY_FIXTURES / "adapters", lock=REGISTRY_FIXTURES / "images.lock"
    )


async def snapshot(project: Path) -> Snapshot:
    async with await Store.open(project) as store:
        return await store.snapshot()


async def test_a_container_run_stores_its_records_on_evidence_with_the_image_digest(
    project: Path,
) -> None:
    containers = FakeContainerCli(stdout=FOUND_WWW)

    result = await run_adapter(
        project, "subfinder", E1, "acme", registry=registry(), containers=containers
    )

    assert [(e.type, e.value) for e in result.new_entities] == [
        (EntityType.DOMAIN, "www.example.com")
    ]
    async with await Store.open(project) as store:
        evidence = await store.get_evidence(result.summary.evidence)
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.adapter == "subfinder"
    assert evidence.record.adapter_version == "2.6.7"
    assert evidence.record.image_digest == DIGEST
    assert evidence.record.exit_status == 0
    assert evidence.record.egress == "direct"
    assert evidence.record.endpoint is None
