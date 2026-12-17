"""`images.lock`: the image each container adapter runs, pinned by digest (ADR-0009, ADR-0020).

The lock is TOML with one `[images]` table, written by `.github/workflows/images.yml`:

    [images]
    <name> = "<repository>:<TOOL_VERSION>-<tree>@sha256:<digest>"

`<tree>` is the first 12 hex digits of the git tree hash of `adapters/<name>/`, so the
adapter's version is the tag up to its last `-`. Not every pinned image is an adapter: the
egress forwarder is pinned here too but has no manifest (ADR-0021).
"""

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import override

ADAPTER_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
"""What an adapter or image name in `adapters/` may look like (adapters/AGENTS.md)."""

_PIN = re.compile(
    # Path segments are non-empty; a colon only as a registry port, in the first one.
    r"(?P<repository>(?:[a-z0-9.-]+(?::[0-9]+)?/)?[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*)"
    r":(?P<tag>[A-Za-z0-9_][A-Za-z0-9_.-]*-[0-9a-f]{12})"
    r"@(?P<digest>sha256:[0-9a-f]{64})"
)
_PIN_FORMAT = "<repository>:<TOOL_VERSION>-<tree>@sha256:<digest>"


class ImagesLockError(Exception):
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
    keys other than `[images]`, or pins an image in another format.
    """
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ImagesLockError(f"{path}:\n  - not valid TOML: {error}") from None
    problems = [f"{key}: unknown key" for key in data if key != "images"]
    table = data.get("images")
    images: dict[str, PinnedImage] = {}
    if not isinstance(table, dict):
        problems.append("images: missing table")
        table = {}
    for name, value in table.items():
        key = f"images.{name}"
        if not ADAPTER_NAME.fullmatch(name):
            problems.append(f"{key}: not a valid adapter name; names match {ADAPTER_NAME.pattern}")
        elif not isinstance(value, str):
            problems.append(f"{key}: expected a string like {_PIN_FORMAT!r}")
        elif (pin := _PIN.fullmatch(value)) is None:
            problems.append(f"{key}: expected {_PIN_FORMAT!r}, got {value!r}")
        else:
            images[name] = PinnedImage(**pin.groupdict())
    if problems:
        lines = "\n".join(f"  - {problem}" for problem in sorted(problems))
        raise ImagesLockError(f"{path}:\n{lines}")
    return images
