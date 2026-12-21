import os
import sys
from collections.abc import Iterator
from typing import override

import keyring
import pytest
from keyring.backend import KeyringBackend

PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


def _clear_langsmith_cache() -> None:
    utils = sys.modules.get("langsmith.utils")
    if utils is None:
        return
    get_env_var = getattr(utils, "get_env_var", None)
    cache_clear = getattr(get_env_var, "cache_clear", None)
    if callable(cache_clear):
        cache_clear()


class MemoryKeyring(KeyringBackend):
    """An in-memory `KeyringBackend` so tests never touch the real OS keychain."""

    priority = 1

    def __init__(self) -> None:
        self._passwords: dict[tuple[str, str], str] = {}

    @override
    def get_password(self, service: str, username: str) -> str | None:
        return self._passwords.get((service, username))

    @override
    def set_password(self, service: str, username: str, password: str) -> None:
        self._passwords[(service, username)] = password

    @override
    def delete_password(self, service: str, username: str) -> None:
        self._passwords.pop((service, username), None)


@pytest.fixture(autouse=True)
def no_proxy_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's proxy settings must not change what the tests see."""
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture(autouse=True)
def no_tracing_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A developer's LangSmith/LangChain env vars and cache must not leak across tests."""
    for name in list(os.environ):
        if name.startswith(("LANGSMITH_", "LANGCHAIN_")):
            monkeypatch.delenv(name, raising=False)
    _clear_langsmith_cache()
    try:
        yield
    finally:
        monkeypatch.undo()
        _clear_langsmith_cache()


@pytest.fixture(autouse=True)
def user_state_in_tmp(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """vante's user-local state, such as provider approvals, never lands in the real home."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))


@pytest.fixture(autouse=True)
def no_wait_between_llm_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retried LLM requests go again at once, so retry tests don't sleep."""
    from vante import llm

    monkeypatch.setattr(llm, "RETRY_WAIT", (0.0,) * len(llm.RETRY_WAIT))


@pytest.fixture(autouse=True)
def fake_keyring() -> Iterator[MemoryKeyring]:
    """Swap in an empty in-memory keyring backend for every test."""
    original = keyring.get_keyring()
    backend = MemoryKeyring()
    keyring.set_keyring(backend)
    try:
        yield backend
    finally:
        keyring.set_keyring(original)


@pytest.fixture(autouse=True)
def clean_process_redactor() -> Iterator[None]:
    """Secrets configured in one test must not leak into another test's redactor."""
    from vante.redaction import reset_redactor

    reset_redactor()
    try:
        yield
    finally:
        reset_redactor()


@pytest.fixture(autouse=True)
def no_container_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """pytest never runs Docker (ADR-0020): tests that run containers pass a fake CLI."""

    async def refuse(self: object, *args: object, **streams: object) -> None:
        raise AssertionError(f"a test tried to run the container CLI: {args}")

    monkeypatch.setattr("vante.container_runner.DockerCli._start", refuse)


@pytest.fixture
def nonroot_uid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reach container lifecycle checks even when the test runner is root."""
    monkeypatch.setattr(os, "getuid", lambda: 1000)


@pytest.fixture(autouse=True)
def backoff_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Native adapters' HTTP retries go again at once; the list records each requested wait."""
    from vante.adapters import http

    waits: list[float] = []

    async def record(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(http, "_sleep", record)
    return waits


@pytest.fixture
def registry_specialists(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pair the reduced fixture registry with its matching specialist definitions."""
    from pathlib import Path

    from vante import cli
    from vante.specialists import definition

    directory = Path(__file__).parent / "fixtures/registry/specialists"
    monkeypatch.setattr(definition, "bundled_specialists_dir", lambda: directory)
    monkeypatch.setattr(cli, "specialists_dir", lambda: directory)
