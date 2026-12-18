"""API keys: the LLM providers' and the adapters' (ADR-0014, ADR-0025).

A key comes only from vante's secret sources: a ``VANTE_*`` variable or the global config
(both already merged into `Config`), then the OS keychain under service ``vante``, with the
key's config path as the account: ``providers.<provider>.api_key`` for a provider's key and
``keys.<name>`` for an adapter key, one an adapter's manifest lists in `required_keys`.
Project and investigation configs can't hold one.

Nothing here imports LangChain, so `vante doctor`, `vante setup` and `vante init` can say
where a key comes from without loading it (ADR-0005).
"""

from collections.abc import Mapping
from enum import Enum

import keyring
import keyring.errors
from keyring.backends.chainer import ChainerBackend

from vante.config import Config, ModelRole, parse_model_id, setting_source

KEYRING_SERVICE = "vante"
"""The OS keychain service name vante stores provider and adapter keys under."""

PROVIDER_NAMES = {"anthropic": "Anthropic"}
"""Each LLM provider's name as the analyst reads it."""

PROVIDER_ENDPOINTS = {"anthropic": "https://api.anthropic.com"}
"""Each LLM provider's own API, the only place vante sends its calls (ADR-0025)."""


class IgnoredVariable(Enum):
    """Why vante ignores one of a provider SDK's variables: what replaces it."""

    KEY = "key"
    """A key or a token: vante's own key sources replace it."""
    ENDPOINT = "endpoint"
    """The URL calls go to: vante pins the provider's own API."""
    PROXY = "proxy"
    """A proxy: the egress profile ``llm.egress`` names replaces it."""


IGNORED_PROVIDER_VARIABLES = {
    "anthropic": {
        "ANTHROPIC_API_KEY": IgnoredVariable.KEY,
        "ANTHROPIC_AUTH_TOKEN": IgnoredVariable.KEY,
        "ANTHROPIC_BASE_URL": IgnoredVariable.ENDPOINT,
        "ANTHROPIC_API_URL": IgnoredVariable.ENDPOINT,
        "ANTHROPIC_PROXY": IgnoredVariable.PROXY,
    },
}
"""Each provider SDK's variables that vante pins away (ADR-0025), and why; `vante setup` and
`vante doctor` say so when one is set, so its being ignored isn't a surprise."""


def keyring_account(name: str) -> str:
    """The keychain account an adapter key is stored under: its config key path."""
    return f"keys.{name}"


def adapter_key(name: str, config: Config) -> str | None:
    """The adapter key `name` from config or the OS keychain, or `None` if neither has it.

    An unavailable keychain counts as not having it.
    """
    configured = config.keys.get(name)
    if configured is not None:
        return configured.get_secret_value()
    return _from_keychain(keyring_account(name))


def provider_account(provider: str) -> str:
    """The keychain account `provider`'s API key is stored under: its config key path."""
    return f"providers.{provider}.api_key"


def provider_key_variable(provider: str) -> str:
    """The ``VANTE_*`` variable that holds `provider`'s API key."""
    return f"VANTE_PROVIDERS__{provider.upper()}__API_KEY"


def ignored_variables_in(provider: str, env: Mapping[str, str]) -> dict[str, IgnoredVariable]:
    """The variables of `provider`'s SDK that are set in the environment `env`, although vante
    ignores them, each with why."""
    return {
        name: kind
        for name, kind in IGNORED_PROVIDER_VARIABLES[provider].items()
        if env.get(name, "")
    }


def provider_key_advice(provider: str) -> str:
    """How the analyst gives vante `provider`'s provider key, wherever one is missing."""
    return (
        "run `vante setup` to store one in the OS keychain, or set "
        f"{provider_key_variable(provider)}"
    )


def configured_providers(config: Config) -> list[str]:
    """The providers of the models `config` selects, in role order."""
    models = (config.models.for_role(role) for role in ModelRole)
    return list(dict.fromkeys(parse_model_id(model)[0] for model in models))


def provider_key(provider: str, config: Config) -> str | None:
    """`provider`'s API key: ``VANTE_*`` variable > global config > OS keychain.

    `load_config` already merges ``VANTE_PROVIDERS__<PROVIDER>__API_KEY`` over the global
    config's ``[providers.<provider>] api_key`` into `config`. When neither sets it, this
    checks the OS keychain and treats an unavailable keychain as unset.
    """
    configured = _configured_provider_key(provider, config)
    if configured is not None:
        return configured
    return _from_keychain(provider_account(provider))


def provider_key_source(
    provider: str, config: Config, *, env: Mapping[str, str] | None = None
) -> str | None:
    """Where `provider_key` finds `provider`'s key, or `None` if it finds none. Names the
    source, never the key.

    `env` is the process environment `config` was loaded from; the real one when `None`.
    """
    if _configured_provider_key(provider, config) is not None:
        source = setting_source(provider_account(provider), env=env)
        return source or "the global config"
    if _from_keychain(provider_account(provider)) is None:
        return None
    return keychain_entry(provider_account(provider))


def providers_without_key(config: Config) -> list[str]:
    """The providers of the models `config` selects that no secret source has a key for."""
    return [p for p in configured_providers(config) if provider_key(p, config) is None]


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
    except Exception:  # whatever a backend raises, as `keyring`'s own `viable` does
        return False


def keychain_chains_a_file_keyring() -> bool:
    """Whether `keyring` chains a real OS keychain with a backend below priority 1, such as a
    ``keyrings.alt`` file, which is why `keychain_usable` refuses it."""
    try:
        backend = keyring.get_keyring()
        if not isinstance(backend, ChainerBackend):
            return False
        priorities = [float(each.priority) for each in backend.backends]
    except Exception:  # whatever a backend raises, as in `keychain_usable`
        return False
    return any(p >= 1 for p in priorities) and any(p < 1 for p in priorities)


def store_provider_key(provider: str, key: str) -> None:
    """Store `provider`'s API key in the OS keychain; raises `keyring.errors.KeyringError`
    when the keychain can't take it."""
    keyring.set_password(KEYRING_SERVICE, provider_account(provider), key)


def keychain_entry(account: str) -> str:
    """Where in the OS keychain the key stored under `account` lives, as the analyst reads it."""
    return f"the OS keychain (service {KEYRING_SERVICE}, account {account})"


def _configured_provider_key(provider: str, config: Config) -> str | None:
    if provider == "anthropic":
        secret = config.providers.anthropic.api_key
        return None if secret is None else secret.get_secret_value()
    return None


def _from_keychain(account: str) -> str | None:
    try:
        from_keychain = keyring.get_password(KEYRING_SERVICE, account)
    except keyring.errors.KeyringError:
        return None
    if from_keychain is None or not from_keychain.strip():
        return None
    return from_keychain
