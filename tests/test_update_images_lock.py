"""Tests for `.github/scripts/update_images_lock.py` (lock regeneration and download sizes)."""

import importlib.util
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Protocol, cast

import pytest

from vante.adapters.images import read_images_lock

SCRIPT = Path(__file__).parents[1] / ".github" / "scripts" / "update_images_lock.py"

REPO = "ghcr.io/jslaw42/vante-adapter-subfinder"
INDEX_DIGEST = "sha256:" + "60" * 32
AMD64_MANIFEST_DIGEST = "sha256:" + "a1" * 32
ARM64_MANIFEST_DIGEST = "sha256:" + "b2" * 32
AMD64_ATTEST_DIGEST = "sha256:" + "c3" * 32
ARM64_ATTEST_DIGEST = "sha256:" + "d4" * 32

AMD64_MANIFEST_ENTRY = {
    "mediaType": "application/vnd.oci.image.manifest.v1+json",
    "digest": AMD64_MANIFEST_DIGEST,
    "size": 1682,
    "platform": {"architecture": "amd64", "os": "linux"},
}

# Recorded shape of `docker buildx imagetools inspect --raw` for a multi-platform
# BuildKit build with `platforms: linux/amd64,linux/arm64`, `provenance: mode=max`,
# and `sbom: true`.
RECORDED_INDEX = {
    "schemaVersion": 2,
    "mediaType": "application/vnd.oci.image.index.v1+json",
    "manifests": [
        AMD64_MANIFEST_ENTRY,
        {
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": ARM64_MANIFEST_DIGEST,
            "size": 1682,
            "platform": {"architecture": "arm64", "os": "linux"},
        },
        {
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": AMD64_ATTEST_DIGEST,
            "size": 566,
            "annotations": {
                "vnd.docker.reference.digest": AMD64_MANIFEST_DIGEST,
                "vnd.docker.reference.type": "attestation-manifest",
            },
            "platform": {"architecture": "unknown", "os": "unknown"},
        },
        {
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": ARM64_ATTEST_DIGEST,
            "size": 566,
            "annotations": {
                "vnd.docker.reference.digest": ARM64_MANIFEST_DIGEST,
                "vnd.docker.reference.type": "attestation-manifest",
            },
            "platform": {"architecture": "unknown", "os": "unknown"},
        },
    ],
}

RECORDED_AMD64_MANIFEST = {
    "schemaVersion": 2,
    "mediaType": "application/vnd.oci.image.manifest.v1+json",
    "config": {
        "mediaType": "application/vnd.oci.image.config.v1+json",
        "digest": "sha256:" + "11" * 32,
        "size": 4120,
    },
    "layers": [
        {
            "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
            "digest": "sha256:" + "12" * 32,
            "size": 12_000_000,
        },
        {
            "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
            "digest": "sha256:" + "13" * 32,
            "size": 19_453_160,
        },
    ],
}

RECORDED_ARM64_MANIFEST = {
    "schemaVersion": 2,
    "mediaType": "application/vnd.oci.image.manifest.v1+json",
    "config": {
        "mediaType": "application/vnd.oci.image.config.v1+json",
        "digest": "sha256:" + "21" * 32,
        "size": 4116,
    },
    "layers": [
        {
            "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
            "digest": "sha256:" + "22" * 32,
            "size": 11_500_000,
        },
        {
            "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
            "digest": "sha256:" + "23" * 32,
            "size": 18_380_300,
        },
    ],
}


class _UpdaterModule(Protocol):
    def platform_sizes(
        self,
        repository: str,
        digest: str,
        inspect_raw: Callable[[str], str],
    ) -> dict[str, int]: ...

    def regenerate_lock(
        self,
        existing_text: str,
        adapters: Sequence[Mapping[str, str]],
        *,
        resolve_digest: Callable[[str, str], str],
        inspect_raw: Callable[[str], str],
    ) -> str: ...

    def main(
        self,
        argv: list[str],
        *,
        stdin_text: str | None = None,
        resolve_digest: Callable[[str, str], str] = ...,
        inspect_raw: Callable[[str], str] = ...,
    ) -> int: ...


