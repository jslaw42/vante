"""Which configured secrets the process-wide redactor knows (ADR-0014)."""

from pathlib import Path
from typing import override

import keyring
import keyring.errors
import pytest
from conftest import MemoryKeyring
from keyring.backend import KeyringBackend
from redaction_support import isolated_global_config

from vante.adapters.registry import Registry
from vante.config import load_config
from vante.keys import KEYRING_SERVICE, adapter_key, provider_key, register_process_secrets
from vante.redaction import configure_redactor, process_redactor


def test_process_secrets_cover_config_fields_url_passwords_and_keychain_keys(
    tmp_path: Path, fake_keyring: MemoryKeyring
) -> None:
    xdg = tmp_path / "xdg"
    config_file = xdg / "vante" / "config.toml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text(
        '[dns]\nresolver = "https://user:dns-pass-9999@doh.example/dns-query"\n'
        '[egress.profiles.corp]\nurl = "http://analyst:p%40ssword123@proxy.example:3128"\n'
        '[egress.profiles.short]\nurl = "http://analyst:s%40cret@proxy.example:3128"\n'
        '[keys]\nshodan = "shodan-from-toml-123"\nshort = "tiny123"\n',
        encoding="utf-8",
    )
    config_file.write_text(
        config_file.read_text() + '[providers.gateway]\nbase_url = "https://gw.example/v1"\n'
    )
    fake_keyring.set_password(
        KEYRING_SERVICE, "providers.gateway.api_key@https://gw.example/v1", "sk-gw-keychain-8888"
    )
    fake_keyring.set_password(KEYRING_SERVICE, "keys.hibp", "hibp-keychain-7777")
    env = {"XDG_CONFIG_HOME": str(xdg)}

    register_process_secrets(env, required_keys=())
    adapter_key("hibp", load_config(env=env))

    assert process_redactor().redact_text(
        "llm=sk-gw-keychain-8888 shodan=shodan-from-toml-123 hibp=hibp-keychain-7777 "
        "dns=dns-pass-9999 proxy=p@ssword123 enc=p%40ssword123 short=tiny123 sp=s@cret se=s%40cret"
    ) == (
        "llm=[REDACTED:providers.gateway.api_key] "
        "shodan=[REDACTED:keys.shodan] "
        "hibp=[REDACTED:keys.hibp] "
        "dns=[REDACTED:dns.resolver] "
        "proxy=[REDACTED:egress.profiles.corp.url] "
        "enc=[REDACTED:egress.profiles.corp.url] "
        "short=tiny123 sp=s@cret se=s%40cret"
    )


def test_process_secrets_ignore_an_unavailable_keychain(tmp_path: Path) -> None:
    class _BrokenKeyring(KeyringBackend):
        priority = 1

        @override
        def get_password(self, service: str, username: str) -> str | None:
            raise keyring.errors.NoKeyringError("no backend")

        @override
        def set_password(self, service: str, username: str, password: str) -> None:
            raise keyring.errors.NoKeyringError("no backend")

    env = {"XDG_CONFIG_HOME": str(tmp_path / "xdg"), "VANTE_KEYS__SHODAN": "shodan-env-secret-1"}
    original = keyring.get_keyring()
    keyring.set_keyring(_BrokenKeyring())
    try:
        register_process_secrets(env, required_keys=())
        assert adapter_key("hibp", load_config(env=env)) is None
    finally:
        keyring.set_keyring(original)

    assert process_redactor().redact_text("shodan-env-secret-1") == "[REDACTED:keys.shodan]"


def test_process_secrets_read_each_providers_key_by_its_own_config_and_endpoint(
    tmp_path: Path, fake_keyring: MemoryKeyring
) -> None:
    fake_keyring.set_password(
        KEYRING_SERVICE, "providers.second.api_key@https://second.example/v1", "second-keychain-42"
    )
    fake_keyring.set_password(
        KEYRING_SERVICE, "providers.second.api_key@https://old.example/v1", "old-endpoint-key-43"
    )
    env = {
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "VANTE_PROVIDERS__FIRST__BASE_URL": "https://first.example/v1",
        "VANTE_PROVIDERS__FIRST__API_KEY": "first-env-key-41",
        "VANTE_PROVIDERS__SECOND__BASE_URL": "https://second.example/v1",
    }

    register_process_secrets(env, required_keys=())

    assert process_redactor().redact_text(
        "a=first-env-key-41 b=second-keychain-42 c=old-endpoint-key-43"
    ) == (
        "a=[REDACTED:providers.first.api_key] b=[REDACTED:providers.second.api_key] "
        "c=old-endpoint-key-43"
    )


