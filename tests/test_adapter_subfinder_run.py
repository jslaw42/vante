"""How the subfinder wrapper runs subfinder: its arguments, proxy, time limit and failures."""

import hashlib
import json
from pathlib import Path

import pytest
from fake_subfinder import (
    RECORDED,
    FakeSubfinder,
    adapter_input,
    found,
    run_wrapper,
    subfinder_output,
)

from adapters.subfinder import wrapper
from vante.schema import (
    ArtifactRecord,
)

ALL_SOURCES_FAILED_STDERR = (
    "[INF] Enumerating subdomains for example.invalid\n"
    "[INF] Found 0 subdomains for example.invalid in 4 milliseconds 551 microseconds\n"
    "[INF] Printing source statistics for example.invalid\n"
    "\n"
    " Source               Duration      Results   Requests     Errors\n"
    "────────────────────────────────────────────────────────────────────\n"
    " anubis               2ms                 0          1          1\n"
    " builtwith            0s                  0          0          0\n"
    " crtname              3ms                 0          1          1\n"
    " crtsh                3ms                 0          1          2\n"
    " driftnet             3ms                 0          4          4\n"
    " virustotal           0s                  0          0          0\n"
    "\n"
    "\n"
    " The following sources were included but skipped...\n"
)
GENUINE_EMPTY_STDERR = (
    "[INF] Enumerating subdomains for quiet.example\n"
    "[INF] Found 0 subdomains for quiet.example in 420 milliseconds\n"
    "[INF] Printing source statistics for quiet.example\n"
    "\n"
    " Source               Duration      Results   Requests     Errors\n"
    "────────────────────────────────────────────────────────────────────\n"
    " anubis               120ms               0          1          0\n"
    " builtwith            0s                  0          0          0\n"
    " crtsh                300ms               0          1          2\n"
    " virustotal           0s                  0          0          0\n"
)


def test_subfinder_gets_every_input_domain_at_once_with_its_default_sources(tmp_path: Path) -> None:
    subfinder = FakeSubfinder(RECORDED.read_bytes())

    records = run_wrapper(
        adapter_input(("e1", "Example.COM."), ("e2", "example.net")), tmp_path, subfinder
    )

    assert subfinder.files["-dL"] == "example.com\nexample.net\n"
    flags = [arg for arg in subfinder.argv[1:] if arg.startswith("-")]
    assert sorted(flags) == ["-dL", "-duc", "-max-time", "-nc", "-o", "-oJ", "-stats"]
    assert subfinder.timeout == 540
    assert subfinder.argv[subfinder.argv.index("-max-time") + 1] == "9"
    assert len(found(records)) == 12


@pytest.mark.parametrize("scheme", ["http", "https", "socks5", "socks5h"])
def test_the_proxy_reaches_subfinder_through_its_config_file_never_its_argv(
    tmp_path: Path, scheme: str
) -> None:
    proxy = f"{scheme}://proxyuser:p%40ss@172.30.0.2:1080"
    subfinder = FakeSubfinder()

    run_wrapper(adapter_input(("e1", "example.com")), tmp_path, subfinder, ADAPTER_PROXY=proxy)

    # subfinder's -config file is YAML; a JSON string is a YAML string too.
    assert subfinder.files["-config"] == f"proxy: {json.dumps(proxy)}\n"
    for secret in ("proxyuser", "p%40ss", "172.30.0.2"):
        assert not any(secret in arg for arg in subfinder.argv)


@pytest.mark.parametrize(
    "bad_proxy",
    [
        "ftp://proxy.example:21",
        "http://",
        "socks5h://:1080",
        "http://proxy.example:99999",
        "http://secretuser:s3cret@proxy.example:8080\nextra: 1",
        "not a url",
    ],
)
def test_invalid_adapter_proxy_is_refused_without_leaking_credentials(
    tmp_path: Path, bad_proxy: str
) -> None:
    subfinder = FakeSubfinder()

    with pytest.raises(wrapper.WrapperError, match="ADAPTER_PROXY") as caught:
        run_wrapper(
            adapter_input(("e1", "example.com")), tmp_path, subfinder, ADAPTER_PROXY=bad_proxy
        )

    assert subfinder.argv == []
    assert "s3cret" not in str(caught.value)
    assert "secretuser" not in str(caught.value)


def test_a_failed_subfinder_run_fails_the_wrapper(tmp_path: Path) -> None:
    subfinder = FakeSubfinder(subfinder_output(("www.example.com", "example.com")), returncode=2)

    with pytest.raises(wrapper.WrapperError, match="subfinder exited with status 2"):
        run_wrapper(adapter_input(("e1", "example.com")), tmp_path, subfinder)


