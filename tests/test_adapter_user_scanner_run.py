"""How the user-scanner wrapper runs user-scanner: its arguments, failures, retries and time."""

import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import override

import pytest
from fake_user_scanner import (
    ALLOWED,
    JANE,
    NOBODY,
    FakeScanner,
    accounts_on,
    adapter_input,
    result,
    run_wrapper,
    wrapper,
)
from wrapper_support import Clock, outcomes

from user_scanner.scanning import RETRY_DELAYS
from user_scanner.tool import USER_SCANNER


def test_each_email_gets_one_email_scan_of_exactly_the_allowlisted_modules(
    tmp_path: Path,
) -> None:
    scanner = FakeScanner()

    run_wrapper(adapter_input(("e1", JANE), ("e2", NOBODY)), tmp_path, scanner)

    assert len(scanner.argvs) == 2
    for argv, email in zip(scanner.argvs, (JANE, NOBODY), strict=True):
        assert argv[0] == USER_SCANNER
        assert argv[1:3] == [f"--email={email}", "-m"]
        assert argv[3].split(",") == ALLOWED
        assert argv[4:7] == ["-f", "json", "-o"]
        assert len(argv) == 8
    flags = {arg for argv in scanner.argvs for arg in argv}
    assert not flags & {"--hudson", "--hudson-scan", "--cross-scan", "--allow-loud", "-U"}


def test_the_tool_runs_without_update_checks_prompts_or_the_wrappers_environment(
    tmp_path: Path,
) -> None:
    scanner = FakeScanner()

    run_wrapper(
        adapter_input(("e1", JANE)),
        tmp_path,
        scanner,
        ADAPTER_PROXY="http://user:pass@10.0.0.2:3128",
    )

    [(_, env, _)] = scanner.calls
    assert json.loads(scanner.files["config"]) == {
        "auto_update_status": False,
        "auto_hudson_prompt": True,
        "auto_loud_single_module_prompt": True,
    }
    assert "ADAPTER_PROXY" not in env
    assert "ADAPTER_VERSION" not in env
    assert not any("pass" in value for value in env.values())


@pytest.mark.parametrize("scheme", ["http", "https", "socks5h"])
def test_the_proxy_reaches_the_tool_through_a_file_in_tmp_never_its_argv(
    tmp_path: Path, scheme: str
) -> None:
    scanner = FakeScanner()
    proxy = f"{scheme}://user:s3cret@10.0.0.2:3128"

    run_wrapper(adapter_input(("e1", JANE)), tmp_path, scanner, ADAPTER_PROXY=proxy)

    [argv] = scanner.argvs
    proxy_file = Path(argv[argv.index("-P") + 1])
    assert proxy_file.is_relative_to(tmp_path)
    assert scanner.files["-P"] == f"{proxy}\n"
    assert not any("s3cret" in arg for arg in argv)
    assert not proxy_file.exists(), "the proxy file is removed after the run"


@pytest.mark.parametrize(
    "proxy",
    [
        "ftp://user:s3cret@proxy.example:21",
        "socks5://user:s3cret@proxy.example:1080",
        "http://user:s3cret@proxy.example:3128/#\nhttp://evil",
        "http://user:s3cret@:3128",
        "# http://user:s3cret@proxy.example:3128",
    ],
)
def test_an_invalid_adapter_proxy_is_refused_without_leaking_credentials(
    tmp_path: Path, proxy: str
) -> None:
    scanner = FakeScanner()

    with pytest.raises(wrapper.WrapperError) as error:
        run_wrapper(adapter_input(("e1", JANE)), tmp_path, scanner, ADAPTER_PROXY=proxy)

    assert "s3cret" not in str(error.value)
    assert scanner.calls == []


