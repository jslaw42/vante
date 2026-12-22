"""Registry variants shared by lead and session tests."""

import shutil
from pathlib import Path

from vante.adapters.registry import Registry, load_registry

FIXTURES = Path(__file__).parent / "fixtures" / "registry"


KNOWN_ADAPTERS = (
    "companies-house, crtsh, dns, email-domain, gleif, gravatar, holehe, maigret, rdap, "
    "recherche-entreprises, shodan, subfinder, web-search, xposedornot"
)


def active_subfinder_registry(tmp_path: Path) -> Registry:
    """The fixture registry, but with subfinder active instead of passive."""
    adapters = shutil.copytree(FIXTURES / "adapters", tmp_path / "active-adapters")
    manifest = adapters / "subfinder" / "manifest.toml"
    manifest.write_text(manifest.read_text().replace('scope = "passive"', 'scope = "active"'))
    return load_registry(adapters_dir=adapters, lock=FIXTURES / "images.lock")


def adapters_with_terms(tmp_path: Path, name: str, terms: str) -> Path:
    """The fixture registry's adapters, but the manifest of `name` states its source's terms."""
    adapters = shutil.copytree(FIXTURES / "adapters", tmp_path / "adapters")
    manifest = adapters / name / "manifest.toml"
    manifest.write_text(f'terms = "{terms}"\n' + manifest.read_text())
    return adapters


def adapters_with_holehe_keys(tmp_path: Path, required_keys: str) -> Path:
    """Keep the bundled specialists' manifests when changing holehe's required keys."""
    adapters = shutil.copytree(FIXTURES / "adapters", tmp_path / "adapters")
    manifest = adapters / "holehe" / "manifest.toml"
    manifest.write_text(
        manifest.read_text().replace('required_keys = ["hibp"]', f"required_keys = {required_keys}")
    )
    return adapters
