"""Defensive redaction at storage, logging and error boundaries (ADR-0014)."""

# ruff: noqa: S105 -- all keys in these tests are deliberately fake.

import logging
import traceback
from pathlib import Path
from typing import Any, override

import httpx2
import keyring
import keyring.errors
import pytest
from conftest import MemoryKeyring
from keyring.backend import KeyringBackend
from pydantic import JsonValue

from vante.adapters.registry import Registry
from vante.config import load_config
from vante.keys import KEYRING_SERVICE, adapter_key, provider_key, register_process_secrets
from vante.redaction import (
    MIN_SECRET_LENGTH,
    RedactingFilter,
    Redactor,
    configure_redactor,
    install_logging_redaction,
    process_redactor,
    reset_redactor,
)


def test_replaces_configured_secrets_with_config_path_placeholder() -> None:
    redactor = Redactor(
        {
            "providers.anthropic.api_key": "sk-ant-api03-verysecretvalue",
            "keys.shodan": "shodan-key-987654321",
        }
    )

    text = (
        "request to https://api.shodan.io?key=shodan-key-987654321 "
        "with auth sk-ant-api03-verysecretvalue failed"
    )

    assert redactor.redact_text(text) == (
        "request to https://api.shodan.io?key=[REDACTED:keys.shodan] "
        "with auth [REDACTED:providers.anthropic.api_key] failed"
    )


def test_ignores_values_shorter_than_eight_characters() -> None:
    assert MIN_SECRET_LENGTH == 8
    redactor = Redactor(
        {
            "keys.too_short": "1234567",
            "keys.just_long_enough": "12345678",
        }
    )

    assert redactor.redact_text("short=1234567 exact=12345678") == (
        "short=1234567 exact=[REDACTED:keys.just_long_enough]"
    )


def test_replaces_longest_matches_first_and_handles_regex_metacharacters() -> None:
    redactor = Redactor(
        {
            "keys.base": "secret+key",
            "keys.extended": "secret+key[v2].*",
            "keys.duplicate_b": "shared-secret-value",
            "keys.duplicate_a": "shared-secret-value",
        }
    )

    assert redactor.redact_text("a=secret+key[v2].* b=secret+key c=shared-secret-value") == (
        "a=[REDACTED:keys.extended] b=[REDACTED:keys.base] c=[REDACTED:keys.duplicate_a]"
    )


def test_also_redacts_percent_encoded_form_of_secrets_but_never_short_ones() -> None:
    redactor = Redactor(
        {
            "keys.special": "sec+ret/key=123",
            "keys.short_special": "a/b/c",
        }
    )

    assert redactor.redact_text(
        "raw=sec+ret/key=123 enc=sec%2Bret%2Fkey%3D123 short=a%2Fb%2Fc"
    ) == ("raw=[REDACTED:keys.special] enc=[REDACTED:keys.special] short=a%2Fb%2Fc")


def test_add_registers_new_secret_and_ignores_short_values() -> None:
    redactor = Redactor()
    assert redactor.is_empty

    redactor.add("keys.short", "tiny")
    assert redactor.is_empty

    redactor.add("keys.shodan", "shodan-keychain-9999")
    assert not redactor.is_empty
    assert redactor.redact_text("got shodan-keychain-9999") == "got [REDACTED:keys.shodan]"


def test_redact_bytes_redacts_exact_matches_in_text_and_binary_data() -> None:
    redactor = Redactor({"keys.shodan": "shodan-secret-12345"})

    text_bytes = b'{"url": "https://api.shodan.io?key=shodan-secret-12345"}\n'
    assert redactor.redact_bytes(text_bytes) == (
        b'{"url": "https://api.shodan.io?key=[REDACTED:keys.shodan]"}\n'
    )

    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\xff\xfeshodan-secret-12345"
    assert redactor.redact_bytes(png_bytes) == png_bytes.replace(
        b"shodan-secret-12345", b"[REDACTED:keys.shodan]"
    )


def test_redact_attributes_and_value_recurse_through_keys_and_nested_containers() -> None:
    redactor = Redactor({"keys.hibp": "hibp-secret-token-42"})

    attributes: dict[str, JsonValue] = {
        "header": "hibp-secret-token-42",
        "url:hibp-secret-token-42": ["ok", {"nested": "prefix hibp-secret-token-42"}],
        "count": 3,
        "score": 0.95,
        "verified": True,
        "empty": None,
    }
    assert redactor.redact_attributes(attributes) == {
        "header": "[REDACTED:keys.hibp]",
        "url:[REDACTED:keys.hibp]": ["ok", {"nested": "prefix [REDACTED:keys.hibp]"}],
        "count": 3,
        "score": 0.95,
        "verified": True,
        "empty": None,
    }

    assert redactor.redact_value(("hibp-secret-token-42", b"hibp-secret-token-42", 7)) == (
        "[REDACTED:keys.hibp]",
        b"[REDACTED:keys.hibp]",
        7,
    )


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

    register_process_secrets(env)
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
        register_process_secrets(env)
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

    register_process_secrets(env)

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


def test_process_secrets_cover_every_registered_adapters_keychain_only_keys(
    tmp_path: Path, fake_keyring: MemoryKeyring
) -> None:
    fake_keyring.set_password(KEYRING_SERVICE, "keys.hibp", "hibp-keychain-only-31")

    register_process_secrets(
        {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}, registry=lambda: _registry_needing_keys("hibp")
    )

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

    register_process_secrets(
        {"XDG_CONFIG_HOME": str(xdg)}, registry=lambda: _registry_needing_keys("hibp")
    )

    assert process_redactor().redact_text("hibp-keychain-only-32") == "[REDACTED:keys.hibp]"


