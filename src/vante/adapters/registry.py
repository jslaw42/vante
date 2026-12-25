"""Every adapter vante knows, native and container, by name (ADR-0020).

Native adapters are built in. Container adapters are known from their `manifest.toml` in the
adapters directory, and their image and version from `images.lock`. A directory in the
adapters directory without a manifest, such as the egress forwarder's, is an image but not an
adapter: the registry keeps its pin apart. A container adapter that has a manifest but no pin is
known, but can't run.
"""

from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import product
from pathlib import Path
from typing import Any, ClassVar

from vante.adapters.base import Adapter, AdapterManifest
from vante.adapters.companies_house import (
    API_URL,
    KEY_NAME,
    CompaniesHouseAdapter,
    CompaniesHouseRunSettings,
)
from vante.adapters.crtsh import CRTSH_URL, CrtshAdapter
from vante.adapters.dns import DnsAdapter
from vante.adapters.email_domain import EmailDomainAdapter
from vante.adapters.gleif import LEI_RECORDS, GleifAdapter
from vante.adapters.gravatar import PROFILES, GravatarAdapter
from vante.adapters.images import ADAPTER_NAME, PinnedImage, read_images_lock
from vante.adapters.manifest import MANIFEST_FILE, ManifestError, ManifestFile, read_manifest_file
from vante.adapters.rdap import RdapAdapter, RdapRunSettings
from vante.adapters.recherche_entreprises import COMPANY_SEARCH, RechercheEntreprisesAdapter
from vante.adapters.settings import settings_problems
from vante.adapters.shodan import INTERNETDB, ShodanAdapter
from vante.adapters.web_search import WebSearchAdapter, WebSearchOptions, search_refusal
from vante.adapters.xposedornot import BREACH_ANALYTICS, XposedOrNotAdapter
from vante.config import (
    Config,
    CrtshSettings,
    DnsSettings,
    GleifSettings,
    RechercheEntreprisesSettings,
    user_cache_dir,
)
from vante.errors import VanteError
from vante.keys import adapter_key
from vante.schema import AdapterScope, EntityType


class AdapterKind(StrEnum):
    """How an adapter runs: inside vante, or as a tool in a container."""

    NATIVE = "native"
    CONTAINER = "container"


@dataclass(frozen=True, kw_only=True)
class NativeAdapter[S]:
    """A built-in native adapter and how the runner sets up a run of it.

    `S` is the adapter's settings type. `settings` picks them out of the
    effective config, and `endpoint` names the API a run with those settings
    queries, which goes into the adapter run's evidence (ingest redacts it).
    `config_refusal` says why the effective config leaves the adapter unable
    to run, such as web-search without a search instance, or `None` when it
    can run; the runner refuses such a run, and the doctor and capabilities
    report it.
    """

    kind: ClassVar[AdapterKind] = AdapterKind.NATIVE

    adapter: Adapter[S]
    settings: Callable[[Config], S]
    endpoint: Callable[[S], str | None]
    config_refusal: Callable[[Config], str | None] = field(default=lambda _config: None)

    @property
    def name(self) -> str:
        return self.adapter.manifest.name

    @property
    def manifest(self) -> AdapterManifest:
        return self.adapter.manifest

    @property
    def runnable(self) -> bool:
        return True

    @property
    def network(self) -> bool:
        """Whether a run sends network traffic; without, it takes no egress."""
        return self.manifest.network

    @property
    def scope(self) -> AdapterScope:
        return self.manifest.scope

    @property
    def accepts(self) -> Collection[EntityType]:
        return self.manifest.accepts

    @property
    def produces(self) -> Collection[EntityType]:
        return self.manifest.produces

    @property
    def snapshot_attributes(self) -> Collection[str]:
        return self.manifest.snapshot_attributes

    @property
    def required_keys(self) -> Collection[str]:
        return self.manifest.required_keys


@dataclass(frozen=True, kw_only=True)
class ContainerAdapter:
    """A container adapter as its manifest file and `images.lock` describe it."""

    kind: ClassVar[AdapterKind] = AdapterKind.CONTAINER

    name: str
    manifest_file: ManifestFile
    """What its `manifest.toml` says, so it can be described even before its image is pinned."""
    manifest: AdapterManifest | None
    """Its full manifest, or `None` while `images.lock` doesn't pin its image: then it can't
    run, because only the image tag says which version it is."""

    @property
    def runnable(self) -> bool:
        """Whether its image is pinned, so a run of it can start."""
        return self.manifest is not None

    @property
    def network(self) -> bool:
        """Always true: a container adapter's tool gets a network, if only its egress."""
        return True

    @property
    def scope(self) -> AdapterScope:
        """Its scope, from its manifest file, even before its image is pinned."""
        return self.manifest_file.scope

    @property
    def accepts(self) -> Collection[EntityType]:
        """The entity types it takes, from its manifest file, even before its image is pinned."""
        return self.manifest_file.accepts

    @property
    def produces(self) -> Collection[EntityType]:
        """The entity types it yields, from its manifest file, even before its image is pinned."""
        return self.manifest_file.produces

    @property
    def snapshot_attributes(self) -> Collection[str]:
        """The attributes a later run replaces, from its manifest file."""
        return self.manifest_file.snapshot_attributes

    @property
    def required_keys(self) -> Collection[str]:
        """The adapter keys it needs, from its manifest file, even before its image is pinned."""
        return self.manifest_file.required_keys


