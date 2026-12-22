"""The error log: where swallowed errors go, who can read it, how large it gets (ADR-0014)."""

import errno
import io
import logging
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import override

import pytest
from cli_support import replace_dependencies, runner

from vante import error_log
from vante.adapters.registry import Registry
from vante.cli import app
from vante.config import user_state_dir
from vante.error_log import error_log_path, install_error_log
from vante.redaction import register_secret

SECRET = "sk-very-secret-value"  # noqa: S105 - a made-up key

logger = logging.getLogger("vante.test")


def log_error(message: str) -> None:
    try:
        raise RuntimeError(message)
    except RuntimeError:
        logger.exception("Something failed")


def test_the_log_lives_in_the_analysts_state_directory(tmp_path: Path) -> None:
    assert error_log_path({"XDG_STATE_HOME": str(tmp_path)}) == tmp_path / "vante" / "vante.log"
    assert user_state_dir({"HOME": str(tmp_path)}) == tmp_path / ".local" / "state" / "vante"


def test_an_error_is_logged_with_its_traceback_and_without_secrets() -> None:
    register_secret("keys.example", SECRET)
    install_error_log()

    log_error(f"it broke on {SECRET}")

    text = error_log_path().read_text()
    assert "ERROR" in text
    assert "vante.test: Something failed" in text
    assert "Traceback (most recent call last):" in text
    assert "in log_error" in text
    assert "RuntimeError: it broke on [REDACTED:keys.example]" in text
    assert SECRET not in text


def test_no_log_is_created_until_something_goes_wrong() -> None:
    install_error_log()
    logger.info("all is well")

    assert not error_log_path().exists()


def test_only_the_owner_can_read_the_log_and_its_backups(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(error_log, "MAX_BYTES", 100)  # less than one entry
    path = error_log_path()
    path.parent.mkdir(parents=True)
    path.touch(mode=0o644)
    path.chmod(0o644)
    install_error_log()

    for _ in range(4):
        log_error("it broke")

    files = list(path.parent.iterdir())
    assert len(files) > 1
    assert {stat.S_IMODE(file.stat().st_mode) for file in files} == {0o600}


def test_the_log_stays_bounded_whatever_the_errors_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(error_log, "MAX_BYTES", 5000)
    monkeypatch.setattr(error_log, "MAX_ENTRY", 1000)
    install_error_log()

    for number in range(40):
        log_error(f"error {number} " + "x" * 100_000 + " end")

    files = list(error_log_path().parent.iterdir())
    assert len(files) == error_log.BACKUPS + 1
    assert all(file.stat().st_size <= 5000 for file in files)
    latest = error_log_path().read_text()
    assert "characters left out" in latest
    assert latest.endswith("x end\n")


def test_installing_again_logs_each_error_once() -> None:
    install_error_log()
    install_error_log()

    log_error("it broke")

    assert error_log_path().read_text().count("RuntimeError: it broke") == 1


def test_a_log_that_cannot_be_written_fails_silently(capsys: pytest.CaptureFixture[str]) -> None:
    state = Path(os.environ["XDG_STATE_HOME"])
    (state / "vante").write_text("a file where the directory should be")
    install_error_log()

    log_error("it broke")

    assert capsys.readouterr() == ("", "")


def test_a_full_disk_never_stops_the_code_that_logs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class FullDisk(io.RawIOBase):
        @override
        def writable(self) -> bool:
            return True

        @override
        def write(self, data: object) -> int:
            raise OSError(errno.ENOSPC, "No space left on device")

    def open_on_full_disk(*_: object, **__: object) -> io.TextIOWrapper:
        return io.TextIOWrapper(io.BufferedWriter(FullDisk()))

    monkeypatch.setattr(error_log, "open", open_on_full_disk, raising=False)
    install_error_log()

    log_error("it broke")

    assert capsys.readouterr() == ("", "")


def test_logged_errors_and_warnings_stay_off_the_terminal() -> None:
    # In a process of its own, since pytest's handlers hide what logging prints by itself.
    script = (
        "import logging; from vante.error_log import install_error_log; install_error_log();"
        "logging.getLogger('vante.x').error('ours'); logging.getLogger('other').error('theirs');"
        "logging.getLogger('other').warning('a payload')"
    )
    result = subprocess.run(  # noqa: S603 - this interpreter and a fixed script
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )

    assert (result.stdout, result.stderr) == ("", "")
    text = error_log_path().read_text()
    assert "ours" in text
    assert "theirs" in text
    assert "a payload" not in text


def test_an_error_a_command_only_shows_reaches_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_KEYS__COMPANIES_HOUSE", SECRET)

    def broken_setup() -> Registry:
        raise RuntimeError(f"the keychain broke on {SECRET}")

    replace_dependencies(monkeypatch, can_ask=lambda: True, registry=broken_setup)

    result = runner.invoke(app, ["init", str(tmp_path / "project")], input="y\n")

    assert result.exit_code == 0
    assert "error: RuntimeError: the keychain broke on [REDACTED:" in result.stderr
    assert "Traceback" not in result.output
    text = error_log_path().read_text()
    assert "in broken_setup" in text
    assert "RuntimeError: the keychain broke on [REDACTED:keys.companies_house]" in text
    assert SECRET not in text