def test_process_secrets_cover_the_bundled_adapters_by_default(
    tmp_path: Path, fake_keyring: MemoryKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vante.adapters import registry as registry_module

    monkeypatch.setattr(
        registry_module, "bundled_registry", lambda: _registry_needing_keys("shodan")
    )
    fake_keyring.set_password(KEYRING_SERVICE, "keys.shodan", "shodan-keychain-only-33")

    register_process_secrets({"XDG_CONFIG_HOME": str(tmp_path / "xdg")})

    assert process_redactor().redact_text("shodan-keychain-only-33") == "[REDACTED:keys.shodan]"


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
    reset_redactor()
    assert process_redactor().is_empty


def test_redacting_filter_redacts_messages_args_urls_tracebacks_and_preserves_numbers() -> None:
    redactor = Redactor(
        {
            "keys.shodan": "shodan-log-secret-42",
            "keys.short": "tiny123",
        }
    )
    records: list[str] = []

    class _Collector(logging.Handler):
        @override
        def emit(self, record: logging.LogRecord) -> None:
            records.append(self.format(record))

    handler = _Collector()
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    handler.addFilter(RedactingFilter(redactor))

    logger = logging.getLogger("vante.test.redacting_filter")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        logger.info(
            "fetched %d items in %.2fs from %s short=%s",
            3,
            1.25,
            httpx2.URL("https://api.shodan.io/host?key=shodan-log-secret-42"),
            "tiny123",
        )
        logger.warning(
            "mapping %(key)s count=%(n)d",
            {"key": "shodan-log-secret-42", "n": 7},
        )
        try:
            raise RuntimeError("upstream rejected shodan-log-secret-42")
        except RuntimeError:
            logger.exception("call failed with shodan-log-secret-42")
    finally:
        logger.removeHandler(handler)

    assert records[0] == (
        "INFO fetched 3 items in 1.25s from "
        "https://api.shodan.io/host?key=[REDACTED:keys.shodan] short=tiny123"
    )
    assert records[1] == "WARNING mapping [REDACTED:keys.shodan] count=7"
    assert "shodan-log-secret-42" not in records[2]
    assert "[REDACTED:keys.shodan]" in records[2]
    assert "RuntimeError: upstream rejected [REDACTED:keys.shodan]" in records[2]


def test_process_logging_redaction_covers_child_loggers_and_is_idempotent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = load_config(
        env={
            "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
            "VANTE_KEYS__SHODAN": "shodan-child-logger-key",
            "VANTE_KEYS__SHORT": "1234567",
        }
    )
    configure_redactor(config)
    install_logging_redaction()
    install_logging_redaction()

    child = logging.getLogger("vante.test.child.deep")
    with caplog.at_level(logging.INFO, logger="vante.test.child.deep"):
        child.info("leaked %s%s and short %s", "shodan-child-", "logger-key", "1234567")

    assert "shodan-child-logger-key" not in caplog.text
    assert "[REDACTED:keys.shodan]" in caplog.text
    assert "1234567" in caplog.text


async def test_store_redacts_evidence_entities_relations_and_claims_on_write(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    from vante.schema import Entity, EntityType, RelationType
    from vante.store import AdapterRun, AnalystInput, Relation, Store

    secret = "shodan-store-secret-99"
    short = "tiny123"
    redactor = Redactor({"keys.shodan": secret, "keys.short": short})
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

    async with await Store.open(tmp_path, redactor=redactor) as store:
        async with store.write() as tx:
            await tx.add_investigation("case-1")
            ev_input = await tx.record_evidence(
                AnalystInput("case-1", f"seed using {secret} and {short}")
            )
            ev_run = await tx.record_evidence(
                AdapterRun(
                    investigation="case-1",
                    adapter="shodan",
                    adapter_version="0.1.0",
                    contract_version="1",
                    image_digest=None,
                    command=f"shodan-adapter --key {secret} --short {short}",
                    started_at=now,
                    ended_at=now,
                    egress=f"proxy://user:{secret}@proxy.example:3128",
                    endpoint=f"https://api.shodan.io/host?key={secret}",
                    exit_status=0,
                )
            )
            domain = await tx.upsert_entity(
                Entity(
                    type=EntityType.DOMAIN,
                    value="example.com",
                    attributes={
                        "raw_header": f"Bearer {secret}",
                        f"key_{secret}": {"nested": [secret, short]},
                    },
                ),
                evidence=ev_run,
            )
            ip = await tx.upsert_entity(
                Entity(type=EntityType.IP, value="192.0.2.10"),
                evidence=ev_run,
            )
            url = await tx.upsert_entity(
                Entity(
                    type=EntityType.URL,
                    value=f"https://api.shodan.io/host?key={secret}",
                    attributes={"note": secret},
                ),
                evidence=ev_run,
            )
            rel = await tx.upsert_relation(
                Relation(
                    type=RelationType.RESOLVES_TO,
                    source=domain.id,
                    target=ip.id,
                    attributes={"via": secret, "short": short},
                ),
                evidence=ev_run,
            )
            claim = await tx.propose_claim(
                Entity(
                    type=EntityType.DOCUMENT,
                    value=f"Report for {secret}",
                    attributes={"excerpt": secret},
                ),
                investigation="case-1",
                confidence=0.8,
                rationale=f"matched token {secret} ({short})",
                evidence=[ev_input],
            )
            confirmed = await tx.confirm_claim(
                claim.id,
                investigation="case-1",
                note=f"verified with {secret}",
            )

        stored_input = await store.get_evidence(ev_input)
        assert isinstance(stored_input.record, AnalystInput)
        assert stored_input.record.description == "seed using [REDACTED:keys.shodan] and tiny123"

        stored_run = await store.get_evidence(ev_run)
        assert isinstance(stored_run.record, AdapterRun)
        assert (
            stored_run.record.command
            == "shodan-adapter --key [REDACTED:keys.shodan] --short tiny123"
        )
        assert stored_run.record.egress == "proxy://user:[REDACTED:keys.shodan]@proxy.example:3128"
        assert stored_run.record.endpoint == "https://api.shodan.io/host?key=[REDACTED:keys.shodan]"

        assert domain.attributes == {
            "raw_header": "Bearer [REDACTED:keys.shodan]",
            "key_[REDACTED:keys.shodan]": {"nested": ["[REDACTED:keys.shodan]", "tiny123"]},
        }
        assert url.value == "https://api.shodan.io/host?key=[REDACTED:keys.shodan]"
        assert url.normalized_key == "https://api.shodan.io/host?key=[REDACTED:keys.shodan]"
        assert rel.attributes == {"via": "[REDACTED:keys.shodan]", "short": "tiny123"}

        assert isinstance(confirmed.asserts, Entity)
        assert confirmed.asserts.value == "Report for [REDACTED:keys.shodan]"
        assert confirmed.asserts.attributes == {"excerpt": "[REDACTED:keys.shodan]"}
        assert confirmed.rationale == "matched token [REDACTED:keys.shodan] (tiny123)"

    for db_file in tmp_path.glob("vante.db*"):
        assert secret.encode("utf-8") not in db_file.read_bytes()


async def test_store_artifacts_hash_redacted_text_and_binary_content(
    tmp_path: Path,
) -> None:
    import hashlib

    from vante.store import Store

    secret = "shodan-artifact-key-88"
    short = "abc1234"
    redactor = Redactor({"keys.shodan": secret, "keys.short": short})
    expected_text = b'{"token": "[REDACTED:keys.shodan]", "short": "abc1234"}\n'
    expected_sha = hashlib.sha256(expected_text).hexdigest()

    src_text = tmp_path / "raw.json"
    src_text.write_bytes(f'{{"token": "{secret}", "short": "{short}"}}\n'.encode())
    binary_bytes = b"\x89PNG\r\n\x1a\n\xff\xfe" + secret.encode("utf-8")
    src_binary = tmp_path / "capture.png"
    src_binary.write_bytes(binary_bytes)

    project = tmp_path / "project"
    project.mkdir()

    async with await Store.open(project, redactor=redactor) as store:
        sha_from_bytes = await store.put_artifact(src_text.read_bytes())
        sha_from_file = await store.put_artifact_file(src_text)
        sha_bin_bytes = await store.put_artifact(binary_bytes)
        sha_bin_file = await store.put_artifact_file(src_binary)

        assert sha_from_bytes == expected_sha
        assert sha_from_file == expected_sha
        assert store.artifact_path(expected_sha).read_bytes() == expected_text
        assert secret.encode("utf-8") not in store.artifact_path(expected_sha).read_bytes()

        safe_binary = binary_bytes.replace(secret.encode(), b"[REDACTED:keys.shodan]")
        expected_bin_sha = hashlib.sha256(safe_binary).hexdigest()
        assert sha_bin_bytes == expected_bin_sha
        assert sha_bin_file == expected_bin_sha
        assert store.artifact_path(expected_bin_sha).read_bytes() == safe_binary


async def test_store_uses_process_redactor_by_default(tmp_path: Path) -> None:
    from vante.schema import Entity, EntityType
    from vante.store import AnalystInput, Store

    secret = "shodan-process-default-99"
    config = load_config(
        env={
            "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
            "VANTE_KEYS__SHODAN": secret,
        }
    )
    configure_redactor(config)
    project = tmp_path / "project"
    project.mkdir()

    async with await Store.open(project) as store:
        async with store.write() as tx:
            await tx.add_investigation("case-1")
            ev = await tx.record_evidence(AnalystInput("case-1", f"note {secret}"))
            entity = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="example.com", attributes={"k": secret}),
                evidence=ev,
            )

        assert entity.attributes == {"k": "[REDACTED:keys.shodan]"}

    assert (project / "vante.db").is_file()
    for db_file in project.glob("vante.db*"):
        assert secret.encode("utf-8") not in db_file.read_bytes()


