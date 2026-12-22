"""API keys: the LLM providers' and the adapters' (ADR-0014, ADR-0028).

A key comes only from vante's secret sources: a ``VANTE_*`` variable or the global config
(both already merged into `Config`), then the OS keychain under service ``vante``. An adapter
key's keychain account is its config path, ``keys.<name>``. A provider's is its config path
bound to its normalized endpoint, ``providers.<alias>.api_key@<base_url>``, so a provider
whose base URL changes never sends the old endpoint's key to the new one. A provider with
``auth = false`` has no key at all. Project and investigation configs can't hold a key.

Every key resolved here is registered with the process redactor, so it is never stored or
logged unredacted (ADR-0014). Nothing here imports LangChain, so `vante doctor`, `vante setup`
and `vante init` can say where a key comes from without loading it (ADR-0005).
"""

import contextlib
from collections.abc import Callable, Iterator, Mapping
from enum import Enum

import keyring
import keyring.errors
from keyring.backends.chainer import ChainerBackend

from vante.adapters import registry as adapter_registry
from vante.adapters.registry import ContainerAdapter, Registry
from vante.config import (
    KEYRING_SERVICE,
    Config,
    ConfigError,
    load_config,
    normalize_base_url,
    parse_model_reference,
    setting_source,
    unvalidated_provider_endpoints,
    unvalidated_secrets,
)
from vante.redaction import configure_redactor, register_secret


class IgnoredVariable(Enum):
    """Why vante ignores one of the OpenAI SDK's or LangChain's variables: what replaces it."""

    KEY = "key"
    """A key or a token: vante's own key sources replace it."""
    ENDPOINT = "endpoint"
    """Where calls go: each provider's own ``base_url`` replaces it."""
    PROXY = "proxy"
    """A proxy: the egress profile ``llm.egress`` names replaces it."""
    ROUTING = "routing"
    """An organization, a project, headers or an API flavour: vante sends none of them."""


IGNORED_LLM_VARIABLES = {
    "OPENAI_API_KEY": IgnoredVariable.KEY,
    "OPENAI_ADMIN_KEY": IgnoredVariable.KEY,
    "AZURE_OPENAI_API_KEY": IgnoredVariable.KEY,
    "AZURE_OPENAI_AD_TOKEN": IgnoredVariable.KEY,
    "LANGSMITH_GATEWAY_API_KEY": IgnoredVariable.KEY,
    "OPENAI_BASE_URL": IgnoredVariable.ENDPOINT,
    "OPENAI_API_BASE": IgnoredVariable.ENDPOINT,
    "AZURE_OPENAI_ENDPOINT": IgnoredVariable.ENDPOINT,
    "LANGSMITH_GATEWAY": IgnoredVariable.ENDPOINT,
    "OPENAI_PROXY": IgnoredVariable.PROXY,
    "OPENAI_ORG_ID": IgnoredVariable.ROUTING,
    "OPENAI_ORGANIZATION": IgnoredVariable.ROUTING,
    "OPENAI_PROJECT_ID": IgnoredVariable.ROUTING,
    "OPENAI_CUSTOM_HEADERS": IgnoredVariable.ROUTING,
    "OPENAI_API_TYPE": IgnoredVariable.ROUTING,
    "OPENAI_API_VERSION": IgnoredVariable.ROUTING,
}
"""The OpenAI SDK's and LangChain's variables that vante pins away, and why; `vante setup` and
`vante doctor` say so when one is set, so its being ignored isn't a surprise."""


def keyring_account(name: str) -> str:
    """The keychain account an adapter key is stored under: its config key path."""
    return f"keys.{name}"


def adapter_key(name: str, config: Config) -> str | None:
    """The adapter key `name` from config or the OS keychain, or `None` if neither has it.

    An unavailable keychain counts as not having it. Any resolved key is registered with
    the process redactor so it is never stored or logged unredacted (ADR-0014).
    """
    configured = config.keys.get(name)
    value = configured.get_secret_value() if configured is not None else None
    return _registered(keyring_account(name), value)


