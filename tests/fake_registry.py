"""The fixture registry, its variants and what its adapters print."""

import shutil
from pathlib import Path

from fake_containers import jsonl

from vante.adapters.registry import Registry, load_registry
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

REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"
DIGEST = "sha256:" + "ab" * 32
SUBFINDER_IMAGE = f"ghcr.io/jslaw42/vante-adapter-subfinder@{DIGEST}"
FORWARDER_IMAGE = "ghcr.io/jslaw42/vante-adapter-egress-forwarder@sha256:" + "1" * 64

E1 = VanteId.parse("e1")
HEADER = HeaderRecord(
    contract_version="1.1", adapter=AdapterInfo(name="subfinder", version="2.6.7")
)
WWW = EntityRecord(ref="www", type=EntityType.DOMAIN, value="www.example.com")
WWW_UNDER_E1 = RelationRecord(
    type=RelationType.SUBDOMAIN_OF, source=RefEndpoint(ref="www"), target=IdEndpoint(id=E1)
)
FOUND_WWW = jsonl(HEADER, WWW, WWW_UNDER_E1)
"""What the fixture registry's subfinder prints when it finds www.example.com under e1."""


KNOWN_ADAPTERS = (
    "companies-house, crtsh, dns, email-domain, gleif, gravatar, holehe, maigret, rdap, "
    "recherche-entreprises, shodan, subfinder, web-search, xposedornot"
)


def fixture_registry() -> Registry:
    return load_registry(
        adapters_dir=REGISTRY_FIXTURES / "adapters",
        lock=REGISTRY_FIXTURES / "images.lock",
    )


def pinned_registry() -> Registry:
    """The fixture registry without holehe, which images.lock doesn't pin, so it can't run."""
    registry = fixture_registry()
    adapters = {name: a for name, a in registry.adapters.items() if name != "holehe"}
    return Registry(adapters, registry.images)


def active_subfinder_registry(tmp_path: Path) -> Registry:
    """The fixture registry, but with subfinder active instead of passive."""
    adapters = shutil.copytree(REGISTRY_FIXTURES / "adapters", tmp_path / "active-adapters")
    manifest = adapters / "subfinder" / "manifest.toml"
    manifest.write_text(manifest.read_text().replace('scope = "passive"', 'scope = "active"'))
    return load_registry(adapters_dir=adapters, lock=REGISTRY_FIXTURES / "images.lock")


def adapters_with_terms(tmp_path: Path, name: str, terms: str) -> Path:
    """The fixture registry's adapters, but the manifest of `name` states its source's terms."""
    adapters = shutil.copytree(REGISTRY_FIXTURES / "adapters", tmp_path / "adapters")
    manifest = adapters / name / "manifest.toml"
    manifest.write_text(f'terms = "{terms}"\n' + manifest.read_text())
    return adapters


def adapters_with_holehe_keys(tmp_path: Path, required_keys: str) -> Path:
    """Keep the bundled specialists' manifests when changing holehe's required keys."""
    adapters = shutil.copytree(REGISTRY_FIXTURES / "adapters", tmp_path / "adapters")
    manifest = adapters / "holehe" / "manifest.toml"
    manifest.write_text(
        manifest.read_text().replace('required_keys = ["hibp"]', f"required_keys = {required_keys}")
    )
    return adapters
