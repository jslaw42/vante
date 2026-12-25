"""The user-scanner CLI: its configuration, and one email scan with it."""

import json
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from adapters.shared.contract import SubjectFailed
from user_scanner.answers import RawResult, read_results

USER_SCANNER = "/opt/user-scanner/bin/user-scanner"
TOOL_CONFIG = {
    "auto_update_status": False,  # no PyPI check and no update prompt
    # True keeps the prompt before a Hudson Rock lookup; False would run it unasked. Only
    # `--hudson` starts one, which the wrapper never passes, so this is a second guard.
    "auto_hudson_prompt": True,
    # True keeps user-scanner's guard: a loud module is skipped when nobody can be asked.
    "auto_loud_single_module_prompt": True,
}
"""user-scanner's config file, which it reads from `USER_SCANNER_CONFIG`."""

type Scanner = Callable[
    [Sequence[str], Mapping[str, str], float], subprocess.CompletedProcess[bytes]
]
"""Runs user-scanner with an argv, environment and timeout (seconds), returning its exit
status and output."""


class UserScanner:
    """user-scanner, configured in the directory `work` to go through `proxy` when there is one."""

    def __init__(self, work: Path, proxy: str, scanner: Scanner) -> None:
        self._work = work
        self._scanner = scanner
        config = work / "config.json"
        config.write_text(json.dumps(TOOL_CONFIG))
        self._proxies: Path | None = None
        if proxy:
            # The proxy URL may carry credentials, so it goes in user-scanner's proxy
            # list, not argv, which the host's process list shows (ADR-0020).
            self._proxies = work / "proxies.txt"
            self._proxies.write_text(f"{proxy}\n")
        self._env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(work),
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "NO_COLOR": "1",
            "USER_SCANNER_CONFIG": str(config),
        }

    def scan(self, email: str, modules: Sequence[str], timeout: float) -> list[RawResult]:
        """One email scan of `modules`, returning the results it wrote."""
        output = self._work / "results.json"
        # user-scanner appends to an existing JSON file.
        output.unlink(missing_ok=True)
        # `--email=` keeps an address that starts with `-` from reading as a flag.
        argv = [
            USER_SCANNER,
            f"--email={email}",
            "-m",
            ",".join(modules),
            "-f",
            "json",
            "-o",
            str(output),
        ]
        if self._proxies is not None:
            argv += ["-P", str(self._proxies)]
        try:
            completed = self._scanner(argv, self._env, timeout)
        except subprocess.TimeoutExpired as error:
            _relay(error.stderr)
            raise SubjectFailed(f"user-scanner timed out after {timeout:g}s") from None
        _relay(completed.stderr)
        if completed.returncode != 0:
            _relay(completed.stdout)
            raise SubjectFailed(f"user-scanner exited with status {completed.returncode}")
        try:
            return read_results(output.read_bytes())
        except OSError as error:
            raise SubjectFailed(f"user-scanner wrote no results: {error}") from None


def exec_user_scanner(
    argv: Sequence[str], env: Mapping[str, str], timeout: float
) -> subprocess.CompletedProcess[bytes]:
    # No stdin, so any prompt user-scanner might show ends instead of waiting. Its stdout is
    # progress and results, kept only to explain a failure; the JSON file is the output.
    return subprocess.run(  # noqa: S603
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=dict(env),
        cwd=env["HOME"],
        timeout=timeout,
        check=False,
    )


def _relay(output: bytes | str | None) -> None:
    text = output.decode(errors="replace") if isinstance(output, bytes) else output or ""
    if text:
        sys.stderr.write(text if text.endswith("\n") else f"{text}\n")
