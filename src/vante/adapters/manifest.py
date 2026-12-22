"""`manifest.toml`: how a container adapter describes itself in `adapters/<name>/` (ADR-0020).

    accepts = ["domain"]          # entity types, from the closed vocabulary
    produces = ["domain", "ip"]
    scope = "passive"             # "active", or "per-host": active on a subject host's URL
    batch = true                  # whether one run takes many input entities
    timeout = 300                 # seconds
    proxy = true                  # whether it can run behind a proxy egress profile
    required_keys = []            # API keys it needs, by their name in the global config
    snapshot_attributes = []      # optional; attributes a later run replaces (ADR-0039)
    settings = ["max_results"]    # optional; keys of its own config section it receives
    hardening_exceptions = []     # optional; none are supported yet
    terms = "No commercial use."  # optional; the source's terms of use, on one line

    [resources]                   # default limits; config can override them
    memory = "512m"
    cpus = 1.5
    pids = 128
    tmpfs_size = "64m"

The adapter's name is its directory's name. The manifest has no `version`: that comes from the
image tag in `images.lock`, so the manifest alone isn't a full `AdapterManifest`. Every key is
required except the ones marked optional, and unknown keys are errors.
What `settings` may name is checked against the config when the registry loads: see
`vante.adapters.settings`.
"""

import tomllib
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    Strict,
    ValidationError,
    field_validator,
)
from pydantic_core import ErrorDetails, PydanticCustomError

from vante.adapters.base import AdapterManifest, Resources
from vante.adapters.images import PinnedImage
from vante.config import MAX_TIMEOUT, ByteSize, Cpus, KeyName
from vante.errors import VanteError
from vante.schema import AdapterScope, EntityType

MANIFEST_FILE = "manifest.toml"

# Enums are matched by value, which strict mode would refuse for a plain string.
_EntityTypes = Annotated[list[Annotated[EntityType, Strict(False)]], Field(min_length=1)]


class ManifestError(VanteError):
    """A container adapter's `manifest.toml` is missing a key, has an unknown one or a bad value."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _Resources(_Model):
    memory: ByteSize
    cpus: Cpus
    pids: Annotated[int, Field(gt=0)]
    tmpfs_size: ByteSize


class ManifestFile(_Model):
    """A validated `manifest.toml`."""

    accepts: _EntityTypes
    produces: _EntityTypes
    scope: Annotated[AdapterScope, Strict(False)]
    batch: bool
    timeout: Annotated[int, Field(gt=0, le=MAX_TIMEOUT.total_seconds())]
    proxy: bool
    required_keys: list[KeyName]
    snapshot_attributes: list[Annotated[str, Field(pattern=r"\S")]] = []
    settings: list[str] = []
    hardening_exceptions: list[str] = []
    # No line breaks or other control characters: `vante tools info` prints it on one line.
    terms: Annotated[str, Field(pattern=r"^[^\s\p{C}]\P{C}*$")] | None = None
    resources: _Resources

    @field_validator("hardening_exceptions")
    @classmethod
    def _none_yet(cls, exceptions: list[str]) -> list[str]:
        if exceptions:
            raise PydanticCustomError(
                "hardening_exception", "vante supports no hardening exceptions yet"
            )
        return exceptions

    def adapter_manifest(self, name: str, image: PinnedImage) -> AdapterManifest:
        """The full manifest of the adapter `name`, whose version comes from `image`'s tag."""
        return AdapterManifest(
            name=name,
            version=image.version,
            accepts=frozenset(self.accepts),
            produces=frozenset(self.produces),
            scope=self.scope,
            batch=self.batch,
            timeout=timedelta(seconds=self.timeout),
            proxy=self.proxy,
            required_keys=frozenset(self.required_keys),
            snapshot_attributes=frozenset(self.snapshot_attributes),
            settings=tuple(self.settings),
            image=image,
            resources=Resources(**self.resources.model_dump()),
            terms=self.terms,
        )


def read_manifest_file(path: Path) -> ManifestFile:
    """Read and validate the `manifest.toml` at `path`.

    Raises `ManifestError` naming the file and every key that is missing, unknown or invalid.
    """
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ManifestError(f"{path}:\n  - not valid TOML: {error}") from None
    try:
        return ManifestFile.model_validate(data)
    except ValidationError as error:
        lines = "\n".join(f"  - {_describe(e)}" for e in error.errors())
        raise ManifestError(f"{path}:\n{lines}") from None


def _describe(error: ErrorDetails) -> str:
    key = _key(error["loc"])
    match error["type"]:
        case "extra_forbidden":
            return f"{key}: unknown key"
        case "missing":
            return f"{key}: missing key"
        case "enum":
            expected = _ctx(error).get("expected", "")
            return f"{key}: {error['input']!r} isn't one of {expected}"
        case _:
            return f"{key}: {error['msg']}"


def _ctx(error: ErrorDetails) -> dict[str, Any]:
    return dict(error.get("ctx") or {})


def _key(loc: tuple[int | str, ...]) -> str:
    key = ""
    for part in loc:
        key += f"[{part}]" if isinstance(part, int) else f".{part}" if key else part
    return key
