"""Which key and model a role gets, and what is said when there is none."""

from pathlib import Path
from typing import override

import pytest
from conftest import MemoryKeyring
from fake_provider import FakeEndpoint
from llm_support import GATEWAY, GATEWAY_URL, LEAD, llm_config, local_config

from vante import llm
from vante.config import Config, ModelRole
from vante.keys import KEYRING_SERVICE, provider_account, store_provider_key
from vante.llm import LlmError, chat_model

# Keys


def test_key_precedence_is_env_over_global_over_keychain(
    tmp_path: Path, fake_keyring: MemoryKeyring
) -> None:
    store_provider_key("gateway", GATEWAY_URL, "sk-from-keychain")
    endpoint = FakeEndpoint()

    for config in (
        llm_config(tmp_path, key=None),
        llm_config(tmp_path, GATEWAY + 'api_key = "sk-from-global"\n' + LEAD, key=None),
        llm_config(tmp_path, GATEWAY + 'api_key = "sk-from-global"\n' + LEAD, key="sk-from-env"),
    ):
        chat_model("lead", config, network=endpoint.network).invoke("ping")

    assert endpoint.authorizations() == [
        "Bearer sk-from-keychain",
        "Bearer sk-from-global",
        "Bearer sk-from-env",
    ]


def test_a_keychain_key_is_bound_to_the_alias_and_the_normalized_endpoint(
    fake_keyring: MemoryKeyring,
) -> None:
    store_provider_key("gateway", "HTTPS://Gateway.Example:443/api/v1/", "sk-bound-key")

    account = provider_account("gateway", GATEWAY_URL)
    assert fake_keyring.get_password(KEYRING_SERVICE, account) == "sk-bound-key"
    assert account != provider_account("gateway", "https://other.example/api/v1")
    assert account != provider_account("other", GATEWAY_URL)


def test_a_changed_endpoint_never_reuses_the_old_keychain_key(tmp_path: Path) -> None:
    store_provider_key("gateway", GATEWAY_URL, "sk-for-the-old-endpoint")
    moved = '[providers.gateway]\nbase_url = "https://new-gateway.example/v1"\n' + LEAD
    endpoint = FakeEndpoint()

    with pytest.raises(LlmError, match="no API key") as excinfo:
        chat_model("lead", llm_config(tmp_path, moved, key=None), network=endpoint.network)

    assert "sk-for-the-old-endpoint" not in str(excinfo.value)
    assert endpoint.requests == []


def test_a_missing_key_says_how_to_give_one_and_that_openai_api_key_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-foreign-key-never-use")

    with pytest.raises(LlmError) as excinfo:
        chat_model("lead", llm_config(tmp_path, key=None))

    message = str(excinfo.value)
    assert "'gateway'" in message
    assert "vante setup" in message
    assert "VANTE_PROVIDERS__GATEWAY__API_KEY" in message
    assert "OPENAI_API_KEY is set in the environment, but vante ignores it" in message
    assert "sk-foreign-key-never-use" not in message


def test_an_unavailable_keychain_counts_as_no_key(tmp_path: Path) -> None:
    import keyring
    import keyring.errors
    from keyring.backend import KeyringBackend

    class Unavailable(KeyringBackend):
        priority = 1

        @override
        def get_password(self, service: str, username: str) -> str | None:
            raise keyring.errors.NoKeyringError("no backend")

        @override
        def set_password(self, service: str, username: str, password: str) -> None:
            raise keyring.errors.NoKeyringError("no backend")

        @override
        def delete_password(self, service: str, username: str) -> None:
            raise keyring.errors.NoKeyringError("no backend")

    original = keyring.get_keyring()
    keyring.set_keyring(Unavailable())
    try:
        with pytest.raises(LlmError, match="vante setup"):
            chat_model("lead", llm_config(tmp_path, key=None))
    finally:
        keyring.set_keyring(original)


def test_a_provider_without_auth_ignores_a_keychain_key_for_its_endpoint(
    tmp_path: Path,
) -> None:
    store_provider_key("local", "http://localhost:11434/v1", "sk-stale-keychain-key")
    endpoint = FakeEndpoint()

    chat_model("lead", local_config(tmp_path), network=endpoint.network).invoke("ping")

    assert endpoint.authorizations() == [None]


# Model resolution


def test_an_undefined_provider_alias_is_refused_when_a_model_is_built(tmp_path: Path) -> None:
    config = llm_config(tmp_path, project_toml='[models]\nlead = "teamgw:gpt-5"\n')

    with pytest.raises(LlmError) as excinfo:
        chat_model("lead", config)

    message = str(excinfo.value)
    assert "teamgw" in message
    assert "[providers.teamgw]" in message


def test_no_lead_model_is_an_llm_error_naming_the_setting(tmp_path: Path) -> None:
    with pytest.raises(LlmError, match=r"models\.lead"):
        chat_model("specialist", llm_config(tmp_path, GATEWAY))


def test_an_invalid_role_or_model_override_is_an_llm_error(tmp_path: Path) -> None:
    config = llm_config(tmp_path)

    with pytest.raises(LlmError, match="scout"):
        chat_model("scout", config)
    with pytest.raises(LlmError, match="provider:model"):
        chat_model("lead", config, model="gpt-5")
    with pytest.raises(LlmError, match="nowhere"):
        chat_model("lead", config, model="nowhere:gpt-5")


def test_the_test_chat_model_hook_injects_a_fake_without_a_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[ModelRole, str]] = []
    sentinel = object()

    def inject(role: ModelRole, cfg: Config, model_reference: str) -> object:
        seen.append((role, model_reference))
        return sentinel

    monkeypatch.setattr(llm, "test_chat_model", inject)

    assert chat_model("specialist", llm_config(tmp_path, key=None)) is sentinel
    assert seen == [(ModelRole.SPECIALIST, "gateway:big-model")]


def test_specialist_and_report_inherit_the_lead_and_a_model_override_wins(
    tmp_path: Path,
) -> None:
    config = llm_config(tmp_path)
    endpoint = FakeEndpoint()

    for role in ModelRole:
        chat_model(role, config, network=endpoint.network).invoke("ping")
    chat_model(
        "specialist", config, model="gateway:anthropic/claude:beta", network=endpoint.network
    ).invoke("ping")

    assert [body["model"] for body in endpoint.bodies()] == [
        "big-model",
        "big-model",
        "big-model",
        "anthropic/claude:beta",
    ]