type RegisteredAdapter = NativeAdapter[Any] | ContainerAdapter


def _companies_house_settings(config: Config) -> CompaniesHouseRunSettings:
    return CompaniesHouseRunSettings(
        max_matches=config.companies_house.max_matches,
        max_people=config.companies_house.max_people,
        key=adapter_key(KEY_NAME, config),
    )


def _companies_house_endpoint(settings: CompaniesHouseRunSettings) -> str:
    return API_URL


def _crtsh_settings(config: Config) -> CrtshSettings:
    return config.crtsh


def _crtsh_endpoint(settings: CrtshSettings) -> str:
    return CRTSH_URL


def _dns_settings(config: Config) -> DnsSettings:
    return config.dns


def _dns_endpoint(settings: DnsSettings) -> str:
    return str(settings.resolver)


def _gleif_settings(config: Config) -> GleifSettings:
    return config.gleif


def _gleif_endpoint(settings: GleifSettings) -> str:
    return LEI_RECORDS


def _gravatar_endpoint(settings: None) -> str:
    return PROFILES


def _rdap_settings(config: Config) -> RdapRunSettings:
    return RdapRunSettings(user_cache_dir() / "rdap")


def _rdap_endpoint(settings: RdapRunSettings) -> None:
    # A batch may query several registries. Its endpoints.json artifact maps subjects to URLs.
    return None


def _recherche_entreprises_settings(config: Config) -> RechercheEntreprisesSettings:
    return config.recherche_entreprises


def _recherche_entreprises_endpoint(settings: RechercheEntreprisesSettings) -> str:
    return COMPANY_SEARCH


def _shodan_endpoint(settings: None) -> str:
    return INTERNETDB


def _no_settings(config: Config) -> None:
    return None


def _no_endpoint(settings: None) -> None:
    return None


def _web_search_endpoint(options: WebSearchOptions) -> str | None:
    return options.endpoint


def _xposedornot_endpoint(settings: None) -> str:
    return BREACH_ANALYTICS


NATIVE_ADAPTERS: Mapping[str, NativeAdapter[Any]] = {
    "companies-house": NativeAdapter(
        adapter=CompaniesHouseAdapter(),
        settings=_companies_house_settings,
        endpoint=_companies_house_endpoint,
    ),
    "crtsh": NativeAdapter(
        adapter=CrtshAdapter(), settings=_crtsh_settings, endpoint=_crtsh_endpoint
    ),
    "dns": NativeAdapter(adapter=DnsAdapter(), settings=_dns_settings, endpoint=_dns_endpoint),
    "email-domain": NativeAdapter(
        adapter=EmailDomainAdapter(), settings=_no_settings, endpoint=_no_endpoint
    ),
    "gleif": NativeAdapter(
        adapter=GleifAdapter(), settings=_gleif_settings, endpoint=_gleif_endpoint
    ),
    "gravatar": NativeAdapter(
        adapter=GravatarAdapter(), settings=_no_settings, endpoint=_gravatar_endpoint
    ),
    "rdap": NativeAdapter(adapter=RdapAdapter(), settings=_rdap_settings, endpoint=_rdap_endpoint),
    "recherche-entreprises": NativeAdapter(
        adapter=RechercheEntreprisesAdapter(),
        settings=_recherche_entreprises_settings,
        endpoint=_recherche_entreprises_endpoint,
    ),
    "shodan": NativeAdapter(
        adapter=ShodanAdapter(), settings=_no_settings, endpoint=_shodan_endpoint
    ),
    "web-search": NativeAdapter(
        adapter=WebSearchAdapter(),
        settings=WebSearchOptions.from_config,
        endpoint=_web_search_endpoint,
        config_refusal=search_refusal,
    ),
    "xposedornot": NativeAdapter(
        adapter=XposedOrNotAdapter(), settings=_no_settings, endpoint=_xposedornot_endpoint
    ),
}
"""Every built-in native adapter, keyed by its manifest name."""