def _load_updater() -> _UpdaterModule:
    spec = importlib.util.spec_from_file_location("update_images_lock", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast(_UpdaterModule, module)


def _fake_inspector(documents: Mapping[str, object]) -> Callable[[str], str]:
    def inspect_raw(ref: str) -> str:
        if ref not in documents:
            raise AssertionError(f"unexpected inspect_raw({ref!r})")
        return json.dumps(documents[ref])

    return inspect_raw


def test_platform_sizes_sums_layers_and_config_excluding_attestations() -> None:
    updater = _load_updater()
    # Attestation digests are deliberately omitted from the fake inspector so
    # attempting to fetch them fails the test immediately.
    inspector = _fake_inspector(
        {
            f"{REPO}@{INDEX_DIGEST}": RECORDED_INDEX,
            f"{REPO}@{AMD64_MANIFEST_DIGEST}": RECORDED_AMD64_MANIFEST,
            f"{REPO}@{ARM64_MANIFEST_DIGEST}": RECORDED_ARM64_MANIFEST,
        }
    )

    sizes = updater.platform_sizes(REPO, INDEX_DIGEST, inspector)

    assert sizes == {
        "amd64": 31_457_280,  # 4_120 + 12_000_000 + 19_453_160
        "arm64": 29_884_416,  # 4_116 + 11_500_000 + 18_380_300
    }


def test_platform_sizes_skips_attestation_even_if_it_declares_a_platform() -> None:
    updater = _load_updater()
    index = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [
            AMD64_MANIFEST_ENTRY,
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": AMD64_ATTEST_DIGEST,
                "size": 566,
                "annotations": {"vnd.docker.reference.type": "attestation-manifest"},
                "platform": {"architecture": "amd64", "os": "linux"},
            },
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "artifactType": "application/vnd.example.sbom+json",
                "digest": ARM64_ATTEST_DIGEST,
                "size": 999,
                "platform": {"architecture": "arm64", "os": "linux"},
            },
        ],
    }
    inspector = _fake_inspector(
        {
            f"{REPO}@{INDEX_DIGEST}": index,
            f"{REPO}@{AMD64_MANIFEST_DIGEST}": RECORDED_AMD64_MANIFEST,
        }
    )

    assert updater.platform_sizes(REPO, INDEX_DIGEST, inspector) == {"amd64": 31_457_280}


def test_platform_sizes_rejects_a_manifest_list_with_no_supported_platforms() -> None:
    updater = _load_updater()
    index = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.docker.distribution.manifest.list.v2+json",
        "manifests": [
            {
                "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
                "digest": AMD64_MANIFEST_DIGEST,
                "size": 500,
                "platform": {"architecture": "386", "os": "linux"},
            }
        ],
    }

    with pytest.raises(ValueError, match="no supported"):
        updater.platform_sizes(
            REPO, INDEX_DIGEST, _fake_inspector({f"{REPO}@{INDEX_DIGEST}": index})
        )


def test_regenerate_lock_keeps_unchanged_pins_computes_sizes_and_is_readable(
    tmp_path: Path,
) -> None:
    updater = _load_updater()
    forwarder_repo = "ghcr.io/jslaw42/vante-adapter-egress-forwarder"
    forwarder_digest = "sha256:" + "3a" * 32
    forwarder_amd64 = "sha256:" + "e1" * 32
    forwarder_arm64 = "sha256:" + "e2" * 32
    existing = (
        "# Adapter images pinned by digest.\n\n"
        "[images]\n"
        f'egress-forwarder = "{forwarder_repo}:1.0.0-dffe14bb578a@{forwarder_digest}"\n'
        'removed-adapter = "ghcr.io/jslaw42/vante-adapter-old:1.0.0-000000000000'
        f'@sha256:{"00" * 32}"\n'
    )
    adapters = [
        {"name": "subfinder", "image": REPO, "tag": "v2.17.0-17ffe24c82a7"},
        {"name": "egress-forwarder", "image": forwarder_repo, "tag": "1.0.0-dffe14bb578a"},
    ]
    resolved: list[tuple[str, str]] = []

    def resolve_digest(image: str, tag: str) -> str:
        resolved.append((image, tag))
        assert image == REPO
        assert tag == "v2.17.0-17ffe24c82a7"
        return INDEX_DIGEST

    inspector = _fake_inspector(
        {
            f"{REPO}@{INDEX_DIGEST}": RECORDED_INDEX,
            f"{REPO}@{AMD64_MANIFEST_DIGEST}": RECORDED_AMD64_MANIFEST,
            f"{REPO}@{ARM64_MANIFEST_DIGEST}": RECORDED_ARM64_MANIFEST,
            f"{forwarder_repo}@{forwarder_digest}": {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [
                    {
                        "digest": forwarder_amd64,
                        "size": 1000,
                        "platform": {"architecture": "amd64", "os": "linux"},
                    },
                    {
                        "digest": forwarder_arm64,
                        "size": 1000,
                        "platform": {"architecture": "arm64", "os": "linux", "variant": "v8"},
                    },
                ],
            },
            f"{forwarder_repo}@{forwarder_amd64}": {
                "config": {"size": 2000},
                "layers": [{"size": 12_000_000}],
            },
            f"{forwarder_repo}@{forwarder_arm64}": {
                "config": {"size": 2000},
                "layers": [{"size": 11_000_000}],
            },
        }
    )

    regenerated = updater.regenerate_lock(
        existing, adapters, resolve_digest=resolve_digest, inspect_raw=inspector
    )

    # Unchanged egress-forwarder wasn't re-resolved, only newly added subfinder was.
    assert resolved == [(REPO, "v2.17.0-17ffe24c82a7")]
    assert regenerated == (
        "# Adapter images pinned by digest.\n\n"
        "[images]\n"
        f'egress-forwarder = "{forwarder_repo}:1.0.0-dffe14bb578a@{forwarder_digest}"\n'
        f'subfinder = "{REPO}:v2.17.0-17ffe24c82a7@{INDEX_DIGEST}"\n\n'
        "[sizes.egress-forwarder]\n"
        "amd64 = 12002000\n"
        "arm64 = 11002000\n\n"
        "[sizes.subfinder]\n"
        "amd64 = 31457280\n"
        "arm64 = 29884416\n"
    )
    lock_path = tmp_path / "images.lock"
    lock_path.write_text(regenerated, encoding="utf-8")
    parsed = read_images_lock(lock_path)
    assert set(parsed) == {"egress-forwarder", "subfinder"}
    assert parsed["egress-forwarder"].size_for("amd64") == 12_002_000
    assert parsed["egress-forwarder"].size_for("arm64") == 11_002_000
    assert parsed["subfinder"].size_for("amd64") == 31_457_280
    assert parsed["subfinder"].size_for("arm64") == 29_884_416