async def test_ingest_redacts_artifacts_runner_artifacts_and_records_post_redaction_hashes(
    tmp_path: Path,
) -> None:
    import hashlib
    from datetime import UTC, datetime, timedelta

    from vante.adapters.base import AdapterManifest, AdapterScope
    from vante.ingest import AdapterRunMetadata, RunnerArtifact, ingest
    from vante.schema import (
        CONTRACT_VERSION,
        AdapterInfo,
        ArtifactRecord,
        EntityRecord,
        EntityType,
        HeaderRecord,
    )
    from vante.store import AdapterRun, ArtifactRef, Store

    secret = "shodan-ingest-secret-77"
    redactor = Redactor({"keys.shodan": secret})
    artifact_dir = tmp_path / "out"
    artifact_dir.mkdir()
    raw_artifact_bytes = f'{{"query": "https://api.shodan.io?key={secret}"}}\n'.encode()
    raw_artifact = artifact_dir / "response.json"
    raw_artifact.write_bytes(raw_artifact_bytes)
    raw_sha = hashlib.sha256(raw_artifact_bytes).hexdigest()

    expected_redacted_artifact = b'{"query": "https://api.shodan.io?key=[REDACTED:keys.shodan]"}\n'
    expected_artifact_sha = hashlib.sha256(expected_redacted_artifact).hexdigest()

    raw_stderr = f"warning: auth header {secret}\n".encode()
    expected_redacted_stderr = b"warning: auth header [REDACTED:keys.shodan]\n"
    expected_stderr_sha = hashlib.sha256(expected_redacted_stderr).hexdigest()

    manifest = AdapterManifest(
        name="fake-shodan",
        version="0.1.0",
        accepts=frozenset({EntityType.DOMAIN}),
        produces=frozenset({EntityType.DOMAIN}),
        scope=AdapterScope.PASSIVE,
        batch=False,
        timeout=timedelta(seconds=30),
        proxy=True,
        required_keys=frozenset({"shodan"}),
    )
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    run = AdapterRunMetadata(
        manifest=manifest,
        inputs=(),
        investigation="case-1",
        started_at=now,
        ended_at=now,
        command=f"fake-shodan --key {secret}",
        egress="direct",
        endpoint=f"https://api.shodan.io/dns?key={secret}",
        image_digest=None,
        exit_status=0,
        artifacts=(RunnerArtifact(content=raw_stderr, media_type="text/plain"),),
    )
    records = [
        HeaderRecord(
            contract_version=CONTRACT_VERSION,
            adapter=AdapterInfo(name="fake-shodan", version="0.1.0"),
        ),
        EntityRecord(
            ref="d1",
            type=EntityType.DOMAIN,
            value="example.com",
            attributes={"leaked": f"token={secret}"},
        ),
        ArtifactRecord(sha256=raw_sha, path="response.json", media_type="application/json"),
    ]

    project = tmp_path / "project"
    project.mkdir()
    async with await Store.open(project, redactor=redactor) as store:
        async with store.write() as tx:
            await tx.add_investigation("case-1")
        summary = await ingest(store, run, records, artifact_dir=artifact_dir)

        evidence = await store.get_evidence(summary.evidence)
        assert isinstance(evidence.record, AdapterRun)
        assert evidence.record.artifacts == (
            ArtifactRef(expected_artifact_sha, "application/json"),
            ArtifactRef(expected_stderr_sha, "text/plain"),
        )
        assert store.artifact_path(expected_artifact_sha).read_bytes() == expected_redacted_artifact
        assert store.artifact_path(expected_stderr_sha).read_bytes() == expected_redacted_stderr

        entity = await store.get_entity(summary.new_entities[0])
        assert entity.attributes == {"leaked": "token=[REDACTED:keys.shodan]"}

    assert (project / "vante.db").is_file()
    for db_file in project.glob("vante.db*"):
        assert secret.encode("utf-8") not in db_file.read_bytes()
    for art_file in (project / "artifacts").iterdir():
        assert secret.encode("utf-8") not in art_file.read_bytes()


async def test_ingest_redacts_secrets_in_ingest_error_messages(tmp_path: Path) -> None:
    from collections.abc import AsyncGenerator
    from datetime import UTC, datetime, timedelta

    from vante.adapters.base import AdapterManifest, AdapterScope
    from vante.ingest import AdapterRunMetadata, IngestError, ingest
    from vante.schema import ContractRecord, EntityType
    from vante.store import Store

    secret = "shodan-error-secret-55"
    redactor = Redactor({"keys.shodan": secret})
    manifest = AdapterManifest(
        name="fake-shodan",
        version="0.1.0",
        accepts=frozenset({EntityType.DOMAIN}),
        produces=frozenset({EntityType.DOMAIN}),
        scope=AdapterScope.PASSIVE,
        batch=False,
        timeout=timedelta(seconds=30),
        proxy=True,
        required_keys=frozenset({"shodan"}),
    )
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    run = AdapterRunMetadata(
        manifest=manifest,
        inputs=(),
        investigation="case-1",
        started_at=now,
        ended_at=now,
        command="fake-shodan",
        egress="direct",
        endpoint=None,
        image_digest=None,
        exit_status=0,
    )

    async def failing_stream() -> AsyncGenerator[ContractRecord]:
        raise RuntimeError(f"upstream failed for key {secret}")
        yield  # pragma: no cover

    project = tmp_path / "project"
    project.mkdir()
    artifact_dir = tmp_path / "out"
    artifact_dir.mkdir()
    async with await Store.open(project, redactor=redactor) as store:
        with pytest.raises(IngestError) as exc_info:
            await ingest(store, run, failing_stream(), artifact_dir=artifact_dir)

    assert secret not in str(exc_info.value)
    assert "[REDACTED:keys.shodan]" in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def _fake_container_registry(
    *,
    name: str = "leaky-tool",
    required_keys: frozenset[str] = frozenset({"shodan", "hibp"}),
) -> object:
    from datetime import timedelta

    from vante.adapters.base import AdapterManifest, AdapterScope, Resources
    from vante.adapters.images import PinnedImage
    from vante.adapters.manifest import ManifestFile
    from vante.adapters.registry import ContainerAdapter, Registry
    from vante.schema import EntityType

    image = PinnedImage(
        repository="ghcr.io/vante/leaky-tool",
        tag="0.1.0",
        digest="sha256:" + "a" * 64,
    )
    resources = Resources(
        memory=256 * 1024 * 1024,
        cpus=1.0,
        pids=64,
        tmpfs_size=32 * 1024 * 1024,
    )
    manifest = AdapterManifest(
        name=name,
        version="0.1.0",
        accepts=frozenset({EntityType.DOMAIN}),
        produces=frozenset({EntityType.DOMAIN, EntityType.DOCUMENT}),
        scope=AdapterScope.PASSIVE,
        batch=False,
        timeout=timedelta(seconds=30),
        proxy=True,
        required_keys=required_keys,
        image=image,
        resources=resources,
    )
    manifest_file = ManifestFile.model_validate(
        {
            "accepts": ["domain"],
            "produces": ["domain", "document"],
            "scope": "passive",
            "batch": False,
            "timeout": 30,
            "proxy": True,
            "required_keys": sorted(required_keys),
            "resources": {"memory": "256m", "cpus": 1.0, "pids": 64, "tmpfs_size": "32m"},
            "hardening_exceptions": [],
        }
    )
    return Registry(
        adapters={
            name: ContainerAdapter(name=name, manifest_file=manifest_file, manifest=manifest)
        },
        images={name: image},
    )