def test_a_failed_tool_run_fails_only_its_subject(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class FailsForNobody(FakeScanner):
        @override
        def __call__(
            self, argv: Sequence[str], env: Mapping[str, str], timeout: float
        ) -> subprocess.CompletedProcess[bytes]:
            self.returncode = 1 if f"--email={NOBODY}" in argv else 0
            self.stderr = b"Traceback: boom\n" if self.returncode else b""
            return super().__call__(argv, env, timeout)

    def jane_on_gravatar(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [
            result(m, email, "Registered" if m == "gravatar" else "Not Registered") for m in modules
        ]

    records = run_wrapper(
        adapter_input(("e1", JANE), ("e2", NOBODY)), tmp_path, FailsForNobody(jane_on_gravatar)
    )

    assert accounts_on(records) == [("e1", "gravatar", {})]
    assert outcomes(records) == {"e2": "failed"}
    err = capsys.readouterr().err
    assert "Traceback: boom" in err
    assert "exited with status 1" in err


def test_output_that_isnt_user_scanners_json_fails_its_subject(tmp_path: Path) -> None:
    def garbage(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [{"status": "Registered"}]

    records = run_wrapper(adapter_input(("e1", JANE)), tmp_path, FakeScanner(garbage))

    assert accounts_on(records) == []
    assert outcomes(records) == {"e1": "failed"}


def test_a_result_from_a_module_that_isnt_allowlisted_fails_its_subject(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def loud(email: str, modules: list[str]) -> list[dict[str, object]]:
        rogue = result("github", email, "Registered") | {"site_name": "Netflix"}
        return [rogue, *(result(m, email) for m in modules)]

    records = run_wrapper(adapter_input(("e1", JANE)), tmp_path, FakeScanner(loud))

    assert outcomes(records) == {"e1": "failed"}
    assert "'Netflix'" in capsys.readouterr().err


def test_a_subject_where_every_module_errs_failed(tmp_path: Path) -> None:
    def all_errors(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [result(m, email, "Error", reason="Connection timed out") for m in modules]

    clock = Clock()
    records = run_wrapper(adapter_input(("e1", JANE)), tmp_path, FakeScanner(all_errors), clock)

    assert outcomes(records) == {"e1": "failed"}
    assert clock.slept == [], "only rate limits and server errors are retried"


def test_some_modules_erring_doesnt_fail_the_subject(tmp_path: Path) -> None:
    def spotify_errs(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [
            result(m, email, "Error", reason="Unexpected error [400]")
            if m == "spotify"
            else result(m, email)
            for m in modules
        ]

    records = run_wrapper(adapter_input(("e1", JANE)), tmp_path, FakeScanner(spotify_errs))

    assert outcomes(records) == {}


def test_rate_limited_modules_are_retried_alone_with_backoff_and_count_once_answered(
    tmp_path: Path,
) -> None:
    calls = 0

    def limited_twice(email: str, modules: list[str]) -> list[dict[str, object]]:
        nonlocal calls
        calls += 1
        if calls < 3:
            return [
                result(m, email, "Error", reason="Rate limited (429)")
                if m in {"x", "instagram"}
                else result(m, email)
                for m in modules
            ]
        return [result(m, email, "Registered") for m in modules]

    clock = Clock()
    scanner = FakeScanner(limited_twice)
    records = run_wrapper(adapter_input(("e1", JANE)), tmp_path, scanner, clock)

    assert [argv[3] for argv in scanner.argvs] == [",".join(ALLOWED), "x,instagram", "x,instagram"]
    assert clock.slept == list(RETRY_DELAYS)
    assert accounts_on(records) == [("e1", "twitter", {}), ("e1", "instagram", {})]
    assert outcomes(records) == {}


def test_a_rate_limit_that_persists_marks_the_subject_rate_limited(tmp_path: Path) -> None:
    def x_limited(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [
            result(m, email, "Error", reason="Rate limited wait for few minutes or use '-d' flag")
            if m == "x"
            else result(m, email, "Registered" if m == "dropbox" else "Not Registered")
            for m in modules
        ]

    clock = Clock()
    scanner = FakeScanner(x_limited)
    records = run_wrapper(adapter_input(("e1", JANE), ("e2", NOBODY)), tmp_path, scanner, clock)

    assert len(scanner.argvs) == 2 * (1 + len(RETRY_DELAYS))
    assert accounts_on(records) == [("e1", "dropbox", {}), ("e2", "dropbox", {})]
    assert outcomes(records) == {"e1": "rate_limited", "e2": "rate_limited"}


def test_a_server_error_is_retried_and_one_that_persists_counts_as_an_error(
    tmp_path: Path,
) -> None:
    def server_errors(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [result(m, email, "Error", reason="HTTP 503") for m in modules]

    clock = Clock()
    scanner = FakeScanner(server_errors)
    records = run_wrapper(adapter_input(("e1", JANE)), tmp_path, scanner, clock)

    assert len(scanner.argvs) == 1 + len(RETRY_DELAYS)
    assert outcomes(records) == {"e1": "failed"}


def test_retries_stop_when_the_time_budget_cant_cover_another_call(tmp_path: Path) -> None:
    def limited(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [result(m, email, "Error", reason="Status 429") for m in modules]

    clock = Clock()
    scanner = FakeScanner(limited)
    settings: dict[str, object] = {"timeout_seconds": RETRY_DELAYS[0] + 1}
    records = run_wrapper(adapter_input(("e1", JANE), settings=settings), tmp_path, scanner, clock)

    assert len(scanner.argvs) == 1
    assert outcomes(records) == {"e1": "rate_limited"}


def test_a_timed_out_call_fails_its_subject_and_later_subjects_get_the_rest_of_the_budget(
    tmp_path: Path,
) -> None:
    scanner = FakeScanner(timed_out=lambda email: email == JANE)
    clock = Clock()

    records = run_wrapper(
        adapter_input(("e1", JANE), ("e2", NOBODY), settings={"timeout_seconds": 300}),
        tmp_path,
        scanner,
        clock,
    )

    assert [timeout for _, _, timeout in scanner.calls] == [300, 300]
    assert outcomes(records) == {"e1": "failed"}


def test_subjects_left_when_the_budget_is_spent_fail_without_a_call(tmp_path: Path) -> None:
    clock = Clock()

    class Slow(FakeScanner):
        @override
        def __call__(
            self, argv: Sequence[str], env: Mapping[str, str], timeout: float
        ) -> subprocess.CompletedProcess[bytes]:
            clock.now += 100
            return super().__call__(argv, env, timeout)

    scanner = Slow()
    records = run_wrapper(
        adapter_input(("e1", JANE), ("e2", NOBODY), settings={"timeout_seconds": 100}),
        tmp_path,
        scanner,
        clock,
    )

    assert len(scanner.argvs) == 1
    assert outcomes(records) == {"e2": "failed"}


@pytest.mark.parametrize(
    "email",
    [
        "j[a-z]{3}@example.com",  # user-scanner would expand it into other addresses
        "j\\a@example.com",
        "jane@xn--80ak6aa92e.xn--p1ai",  # user-scanner wants an alphabetic TLD
        "jane doe@example.com",
    ],
)
def test_an_email_user_scanner_would_misread_fails_its_subject_without_a_call(
    tmp_path: Path, email: str
) -> None:
    scanner = FakeScanner()

    records = run_wrapper(adapter_input(("e1", email), ("e2", JANE)), tmp_path, scanner)

    assert [argv[1] for argv in scanner.argvs] == [f"--email={JANE}"]
    assert outcomes(records) == {"e1": "failed"}
