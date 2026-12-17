"""Regenerate `src/vante/images.lock` with pinned digests and per-platform download sizes.

    update_images_lock.py <lock-path> <<< "$ADAPTERS"

Reads the `ADAPTERS` JSON array (`[{"name", "image", "tag"}, ...]`) from standard input,
keeps existing pins in `<lock-path>` whose `image:tag` is unchanged, resolves the rest
through `docker buildx imagetools inspect`, and computes each pinned digest's compressed
download size per published platform (`amd64`, `arm64`) from its OCI/Docker manifest list
(layers plus config blob, excluding attestation manifests).

Used by `.github/workflows/images.yml`; stdlib-only so it runs without extra packages.
"""

import json
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

PLATFORMS: tuple[str, ...] = ("amd64", "arm64")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def _non_negative_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label}: expected a non-negative integer, got {value!r}")
    return value


def _manifest_download_size(manifest: object, ref: str) -> int:
    if not isinstance(manifest, dict):
        raise ValueError(f"{ref}: expected a manifest JSON object")
    config = manifest.get("config")
    if not isinstance(config, dict):
        raise ValueError(f"{ref}: manifest has no config object")
    total = _non_negative_int(config.get("size"), f"{ref}: config.size")
    layers = manifest.get("layers")
    if not isinstance(layers, list) or not layers:
        raise ValueError(f"{ref}: manifest has no layers")
    for index, layer in enumerate(layers):
        if not isinstance(layer, dict):
            raise ValueError(f"{ref}: layers[{index}] is not an object")
        total += _non_negative_int(layer.get("size"), f"{ref}: layers[{index}].size")
    if total <= 0:
        raise ValueError(f"{ref}: download size must be positive, got {total}")
    return total


def _is_attestation(entry: Mapping[str, object]) -> bool:
    if entry.get("artifactType"):
        return True
    annotations = entry.get("annotations")
    return (
        isinstance(annotations, dict)
        and (annotations.get("vnd.docker.reference.type") == "attestation-manifest") is True
    )


def platform_sizes(
    repository: str,
    digest: str,
    inspect_raw: Callable[[str], str],
) -> dict[str, int]:
    """Compute compressed download sizes in bytes by platform for `repository@digest`."""
    index_ref = f"{repository}@{digest}"
    index = json.loads(inspect_raw(index_ref))
    if not isinstance(index, dict) or not isinstance(index.get("manifests"), list):
        raise ValueError(f"{index_ref}: expected a manifest list with a 'manifests' array")

    sizes: dict[str, int] = {}
    for entry in index["manifests"]:
        if not isinstance(entry, dict) or _is_attestation(entry):
            continue
        plat = entry.get("platform")
        if not isinstance(plat, dict) or plat.get("os") != "linux":
            continue
        arch = plat.get("architecture")
        if not isinstance(arch, str) or arch not in PLATFORMS:
            continue
        if arch in sizes:
            raise ValueError(f"{index_ref}: duplicate manifest for linux/{arch}")
        manifest_digest = entry.get("digest")
        if not isinstance(manifest_digest, str) or not _DIGEST.fullmatch(manifest_digest):
            raise ValueError(f"{index_ref}: invalid digest {manifest_digest!r} for linux/{arch}")
        manifest_ref = f"{repository}@{manifest_digest}"
        manifest = json.loads(inspect_raw(manifest_ref))
        sizes[arch] = _manifest_download_size(manifest, manifest_ref)

    if not sizes:
        raise ValueError(f"{index_ref}: no supported linux platform manifests found")
    return {arch: sizes[arch] for arch in PLATFORMS if arch in sizes}


def _header_before_images(existing_text: str) -> list[str]:
    header: list[str] = []
    for line in existing_text.splitlines():
        if line == "[images]":
            return header
        header.append(line)
    return header


def _existing_digest(
    existing_images: Mapping[str, object], name: str, image: str, tag: str
) -> str | None:
    pin = existing_images.get(name)
    prefix = f"{image}:{tag}@"
    if isinstance(pin, str) and pin.startswith(prefix):
        digest = pin.removeprefix(prefix)
        if _DIGEST.fullmatch(digest):
            return digest
    return None


def regenerate_lock(
    existing_text: str,
    adapters: Sequence[Mapping[str, str]],
    *,
    resolve_digest: Callable[[str, str], str],
    inspect_raw: Callable[[str], str],
) -> str:
    """Regenerate `images.lock` text with `[images]` and `[sizes.<name>]` tables."""
    existing_data = tomllib.loads(existing_text) if existing_text.strip() else {}
    raw_images = existing_data.get("images")
    existing_images: dict[str, object] = (
        {str(key): value for key, value in raw_images.items()}
        if isinstance(raw_images, dict)
        else {}
    )

    ordered = sorted(adapters, key=lambda entry: entry["name"])
    pin_lines: list[str] = []
    size_sections: list[list[str]] = []

    for adapter in ordered:
        name = adapter["name"]
        image = adapter["image"]
        tag = adapter["tag"]
        digest = _existing_digest(existing_images, name, image, tag)
        if digest is None:
            digest = resolve_digest(image, tag)
            if not _DIGEST.fullmatch(digest):
                raise ValueError(f"no digest for {image}:{tag}: got {digest!r}")
        pin_lines.append(f'{name} = "{image}:{tag}@{digest}"')
        sizes = platform_sizes(image, digest, inspect_raw)
        size_sections.append(
            [f"[sizes.{name}]", *(f"{arch} = {size}" for arch, size in sizes.items())]
        )

    lines = [*_header_before_images(existing_text), "[images]", *pin_lines]
    for section in size_sections:
        lines.append("")
        lines.extend(section)
    return "\n".join(lines) + "\n"


def _run_imagetools(args: list[str]) -> str:
    docker = shutil.which("docker")
    if docker is None:
        raise RuntimeError("docker executable not found on PATH")
    result = subprocess.run(  # noqa: S603 - fixed docker binary with validated args
        [docker, "buildx", "imagetools", "inspect", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def _docker_digest(image: str, tag: str) -> str:
    output = _run_imagetools([f"{image}:{tag}", "--format", "{{json .Manifest}}"])
    data = json.loads(output)
    digest = data.get("digest") if isinstance(data, dict) else None
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise ValueError(f"no digest for {image}:{tag}")
    return digest


def _docker_raw(image_ref: str) -> str:
    return _run_imagetools(["--raw", image_ref])


def main(
    argv: list[str],
    *,
    stdin_text: str | None = None,
    resolve_digest: Callable[[str, str], str] = _docker_digest,
    inspect_raw: Callable[[str], str] = _docker_raw,
) -> int:
    if len(argv) != 1:
        print("::error::usage: update_images_lock.py <lock-path>", file=sys.stderr)
        return 1
    lock_path = Path(argv[0])
    try:
        raw_adapters = sys.stdin.read() if stdin_text is None else stdin_text
        adapters = json.loads(raw_adapters)
        if not isinstance(adapters, list):
            raise ValueError("ADAPTERS input must be a JSON array")
        existing = lock_path.read_text(encoding="utf-8") if lock_path.exists() else ""
        updated = regenerate_lock(
            existing,
            adapters,
            resolve_digest=resolve_digest,
            inspect_raw=inspect_raw,
        )
        lock_path.write_text(updated, encoding="utf-8")
    except (
        ValueError,
        OSError,
        RuntimeError,
        subprocess.CalledProcessError,
        tomllib.TOMLDecodeError,
    ) as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
