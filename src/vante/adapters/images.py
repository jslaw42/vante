"""`images.lock`: the image each container adapter runs, pinned by digest (ADR-0009, ADR-0020).

The lock is TOML with an `[images]` table and optional `[sizes.<name>]` tables, written by
`.github/workflows/images.yml`:

    [images]
    <name> = "<repository>:<TOOL_VERSION>-<tree>@sha256:<digest>"

    [sizes.<name>]
    amd64 = <bytes>
    arm64 = <bytes>

`<tree>` is 12 hex digits that identify the image's source: `adapters/<name>/` and, for an image
that takes it, `adapters/shared/` (ADR-0040). The adapter's version is the tag up to its last `-`.
Each `[sizes.<name>]` records the compressed download size in bytes per published platform (layers
plus config blob, excluding attestations).
Not every pinned image is an adapter: the egress forwarder is pinned here too but has no
manifest (ADR-0021).
"""

import platform
import re
import tomllib
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import override

from vante.errors import VanteError

ADAPTER_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
"""What an adapter or image name in `adapters/` may look like (adapters/AGENTS.md)."""

PLATFORMS: tuple[str, ...] = ("amd64", "arm64")
"""The image platforms `images.lock` records download sizes for."""

_MACHINE_TO_PLATFORM: Mapping[str, str] = {
    "x86_64": "amd64",
    "amd64": "amd64",
    "aarch64": "arm64",
    "arm64": "arm64",
}
_EMPTY_SIZES: Mapping[str, int] = MappingProxyType({})
_TOP_LEVEL_KEYS = frozenset({"images", "sizes"})

_PIN = re.compile(
    # Path segments are non-empty; a colon only as a registry port, in the first one.
    r"(?P<repository>(?:[a-z0-9.-]+(?::[0-9]+)?/)?[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*)"
    r":(?P<tag>[A-Za-z0-9_][A-Za-z0-9_.-]*-[0-9a-f]{12})"
    r"@(?P<digest>sha256:[0-9a-f]{64})"
)
_PIN_FORMAT = "<repository>:<TOOL_VERSION>-<tree>@sha256:<digest>"


class ImagesLockError(VanteError):
    """`images.lock` isn't in the format the images workflow writes."""


@dataclass(frozen=True, kw_only=True)
class PinnedImage:
    """An image as `images.lock` pins it: its tag for people, its digest for running it."""

    repository: str
    """For example `ghcr.io/jslaw42/vante-adapter-subfinder`."""
    tag: str
    """`<TOOL_VERSION>-<tree>`."""
    digest: str
    """`sha256:<hex>`, the only thing vante trusts about the image."""
    sizes: Mapping[str, int] = field(default=_EMPTY_SIZES, hash=False)
    """Compressed download size in bytes by platform (`amd64`, `arm64`), if `images.lock` has it."""

    def __post_init__(self) -> None:
        if not isinstance(self.sizes, MappingProxyType):
            object.__setattr__(self, "sizes", MappingProxyType(dict(self.sizes)))

    def size_for(self, platform_name: str) -> int | None:
        """The compressed download size in bytes for `platform_name`, or `None` if absent."""
        return self.sizes.get(platform_name)

    @property
    def version(self) -> str:
        """The wrapped tool's version: the tag up to its last `-`."""
        return self.tag.rpartition("-")[0]

    @property
    def by_digest(self) -> str:
        """The reference vante pulls and runs: `<repository>@sha256:<digest>`."""
        return f"{self.repository}@{self.digest}"

    @override
    def __str__(self) -> str:
        return f"{self.repository}:{self.tag}@{self.digest}"


def read_images_lock(path: Path) -> Mapping[str, PinnedImage]:
    """Every image `path` pins, by name.

    Raises `ImagesLockError` naming the file and the key when the lock isn't valid TOML, has
    keys other than `[images]` and optional `[sizes]`, pins an image in another format, or
    records an invalid size entry.
    """
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ImagesLockError(f"{path}:\n  - not valid TOML: {error}") from None
    problems = [f"{key}: unknown key" for key in data if key not in _TOP_LEVEL_KEYS]
    table = data.get("images")
    if not isinstance(table, dict):
        problems.append("images: missing table")
        table = {}
    pins = _read_pins(table, problems)
    sizes = _read_sizes(data["sizes"], table, problems) if "sizes" in data else {}
    if problems:
        lines = "\n".join(f"  - {problem}" for problem in sorted(problems))
        raise ImagesLockError(f"{path}:\n{lines}")
    return {
        name: PinnedImage(**fields, sizes=sizes.get(name, _EMPTY_SIZES))
        for name, fields in pins.items()
    }


def _read_pins(table: Mapping[str, object], problems: list[str]) -> dict[str, dict[str, str]]:
    """The parts of each valid pin in `[images]`, by image name. Adds what is wrong with the
    others to `problems`."""
    pins: dict[str, dict[str, str]] = {}
    for name, value in table.items():
        key = f"images.{name}"
        if not ADAPTER_NAME.fullmatch(name):
            problems.append(f"{key}: not a valid adapter name; names match {ADAPTER_NAME.pattern}")
        elif not isinstance(value, str):
            problems.append(f"{key}: expected a string like {_PIN_FORMAT!r}")
        elif (pin := _PIN.fullmatch(value)) is None:
            problems.append(f"{key}: expected {_PIN_FORMAT!r}, got {value!r}")
        else:
            pins[name] = pin.groupdict()
    return pins


def _read_sizes(
    table: object, pinned: Collection[str], problems: list[str]
) -> dict[str, dict[str, int]]:
    """The download sizes in `[sizes]`, by image name and platform. Adds an entry that isn't for
    a `pinned` image, or isn't valid, to `problems`."""
    if not isinstance(table, dict):
        problems.append("sizes: expected a table")
        return {}
    sizes: dict[str, dict[str, int]] = {}
    for name, entry in table.items():
        key = f"sizes.{name}"
        if name not in pinned:
            problems.append(f"{key}: not pinned in [images]")
        elif not isinstance(entry, dict):
            problems.append(f"{key}: expected a table")
        else:
            sizes[name] = _read_platform_sizes(key, entry, problems)
    return sizes


def _read_platform_sizes(
    key: str, entry: Mapping[str, object], problems: list[str]
) -> dict[str, int]:
    """One image's download size for each platform, from its table `key`."""
    sizes: dict[str, int] = {}
    for arch, size in entry.items():
        arch_key = f"{key}.{arch}"
        if arch not in PLATFORMS:
            expected = ", ".join(PLATFORMS)
            problems.append(f"{arch_key}: unknown platform; expected one of {expected}")
        elif isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            problems.append(f"{arch_key}: expected a positive integer, got {size!r}")
        else:
            sizes[arch] = size
    return sizes


def host_platform(machine: str | None = None) -> str | None:
    """The image platform (`amd64` or `arm64`) for `machine` (default: `platform.machine()`),
    or `None` when the host architecture isn't one vante publishes images for.
    """
    raw = platform.machine() if machine is None else machine
    return _MACHINE_TO_PLATFORM.get(raw.lower())


def download_size(image: PinnedImage, *, machine: str | None = None) -> int | None:
    """`image`'s compressed download size in bytes for the host's architecture, or `None` when
    the lock has no size for it or the host architecture isn't published.
    """
    arch = host_platform(machine)
    return None if arch is None else image.size_for(arch)
