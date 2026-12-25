"""`vante setup`: a fresh machine to ready in one step, as the analyst runs it (ADR-0025).

The container CLI is a fake that never runs Docker, the OS keychain is an in-memory keyring,
and the LLM provider is the real client over a fake transport.
"""

import logging
import re
from pathlib import Path

import keyring
import pytest
from cli_support import ACCOUNT, GLOBAL, KEY, lines, runner
from fake_containers import FakeContainerCli
from fake_provider import FakeEndpoint
from fake_registry import FORWARDER_IMAGE as FORWARDER
from fake_registry import SUBFINDER_IMAGE as SUBFINDER
from setup_support import CONNECTED, MODELS

from vante.cli import app

pytestmark = pytest.mark.usefixtures("setup_environment")


def test_setup_checks_the_runtime_pulls_images_and_stores_a_key_it_was_asked_to_check(
    containers: FakeContainerCli,
    provider: FakeEndpoint,
    global_config: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    result = runner.invoke(app, ["setup"], input=f"y\n{KEY}\ny\n")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    for line in (
        "Container runtime",
        "✓ docker found; the daemon answers (OrbStack, version 29.8.2)",
        "Images",
        "egress-forwarder 12.3 MB",
        "subfinder 45.6 MB",
        "2 images to pull, 57.9 MB to download",
        "✓ images pulled 2 images",
        "LLM provider",
        f"✓ gateway key stored in the OS keychain (service vante, account {ACCOUNT})",
        "Models",
        MODELS,
        "Connection check",
        CONNECTED,
        "vante is ready.",
    ):
        assert line in shown, line
    assert containers.pulls == [FORWARDER, SUBFINDER]
    assert keyring.get_password("vante", ACCOUNT) == KEY
    assert provider.authorizations() == [f"Bearer {KEY}"]
    assert [(r.method, str(r.url)) for r in provider.requests] == [
        ("GET", "https://gateway.example/v1/models")
    ]
    assert global_config.read_text() == GLOBAL
    assert KEY not in result.output
    assert KEY not in caplog.text


def test_a_second_run_shows_what_is_done_and_asks_nothing(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path
) -> None:
    assert runner.invoke(app, ["setup"], input=f"y\n{KEY}\n\n").exit_code == 0
    written = global_config.read_text()
    containers.pulls.clear()
    provider.requests.clear()

    result = runner.invoke(app, ["setup"], input="")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    for line in (
        "✓ images all 3 pinned images are pulled",
        "✓ gateway https://gateway.example/v1, remote, through the egress profile direct; key "
        f"from the OS keychain (service vante, account {ACCOUNT})",
        MODELS,
        "vante is ready.",
    ):
        assert line in shown, line
    assert "?" not in result.output
    assert containers.pulls == []
    assert provider.requests == []
    assert global_config.read_text() == written


def test_minimal_skips_the_images_but_still_checks_the_runtime_and_stores_the_key(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    assert "✓ docker found; the daemon answers (OrbStack, version 29.8.2)" in shown
    assert "- images skipped (--minimal); `vante tools pull` pulls them when you want them" in shown
    assert containers.pulls == []
    assert containers.inspected == []
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_yes_pulls_without_asking_but_still_asks_for_the_key(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    result = runner.invoke(app, ["setup", "--yes"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert "Pull them now? [Y/n]: y (--yes)" in result.output
    assert "never a prompt. [y/N]: n (--yes)" in result.output
    assert provider.requests == []
    assert containers.pulls == [FORWARDER, SUBFINDER]
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_declining_the_pull_leaves_the_images_for_later(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    result = runner.invoke(app, ["setup"], input=f"n\n{KEY}\n\n")

    assert result.exit_code == 0, result.output
    assert "! images not pulled; `vante tools pull` pulls them when you want them" in lines(
        result.output
    )
    assert containers.pulls == []


def test_an_image_without_a_recorded_size_is_shown_as_size_unknown(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    lock = tmp_path / "images.lock"
    lock.write_text(lock.read_text().split("\n[sizes.subfinder]")[0])

    result = runner.invoke(app, ["setup"], input=f"y\n{KEY}\n\n")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    assert "subfinder size unknown" in shown
    assert "2 images to pull, 12.3 MB to download plus subfinder, whose size is unknown" in shown


def test_a_failed_pull_says_so_and_exits_1(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    containers.pull_errors = {SUBFINDER: "manifest unknown"}

    result = runner.invoke(app, ["setup"], input=f"y\n{KEY}\n\n")

    assert result.exit_code == 1, result.output
    shown = lines(result.output)
    assert (
        "✗ images couldn't pull subfinder: manifest unknown; run `vante tools pull` to try again"
        in shown
    )
    assert "Setup isn't finished; see what failed above." in shown


def test_pull_progress_and_errors_are_shown_redacted(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "fixture-pull-secret-11"  # noqa: S105 -- a fake key
    monkeypatch.setenv("VANTE_KEYS__DEMO", secret)
    containers.pull_output = [f"auth to registry as {secret}"]
    containers.pull_errors = {SUBFINDER: f"denied for {secret}"}

    result = runner.invoke(app, ["setup"], input=f"y\n{KEY}\n\n")

    assert result.exit_code == 1, result.output
    assert secret not in result.output
    shown = lines(result.output)
    assert "auth to registry as [REDACTED:keys.demo]" in shown
    assert "✗ images couldn't pull subfinder: denied for [REDACTED:keys.demo]; run " in (
        result.output
    )


def test_without_a_usable_runtime_setup_gives_doctors_advice_and_exits_1(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    containers.not_installed = True

    result = runner.invoke(app, ["setup"], input=f"{KEY}\n\n")

    assert result.exit_code == 1, result.output
    shown = lines(result.output)
    assert (
        "✗ docker the container CLI 'docker' isn't installed or isn't on PATH; "
        "install Docker, OrbStack, Colima or Podman, or set container.cli"
    ) in shown
    assert "- images not pulled: no usable container runtime" in shown
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_the_size_shown_is_for_the_platform_extra_args_pulls_for(
    containers: FakeContainerCli,
    provider: FakeEndpoint,
    tmp_path: Path,
    global_config: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("vante.adapters.images.platform.machine", lambda: "x86_64")
    lock = tmp_path / "images.lock"
    lock.write_text(lock.read_text().replace("arm64 = 45_600_000", "arm64 = 40_100_000"))
    global_config.write_text(GLOBAL + '[container]\nextra_args = ["--platform", "linux/arm64"]\n')

    result = runner.invoke(app, ["setup"], input=f"y\n{KEY}\n\n")

    assert result.exit_code == 0, result.output
    assert "subfinder 40.1 MB" in lines(result.output)
    assert containers.pull_platforms == ["linux/arm64", "linux/arm64"]


def test_the_yes_help_says_what_it_answers_and_how_to_script_the_rest() -> None:
    result = runner.invoke(app, ["setup", "--help"])

    assert result.exit_code == 0, result.output
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    shown = " ".join(" ".join(line.strip("│ ") for line in plain.splitlines()).split())
    assert "standard input" not in shown
    assert (
        "Give every yes-or-no question its default answer, for scripts; that never opts into "
        "the connection check. It still asks at the terminal for a provider, model or key that "
        "isn't configured; to script them, set VANTE_PROVIDERS__<ALIAS>__BASE_URL, "
        "VANTE_PROVIDERS__<ALIAS>__API_KEY and VANTE_MODELS__LEAD instead." in shown
    ), shown
