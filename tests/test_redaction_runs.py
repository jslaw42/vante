"""An adapter run echoes no configured secret, whatever it prints or raises (ADR-0014)."""

# ruff: noqa: S105 -- all keys in these tests are deliberately fake.

# ruff: noqa: S105 -- all keys in these tests are deliberately fake.

import traceback
from pathlib import Path

import httpx2
import pytest
from adapter_runs import run_adapter
from conftest import MemoryKeyring
from redaction_support import fake_container_registry, isolated_global_config

from vante.adapters.registry import Registry
from vante.keys import KEYRING_SERVICE


async def test_fake_container_echoes_no_raw_keys_to_stderr_artifact_or_entity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_keyring: MemoryKeyring,
) -> None:
    import hashlib
    import os

    from fake_containers import FakeContainerCli, jsonl

    from vante.project import init_project, new_investigation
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
    registry = fake_container_registry()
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
    from vante.adapters.registry import NativeAdapter
    from vante.config import Config
    from vante.project import init_project, new_investigation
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
    container_registry = fake_container_registry()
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


async def test_run_adapter_redacts_any_error_it_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import traceback
    from collections.abc import AsyncIterator
    from datetime import timedelta

    from vante.adapters.base import AdapterManifest, AdapterScope, RunContext
    from vante.adapters.registry import NativeAdapter
    from vante.config import Config
    from vante.project import init_project, new_investigation
    from vante.schema import ContractRecord, EntityType, VanteId

    secret = "fixture-settings-secret-2"
    isolated_global_config(tmp_path, monkeypatch, f'[keys]\nshodan = "{secret}"\n')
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