def provider_key_path(alias: str) -> str:
    """The config path of `alias`'s key, which the redactor names it by."""
    return f"providers.{alias}.api_key"


def provider_account(alias: str, base_url: str) -> str:
    """The keychain account `alias`'s key is stored under: its config path bound to the
    normalized `base_url`, so a changed endpoint never finds the old endpoint's key."""
    return f"{provider_key_path(alias)}@{normalize_base_url(base_url)}"


def provider_key_variable(alias: str) -> str:
    """The ``VANTE_*`` variable that holds `alias`'s API key."""
    return f"VANTE_PROVIDERS__{alias.upper()}__API_KEY"


def ignored_variables_in(env: Mapping[str, str]) -> dict[str, IgnoredVariable]:
    """The SDK variables set in the environment `env`, although vante ignores them, each with
    why."""
    return {name: kind for name, kind in IGNORED_LLM_VARIABLES.items() if env.get(name, "")}


def provider_key_advice(alias: str) -> str:
    """How the analyst gives vante `alias`'s key, wherever one is missing."""
    return (
        f"run `vante setup` to store one in the OS keychain, or set {provider_key_variable(alias)}"
    )


def configured_providers(config: Config) -> list[str]:
    """The aliases of the models `config` selects for its roles, in role order; none when no
    lead model is configured."""
    return list(
        dict.fromkeys(parse_model_reference(m)[0] for m in config.models.by_role().values())
    )


def provider_key(alias: str, config: Config) -> str | None:
    """`alias`'s API key: ``VANTE_*`` variable > global config > OS keychain.

    `None` when `alias` isn't defined, has ``auth = false``, or no source has a key; an
    unavailable keychain counts as none. `load_config` already merges
    ``VANTE_PROVIDERS__<ALIAS>__API_KEY`` over the global config into `config`. Any resolved key
    is registered with the process redactor (ADR-0014).
    """
    found = _find_provider_key(alias, config)
    return None if found is None else found[0]


def provider_key_source(
    alias: str, config: Config, *, env: Mapping[str, str] | None = None
) -> str | None:
    """Where `provider_key` finds `alias`'s key, or `None` if it finds none. Names the source,
    never the key.

    `env` is the process environment `config` was loaded from; the real one when `None`.
    """
    found = _find_provider_key(alias, config)
    if found is None:
        return None
    _, account = found
    if account is None:
        return setting_source(provider_key_path(alias), env=env) or "the global config"
    return keychain_entry(account)


def _find_provider_key(alias: str, config: Config) -> tuple[str, str | None] | None:
    """`alias`'s key, registered with the redactor, and the keychain account it came from
    (`None` when ``VANTE_*`` or the global config set it); `None` when `alias` isn't defined,
    needs no key or has none."""
    provider = config.providers.get(alias)
    if provider is None or not provider.auth:
        return None
    if provider.api_key is not None:
        value, account = provider.api_key.get_secret_value(), None
    else:
        account = provider_account(alias, provider.base_url)
        value = _from_keychain(account)
        if value is None:
            return None
    register_secret(provider_key_path(alias), value)
    return value, account


def providers_without_key(config: Config) -> list[str]:
    """The defined providers of the models `config` selects that need a key and have none."""
    return [
        alias
        for alias in configured_providers(config)
        if (provider := config.providers.get(alias)) is not None
        and provider.auth
        and _find_provider_key(alias, config) is None
    ]