_PACKAGE = Path(__file__).resolve().parents[1]


def bundled_adapters_dir() -> Path:
    """Where the container adapters' manifests are: in vante's wheel, `vante/_adapters/`.

    The wheel copies each `adapters/<name>/manifest.toml` there (see `pyproject.toml`). In a
    source checkout, where vante runs from `src/`, they are read from `adapters/` directly.
    """
    source = _PACKAGE.parents[1] / "adapters"
    if _PACKAGE.parent.name == "src" and source.is_dir():
        return source
    return _PACKAGE / "_adapters"


IMAGES_LOCK = _PACKAGE / "images.lock"
"""The images this vante release pins."""

EGRESS_FORWARDER = "egress-forwarder"
"""The egress forwarder's name in `adapters/` and `images.lock`: an image, not an adapter."""


class UnknownAdapterError(VanteError, LookupError):
    """No adapter has the name that was asked for."""


@dataclass(frozen=True)
class Registry:
    """Every known adapter, by name, and every image `images.lock` pins."""

    adapters: Mapping[str, RegisteredAdapter]
    images: Mapping[str, PinnedImage] = field(default_factory=dict)
    """Every pinned image by name: the container adapters' and ones that aren't adapters,
    such as the egress forwarder's (ADR-0021)."""

    @property
    def egress_forwarder(self) -> PinnedImage | None:
        """The egress forwarder's image, or `None` while `images.lock` doesn't pin it."""
        return self.images.get(EGRESS_FORWARDER)

    def get(self, name: str) -> RegisteredAdapter:
        """The adapter called `name`; `UnknownAdapterError` names the known ones."""
        adapter = self.adapters.get(name)
        if adapter is None:
            known = ", ".join(sorted(self.adapters))
            raise UnknownAdapterError(f"no adapter named {name!r}; known adapters: {known}")
        return adapter

    def snapshot_owners(self, *, other_than: str) -> dict[tuple[EntityType, str], str]:
        """The snapshot attributes the adapter `other_than` may not write, with their owners.

        An adapter owns its names on the entity types it produces (ADR-0039).
        """
        return {
            (entity_type, attribute): adapter.name
            for adapter in self
            if adapter.name != other_than
            for entity_type in adapter.produces
            for attribute in adapter.snapshot_attributes
        }

    @property
    def required_keys(self) -> frozenset[str]:
        """The adapter keys its adapters need, by their name in the global config."""
        return frozenset(key for adapter in self for key in adapter.required_keys)

    def __iter__(self) -> Iterator[RegisteredAdapter]:
        """The adapters in name order."""
        return iter([self.adapters[name] for name in sorted(self.adapters)])


def load_registry(*, adapters_dir: Path, lock: Path) -> Registry:
    """The native adapters plus the container adapters in `adapters_dir`, pinned by `lock`.

    Raises `ManifestError` for an invalid manifest or adapter name or a snapshot attribute two
    adapters name, and `ImagesLockError` for an invalid lock.
    """
    images = read_images_lock(lock)
    adapters: dict[str, RegisteredAdapter] = dict(NATIVE_ADAPTERS)
    for path in sorted(adapters_dir.glob(f"*/{MANIFEST_FILE}")):
        name = path.parent.name
        if not ADAPTER_NAME.fullmatch(name):
            raise ManifestError(
                f"{path}:\n  - {name!r} isn't a valid adapter name; names match "
                f"{ADAPTER_NAME.pattern}"
            )
        if name in NATIVE_ADAPTERS:
            raise ManifestError(f"{path}:\n  - a native adapter is already called {name!r}")
        manifest_file = read_manifest_file(path)
        if problems := settings_problems(name, manifest_file.settings):
            raise ManifestError("\n  - ".join([f"{path}:", *problems]))
        image = images.get(name)
        manifest = None if image is None else manifest_file.adapter_manifest(name, image)
        adapters[name] = ContainerAdapter(name=name, manifest_file=manifest_file, manifest=manifest)
    registry = Registry(adapters, images)
    owners: dict[tuple[EntityType, str], str] = {}
    for adapter in registry:
        for entity_type, attribute in product(
            sorted(adapter.produces), sorted(adapter.snapshot_attributes)
        ):
            owner = owners.setdefault((entity_type, attribute), adapter.name)
            if owner != adapter.name:
                raise ManifestError(
                    f"the {owner} and {adapter.name} adapters both name {attribute!r} on "
                    f"{entity_type} entities as a snapshot attribute; only one may write it"
                )
    return registry


def bundled_registry() -> Registry:
    """The adapters this vante release ships: its manifests, pinned by its `images.lock`."""
    return load_registry(adapters_dir=bundled_adapters_dir(), lock=IMAGES_LOCK)