def _registry_needing_keys(*names: str) -> Registry:
    from collections.abc import AsyncIterator
    from datetime import timedelta

    from vante.adapters.base import AdapterManifest, AdapterScope, RunContext
    from vante.adapters.registry import NativeAdapter
    from vante.config import Config
    from vante.schema import ContractRecord, EntityType

    class _Native:
        manifest = AdapterManifest(
            name="keyed",
            version="0.1.0",
            accepts=frozenset({EntityType.DOMAIN}),
            produces=frozenset({EntityType.DOMAIN}),
            scope=AdapterScope.PASSIVE,
            batch=False,
            timeout=timedelta(seconds=30),
            proxy=True,
            required_keys=frozenset(names),
        )

        async def run(self, context: RunContext[Config]) -> AsyncIterator[ContractRecord]:
            raise AssertionError("never run")
            yield  # pragma: no cover

    adapter = NativeAdapter(adapter=_Native(), settings=lambda c: c, endpoint=lambda _s: None)
    return Registry(adapters={"keyed": adapter})


def test_process_secrets_cover_the_adapters_keychain_only_keys(
    tmp_path: Path, fake_keyring: MemoryKeyring
) -> None:
    fake_keyring.set_password(KEYRING_SERVICE, "keys.hibp", "hibp-keychain-only-31")

    register_process_secrets({"XDG_CONFIG_HOME": str(tmp_path / "xdg")}, required_keys={"hibp"})

    assert process_redactor().redact_text("purpose: hibp-keychain-only-31") == (
        "purpose: [REDACTED:keys.hibp]"
    )


def test_an_invalid_global_config_still_registers_adapters_keychain_only_keys(
    tmp_path: Path, fake_keyring: MemoryKeyring
) -> None:
    xdg = tmp_path / "xdg"
    (xdg / "vante").mkdir(parents=True)
    (xdg / "vante" / "config.toml").write_text("[container]\ncli = 42\n", encoding="utf-8")
    fake_keyring.set_password(KEYRING_SERVICE, "keys.hibp", "hibp-keychain-only-32")

    register_process_secrets({"XDG_CONFIG_HOME": str(xdg)}, required_keys={"hibp"})

    assert process_redactor().redact_text("hibp-keychain-only-32") == "[REDACTED:keys.hibp]"


def test_the_cli_registers_the_bundled_adapters_keychain_only_keys(
    tmp_path: Path, fake_keyring: MemoryKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    fake_keyring.set_password(KEYRING_SERVICE, "keys.companies_house", "house-keychain-only-33")

    CliRunner().invoke(app, ["ls"])

    assert process_redactor().redact_text("house-keychain-only-33") == (
        "[REDACTED:keys.companies_house]"
    )


def test_keychain_keys_resolved_later_are_registered_on_process_redactor(
    tmp_path: Path, fake_keyring: MemoryKeyring
) -> None:
    config = load_config(
        env={
            "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
            "VANTE_PROVIDERS__GATEWAY__BASE_URL": "https://gw.example/v1",
        }
    )
    configure_redactor(config)
    fake_keyring.set_password(KEYRING_SERVICE, "keys.shodan", "shodan-late-keychain")
    fake_keyring.set_password(
        KEYRING_SERVICE, "providers.gateway.api_key@https://gw.example/v1", "sk-gw-late-keychain"
    )

    assert adapter_key("shodan", config) == "shodan-late-keychain"
    assert provider_key("gateway", config) == "sk-gw-late-keychain"

    assert process_redactor().redact_text("shodan-late-keychain sk-gw-late-keychain") == (
        "[REDACTED:keys.shodan] [REDACTED:providers.gateway.api_key]"
    )


def test_an_invalid_global_config_still_redacts_its_and_the_keychains_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_keyring: MemoryKeyring
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    runner = CliRunner()
    assert runner.invoke(app, ["init"]).exit_code == 0
    in_file, in_env = "fixture-file-secret-12", "fixture-env-secret-13"
    in_keychain = "sk-gw-keychain-secret-14"
    isolated_global_config(
        tmp_path,
        monkeypatch,
        f'[keys]\nhibp = "{in_file}"\n[container]\ncli = 42\n'
        '[providers.gateway]\nbase_url = "https://gw.example/v1/"\n',
    )
    monkeypatch.setenv("VANTE_KEYS__SHODAN", in_env)
    fake_keyring.set_password(
        KEYRING_SERVICE, "providers.gateway.api_key@https://gw.example/v1", in_keychain
    )
    purpose = f"quotes {in_file}, {in_env} and {in_keychain}"

    result = runner.invoke(app, ["inv", "new", "case", "--purpose", purpose])

    assert result.exit_code == 0, result.output
    stored = (tmp_path / "vante.db").read_bytes()
    for secret in (in_file, in_env, in_keychain):
        assert secret.encode() not in stored
        assert secret not in result.output
    assert b"[REDACTED:keys.hibp]" in stored


def test_the_cli_registers_the_keys_of_the_adapters_it_knows_at_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_keyring: MemoryKeyring
) -> None:
    from cli_support import replace_dependencies, runner

    from vante.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    replace_dependencies(monkeypatch, registry=lambda: _registry_needing_keys("hibp"))
    fake_keyring.set_password(KEYRING_SERVICE, "keys.hibp", "hibp-keychain-only-15")

    runner.invoke(app, ["ls"])

    assert process_redactor().redact_text("hibp-keychain-only-15") == "[REDACTED:keys.hibp]"
