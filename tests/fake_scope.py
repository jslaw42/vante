"""A fake per-host manifest using the fixture registry's pinned container."""

from pathlib import Path

from vante.adapters.registry import Registry, load_registry
from vante.schema import EntityType
from vante.specialists import Specialist

REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"


def per_host_reader(tmp_path: Path) -> tuple[Registry, Specialist]:
    adapters = tmp_path / "adapters"
    (adapters / "subfinder").mkdir(parents=True)
    manifest = (REGISTRY_FIXTURES / "adapters/subfinder/manifest.toml").read_text()
    (adapters / "subfinder/manifest.toml").write_text(
        manifest.replace('["domain"]', '["url"]').replace('"passive"', '"per-host"')
    )
    registry = load_registry(adapters_dir=adapters, lock=REGISTRY_FIXTURES / "images.lock")
    reader = Specialist(
        name="reader",
        description="Read pages",
        accepts=frozenset({EntityType.URL}),
        adapters=("subfinder",),
        prompt="Read pages.",
    )
    return registry, reader