async def test_fake_container_echoes_no_raw_keys_to_stderr_artifact_or_entity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_keyring: MemoryKeyring,
) -> None:
    import hashlib
    import os

    from fake_containers import FakeContainerCli, jsonl

    from vante.adapters.registry import Registry
    from vante.project import init_project, new_investigation
    from vante.runner import run_adapter
    from vante.schema import (
        CONTRACT_VERSION,
        AdapterInfo,
        ArtifactRecord,
        ClaimRecord,
        EntityRecord,
        EntityType,
        HeaderRecord,
        VanteId,
    )
    from vante.store import AdapterRun, Store

    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)

    secret = "shodan-e2e-secret-9999"
    keychain_secret = "hibp-keychain-secret-8888"
    short_secret = "abc1234"

    xdg = tmp_path / "xdg"
    config_file = xdg / "vante" / "config.toml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text(
        f'[keys]\nshodan = "{secret}"\nshort = "{short_secret}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    fake_keyring.set_password(KEYRING_SERVICE, "keys.hibp", keychain_secret)

    project = await init_project(tmp_path / "case")
    await new_investigation(project, "inv-1", ["domain:example.com"])

    raw_artifact = (
        f'{{"shodan": "{secret}", "hibp": "{keychain_secret}", "short": "{short_secret}"}}\n'
    ).encode()
    raw_artifact_sha = hashlib.sha256(raw_artifact).hexdigest()
    raw_stderr = (f"debug: shodan={secret} hibp={keychain_secret} short={short_secret}\n").encode()

    records = jsonl(
        HeaderRecord(
            contract_version=CONTRACT_VERSION,
            adapter=AdapterInfo(name="leaky-tool", version="0.1.0"),
        ),
        EntityRecord(
            ref="sub1",
            type=EntityType.DOMAIN,
            value="api.example.com",
            attributes={
                "auth": f"Bearer {secret}",
                "backup": keychain_secret,
                "short": short_secret,
            },
        ),
        ClaimRecord(
            asserts=EntityRecord(
                ref="doc1",
                type=EntityType.DOCUMENT,
                value=f"Note {secret}",
                attributes={"key": keychain_secret},
            ),
            confidence=0.7,
            rationale=f"found via {secret} and {short_secret}",
        ),
        ArtifactRecord(sha256=raw_artifact_sha, path="capture.json", media_type="application/json"),
    )
    cli = FakeContainerCli(
        stdout=records,
        stderr=raw_stderr,
        writes={"capture.json": raw_artifact},
    )
    registry = _fake_container_registry()
    assert isinstance(registry, Registry)

    result = await run_adapter(
        project,
        "leaky-tool",
        VanteId.parse("e1"),
        "inv-1",
        registry=registry,
        containers=cli,
    )

    assert len(result.new_entities) == 1
    assert result.new_entities[0].attributes == {
        "auth": "Bearer [REDACTED:keys.shodan]",
        "backup": "[REDACTED:keys.hibp]",
        "short": short_secret,
    }

    async with await Store.open(project) as store:
        evidence = await store.get_evidence(result.summary.evidence)
        assert isinstance(evidence.record, AdapterRun)
        assert len(evidence.record.artifacts) == 2
        stored_contents = [
            store.artifact_path(ref.sha256).read_text("utf-8") for ref in evidence.record.artifacts
        ]
        assert (
            '{"shodan": "[REDACTED:keys.shodan]", "hibp": "[REDACTED:keys.hibp]", '
            f'"short": "{short_secret}"}}\n'
        ) in stored_contents
        assert (
            f"debug: shodan=[REDACTED:keys.shodan] hibp=[REDACTED:keys.hibp] short={short_secret}\n"
        ) in stored_contents

        claim = await store.get_claim(result.summary.claims[0])
        assert claim.rationale == f"found via [REDACTED:keys.shodan] and {short_secret}"

    # Verify raw database bytes and every artifact file on disk contain zero unredacted secrets.
    assert (project / "vante.db").is_file()
    for db_file in project.glob("vante.db*"):
        raw_db = db_file.read_bytes()
        assert secret.encode("utf-8") not in raw_db
        assert keychain_secret.encode("utf-8") not in raw_db

    artifact_files = [f for f in (project / "artifacts").rglob("*") if f.is_file()]
    assert len(artifact_files) == 2, [f.name for f in artifact_files]
    for art_file in artifact_files:
        raw_bytes = art_file.read_bytes()
        assert secret.encode("utf-8") not in raw_bytes
        assert keychain_secret.encode("utf-8") not in raw_bytes


async def test_failing_container_and_native_adapters_redact_secrets_from_error_messages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_keyring: MemoryKeyring,
) -> None:
    import os
    from collections.abc import AsyncIterator
    from datetime import timedelta

    import httpx2
    from fake_containers import FakeContainerCli

    from vante.adapters.base import AdapterManifest, AdapterRunError, AdapterScope, RunContext
    from vante.adapters.registry import NativeAdapter, Registry
    from vante.config import Config
    from vante.project import init_project, new_investigation
    from vante.runner import run_adapter
    from vante.schema import ContractRecord, EntityType, VanteId

    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)

    secret = "shodan-fail-secret-4444"
    keychain_secret = "hibp-fail-secret-5555"
    short_secret = "short77"

    xdg = tmp_path / "xdg"
    config_file = xdg / "vante" / "config.toml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text(
        f'[keys]\nshodan = "{secret}"\nshort = "{short_secret}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    fake_keyring.set_password(KEYRING_SERVICE, "keys.hibp", keychain_secret)

    project = await init_project(tmp_path / "case")
    await new_investigation(project, "inv-1", ["domain:example.com"])

    # 1) Failing container adapter echoing secrets into stderr
    container_registry = _fake_container_registry()
    assert isinstance(container_registry, Registry)
    failing_cli = FakeContainerCli(
        exit_status=1,
        stderr=f"fatal: key={secret} backup={keychain_secret} short={short_secret}\n".encode(),
    )
    with pytest.raises(AdapterRunError) as container_err:
        await run_adapter(
            project,
            "leaky-tool",
            VanteId.parse("e1"),
            "inv-1",
            registry=container_registry,
            containers=failing_cli,
        )
    container_msg = str(container_err.value)
    assert secret not in container_msg
    assert keychain_secret not in container_msg
    assert "[REDACTED:keys.shodan]" in container_msg
    assert "[REDACTED:keys.hibp]" in container_msg
    assert short_secret in container_msg

    # 2) Failing native adapter raising an error containing secrets
    class _FailingNative:
        manifest = AdapterManifest(
            name="leaky-native",
            version="0.1.0",
            accepts=frozenset({EntityType.DOMAIN}),
            produces=frozenset({EntityType.DOMAIN}),
            scope=AdapterScope.PASSIVE,
            batch=False,
            timeout=timedelta(seconds=30),
            proxy=True,
            required_keys=frozenset({"shodan", "hibp"}),
        )

        async def run(self, context: RunContext[Config]) -> AsyncIterator[ContractRecord]:
            raise RuntimeError(
                f"request failed with {secret}, {keychain_secret} and {short_secret}"
            )
            yield  # pragma: no cover

    native_registry = Registry(
        adapters={
            "leaky-native": NativeAdapter(
                adapter=_FailingNative(),
                settings=lambda cfg: cfg,
                endpoint=lambda _s: None,
            )
        }
    )
    with pytest.raises(AdapterRunError) as native_err:
        await run_adapter(
            project,
            "leaky-native",
            VanteId.parse("e1"),
            "inv-1",
            transport=httpx2.MockTransport(lambda _req: httpx2.Response(200)),
            registry=native_registry,
        )
    native_msg = str(native_err.value)
    assert secret not in native_msg
    assert keychain_secret not in native_msg
    assert "[REDACTED:keys.shodan]" in native_msg
    assert "[REDACTED:keys.hibp]" in native_msg
    assert short_secret in native_msg
    shown = "".join(traceback.format_exception(native_err.value))
    assert secret not in shown
    assert keychain_secret not in shown


