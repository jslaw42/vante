"""What `vante tools` shows and does: adapters, their pinned images and their limits.

`list_tools` describes every adapter in the registry and whether its image is pulled,
`tool_info` describes one adapter in full, and `pull_plan` and `pull_image` pull pinned
images by digest. Pulling is the only thing in vante that touches an image registry
(ADR-0020): the container runner never pulls.
"""

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from vante.adapters.base import Resources, Scope
from vante.adapters.images import PinnedImage, download_size
from vante.adapters.registry import AdapterKind, ContainerAdapter, RegisteredAdapter, Registry
from vante.config import Config
from vante.container_runner import ContainerCli, Limits, override_limits
from vante.schema import EntityType


class Pulled(StrEnum):
    """Whether an adapter's image is present locally."""

    YES = "yes"
    NO = "no"
    BUILT_IN = "built in"
    """A native adapter has no image: it runs inside vante."""
    NOT_PINNED = "not pinned"
    """`images.lock` pins no image for the container adapter yet, so it can't run."""


@dataclass(frozen=True, kw_only=True)
class ToolRow:
    """One adapter in `vante tools list`."""

    name: str
    kind: AdapterKind
    scope: Scope
    accepts: tuple[EntityType, ...]
    produces: tuple[EntityType, ...]
    pulled: Pulled
    download_size: int | None
    """Compressed download size in bytes for the host's architecture, or `None` when none is
    known."""


async def list_tools(registry: Registry, cli: ContainerCli) -> list[ToolRow]:
    """Every adapter in `registry` in name order, with whether `cli` has its image."""
    rows: list[ToolRow] = []
    for adapter in registry:
        image = _image(adapter)
        rows.append(
            ToolRow(
                name=adapter.name,
                kind=adapter.kind,
                scope=_scope(adapter),
                accepts=_sorted(_accepts(adapter)),
                produces=_sorted(_produces(adapter)),
                pulled=await _pulled(adapter, cli),
                download_size=None if image is None else download_size(image),
            )
        )
    return rows


async def _pulled(adapter: RegisteredAdapter, cli: ContainerCli) -> Pulled:
    if not isinstance(adapter, ContainerAdapter):
        return Pulled.BUILT_IN
    image = _image(adapter)
    if image is None:
        return Pulled.NOT_PINNED
    return Pulled.YES if await cli.has_image(image.by_digest) else Pulled.NO


def _image(adapter: RegisteredAdapter) -> PinnedImage | None:
    return None if adapter.manifest is None else adapter.manifest.image


def _scope(adapter: RegisteredAdapter) -> Scope:
    if isinstance(adapter, ContainerAdapter):
        return adapter.manifest_file.scope
    return adapter.manifest.scope


def _accepts(adapter: RegisteredAdapter) -> Collection[EntityType]:
    if isinstance(adapter, ContainerAdapter):
        return adapter.manifest_file.accepts
    return adapter.manifest.accepts


def _produces(adapter: RegisteredAdapter) -> Collection[EntityType]:
    if isinstance(adapter, ContainerAdapter):
        return adapter.manifest_file.produces
    return adapter.manifest.produces


def _sorted(types: Collection[EntityType]) -> tuple[EntityType, ...]:
    return tuple(sorted(set(types)))


type SettingSource = Callable[[str], str | None]
"""Which config layer sets a dotted key, or `None` if none does (`vante.config.setting_source`)."""


@dataclass(frozen=True, kw_only=True)
class LimitSetting:
    """One limit a container adapter's runs get, and where it comes from."""

    name: str
    value: str
    """Written the way config takes it: ``512m``, ``1.5``, ``300 s``."""
    source: str | None
    """The config layer that sets it, or `None` for the manifest's default."""


@dataclass(frozen=True, kw_only=True)
class ToolInfo:
    """Everything `vante tools info` shows about one adapter."""

    name: str
    container: bool
    version: str | None
    """`None` for a container adapter whose image isn't pinned: only the tag says it."""
    scope: Scope
    accepts: tuple[EntityType, ...]
    produces: tuple[EntityType, ...]
    batch: bool
    proxy: bool
    required_keys: tuple[str, ...]
    timeout: timedelta
    image: PinnedImage | None
    download_size: int | None
    """Compressed download size in bytes for the host's architecture, or `None` when none is
    known."""
    egress: str
    """The egress profile its runs take here."""
    egress_pinned: bool
    """Whether that profile is the adapter's egress pin rather than the selected profile."""
    egress_source: str | None
    """The config layer that pins or selects the profile, or `None` for the default."""
    limits: tuple[LimitSetting, ...]
    """A container adapter's effective limits; none for a native adapter."""
    hardening_exceptions: tuple[str, ...]


