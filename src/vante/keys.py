"""Adapter keys: the API keys an adapter's manifest lists in `required_keys` (ADR-0014).

A key comes only from vante's secret sources: ``[keys] <name>`` in the global config or
``VANTE_KEYS__<NAME>`` (both already merged into `Config.keys`), then the OS keychain under
service ``vante``, account ``keys.<name>``. Project and investigation configs can't hold one.
"""

import keyring
import keyring.errors

from vante.config import Config

KEYRING_SERVICE = "vante"
"""The OS keychain service name vante stores provider and adapter keys under."""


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
    try:
        from_keychain = keyring.get_password(KEYRING_SERVICE, keyring_account(name))
    except keyring.errors.KeyringError:
        return None
    if from_keychain is None or not from_keychain.strip():
        return None
    return from_keychain