def test_cli_redacts_secrets_from_error_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import os

    from fake_containers import FakeContainerCli
    from typer.testing import CliRunner

    from vante import cli as cli_module
    from vante.adapters.registry import Registry
    from vante.project import init_project, new_investigation

    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)

    secret = "shodan-cli-secret-3333"
    xdg = tmp_path / "xdg"
    config_file = xdg / "vante" / "config.toml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text(f'[keys]\nshodan = "{secret}"\n', encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    project = asyncio.run(init_project(tmp_path / "case"))
    asyncio.run(new_investigation(project, "inv-1", ["domain:example.com"]))
    monkeypatch.chdir(project)

    registry = _fake_container_registry()
    assert isinstance(registry, Registry)
    failing_cli = FakeContainerCli(
        exit_status=2,
        stderr=f"boom: {secret}\n".encode(),
    )
    monkeypatch.setattr(cli_module, "adapter_registry", lambda: registry)
    monkeypatch.setattr(cli_module, "container_cli", lambda: failing_cli)
    # The built-in specialists name adapters this fake registry lacks; `dev run`'s blackboard
    # (ADR-0023) would refuse them before the run.
    no_specialists = tmp_path / "specialists"
    no_specialists.mkdir()
    monkeypatch.setattr(cli_module, "specialists_dir", lambda: no_specialists)

    result = CliRunner().invoke(cli_module.app, ["dev", "run", "leaky-tool", "e1"])

    assert result.exit_code == 1
    assert secret not in result.output
    assert "[REDACTED:keys.shodan]" in result.output


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
def test_httpx_logging_still_hides_the_entire_query(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, library: str
) -> None:
    from vante.egress import install_log_scrubbing

    # vante doesn't depend on httpx; it is here only as long as a dependency installs it.
    url_type = pytest.importorskip(library).URL
    install_log_scrubbing()
    configure_redactor(
        load_config(env={"XDG_CONFIG_HOME": str(tmp_path), "VANTE_KEYS__TEST": "configured-key"})
    )
    with caplog.at_level(logging.INFO, logger=library):
        logging.getLogger(library).info(
            "GET %s", url_type("https://example.org/?key=configured-key&private=other")
        )
    assert "https://example.org/?***" in caplog.text
    assert "private=other" not in caplog.text


async def test_file_redaction_streams_split_secrets_and_verifies_original_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    from vante.store import ArtifactChangedError, Store, artifacts

    monkeypatch.setattr(artifacts, "_CHUNK", 5)
    redactor = Redactor({"keys.short": "abcdefgh", "keys.long": "abcdefghijk"})
    source = tmp_path / "capture"
    data = b"\xffxabcdefghijkabcdefghijk-abcdefgh\x00"
    source.write_bytes(data)
    expected = b"\xffx[REDACTED:keys.long][REDACTED:keys.long]-[REDACTED:keys.short]\x00"
    project = tmp_path / "case"
    project.mkdir()
    async with await Store.open(project, redactor=redactor) as store:
        digest = await store.put_artifact_file(
            source, expected_sha256=hashlib.sha256(data).hexdigest()
        )
        assert digest == hashlib.sha256(expected).hexdigest()
        assert store.artifact_path(digest).read_bytes() == expected
        source.write_bytes(b"changed")
        with pytest.raises(ArtifactChangedError):
            await store.put_artifact_file(source, expected_sha256=hashlib.sha256(data).hexdigest())
        assert list((project / "artifacts").iterdir()) == [store.artifact_path(digest)]


def test_late_child_handler_receives_redacted_structured_fields() -> None:
    from io import StringIO

    # Use only synthetic input and a private logger so even a failed redaction
    # cannot send the test record to application or pytest handlers.
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-marker"}))
    logger = logging.Logger("vante.test.extra")
    logger.propagate = False
    output = StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(logging.Formatter("%(message)s %(label)s %(metadata)s"))
    logger.addHandler(handler)
    logger.warning(
        "echo fixture-marker",
        extra={"label": "fixture-marker", "metadata": {"item": "fixture-marker"}},
    )
    assert output.getvalue() == (
        "echo [REDACTED:keys.demo] [REDACTED:keys.demo] {'item': '[REDACTED:keys.demo]'}\n"
    )


def test_a_seed_quoting_a_secret_is_refused_even_with_an_invalid_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    runner = CliRunner()
    assert runner.invoke(app, ["init"]).exit_code == 0
    secret = "sample-secret-812"
    monkeypatch.setenv("VANTE_KEYS__DEMO", secret)
    monkeypatch.setenv("VANTE_EGRESS__PROFILE", secret)
    result = runner.invoke(app, ["inv", "new", "case", "--seed", f"domain:{secret}.example"])
    assert result.exit_code == 1
    assert secret not in result.output
    assert not (tmp_path / "investigations" / "case").exists()
    assert secret.encode() not in (tmp_path / "vante.db").read_bytes()


@pytest.mark.parametrize("source", ["name", "project"])
def test_inv_new_refuses_secret_names_and_forbidden_project_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    runner = CliRunner()
    assert runner.invoke(app, ["init"]).exit_code == 0
    marker = "demo-slug-812"
    if source == "name":
        monkeypatch.setenv("VANTE_KEYS__DEMO", marker)
        name = f"case-{marker}"
    else:
        (tmp_path / "vante.toml").write_text(f'[keys]\ndemo = "{marker}"\n')
        name = "case"
    result = runner.invoke(app, ["inv", "new", name])
    assert result.exit_code == 1
    assert marker not in result.output
    assert not (tmp_path / "investigations" / name).exists()
    assert marker.encode() not in (tmp_path / "vante.db").read_bytes()


def test_structured_logging_cleans_extra_names_and_unused_arguments() -> None:
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-marker"}))
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        @override
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.Logger("vante.test.records")
    logger.propagate = False
    logger.addHandler(Capture())
    logger.warning(
        "event %(event)s",
        {"event": "ok", "unused": "fixture-marker"},
        extra={"fixture-marker": "value"},
    )
    (record,) = records
    assert record.getMessage() == "event ok"
    assert "fixture-marker" not in repr(record.args)
    assert "fixture-marker" not in vars(record)
    assert vars(record)["[REDACTED:keys.demo]"] == "value"


def test_seed_normalization_cannot_reveal_a_configured_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_KEYS__DEMO", "Fixture-Marker")
    runner = CliRunner()
    assert runner.invoke(app, ["init"]).exit_code == 0
    result = runner.invoke(app, ["inv", "new", "case", "--seed", "domain:Fixture-Marker.example"])
    assert "fixture-marker" not in result.output.lower()
    assert result.exit_code == 1
    assert not (tmp_path / "investigations" / "case").exists()
    assert b"fixture-marker" not in (tmp_path / "vante.db").read_bytes().lower()


def test_log_formatters_cannot_expose_logger_names_or_exception_fields() -> None:
    from io import StringIO

    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-marker"}))
    logger = logging.Logger("job.fixture-marker")
    logger.propagate = False
    output = StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(logging.Formatter("%(name)s %(message)s %(failure)s"))
    logger.addHandler(handler)
    logger.warning("echo fixture-marker", extra={"failure": ValueError("fixture-marker")})
    assert (
        output.getvalue()
        == "job.[REDACTED:keys.demo] echo [REDACTED:keys.demo] [REDACTED:keys.demo]\n"
    )


