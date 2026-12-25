"""An adapter that needs keys, and the global config that holds a test's secrets."""

from pathlib import Path

import pytest

from vante.adapters.registry import Registry


def fake_container_registry(
    *,
    name: str = "leaky-tool",
    required_keys: frozenset[str] = frozenset({"shodan", "hibp"}),
) -> Registry:
    from datetime import timedelta

    from vante.adapters.base import AdapterManifest, AdapterScope, Resources
    from vante.adapters.images import PinnedImage
    from vante.adapters.manifest import ManifestFile
    from vante.adapters.registry import ContainerAdapter
    from vante.schema import EntityType

    image = PinnedImage(
        repository="ghcr.io/vante/leaky-tool",
        tag="0.1.0",
        digest="sha256:" + "a" * 64,
    )
    resources = Resources(
        memory=256 * 1024 * 1024,
        cpus=1.0,
        pids=64,
        tmpfs_size=32 * 1024 * 1024,
    )
    manifest = AdapterManifest(
        name=name,
        version="0.1.0",
        accepts=frozenset({EntityType.DOMAIN}),
        produces=frozenset({EntityType.DOMAIN, EntityType.DOCUMENT}),
        scope=AdapterScope.PASSIVE,
        batch=False,
        timeout=timedelta(seconds=30),
        proxy=True,
        required_keys=required_keys,
        image=image,
        resources=resources,
    )
    manifest_file = ManifestFile.model_validate(
        {
            "accepts": ["domain"],
            "produces": ["domain", "document"],
            "scope": "passive",
            "batch": False,
            "timeout": 30,
            "proxy": True,
            "required_keys": sorted(required_keys),
            "resources": {"memory": "256m", "cpus": 1.0, "pids": 64, "tmpfs_size": "32m"},
            "hardening_exceptions": [],
        }
    )
    return Registry(
        adapters={
            name: ContainerAdapter(name=name, manifest_file=manifest_file, manifest=manifest)
        },
        images={name: image},
    )


def isolated_global_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> Path:
    import os

    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    xdg = tmp_path / "xdg"
    config_file = xdg / "vante" / "config.toml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text(text, encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    return config_file