def test_exit_zero_with_zero_results_and_every_source_failing_fails_the_wrapper(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    subfinder = FakeSubfinder(b"", stderr=ALL_SOURCES_FAILED_STDERR.encode())

    with pytest.raises(wrapper.WrapperError, match="every source failed"):
        run_wrapper(adapter_input(("e1", "example.invalid")), tmp_path, subfinder)

    assert "Printing source statistics for example.invalid" in capsys.readouterr().err


def test_exit_zero_with_zero_results_succeeds_when_at_least_one_source_succeeded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    subfinder = FakeSubfinder(b"", stderr=GENUINE_EMPTY_STDERR.encode())

    records = run_wrapper(adapter_input(("e1", "quiet.example")), tmp_path, subfinder)

    assert found(records) == []
    assert "Printing source statistics for quiet.example" in capsys.readouterr().err


def test_timeout_seconds_setting_sets_subprocess_timeout_and_max_time(tmp_path: Path) -> None:
    subfinder = FakeSubfinder()

    run_wrapper(
        adapter_input(("e1", "example.com"), settings={"timeout_seconds": 180}),
        tmp_path,
        subfinder,
    )

    assert subfinder.timeout == 180
    assert subfinder.argv[subfinder.argv.index("-max-time") + 1] == "3"


def test_max_time_accounts_for_ten_domain_waves_and_clamps_to_at_least_one_minute(
    tmp_path: Path,
) -> None:
    many = [(f"e{i}", f"d{i}.example.com") for i in range(1, 16)]
    subfinder = FakeSubfinder()

    run_wrapper(adapter_input(*many), tmp_path, subfinder)

    # 15 domains = 2 waves of 10; 540s / 2 waves = 270s -> 4 minutes per wave.
    assert subfinder.timeout == 540
    assert subfinder.argv[subfinder.argv.index("-max-time") + 1] == "4"

    tight = FakeSubfinder()
    run_wrapper(
        adapter_input(("e1", "example.com"), settings={"timeout_seconds": 30.5}),
        tmp_path,
        tight,
    )
    assert tight.timeout == 30.5
    assert tight.argv[tight.argv.index("-max-time") + 1] == "1"


@pytest.mark.parametrize("bad_timeout", [0, -10, "60", True, False, None, [], 10**400, -(10**400)])
def test_invalid_timeout_seconds_is_refused_before_subfinder_runs(
    tmp_path: Path, bad_timeout: object
) -> None:
    subfinder = FakeSubfinder()

    with pytest.raises(wrapper.WrapperError, match="timeout_seconds"):
        run_wrapper(
            adapter_input(("e1", "example.com"), settings={"timeout_seconds": bad_timeout}),
            tmp_path,
            subfinder,
        )

    assert subfinder.argv == []


def test_timeout_with_partial_output_preserves_complete_lines_and_notes_unfinished_domains(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    complete = subfinder_output(("www.example.com", "example.com"))
    truncated = complete + b'{"host":"cut.example.net","input":"exam'
    stderr = b"[INF] Found 1 subdomains for example.com in 500 milliseconds\n"
    subfinder = FakeSubfinder(truncated, stderr=stderr, timed_out=True)

    records = run_wrapper(
        adapter_input(
            ("e1", "example.com"), ("e2", "example.net"), settings={"timeout_seconds": 5}
        ),
        tmp_path,
        subfinder,
    )

    assert found(records) == [("www.example.com", "e1")]
    [artifact] = [r for r in records if isinstance(r, ArtifactRecord)]
    assert artifact.sha256 == hashlib.sha256(complete).hexdigest()
    assert (tmp_path / "artifacts" / "subfinder.jsonl").read_bytes() == complete
    err = capsys.readouterr().err
    assert (
        "subfinder adapter: subfinder timed out after 5s; keeping partial output; "
        "unfinished domains: example.net"
    ) in err.splitlines()


@pytest.mark.parametrize("partial", [b"", b'{"host":"cut.example.com","input":"exam'])
def test_timeout_with_no_complete_output_fails_with_wrapper_error(
    tmp_path: Path, partial: bytes
) -> None:
    subfinder = FakeSubfinder(partial, timed_out=True)

    with pytest.raises(wrapper.WrapperError, match="timed out"):
        run_wrapper(
            adapter_input(("e1", "example.com"), settings={"timeout_seconds": 5}),
            tmp_path,
            subfinder,
        )