def test_regenerate_lock_replaces_existing_sizes_without_duplicating_tables(
    tmp_path: Path,
) -> None:
    updater = _load_updater()
    existing = (
        "# Header\n\n"
        "[images]\n"
        f'subfinder = "{REPO}:v2.17.0-17ffe24c82a7@{INDEX_DIGEST}"\n\n'
        "[sizes.subfinder]\n"
        "amd64 = 1\n"
        "arm64 = 2\n\n"
        "[sizes.removed]\n"
        "amd64 = 3\n"
    )
    adapters = [{"name": "subfinder", "image": REPO, "tag": "v2.17.0-17ffe24c82a7"}]
    inspector = _fake_inspector(
        {
            f"{REPO}@{INDEX_DIGEST}": RECORDED_INDEX,
            f"{REPO}@{AMD64_MANIFEST_DIGEST}": RECORDED_AMD64_MANIFEST,
            f"{REPO}@{ARM64_MANIFEST_DIGEST}": RECORDED_ARM64_MANIFEST,
        }
    )

    lock_path = tmp_path / "images.lock"
    lock_path.write_text(existing, encoding="utf-8")
    exit_code = updater.main(
        [str(lock_path)],
        stdin_text=json.dumps(adapters),
        resolve_digest=lambda _i, _t: pytest.fail("should reuse existing digest"),
        inspect_raw=inspector,
    )

    assert exit_code == 0
    parsed = read_images_lock(lock_path)
    assert set(parsed) == {"subfinder"}
    assert parsed["subfinder"].size_for("amd64") == 31_457_280
    assert parsed["subfinder"].size_for("arm64") == 29_884_416
    assert "[sizes.removed]" not in lock_path.read_text(encoding="utf-8")


def test_platform_sizes_rejects_duplicate_architecture_manifests() -> None:
    updater = _load_updater()
    index = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [
            AMD64_MANIFEST_ENTRY,
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": ARM64_MANIFEST_DIGEST,
                "size": 1682,
                "platform": {"architecture": "amd64", "os": "linux"},
            },
        ],
    }
    inspector = _fake_inspector(
        {
            f"{REPO}@{INDEX_DIGEST}": index,
            f"{REPO}@{AMD64_MANIFEST_DIGEST}": RECORDED_AMD64_MANIFEST,
        }
    )

    with pytest.raises(ValueError, match="duplicate manifest for linux/amd64"):
        updater.platform_sizes(REPO, INDEX_DIGEST, inspector)


def test_main_returns_nonzero_on_invalid_input(tmp_path: Path) -> None:
    updater = _load_updater()
    lock_path = tmp_path / "images.lock"

    assert updater.main([str(lock_path)], stdin_text="not json") == 1
    assert updater.main([], stdin_text="[]") == 1