def tool_info(registry: Registry, name: str, config: Config, source: SettingSource) -> ToolInfo:
    """Describe the adapter `name` under `config`; `UnknownAdapterError` if there is none."""
    adapter = registry.get(name)
    pin = config.egress.adapters.get(name)
    egress_key = f"egress.adapters.{name}" if pin is not None else "egress.profile"
    common = {
        "name": name,
        "scope": _scope(adapter),
        "accepts": _sorted(_accepts(adapter)),
        "produces": _sorted(_produces(adapter)),
        "egress": config.egress.profile if pin is None else pin,
        "egress_pinned": pin is not None,
        "egress_source": source(egress_key),
    }
    if not isinstance(adapter, ContainerAdapter):
        manifest = adapter.manifest
        return ToolInfo(
            **common,
            container=False,
            version=manifest.version,
            batch=manifest.batch,
            proxy=manifest.proxy,
            required_keys=tuple(sorted(manifest.required_keys)),
            timeout=manifest.timeout,
            image=None,
            download_size=None,
            limits=(),
            hardening_exceptions=(),
        )
    manifest_file = adapter.manifest_file
    defaults = Limits(
        resources=Resources(**manifest_file.resources.model_dump()),
        timeout=timedelta(seconds=manifest_file.timeout),
    )
    effective = override_limits(name, defaults, config)
    image = _image(adapter)
    return ToolInfo(
        **common,
        container=True,
        version=None if image is None else image.version,
        batch=manifest_file.batch,
        proxy=manifest_file.proxy,
        required_keys=tuple(sorted(manifest_file.required_keys)),
        timeout=effective.timeout,
        image=image,
        download_size=None if image is None else download_size(image),
        limits=_limit_settings(name, effective, source),
        hardening_exceptions=tuple(manifest_file.hardening_exceptions),
    )


def _limit_settings(name: str, limits: Limits, source: SettingSource) -> tuple[LimitSetting, ...]:
    resources = limits.resources
    values = {
        "memory": _byte_size(resources.memory),
        "cpus": f"{resources.cpus:g}",
        "pids": str(resources.pids),
        "tmpfs_size": _byte_size(resources.tmpfs_size),
        "timeout": f"{limits.timeout.total_seconds():g} s",
    }
    return tuple(
        LimitSetting(name=knob, value=value, source=source(f"adapters.{name}.limits.{knob}"))
        for knob, value in values.items()
    )


def _byte_size(size: int) -> str:
    """A size in bytes as config writes it, in the largest unit that is at least 1: ``1.5g``."""
    for unit, factor in (("g", 2**30), ("m", 2**20), ("k", 2**10)):
        if size >= factor:
            return f"{size / factor:g}{unit}"
    return f"{size}b"


class UnknownToolError(LookupError):
    """No adapter or pinned image has the name that was asked for."""


@dataclass(frozen=True, kw_only=True)
class PullPlan:
    """What `vante tools pull` does for the names it was given."""

    images: tuple[tuple[str, PinnedImage], ...]
    """The pinned images to pull, by name."""
    native: tuple[str, ...]
    """Native adapters that were named: they have no image to pull."""
    unpinned: tuple[str, ...]
    """Container adapters `images.lock` pins no image for yet."""


def pull_plan(registry: Registry, names: Sequence[str] = ()) -> PullPlan:
    """The images to pull for `names`, or every pinned image when no names are given.

    A name is an adapter's or a pinned image's, such as the egress forwarder's, which isn't
    an adapter. Without names, `unpinned` lists every container adapter that can't be pulled.
    Raises `UnknownToolError` for a name that is neither, before anything is pulled.
    """
    known = set(registry.adapters) | set(registry.images)
    unknown = [name for name in names if name not in known]
    if unknown:
        raise UnknownToolError(
            f"no adapter or image named {unknown[0]!r}; known: {', '.join(sorted(known))}"
        )
    chosen = list(dict.fromkeys(names)) if names else sorted(known)
    adapters = [registry.adapters[name] for name in chosen if name in registry.adapters]
    return PullPlan(
        images=tuple((name, registry.images[name]) for name in chosen if name in registry.images),
        native=tuple(a.name for a in adapters if not isinstance(a, ContainerAdapter) and names),
        unpinned=tuple(
            a.name for a in adapters if isinstance(a, ContainerAdapter) and a.manifest is None
        ),
    )


@dataclass(frozen=True, kw_only=True)
class PulledImage:
    """A pinned image that is now present locally."""

    size: int | None
    """Its size in bytes, as the container CLI reports it."""
    already_pulled: bool
    """Whether it was present before, so it wasn't pulled again."""


async def pull_image(
    cli: ContainerCli,
    image: PinnedImage,
    *,
    platform: str | None = None,
    pulling: Callable[[], None] = lambda: None,
    progress: Callable[[str], None] | None = None,
) -> PulledImage:
    """Pull `image` by digest for `platform` unless it is present already; `pulling` is
    called before a pull, and `progress` with each line of the container CLI's progress.

    The digest fixes the image's content, so an image that is present is never pulled again.
    Raises `PullError` when the pull fails.
    """
    size = await cli.image_size(image.by_digest)
    if size is not None:
        return PulledImage(size=size, already_pulled=True)
    pulling()
    await cli.pull(image.by_digest, platform=platform, progress=progress)
    return PulledImage(size=await cli.image_size(image.by_digest), already_pulled=False)


def format_size(size: int) -> str:
    """A size in bytes the way container CLIs show it, in SI units: ``42.1 MB``."""
    if size < 1000:
        return f"{size} B"
    power = 1
    while size / 1000**power >= 999.95 and power < len(_SI_UNITS):
        power += 1
    return f"{size / 1000**power:.1f} {_SI_UNITS[power - 1]}"


_SI_UNITS = ("kB", "MB", "GB", "TB")
