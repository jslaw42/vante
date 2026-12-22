"""vante's configuration: the one place that reads config files and ``VANTE_*`` variables.

`load_config` merges these layers, lowest precedence first (design §6):

1. built-in defaults
2. the global config, ``$XDG_CONFIG_HOME/vante/config.toml`` (``~/.config/vante/config.toml``)
3. the project's ``vante.toml``
4. the investigation's ``vante.toml``
5. ``VANTE_*`` environment variables
6. CLI flags, passed in as overrides

Each setting is declared once, in `Config`, with the layers that may set it. Each layer's model is
derived from that, holds exactly the keys allowed there, and forbids unknown ones. That is how
secrets are refused in project and investigation configs (ADR-0014): only the global config and
``VANTE_*`` may set secret fields, so a project or investigation ``vante.toml`` that holds one
fails to load with an error naming the file and the key.

Environment variables are spelled ``VANTE_<SECTION>__<KEY>``: the ``VANTE_`` prefix, then the
dotted key path upper-cased with ``__`` between levels. ``dns.resolver`` is ``VANTE_DNS__RESOLVER``
and ``tracing.langsmith`` is ``VANTE_TRACING__LANGSMITH``. An unknown ``VANTE_*`` variable is an
error, and so is a leftover ``[pricing]`` table: vante no longer prices usage (ADR-0030).
A list is spelled as a JSON array: ``VANTE_CONTAINER__EXTRA_ARGS='["--runtime", "runsc"]'``.

A table of named entries, such as ``[adapters.<name>]`` or ``[egress.profiles.<name>]``, takes
the name as one more level: ``VANTE_EGRESS__PROFILES__TOR__URL``. Once every layer is read,
an egress choice that names a profile no layer defines is an error naming where it was made.

CLI overrides map dotted key paths to values, for example ``{"dns.resolver": "https://..."}``.
A ``None`` value means the flag wasn't passed and is skipped.
"""

from vante.config._adapters import (
    QUAD9_DOH,
    CrtshSettings,
    DnsSettings,
    FetchPageSettings,
    GleifSettings,
    RechercheEntreprisesSettings,
)
from vante.config._base import ConfigError
from vante.config._containers import MAX_TIMEOUT, ByteSize, ContainerSettings, Cpus
from vante.config._egress import DIRECT, EgressProfile, EgressSettings
from vante.config._loading import check_project_config, load_config, setting_source
from vante.config._model_choice import model_endpoint, resolve_model
from vante.config._models import (
    ModelReference,
    ModelRole,
    ThinkingLevel,
    lead_model_advice,
    parse_model_reference,
)
from vante.config._paths import global_config_path, user_cache_dir, user_state_dir
from vante.config._providers import (
    KEYRING_SERVICE,
    PROVIDER_ALIAS,
    ProviderSettings,
    define_provider_advice,
    is_loopback_host,
    is_loopback_url,
    is_plain_http_off_loopback,
    normalize_base_url,
)
from vante.config._sections import (
    DEFAULT_CONCURRENCY_CONTAINERS,
    DEFAULT_CONCURRENCY_SPECIALISTS,
    DEFAULT_MAX_DEPTH,
    AutoApprovePolicy,
    BlackboardSettings,
    Config,
    KeyName,
    SpecialistName,
)
from vante.config._unvalidated import unvalidated_provider_endpoints, unvalidated_secrets

__all__ = [
    "DEFAULT_CONCURRENCY_CONTAINERS",
    "DEFAULT_CONCURRENCY_SPECIALISTS",
    "DEFAULT_MAX_DEPTH",
    "DIRECT",
    "KEYRING_SERVICE",
    "MAX_TIMEOUT",
    "PROVIDER_ALIAS",
    "QUAD9_DOH",
    "AutoApprovePolicy",
    "BlackboardSettings",
    "ByteSize",
    "Config",
    "ConfigError",
    "ContainerSettings",
    "Cpus",
    "CrtshSettings",
    "DnsSettings",
    "EgressProfile",
    "EgressSettings",
    "FetchPageSettings",
    "GleifSettings",
    "KeyName",
    "ModelReference",
    "ModelRole",
    "ProviderSettings",
    "RechercheEntreprisesSettings",
    "SpecialistName",
    "ThinkingLevel",
    "check_project_config",
    "define_provider_advice",
    "global_config_path",
    "is_loopback_host",
    "is_loopback_url",
    "is_plain_http_off_loopback",
    "lead_model_advice",
    "load_config",
    "model_endpoint",
    "normalize_base_url",
    "parse_model_reference",
    "resolve_model",
    "setting_source",
    "unvalidated_provider_endpoints",
    "unvalidated_secrets",
    "user_cache_dir",
    "user_state_dir",
]
