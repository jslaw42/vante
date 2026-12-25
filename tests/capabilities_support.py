"""Registries, configs and specialists for the tests of specialist capabilities."""

from pathlib import Path

from fake_registry import (
    REGISTRY_FIXTURES,
    adapters_with_holehe_keys,
)
from pydantic import SecretStr

from vante.adapters.registry import Registry, load_registry
from vante.config import Config, EgressProfile, EgressSettings
from vante.schema import EntityType
from vante.specialists import (
    Specialist,
    bundled_specialists,
)


def registry_with_lock(tmp_path: Path, lock_text: str) -> Registry:
    lock = tmp_path / "images.lock"
    lock.write_text(lock_text, encoding="utf-8")
    return load_registry(adapters_dir=REGISTRY_FIXTURES / "adapters", lock=lock)


def pinned_holehe_registry(tmp_path: Path, *, required_keys: str = '["hibp"]') -> Registry:
    adapters_dir = adapters_with_holehe_keys(tmp_path, required_keys)
    repo = "ghcr.io/jslaw42/vante-adapter"
    lock = tmp_path / "images.lock"
    lock.write_text(
        "[images]\n"
        f'egress-forwarder = "{repo}-egress-forwarder:1.0.0-aaaaaaaaaaaa@sha256:{"11" * 32}"\n'
        f'subfinder = "{repo}-subfinder:2.6.7-0123456789ab@sha256:{"ab" * 32}"\n'
        f'holehe = "{repo}-holehe:1.61.0-bbbbbbbbbbbb@sha256:{"cd" * 32}"\n',
        encoding="utf-8",
    )
    return load_registry(adapters_dir=adapters_dir, lock=lock)


def proxied_config(
    *, pins: dict[str, str] | None = None, keys: dict[str, str] | None = None
) -> Config:
    return Config(
        egress=EgressSettings(
            profile="tor",
            profiles={"tor": EgressProfile(url="socks5h://127.0.0.1:9050")},
            adapters=pins or {},
        ),
        keys={k: SecretStr(v) for k, v in (keys or {}).items()},
    )


def make_specialist(name: str, accepts: set[EntityType], adapters: tuple[str, ...]) -> Specialist:
    return Specialist(
        name=name,
        description=f"{name} specialist",
        accepts=frozenset(accepts),
        adapters=adapters,
        prompt=f"Run {', '.join(adapters)} and report.",
    )


def mapper_catalog(registry: Registry) -> dict[str, Specialist]:
    return {"infra-mapper": bundled_specialists(registry)["infra-mapper"]}