@pytest.mark.parametrize(
    ("args", "hint"),
    [
        (["export", "--format", "fixture-marker"], "--format"),
        (["fixture-marker"], "command"),
        (["--fixture-marker"], "option"),
    ],
)
def test_argument_validation_redacts_invalid_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], hint: str
) -> None:
    from rich.text import Text
    from typer.testing import CliRunner

    from vante.cli import app

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_KEYS__DEMO", "fixture-marker")
    result = CliRunner().invoke(app, args, color=True)
    assert result.exit_code == 2
    rendered = Text.from_ansi(result.output).plain
    assert "fixture-marker" not in rendered
    assert hint in rendered


def test_log_handlers_receive_formatted_tracebacks_without_raw_exception_objects() -> None:
    from io import StringIO

    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-marker"}))
    logger = logging.Logger("vante.test.decode")
    logger.propagate = False
    output = StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(logging.Formatter("%(message)s %(exc_info)s"))
    logger.addHandler(handler)
    payload = b"\xfffixture-marker"
    try:
        payload.decode()
    except UnicodeDecodeError:
        logger.exception("decode failed")
    rendered = output.getvalue()
    assert "fixture-marker" not in rendered
    assert "decode failed None" in rendered
    assert "UnicodeDecodeError" in rendered


def test_structured_logging_redacts_path_objects_and_preserves_numeric_fields() -> None:
    from io import StringIO

    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-marker"}))
    logger = logging.Logger("vante.test.paths")
    logger.propagate = False
    output = StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(logging.Formatter("%(message)s %(path)s %(nested)r %(count)03d"))
    logger.addHandler(handler)
    path = Path("folder/fixture-marker")
    logger.warning("read", extra={"path": path, "nested": [path], "count": 2})
    assert output.getvalue() == (
        "read folder/[REDACTED:keys.demo] ['folder/[REDACTED:keys.demo]'] 002\n"
    )


async def test_store_redacts_investigation_purpose_and_brief_on_write(tmp_path: Path) -> None:
    from vante.store import Store

    secret = "shodan-brief-secret-77"
    redactor = Redactor({"keys.shodan": secret, "keys.short": "tiny123"})

    async with await Store.open(tmp_path, redactor=redactor) as store:
        async with store.write() as tx:
            created = await tx.add_investigation("case-1", purpose=f"why {secret} tiny123")
            briefed = await tx.set_brief("case-1", f"so far: key {secret} leaked")

        assert created.purpose == "why [REDACTED:keys.shodan] tiny123"
        assert briefed.brief == "so far: key [REDACTED:keys.shodan] leaked"
        stored = await store.get_investigation("case-1")
        assert stored.purpose == "why [REDACTED:keys.shodan] tiny123"
        assert stored.brief == "so far: key [REDACTED:keys.shodan] leaked"

    for db_file in tmp_path.glob("vante.db*"):
        assert secret.encode("utf-8") not in db_file.read_bytes()


async def test_store_redacts_lead_rationale_report_error_and_their_audit_entries(
    tmp_path: Path,
) -> None:
    from vante.schema import Entity, EntityType
    from vante.store import Actor, AnalystInput, LeadState, Store

    secret = "shodan-lead-secret-55"
    redacted = "[REDACTED:keys.shodan]"
    redactor = Redactor({"keys.shodan": secret, "keys.short": "tiny123"})

    async with await Store.open(tmp_path, redactor=redactor) as store:
        async with store.write() as tx:
            await tx.add_investigation("case-1")
            ev = await tx.record_evidence(AnalystInput("case-1", "seed"))
            domain = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="example.com"), evidence=ev
            )
            done = await tx.create_lead(
                "case-1",
                specialist="infra",
                subjects=[domain.id],
                rationale=f"try key {secret} (tiny123)",
                proposed_by=Actor.LEAD_AGENT,
            )
            failed = await tx.create_lead(
                "case-1",
                specialist="infra",
                subjects=[domain.id],
                rationale="second pass",
                proposed_by=Actor.LEAD_AGENT,
            )
            for lead in (done.id, failed.id):
                await tx.transition_lead(lead, LeadState.APPROVED, actor=Actor.ANALYST)
                await tx.transition_lead(lead, LeadState.RUNNING, actor=Actor.SYSTEM)
            await tx.transition_lead(
                done.id,
                LeadState.DONE,
                actor=Actor.SYSTEM,
                result_summary=f"found {secret} in banner",
                details={"echo": [secret, "tiny123"]},
            )
            await tx.transition_lead(
                failed.id,
                LeadState.FAILED,
                actor=Actor.SYSTEM,
                error=f"401 for https://api.shodan.io/?key={secret}",
            )

        stored_done = await store.get_lead(done.id)
        assert stored_done.rationale == f"try key {redacted} (tiny123)"
        assert stored_done.result_summary == f"found {redacted} in banner"
        stored_failed = await store.get_lead(failed.id)
        assert stored_failed.error == f"401 for https://api.shodan.io/?key={redacted}"

        details = {entry.action: entry.details for entry in await store.audit_log("case-1")}
        assert details["lead_done"]["result_summary"] == f"found {redacted} in banner"
        assert details["lead_done"]["echo"] == [redacted, "tiny123"]
        assert details["lead_failed"]["error"] == f"401 for https://api.shodan.io/?key={redacted}"

    for db_file in tmp_path.glob("vante.db*"):
        assert secret.encode("utf-8") not in db_file.read_bytes()


async def test_store_redacts_appended_audit_details(tmp_path: Path) -> None:
    from vante.store import Actor, Store

    secret = "shodan-audit-secret-33"
    redacted = "[REDACTED:keys.shodan]"
    redactor = Redactor({"keys.shodan": secret, "keys.short": "tiny123"})

    async with await Store.open(tmp_path, redactor=redactor) as store:
        async with store.write() as tx:
            await tx.add_investigation("case-1")
            appended = await tx.append_audit(
                "case-1",
                actor=Actor.ANALYST,
                action="note",
                details={"text": f"pasted {secret}", f"k_{secret}": {"short": "tiny123"}},
            )

        expected = {"text": f"pasted {redacted}", f"k_{redacted}": {"short": "tiny123"}}
        assert appended.details == expected
        (stored,) = await store.audit_log("case-1")
        assert stored.details == expected

    for db_file in tmp_path.glob("vante.db*"):
        assert secret.encode("utf-8") not in db_file.read_bytes()


def test_inv_new_stores_and_echoes_a_redacted_purpose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    runner = CliRunner()
    assert runner.invoke(app, ["init"]).exit_code == 0
    secret = "sample-purpose-812"
    monkeypatch.setenv("VANTE_KEYS__DEMO", secret)
    result = runner.invoke(app, ["inv", "new", "case", "--purpose", f"check {secret} exposure"])
    assert result.exit_code == 0, result.output
    assert secret not in result.output
    assert "Purpose: check [REDACTED:keys.demo] exposure" in result.output
    for db_file in tmp_path.glob("vante.db*"):
        assert secret.encode() not in db_file.read_bytes()


def _global_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> Path:
    import os

    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    xdg = tmp_path / "xdg"
    config_file = xdg / "vante" / "config.toml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text(text, encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    return config_file


def test_invalid_global_config_names_the_file_and_every_bad_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    config_file = _global_config(tmp_path, monkeypatch, "[container]\ncli = 42\n[bogus]\nx = 1\n")

    result = CliRunner().invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert f"error: {config_file}:" in result.output
    assert "container.cli: Input should be a valid string" in result.output
    assert "bogus.x is not a known setting" in result.output


