"""How the maigret wrapper runs maigret: its arguments, time, proxy, failures and stderr."""

import json
import sys
from pathlib import Path

import pytest
from fake_maigret import (
    FakeMaigret,
    adapter_input,
    facts,
    output,
    report_line,
    run_wrapper,
)

from adapters.maigret import wrapper
from vante.schema import (
    SubjectOutcomeRecord,
)


def test_maigret_searches_each_username_alone_over_the_baked_in_top_500_sites(
    tmp_path: Path,
) -> None:
    maigret = FakeMaigret()

    output(adapter_input(("e1", "@Blue"), ("e2", "-red")), tmp_path, maigret)

    argvs = [argv for argv, _, _ in maigret.calls]
    assert [argv[-2:] for argv in argvs] == [["--", "Blue"], ["--", "-red"]]
    for argv in argvs:
        assert argv[0] == "/opt/maigret/bin/maigret"
        assert {"--no-autoupdate", "--no-recursion"} <= set(argv)
        assert argv[argv.index("--top-sites") + 1] == "500"
        assert argv[argv.index("--json") + 1] == "ndjson"


def test_the_top_sites_setting_sets_how_many_sites_maigret_checks(tmp_path: Path) -> None:
    maigret = FakeMaigret()

    output(adapter_input(("e1", "blue"), settings={"top_sites": 50}), tmp_path, maigret)

    [(argv, _, _)] = maigret.calls
    assert argv[argv.index("--top-sites") + 1] == "50"


@pytest.mark.parametrize(
    "settings",
    [
        {"top_sites": 0},
        {"top_sites": -1},
        {"top_sites": 1.5},
        {"top_sites": True},
        {"top_sites": "500"},
        {"timeout_seconds": 0},
        {"timeout_seconds": "60"},
    ],
)
def test_invalid_settings_are_refused_before_maigret_runs(
    tmp_path: Path, settings: dict[str, object]
) -> None:
    maigret = FakeMaigret()

    with pytest.raises(wrapper.WrapperError, match="must be a positive"):
        output(adapter_input(("e1", "blue"), settings=settings), tmp_path, maigret)
    assert maigret.calls == []


def test_each_username_gets_an_equal_share_of_the_time_left(tmp_path: Path) -> None:
    maigret = FakeMaigret()

    output(
        adapter_input(("e1", "blue"), ("e2", "red"), settings={"timeout_seconds": 215}),
        tmp_path,
        maigret,
    )

    # The first search returned at once, so the second gets all that is left.
    budgets = [timeout for _, _, timeout in maigret.calls]
    assert budgets[0] == pytest.approx(107.5, abs=1)
    assert budgets[1] == pytest.approx(215, abs=1)


@pytest.mark.parametrize("scheme", ["http", "https", "socks5", "socks5h"])
def test_the_proxy_reaches_maigret_through_its_settings_file_never_its_argv(
    tmp_path: Path, scheme: str
) -> None:
    proxy = f"{scheme}://user:secret@10.0.0.1:1080"
    maigret = FakeMaigret()

    output(adapter_input(("e1", "blue")), tmp_path, maigret, ADAPTER_PROXY=proxy)

    [(argv, _, _)] = maigret.calls
    assert not any("secret" in arg for arg in argv)
    assert maigret.settings == [json.dumps({"proxy_url": proxy})]


def test_without_a_proxy_maigret_gets_no_settings_file(tmp_path: Path) -> None:
    maigret = FakeMaigret()

    output(adapter_input(("e1", "blue")), tmp_path, maigret)

    assert maigret.settings == [None]


@pytest.mark.parametrize(
    "proxy",
    ["ftp://user:secret@proxy:21", "http://user:secret@:8080", "http://user:secret@h:99999"],
)
def test_an_invalid_proxy_is_refused_without_leaking_credentials(
    tmp_path: Path, proxy: str
) -> None:
    with pytest.raises(wrapper.WrapperError) as caught:
        output(adapter_input(("e1", "blue")), tmp_path, FakeMaigret(), ADAPTER_PROXY=proxy)

    assert "secret" not in str(caught.value)


def test_a_username_maigret_leaves_no_report_for_is_a_failed_subject(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    maigret = FakeMaigret({"blue": report_line("blue", "GitHub")}, returncode=0)

    records = run_wrapper(adapter_input(("e1", "blue"), ("e2", "re#d")), tmp_path, maigret)

    assert [r for r in records if isinstance(r, SubjectOutcomeRecord)] == [
        SubjectOutcomeRecord.model_validate({"subject": "e2", "status": "failed"})
    ]
    assert list(facts(records)) == ["github"]
    assert "maigret left no report for 're#d'" in capsys.readouterr().err


def test_a_timed_out_search_is_a_failed_subject(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # maigret writes a username's report only when its search is done, so a search killed at
    # its deadline has none; whatever is in the folder isn't the finished report.
    maigret = FakeMaigret({"blue": report_line("blue", "GitHub")}, timed_out=True)

    records = run_wrapper(adapter_input(("e1", "blue")), tmp_path, maigret)

    assert [r for r in records if isinstance(r, SubjectOutcomeRecord)] == [
        SubjectOutcomeRecord.model_validate({"subject": "e1", "status": "failed"})
    ]
    assert facts(records) == {}
    assert "maigret timed out on 'blue'" in capsys.readouterr().err


def test_maigrets_stderr_is_relayed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    maigret = FakeMaigret(stderr=b"WARNING: a site timed out\n")

    output(adapter_input(("e1", "blue")), tmp_path, maigret)

    assert "WARNING: a site timed out" in capsys.readouterr().err


def test_the_real_runner_kills_maigret_at_its_deadline(tmp_path: Path) -> None:
    result = wrapper._exec_maigret(
        [sys.executable, "-c", "import time; time.sleep(30)"], tmp_path, 0.5
    )

    assert result.timed_out


def test_the_real_runner_returns_maigrets_exit_status_and_stderr(tmp_path: Path) -> None:
    result = wrapper._exec_maigret(
        [sys.executable, "-c", "import sys; sys.stderr.write('x'); sys.exit(3)"], tmp_path, 10.0
    )

    assert result == wrapper.MaigretExit(3, b"x")


def test_proxy_diagnostics_cannot_put_credentials_in_the_stderr_artifact(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proxy = "http://user:secret@proxy:8080"
    maigret = FakeMaigret(stderr=f"Failed to connect to {proxy}".encode())

    output(adapter_input(("e1", "blue")), tmp_path, maigret, ADAPTER_PROXY=proxy)

    assert "secret" not in capsys.readouterr().err
