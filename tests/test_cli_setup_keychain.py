"""Where `vante setup` keeps the provider's key, and when it refuses the keychain.

The container CLI is a fake that never runs Docker, the OS keychain is an in-memory keyring,
and the LLM provider is the real client over a fake transport.
"""

from pathlib import Path
from typing import override

import keyring
import pytest
from cli_support import ACCOUNT, KEY, LABEL, lines, runner
from fake_containers import FakeContainerCli
from fake_provider import FakeEndpoint
from keyring.backends import chainer, fail
from keyring.compat import properties
from keyring.errors import PasswordSetError
from setup_support import FileKeyring

from vante.cli import app

pytestmark = pytest.mark.usefixtures("setup_environment")


def test_the_entered_key_is_redacted_from_the_rest_of_the_run(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    from vante.redaction import process_redactor

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 0, result.output
    assert process_redactor().redact_text(f"echo {KEY}") == f"echo [REDACTED:{LABEL}]"


def test_without_a_keychain_setup_explains_the_variable_and_writes_the_key_nowhere(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path, tmp_path: Path
) -> None:
    keyring.set_keyring(fail.Keyring())

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 1, result.output
    assert (
        "✗ gateway no usable OS keychain here, so setup stored the key nowhere; set "
        "VANTE_PROVIDERS__GATEWAY__API_KEY in your environment instead, for example in your "
        "shell profile"
    ) in lines(result.output)
    assert "API key" not in result.output
    assert provider.requests == []
    assert not any(KEY in path.read_text() for path in tmp_path.rglob("*") if path.is_file())


def test_a_key_in_the_vante_variable_counts_as_configured(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", KEY)

    result = runner.invoke(app, ["setup", "--minimal"], input="")

    assert result.exit_code == 0, result.output
    assert (
        "✓ gateway https://gateway.example/v1, remote, through the egress profile direct; key "
        "from VANTE_PROVIDERS__GATEWAY__API_KEY"
    ) in lines(result.output)
    assert KEY not in result.output
    assert keyring.get_password("vante", ACCOUNT) is None


def test_setup_warns_that_openai_api_key_is_ignored(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-someone-elses-key")

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert (
        "! OPENAI_API_KEY is set, but vante ignores it: a provider's key comes only from "
        "VANTE_PROVIDERS__<NAME>__API_KEY, the global config or the OS keychain"
    ) in lines(result.output)
    assert provider.authorizations() == [f"Bearer {KEY}"]
    assert "sk-someone-elses-key" not in result.output


NO_KEYCHAIN = (
    "✗ gateway no usable OS keychain here, so setup stored the key nowhere; set "
    "VANTE_PROVIDERS__GATEWAY__API_KEY in your environment instead, for example in your "
    "shell profile"
)


def test_a_chain_of_file_keyrings_is_not_a_usable_keychain(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = [FileKeyring(), FileKeyring()]
    monkeypatch.setattr("keyring.backend.get_all_keyring", lambda: files)
    keyring.set_keyring(chainer.ChainerBackend())
    assert keyring.get_keyring().priority == 10

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 1, result.output
    assert NO_KEYCHAIN in lines(result.output)
    assert [file.passwords for file in files] == [{}, {}]


class SecretServiceWithoutDBus(FileKeyring):
    """SecretService forced on a host without D-Bus: asking its priority raises, as keyring's
    own backend does."""

    @override
    @properties.classproperty
    def priority(cls) -> float:
        raise RuntimeError(
            "The Secret Service daemon is neither running nor activatable through D-Bus"
        )


def test_a_keychain_that_cant_start_gives_the_variable_advice_not_a_traceback(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    backend = SecretServiceWithoutDBus()
    keyring.set_keyring(backend)

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 1, result.output
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert NO_KEYCHAIN in lines(result.output)
    assert backend.passwords == {}


CHAINED_FILE_KEYRING = (
    "✗ gateway your keyring chains a file keyring, such as one from keyrings.alt, that "
    "could write the key to disk, so setup stored the key nowhere; set "
    "PYTHON_KEYRING_BACKEND to your OS keychain's backend, or set "
    "VANTE_PROVIDERS__GATEWAY__API_KEY in your environment instead"
)


def test_a_keychain_chained_with_a_file_keyring_is_refused_and_says_how_to_fix_it(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OsKeychain(FileKeyring):
        priority = 5

    keychain, file = OsKeychain(), FileKeyring()
    monkeypatch.setattr("keyring.backend.get_all_keyring", lambda: [keychain, file])
    keyring.set_keyring(chainer.ChainerBackend())

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 1, result.output
    assert CHAINED_FILE_KEYRING in lines(result.output)
    assert keychain.passwords == {}
    assert file.passwords == {}


def test_a_chain_of_real_keychains_stores_the_key_in_the_first(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OsKeychain(FileKeyring):
        priority = 5

    class OtherKeychain(FileKeyring):
        priority = 1

    keychain, other = OsKeychain(), OtherKeychain()
    monkeypatch.setattr("keyring.backend.get_all_keyring", lambda: [other, keychain])
    keyring.set_keyring(chainer.ChainerBackend())

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 0, result.output
    assert keychain.passwords == {("vante", ACCOUNT): KEY}
    assert other.passwords == {}


def test_a_chain_that_could_fall_through_to_a_file_keyring_is_not_a_usable_keychain(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ReadOnlyKeychain(FileKeyring):
        """A keychain that only reads, so the chainer moves on to the next backend."""

        priority = 5

        @override
        def set_password(self, service: str, username: str, password: str) -> None:
            raise NotImplementedError

    file = FileKeyring()
    monkeypatch.setattr("keyring.backend.get_all_keyring", lambda: [file, ReadOnlyKeychain()])
    keyring.set_keyring(chainer.ChainerBackend())

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 1, result.output
    assert CHAINED_FILE_KEYRING in lines(result.output)
    assert file.passwords == {}


def test_a_keychain_that_refuses_to_store_the_key_gives_the_variable_advice(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    class LockedKeychain(FileKeyring):
        priority = 5

        @override
        def set_password(self, service: str, username: str, password: str) -> None:
            raise PasswordSetError("Can't store password on keychain: (-25308, 'Unknown Error')")

    keyring.set_keyring(LockedKeychain())

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    assert NO_KEYCHAIN in lines(result.output)
    assert provider.authorizations() == [f"Bearer {KEY}"]
    assert KEY not in result.output
    assert not any(KEY in path.read_text() for path in tmp_path.rglob("*") if path.is_file())