def register_process_secrets(
    env: Mapping[str, str] | None = None,
    *,
    registry: Callable[[], Registry] | None = None,
) -> None:
    """Build the process redactor at CLI start: the global config's secrets, provider keys and
    the adapter keys of every adapter `registry` returns (the bundled adapters when `None`).

    Every key is resolved now, the keychain included, because any command may echo one: an
    investigation's purpose or a claim note can quote a key no adapter run has resolved yet.

    Global settings that fail validation are no reason to stop here: a command that needs them
    says what is wrong when it loads them, and one that doesn't still runs. This registers what
    it can instead: the secret-typed values and URL passwords of the global config and
    ``VANTE_*`` as written, and the keychain's keys. A global config that isn't valid TOML has
    no values to register.
    """
    key_names = sorted(set(_required_keys(registry)))
    try:
        config = load_config(env=env)
    except ConfigError:
        config = None
        for path, value in unvalidated_secrets(env):
            register_secret(path, value)
    else:
        configure_redactor(config)
    for alias, base_url in (
        unvalidated_provider_endpoints(env)
        if config is None
        else [(alias, p.base_url) for alias, p in config.providers.items()]
    ):
        with contextlib.suppress(Exception):  # reported where the command reads the key
            if config is None:
                if (key := _from_keychain(provider_account(alias, base_url))) is not None:
                    register_secret(provider_key_path(alias), key)
            else:
                provider_key(alias, config)
    for name in key_names:
        with contextlib.suppress(Exception):  # reported where the command reads the key
            if config is None:
                _registered(keyring_account(name), None)
            else:
                adapter_key(name, config)


def _required_keys(registry: Callable[[], Registry] | None) -> Iterator[str]:
    """The adapter keys `registry`'s adapters list in `required_keys`; a registry that fails to
    load lists none here and reports its error where it is used."""
    try:
        adapters = (registry or adapter_registry.bundled_registry)()
    except Exception:  # noqa: BLE001 - the command that uses the registry reports it
        return
    for adapter in adapters:
        if isinstance(adapter, ContainerAdapter):
            yield from adapter.manifest_file.required_keys
        else:
            yield from adapter.manifest.required_keys


def keychain_usable() -> bool:
    """Whether `keyring` has a real OS keychain to store keys in.

    Backends below priority 1 are `keyring`'s placeholders for "none" and the plaintext files
    of ``keyrings.alt``, which would write the key to disk. A chainer, which `keyring` ranks 10
    whatever it chains, stores the key in the first backend it chains that doesn't raise
    `NotImplementedError`, so every one it chains must rank 1 or more; otherwise a read-only
    keychain could pass the key on to a file. A backend that raises when asked its priority, as
    SecretService does without D-Bus, isn't usable: `keyring` itself deems such a backend not
    viable.
    """
    try:
        backend = keyring.get_keyring()
        chained = backend.backends if isinstance(backend, ChainerBackend) else [backend]
        return bool(chained) and all(float(each.priority) >= 1 for each in chained)
    except Exception:  # noqa: BLE001 - the backend isn't usable, as `keyring`'s `viable` says
        return False


def keychain_chains_a_file_keyring() -> bool:
    """Whether `keyring` chains a real OS keychain with a backend below priority 1, such as a
    ``keyrings.alt`` file, which is why `keychain_usable` refuses it."""
    try:
        backend = keyring.get_keyring()
        if not isinstance(backend, ChainerBackend):
            return False
        priorities = [float(each.priority) for each in backend.backends]
    except Exception:  # noqa: BLE001 - the backend isn't usable, as in `keychain_usable`
        return False
    return any(p >= 1 for p in priorities) and any(p < 1 for p in priorities)


def store_provider_key(alias: str, base_url: str, key: str) -> None:
    """Store `alias`'s API key for the endpoint `base_url` in the OS keychain; raises
    `keyring.errors.KeyringError` when the keychain can't take it."""
    keyring.set_password(KEYRING_SERVICE, provider_account(alias, base_url), key)


def keychain_entry(account: str) -> str:
    """Where in the OS keychain the key stored under `account` lives, as the analyst reads it."""
    return f"the OS keychain (service {KEYRING_SERVICE}, account {account})"


def _registered(account: str, configured: str | None) -> str | None:
    """`configured`, else the keychain's key under `account`, registered with the redactor."""
    value = configured if configured is not None else _from_keychain(account)
    if value is not None:
        register_secret(account, value)
    return value


def _from_keychain(account: str) -> str | None:
    try:
        from_keychain = keyring.get_password(KEYRING_SERVICE, account)
    except keyring.errors.KeyringError:
        return None
    if from_keychain is None or not from_keychain.strip():
        return None
    return from_keychain
