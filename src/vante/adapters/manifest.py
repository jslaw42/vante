"""`manifest.toml`: how a container adapter describes itself in `adapters/<name>/` (ADR-0020).

    accepts = ["domain"]          # entity types, from the closed vocabulary
    produces = ["domain", "ip"]
    scope = "passive"             # or "active"
    batch = true                  # whether one run takes many input entities
    timeout = 300                 # seconds
    proxy = true                  # whether it can run behind a proxy egress profile
    required_keys = []            # API keys it needs, by their name in the global config
    hardening_exceptions = []     # optional; none are supported yet

    [resources]                   # default limits; config can override them
    memory = "512m"
    cpus = 1.5
    pids = 128
    tmpfs_size = "64m"

The adapter's name is its directory's name. The manifest has no `version`: that comes from the
image tag in `images.lock`, so the manifest alone isn't a full `AdapterManifest`. Every key is
required except `hardening_exceptions`, and unknown keys are errors.
"""

import re
import tomllib
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    Strict,
    ValidationError,
    field_validator,
)
from pydantic_core import ErrorDetails, PydanticCustomError

from vante.adapters.base import AdapterManifest, Resources, Scope
from vante.adapters.images import PinnedImage
from vante.schema import EntityType

MANIFEST_FILE = "manifest.toml"

_SIZE = re.compile(r"[1-9][0-9]*[bkmg]")


def _size(value: str) -> str:
    if not _SIZE.fullmatch(value):
        raise PydanticCustomError(
            "size",
            "{value!r} isn't a size such as '512m': digits, then b, k, m or g",
            {"value": value},
        )
    return value


_Size = Annotated[str, AfterValidator(_size)]
# Enums are matched by value, which strict mode would refuse for a plain string.
_EntityTypes = Annotated[list[Annotated[EntityType, Strict(False)]], Field(min_length=1)]


class ManifestError(Exception):
    """A container adapter's `manifest.toml` is missing a key, has an unknown one or a bad value."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _Resources(_Model):
    memory: _Size
    cpus: Annotated[float, Field(gt=0)]
    pids: Annotated[int, Field(gt=0)]
    tmpfs_size: _Size


class ManifestFile(_Model):
    """A validated `manifest.toml`."""

    accepts: _EntityTypes
    produces: _EntityTypes
    scope: Annotated[Scope, Strict(False)]
    batch: bool
    timeout: Annotated[int, Field(gt=0)]
    proxy: bool
    required_keys: list[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]]
    hardening_exceptions: list[str] = []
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
            image=image,
            resources=Resources(**self.resources.model_dump()),
        )


def read_manifest_file(path: Path) -> ManifestFile:
    """Read and validate the `manifest.toml` at `path`.

    Raises `ManifestError` naming the file and every key that is missing, unknown or invalid.
    """
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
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