def test_invalid_global_config_withholds_secret_values_its_errors_would_echo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    secret = "fixture-global-secret-77"
    _global_config(
        tmp_path,
        monkeypatch,
        f'[keys]\nhibp = "{secret}"\n[container]\nextra_args = ["{secret}"]\n',
    )

    result = CliRunner().invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert secret not in result.output
    assert "container.extra_args: Value error, [REDACTED:keys.hibp] is not allowed" in (
        result.output
    )


@pytest.mark.parametrize(
    ("args", "usage_error"),
    [
        (["tool", "list"], "No such command 'tool'"),
        (["tools", "lst"], "No such command 'lst'"),
        (["doctor", "--bogus"], "No such option: --bogus"),
        (["inv", "new"], "Missing argument"),
    ],
)
def test_usage_errors_win_over_an_invalid_global_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], usage_error: str
) -> None:
    from rich.text import Text
    from typer.testing import CliRunner

    from vante.cli import app

    _global_config(tmp_path, monkeypatch, "[container]\ncli = 42\n")

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 2
    # Rich colours the usage error when it detects CI, splitting the text with ANSI codes.
    rendered = Text.from_ansi(result.output).plain
    assert usage_error in rendered
    assert "container.cli" not in rendered


def test_help_wins_over_an_invalid_global_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    _global_config(tmp_path, monkeypatch, "[container]\ncli = 42\n")

    result = CliRunner().invoke(app, ["tools", "info", "--help"])

    assert result.exit_code == 0
    assert "Show an adapter's manifest" in result.output


def test_usage_errors_redact_secrets_from_an_invalid_global_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    secret = "fixture-global-secret-78"
    _global_config(tmp_path, monkeypatch, f'[keys]\nhibp = "{secret}"\n[container]\ncli = 42\n')

    result = CliRunner().invoke(app, [secret])

    assert result.exit_code == 2
    assert secret not in result.output
    assert "No such command" in result.output


def test_unexpected_cli_errors_reach_the_traceback_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import traceback

    from typer.testing import CliRunner

    from vante import cli as cli_module

    secret = "fixture-unexpected-secret-1"
    _global_config(tmp_path, monkeypatch, f'[keys]\nhibp = "{secret}"\n')

    def explode(*_args: object, **_kwargs: object) -> None:
        try:
            raise LookupError(f"inner {secret}")
        except LookupError as inner:
            raise ValueError(f"outer {secret}") from inner

    monkeypatch.setattr(cli_module, "diagnose", explode)

    result = CliRunner().invoke(cli_module.app, ["doctor"])

    assert isinstance(result.exception, ValueError)
    shown = "".join(traceback.format_exception(result.exception))
    assert secret not in shown
    assert "outer [REDACTED:keys.hibp]" in shown
    assert secret not in result.output


async def test_run_adapter_redacts_any_error_it_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import traceback
    from collections.abc import AsyncIterator
    from datetime import timedelta

    from vante.adapters.base import AdapterManifest, AdapterScope, RunContext
    from vante.adapters.registry import NativeAdapter, Registry
    from vante.config import Config
    from vante.project import init_project, new_investigation
    from vante.runner import run_adapter
    from vante.schema import ContractRecord, EntityType, VanteId

    secret = "fixture-settings-secret-2"
    _global_config(tmp_path, monkeypatch, f'[keys]\nshodan = "{secret}"\n')
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "inv-1", ["domain:example.com"])

    class _Native:
        manifest = AdapterManifest(
            name="leaky-settings",
            version="0.1.0",
            accepts=frozenset({EntityType.DOMAIN}),
            produces=frozenset({EntityType.DOMAIN}),
            scope=AdapterScope.PASSIVE,
            batch=False,
            timeout=timedelta(seconds=30),
            proxy=True,
            required_keys=frozenset({"shodan"}),
        )

        async def run(self, context: RunContext[Config]) -> AsyncIterator[ContractRecord]:
            raise AssertionError("its settings fail before it runs")
            yield  # pragma: no cover

    def settings(config: Config) -> Config:
        raise OSError(2, f"no such file {secret}", f"/keys/{secret}")

    registry = Registry(
        adapters={
            "leaky-settings": NativeAdapter(
                adapter=_Native(), settings=settings, endpoint=lambda _s: None
            )
        }
    )
    with pytest.raises(OSError, match="no such file") as error:
        await run_adapter(
            project,
            "leaky-settings",
            VanteId.parse("e1"),
            "inv-1",
            transport=httpx2.MockTransport(lambda _req: httpx2.Response(200)),
            registry=registry,
        )

    shown = "".join(traceback.format_exception(error.value))
    assert secret not in shown
    assert "[REDACTED:keys.shodan]" in shown


def test_warnings_are_formatted_redacted() -> None:
    import warnings

    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-warning-3"}))

    shown = warnings.formatwarning(
        "deprecated fixture-warning-3", UserWarning, "fixture-warning-3.py", 7
    )

    assert "fixture-warning-3" not in shown
    assert "deprecated [REDACTED:keys.demo]" in shown


def test_uncaught_errors_reach_the_excepthook_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    seen: list[BaseException] = []
    monkeypatch.setattr(sys, "excepthook", lambda _t, value, _tb: seen.append(value))
    secret = "fixture-uncaught-5"
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": secret}))

    try:
        raise ValueError(f"boom {secret}")
    except ValueError as error:
        sys.excepthook(type(error), error, error.__traceback__)

    [shown] = seen
    assert secret not in "".join(traceback.format_exception(shown))
    assert "boom [REDACTED:keys.demo]" in str(shown)


def test_uncaught_thread_errors_reach_the_thread_excepthook_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    seen: list[BaseException | None] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: seen.append(args.exc_value))
    secret = "fixture-uncaught-6"
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": secret}))

    def explode() -> None:
        raise ValueError(f"thread {secret}")

    thread = threading.Thread(target=explode)
    thread.start()
    thread.join()

    [shown] = seen
    assert shown is not None
    assert secret not in "".join(traceback.format_exception(shown))
    assert "thread [REDACTED:keys.demo]" in str(shown)


def test_a_malformed_log_call_is_reported_by_logging_not_raised_into_the_caller(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": "fixture-malformed-4"}))
    logger = logging.getLogger("vante.test.malformed")
    logger.addHandler(handler := logging.StreamHandler())
    try:
        logger.error("bad %d from fixture-malformed-4", "not-a-number")
    finally:
        logger.removeHandler(handler)

    shown = capsys.readouterr().err
    assert "fixture-malformed-4" not in shown
    assert "bad %d from [REDACTED:keys.demo]" in shown


@pytest.mark.parametrize(
    "shown",
    [
        "AbCd+EfGh/IjKl==",  # the value itself
        "AbCd%2BEfGh/IjKl%3D%3D",  # quote(value): "/" is safe by default
        "AbCd%2BEfGh%2FIjKl%3D%3D",  # quote(value, safe=""), and quote_plus with no spaces
        "AbCd%2bEfGh%2fIjKl%3d%3d",  # lowercase hex escapes
        "AbCd%2bEfGh/IjKl%3D%3d",  # mixed
    ],
)
def test_redacts_percent_encoded_forms_of_a_secret(shown: str) -> None:
    redactor = Redactor({"keys.demo": "AbCd+EfGh/IjKl=="})

    assert redactor.redact_text(f"https://api.example/{shown}?x=1") == (
        "https://api.example/[REDACTED:keys.demo]?x=1"
    )
    assert redactor.redact_bytes(f"key={shown}".encode()) == b"key=[REDACTED:keys.demo]"


def test_redacts_a_secret_with_spaces_encoded_by_quote_plus() -> None:
    redactor = Redactor({"keys.demo": "pass phrase/with+plus"})

    assert redactor.redact_text("q=pass+phrase%2Fwith%2Bplus") == "q=[REDACTED:keys.demo]"


async def test_store_redacts_lead_specialist_audit_action_and_usage_role_and_model(
    tmp_path: Path,
) -> None:
    from vante.schema import Entity, EntityType
    from vante.store import Actor, AnalystInput, Store

    secret = "shodan-names-secret-66"
    redacted = "[REDACTED:keys.shodan]"
    redactor = Redactor({"keys.shodan": secret})

    async with await Store.open(tmp_path, redactor=redactor) as store:
        async with store.write() as tx:
            await tx.add_investigation("case-1")
            ev = await tx.record_evidence(AnalystInput("case-1", "seed"))
            domain = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="example.com"), evidence=ev
            )
            lead = await tx.create_lead(
                "case-1",
                specialist=f"infra-{secret}",  # an LLM proposal names it
                subjects=[domain.id],
                rationale="check the host",
                proposed_by=Actor.LEAD_AGENT,
            )
            await tx.append_audit("case-1", actor=Actor.SYSTEM, action=f"note {secret}")
            usage = await tx.record_usage(
                "case-1",
                role=f"lead {secret}",
                model=f"anthropic:{secret}",
                input_tokens=1,
                output_tokens=2,
                lead=lead.id,
            )

        assert lead.specialist == f"infra-{redacted}"
        assert (await store.get_lead(lead.id)).specialist == f"infra-{redacted}"
        entries = await store.audit_log("case-1")
        proposed = next(entry for entry in entries if entry.action == "lead_proposed")
        assert proposed.details["specialist"] == f"infra-{redacted}"
        assert f"note {redacted}" in {entry.action for entry in entries}
        assert (usage.role, usage.model) == (f"lead {redacted}", f"anthropic:{redacted}")
        (stored_usage,) = await store.list_usage("case-1")
        assert (stored_usage.role, stored_usage.model) == (usage.role, usage.model)

    for db_file in tmp_path.glob("vante.db*"):
        assert secret.encode("utf-8") not in db_file.read_bytes()


def test_an_exception_group_is_redacted_with_its_members() -> None:
    import subprocess
    import sys

    from vante.redaction import redact_exception

    secret = "fixture-group-secret-7"
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": secret}))
    member = subprocess.CalledProcessError(3, [sys.executable, "-c", "pass", secret])
    group = ExceptionGroup("tasks failed", [member, ValueError(f"plain {secret}")])

    shown = "".join(traceback.format_exception(redact_exception(group)))

    assert secret not in shown
    assert "[REDACTED:keys.demo]" in shown


def test_an_error_redacted_by_replacement_names_its_type_once() -> None:
    import subprocess

    from vante.redaction import redact_exception

    secret = "fixture-replaced-secret-8"
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": secret}))

    shown = str(redact_exception(subprocess.CalledProcessError(3, ["tool", secret])))

    # Python versions word the message differently; the stdlib's own wording is the reference.
    redacted = subprocess.CalledProcessError(3, ["tool", "[REDACTED:keys.demo]"])
    assert shown == f"CalledProcessError: {redacted}"


def test_unraisable_errors_reach_the_unraisablehook_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gc
    import sys

    seen: list[Any] = []
    monkeypatch.setattr(sys, "unraisablehook", seen.append)
    secret = "fixture-unraisable-9"
    configure_redactor(load_config(env={"VANTE_KEYS__DEMO": secret}))

    class _Named:
        @override
        def __repr__(self) -> str:
            return f"<leaky {secret}>"

    class _Leaky:
        def __del__(self) -> None:
            raise ValueError(f"boom {secret}")

    _Leaky()
    gc.collect()
    [args] = seen
    assert secret not in "".join(traceback.format_exception(args.exc_value))
    assert "boom [REDACTED:keys.demo]" in str(args.exc_value)

    # The object an unraisable error is reported for is named by its redacted repr.
    sys.unraisablehook(type(args)((None, None, None, f"failed {secret}", _Named())))
    reported = seen[-1]
    assert reported.object is None
    assert reported.err_msg == "failed [REDACTED:keys.demo]: <leaky [REDACTED:keys.demo]>"


@pytest.mark.parametrize(
    "args",
    [["init", "other"], ["ls"], ["graph"], ["export"], ["inv", "new", "case"]],
)
def test_commands_that_need_no_global_config_run_with_an_invalid_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    runner = CliRunner()
    assert runner.invoke(app, ["init"]).exit_code == 0
    _global_config(tmp_path, monkeypatch, "[container]\ncli = 42\n")

    result = runner.invoke(app, args)

    assert result.exit_code == 0, result.output
    assert "container.cli" not in result.output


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
    _global_config(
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
    from typer.testing import CliRunner

    from vante import cli as cli_module

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(cli_module, "adapter_registry", lambda: _registry_needing_keys("hibp"))
    fake_keyring.set_password(KEYRING_SERVICE, "keys.hibp", "hibp-keychain-only-15")

    CliRunner().invoke(cli_module.app, ["ls"])

    assert process_redactor().redact_text("hibp-keychain-only-15") == "[REDACTED:keys.hibp]"


def test_overlapping_secrets_are_redacted_whole() -> None:
    redactor = Redactor({"keys.a": "ABCDEFGH", "keys.b": "EFGHIJKL"})

    assert redactor.redact_text("x ABCDEFGHIJKL y") == "x [REDACTED:keys.a] y"
    assert (
        redactor.redact_text("x EFGHIJKLMN ABCDEFGH") == "x [REDACTED:keys.b]MN [REDACTED:keys.a]"
    )
    assert redactor.redact_bytes(b"\xffABCDEFGHIJKL") == b"\xff[REDACTED:keys.a]"
    assert b"".join(redactor.redact_chunks([b"ABCDEF", b"GHIJ", b"KL!"])) == (b"[REDACTED:keys.a]!")


def test_an_invalid_global_config_withholds_a_key_written_as_a_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    _global_config(
        tmp_path,
        monkeypatch,
        '[keys]\nhibp = 12345678901\n[container]\nextra_args = ["12345678901"]\n',
    )

    result = CliRunner().invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert "12345678901" not in result.output
    assert "[REDACTED:keys.hibp]" in result.output


def test_redact_text_chunks_and_text_stream_catch_secrets_split_across_chunks() -> None:
    key_val = "sk-ant-split-secret-12345"
    redactor = Redactor(
        {
            "providers.anthropic.api_key": key_val,
            "keys.a": "ABCDEFGH",
            "keys.b": "EFGHIJKL",
        }
    )
    text = f"prefix {key_val} middle ABCDEFGHIJKL suffix"
    pieces = [text[i : i + 4] for i in range(0, len(text), 4)]

    out_chunks = list(redactor.redact_text_chunks(pieces))
    assert all(key_val not in chunk for chunk in out_chunks)
    assert "".join(out_chunks) == (
        "prefix [REDACTED:providers.anthropic.api_key] middle [REDACTED:keys.a] suffix"
    )

    # Verify incremental feed/flush holds back ambiguous tail and flushes cleanly at end.
    stream = redactor.text_stream()
    emitted: list[str] = []
    for piece in pieces:
        safe = stream.feed(piece)
        if safe:
            emitted.append(safe)
    tail = stream.flush()
    if tail:
        emitted.append(tail)
    assert all(key_val not in chunk for chunk in emitted)
    assert "".join(emitted) == "".join(out_chunks)

    # Empty redactor passes chunks straight through.
    empty = Redactor()
    assert list(empty.redact_text_chunks(["ab", "cd"])) == ["ab", "cd"]
