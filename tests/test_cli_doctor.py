"""`vante doctor`: what can run here, and why not, as the analyst reads it.

The command runs against the fixture registry without holehe, the container CLI is a fake
that never runs Docker, and proxies are fake networks.
"""

import os
from pathlib import Path

import httpx
import pytest
from conftest import MemoryKeyring
from fake_containers import DAEMON_DOWN, FakeContainerCli
from fake_provider import FakeEndpoint
from fake_proxy import FakeProxy
from typer.testing import CliRunner

from vante import cli
from vante.adapters.registry import Registry, load_registry
from vante.cli import app
from vante.container_runner import Completed
from vante.specialists import bundled_specialists_dir

runner = CliRunner()

REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"
SUBFINDER = "ghcr.io/jslaw42/vante-adapter-subfinder@sha256:" + "ab" * 32
ACCOUNT = "providers.gateway.api_key@https://gateway.example/v1"
GLOBAL = (
    '[providers.gateway]\nbase_url = "https://gateway.example/v1"\n'
    '[models]\nlead = "gateway:big-model"\n'
)


@pytest.fixture(autouse=True)
def provider_key(fake_keyring: MemoryKeyring) -> None:
    """A key in the keychain, so only the tests about the LLM provider find none."""
    fake_keyring.set_password("vante", ACCOUNT, "sk-gw-doctor-test-key")
    fake_keyring.set_password("vante", "keys.companies_house", "doctor-api-key")


def pinned_registry() -> Registry:
    registry = load_registry(
        adapters_dir=REGISTRY_FIXTURES / "adapters", lock=REGISTRY_FIXTURES / "images.lock"
    )
    adapters = {name: a for name, a in registry.adapters.items() if name != "holehe"}
    return Registry(adapters, registry.images)


@pytest.fixture(autouse=True)
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No real global config or `VANTE_*` variables, the fixture registry and a wide table."""
    for name in list(os.environ):
        if name.startswith(("VANTE_", "OPENAI_", "AZURE_OPENAI_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    config_toml = tmp_path / "xdg" / "vante" / "config.toml"
    config_toml.parent.mkdir(parents=True)
    config_toml.write_text(GLOBAL)
    monkeypatch.setenv("COLUMNS", "400")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "adapter_registry", pinned_registry)


@pytest.fixture
def containers(monkeypatch: pytest.MonkeyPatch) -> FakeContainerCli:
    fake = FakeContainerCli()
    monkeypatch.setattr(cli, "container_cli", lambda: fake)
    return fake


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch) -> FakeProxy:
    fake = FakeProxy(handler=lambda request: httpx.Response(200), protocol="http")
    monkeypatch.setattr(cli, "egress_network", lambda: fake)
    return fake


def lines(output: str) -> list[str]:
    return [" ".join(line.split()) for line in output.splitlines()]


def test_doctor_says_what_can_run_section_by_section_and_exits_0(
    containers: FakeContainerCli,
) -> None:
    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    shown = lines(result.stdout)
    for line in (
        "Container runtime",
        "✓ docker found; the daemon answers (OrbStack, version 29.8.2)",
        "✓ context local (unix:///var/run/docker.sock)",
        "✓ rootless no",
        "Project",
        "- mount not checked: not in a project",
        "Images",
        "✓ egress-forwarder present",
        "✓ subfinder present",
        "Egress profiles",
        "✓ direct selected; no proxy",
        "Leftovers",
        "✓ leftovers none",
        "LLM",
        "✓ egress direct: no proxy",
        "Adapters, under the egress profile direct (the default)",
        "✓ companies-house can run",
        "✓ dns can run",
        "✓ subfinder can run",
        "Specialists",
        "✓ infra-mapper enabled (adapters: dns, subfinder, crtsh, rdap)",
        "Everything selected can run.",
    ):
        assert line in shown, line
    assert containers.pulls == []


def test_doctor_exits_1_and_says_why_when_an_adapter_cant_run(
    containers: FakeContainerCli,
) -> None:
    containers.missing_images = {SUBFINDER}

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1, result.output
    shown = lines(result.stdout)
    assert "✗ subfinder missing; run `vante tools pull subfinder`" in shown
    assert (
        "✗ subfinder can't run: its image isn't pulled; run `vante tools pull subfinder`" in shown
    )
    assert "Something selected can't run." in shown


def test_doctor_checks_the_current_project_and_shows_the_selected_profile_and_pins(
    containers: FakeContainerCli, network: FakeProxy, tmp_path: Path
) -> None:
    global_toml = tmp_path / "xdg" / "vante" / "config.toml"
    global_toml.write_text(
        GLOBAL + '[egress]\nprofile = "local"\n'
        '[egress.profiles.local]\nurl = "http://analyst:s3cret-pass@127.0.0.1:3128"\n'
    )
    assert runner.invoke(app, ["init", "demo"]).exit_code == 0
    (tmp_path / "demo" / "vante.toml").write_text('[egress.adapters]\ndns = "direct"\n')
    os.chdir(tmp_path / "demo")

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    shown = lines(result.stdout)
    assert f"✓ {tmp_path / 'demo'} the container runtime can mount it" in shown
    assert (
        f"Adapters, under the egress profile local (selected by global config {global_toml})"
        in " ".join(result.stdout.split())
    )
    assert "✓ dns can run, pinned to direct" in shown
    assert "✓ subfinder can run" in shown
    assert "s3cret-pass" not in result.output
    assert network.tcp_connects == [("127.0.0.1", 3128)]


def test_doctor_shows_llm_egress_profile_and_exits_1_when_unreachable(
    containers: FakeContainerCli, network: FakeProxy, tmp_path: Path
) -> None:
    global_toml = tmp_path / "xdg" / "vante" / "config.toml"
    global_toml.write_text(
        GLOBAL + '[llm]\negress = "corp"\n'
        '[egress.profiles.corp]\nurl = "socks5h://analyst:s3cret-pass@127.0.0.1:3128"\n'
    )

    ok_result = runner.invoke(app, ["doctor"])
    assert ok_result.exit_code == 0, ok_result.output
    ok_shown = lines(ok_result.stdout)
    assert "LLM" in ok_shown
    assert "✓ egress corp: socks5h://***@127.0.0.1:3128 is reachable from the host" in ok_shown
    assert "s3cret-pass" not in ok_result.output

    network.reachable = False
    fail_result = runner.invoke(app, ["doctor"])
    assert fail_result.exit_code == 1, fail_result.output
    fail_shown = lines(fail_result.stdout)
    assert any(
        line.startswith("✗ egress corp: the egress profile corp can't reach its proxy")
        for line in fail_shown
    )
    assert "s3cret-pass" not in fail_result.output
    assert "Something selected can't run." in fail_shown


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> FakeEndpoint:
    """The endpoint every LLM request reaches."""
    fake = FakeEndpoint()
    fake.install(monkeypatch)
    return fake


def llm_section(stdout: str) -> list[str]:
    shown = lines(stdout)
    start = shown.index("LLM")
    end = next(i for i, line in enumerate(shown) if i > start and line.startswith("Adapters"))
    return shown[start + 1 : end]


def test_doctor_shows_the_models_and_where_the_llm_providers_key_comes_from_offline(
    containers: FakeContainerCli, endpoint: FakeEndpoint, tmp_path: Path
) -> None:
    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    global_toml = tmp_path / "xdg" / "vante" / "config.toml"
    assert llm_section(result.stdout) == [
        "✓ egress direct: no proxy",
        f"✓ models.lead gateway:big-model, from global config {global_toml}",
        "✓ models.specialist gateway:big-model, the lead model",
        "✓ models.report gateway:big-model, the lead model",
        "✓ gateway https://gateway.example/v1, remote, through the egress profile direct; key "
        f"from the OS keychain (service vante, account {ACCOUNT})",
    ]
    assert "sk-gw-doctor-test-key" not in result.output
    assert endpoint.requests == []
    assert endpoint.connects == []


def test_doctor_without_a_lead_model_only_warns_that_sessions_cant_start(
    containers: FakeContainerCli, tmp_path: Path
) -> None:
    (tmp_path / "xdg" / "vante" / "config.toml").write_text("")

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    assert llm_section(result.stdout) == [
        "✓ egress direct: no proxy",
        "! models.lead no lead model is configured, so sessions can't start; run `vante setup`, "
        'or set [models] lead = "<provider>:<model>" in the global config or VANTE_MODELS__LEAD',
    ]
    assert "Everything selected can run." in lines(result.stdout)


def test_doctor_shows_a_role_the_project_overrides_and_the_provider_it_uses(
    containers: FakeContainerCli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    global_toml = tmp_path / "xdg" / "vante" / "config.toml"
    global_toml.write_text(
        GLOBAL + '[providers.ollama]\nbase_url = "http://localhost:11434/v1"\nauth = false\n'
        "streaming = false\n"
    )
    assert runner.invoke(app, ["init", "case"]).exit_code == 0
    project = tmp_path / "case"
    with (project / "vante.toml").open("a") as config:
        config.write('\n[models]\nreport = "ollama:qwen3:32b"\n')
    monkeypatch.chdir(project)

    result = runner.invoke(app, ["doctor"])

    shown = llm_section(result.stdout)
    assert "✓ models.specialist gateway:big-model, the lead model" in shown
    assert f"✓ models.report ollama:qwen3:32b, from project config {project / 'vante.toml'}" in (
        shown
    )
    assert (
        "✓ ollama http://localhost:11434/v1, on this machine, direct; without authentication; "
        "streaming off"
    ) in shown


def test_doctor_doesnt_need_the_llm_egress_profile_when_every_provider_is_on_this_machine(
    containers: FakeContainerCli, network: FakeProxy, tmp_path: Path
) -> None:
    (tmp_path / "xdg" / "vante" / "config.toml").write_text(
        '[providers.ollama]\nbase_url = "http://127.0.0.1:11434/v1"\nauth = false\n'
        '[models]\nlead = "ollama:qwen3:32b"\n[llm]\negress = "corp"\n'
        '[egress.profiles.corp]\nurl = "socks5h://127.0.0.1:3128"\n'
    )
    network.reachable = False

    result = runner.invoke(app, ["doctor"])

    shown = llm_section(result.stdout)
    assert shown[0] == (
        "- egress corp: not used; every provider in use is on this machine and is reached directly"
    )
    assert not any(line.startswith("✗") for line in shown)
    assert result.exit_code == 0, result.output


def connection_section(stdout: str) -> list[str]:
    shown = lines(stdout)
    start = shown.index("LLM connection (--test-llm)")
    end = next(i for i, line in enumerate(shown) if i > start and line.startswith("Adapters"))
    return shown[start + 1 : end]


def test_test_llm_gets_each_providers_models_list_once_and_never_requests_inference(
    containers: FakeContainerCli, endpoint: FakeEndpoint
) -> None:
    result = runner.invoke(app, ["doctor", "--test-llm"])

    assert result.exit_code == 0, result.output
    assert connection_section(result.stdout) == [
        "✓ gateway https://gateway.example/v1/models answered HTTP 200: the endpoint is "
        "reachable over HTTP; that doesn't show that a model is available or supports tool "
        "calling",
    ]
    assert [(r.method, str(r.url)) for r in endpoint.requests] == [
        ("GET", "https://gateway.example/v1/models")
    ]
    assert endpoint.authorizations() == ["Bearer sk-gw-doctor-test-key"]
    assert "sk-gw-doctor-test-key" not in result.output


@pytest.mark.parametrize(
    ("models_status", "redirect_to", "exit_code", "shown"),
    [
        (
            401,
            None,
            1,
            "✗ gateway https://gateway.example/v1/models refused the credentials with HTTP 401",
        ),
        (
            404,
            None,
            0,
            "! gateway https://gateway.example/v1/models answered HTTP 404; it may not offer a "
            "models list, which says nothing about inference",
        ),
        (
            200,
            "https://elsewhere.example/v1/models",
            0,
            "! gateway https://gateway.example/v1/models answered HTTP 307, a redirect to "
            "https://elsewhere.example/v1/models; vante never follows redirects, so check base_url",
        ),
    ],
)
def test_test_llm_tells_a_refused_key_from_an_inconclusive_answer(
    containers: FakeContainerCli,
    endpoint: FakeEndpoint,
    models_status: int,
    redirect_to: str | None,
    exit_code: int,
    shown: str,
) -> None:
    endpoint.models_status = models_status
    endpoint.redirect_to = redirect_to

    result = runner.invoke(app, ["doctor", "--test-llm"])

    assert result.exit_code == exit_code, result.output
    assert connection_section(result.stdout) == [shown]
    assert len(endpoint.requests) == 1


def test_test_llm_sends_no_authorization_header_to_a_provider_without_auth(
    containers: FakeContainerCli, endpoint: FakeEndpoint, tmp_path: Path
) -> None:
    (tmp_path / "xdg" / "vante" / "config.toml").write_text(
        '[providers.ollama]\nbase_url = "http://localhost:11434/v1"\nauth = false\n'
        '[models]\nlead = "ollama:qwen3:32b"\n'
    )

    result = runner.invoke(app, ["doctor", "--test-llm"])

    assert result.exit_code == 0, result.output
    assert [str(r.url) for r in endpoint.requests] == ["http://localhost:11434/v1/models"]
    assert endpoint.authorizations() == [None]


def test_test_llm_fails_when_the_endpoint_cant_be_reached(
    containers: FakeContainerCli, endpoint: FakeEndpoint
) -> None:
    endpoint.proxy.reachable = False

    result = runner.invoke(app, ["doctor", "--test-llm"])

    assert result.exit_code == 1, result.output
    [shown] = connection_section(result.stdout)
    assert shown.startswith("✗ gateway couldn't reach https://gateway.example/v1/models")


def test_test_llm_never_probes_a_provider_the_project_hasnt_approved(
    containers: FakeContainerCli,
    endpoint: FakeEndpoint,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    global_toml = tmp_path / "xdg" / "vante" / "config.toml"
    global_toml.write_text(
        GLOBAL + '[providers.ollama]\nbase_url = "http://localhost:11434/v1"\nauth = false\n'
    )
    assert runner.invoke(app, ["init", "case"]).exit_code == 0
    project = tmp_path / "case"
    with (project / "vante.toml").open("a") as config:
        config.write('\n[models]\nreport = "ollama:qwen3:32b"\n')
    monkeypatch.chdir(project)

    result = runner.invoke(app, ["doctor", "--test-llm"])

    assert result.exit_code == 0, result.output
    assert [str(r.url) for r in endpoint.requests] == ["https://gateway.example/v1/models"]
    assert connection_section(result.stdout)[1] == (
        "! ollama not probed: needs approval for this project; run `vante providers approve "
        "ollama` first"
    )

    assert runner.invoke(app, ["providers", "approve", "ollama"], input="y\n").exit_code == 0
    endpoint.requests.clear()

    result = runner.invoke(app, ["doctor", "--test-llm"])

    assert [str(r.url) for r in endpoint.requests] == [
        "https://gateway.example/v1/models",
        "http://localhost:11434/v1/models",
    ]


def test_doctor_names_the_vante_variable_when_the_key_comes_from_it(
    containers: FakeContainerCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", "sk-gw-from-the-environment")

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    assert (
        "✓ gateway https://gateway.example/v1, remote, through the egress profile direct; key "
        "from VANTE_PROVIDERS__GATEWAY__API_KEY"
    ) in lines(result.stdout)
    assert "sk-gw-from-the-environment" not in result.output


IGNORED_KEY = (
    "a provider's key comes only from VANTE_PROVIDERS__<NAME>__API_KEY, the global config or "
    "the OS keychain"
)
IGNORED_ENDPOINT = "LLM calls go only to each provider's base_url"
IGNORED_PROXY = (
    "LLM calls to a remote provider go out through the egress profile llm.egress names in the "
    "global config"
)
IGNORED_ROUTING = "vante sends no organization, project or extra headers"


@pytest.mark.parametrize(
    ("variable", "value", "replacement"),
    [
        ("OPENAI_API_KEY", "sk-someone-elses-key", IGNORED_KEY),
        ("OPENAI_ADMIN_KEY", "sk-admin-someone-elses-key", IGNORED_KEY),
        ("OPENAI_BASE_URL", "https://llm-gateway.corp.example", IGNORED_ENDPOINT),
        ("OPENAI_API_BASE", "https://llm-gateway.corp.example", IGNORED_ENDPOINT),
        ("OPENAI_PROXY", "http://proxy.corp.example:3128", IGNORED_PROXY),
        ("OPENAI_ORG_ID", "org-someone-else", IGNORED_ROUTING),
        ("OPENAI_CUSTOM_HEADERS", "X-Team: someone-else", IGNORED_ROUTING),
    ],
)
def test_doctor_only_warns_without_a_key_and_that_a_provider_variable_is_ignored(
    containers: FakeContainerCli,
    fake_keyring: MemoryKeyring,
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    value: str,
    replacement: str,
) -> None:
    fake_keyring.delete_password("vante", ACCOUNT)
    monkeypatch.setenv(variable, value)

    result = runner.invoke(app, ["doctor"])

    # Adapters and the dev commands work without a key, so its absence doesn't fail doctor.
    assert result.exit_code == 0, result.output
    shown = lines(result.stdout)
    assert f"! {variable} is set, but vante ignores it: {replacement}" in shown
    assert (
        "! gateway no key is configured, so sessions can't start; run `vante setup` to store "
        "one in the OS keychain, or set VANTE_PROVIDERS__GATEWAY__API_KEY"
    ) in shown
    assert "Everything selected can run." in shown
    assert value not in result.output


def specialists_with_container_only(tmp_path: Path) -> Path:
    """A specialists directory with built-in infra-mapper and a container-only specialist."""
    directory = tmp_path / "specialists"
    directory.mkdir()
    for path in bundled_specialists_dir().glob("*.md"):
        (directory / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    (directory / "sub-only.md").write_text(
        "+++\n"
        'name = "sub-only"\n'
        'description = "Enumerates subdomains with subfinder"\n'
        'accepts = ["domain"]\n'
        'adapters = ["subfinder"]\n'
        "+++\n"
        "Run subfinder and report.\n",
        encoding="utf-8",
    )
    return directory


@pytest.mark.parametrize(
    ("fake_cli", "expected_reason"),
    [
        (
            FakeContainerCli(
                results={"info": Completed(exit_status=1, stdout="", stderr=f"{DAEMON_DOWN}\n")},
                missing_images={SUBFINDER},
            ),
            f"docker's daemon doesn't answer: {DAEMON_DOWN}",
        ),
        (
            FakeContainerCli(not_installed=True, missing_images={SUBFINDER}),
            "the container CLI 'docker' isn't installed or isn't on PATH; "
            "install Docker, OrbStack, Colima or Podman, or set container.cli",
        ),
    ],
    ids=["daemon-not-running", "cli-missing"],
)
def test_doctor_reports_disabled_container_only_specialist_when_runtime_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_cli: FakeContainerCli,
    expected_reason: str,
) -> None:
    monkeypatch.setenv("COLUMNS", "500")
    monkeypatch.setattr(cli, "container_cli", lambda: fake_cli)
    monkeypatch.setattr(cli, "specialists_dir", lambda: specialists_with_container_only(tmp_path))

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1, result.output
    shown = lines(result.stdout)
    assert "Specialists" in shown
    assert (
        "! infra-mapper enabled (adapters: dns, crtsh, rdap; "
        f"unavailable: subfinder: {expected_reason})"
    ) in shown
    assert (
        "! sub-only disabled, proposes nothing: no runnable or pullable adapters "
        f"(subfinder: {expected_reason})"
    ) in shown
    assert "Something selected can't run." in shown


def test_doctor_reports_container_only_specialist_enabled_when_runtime_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, containers: FakeContainerCli
) -> None:
    monkeypatch.setattr(cli, "specialists_dir", lambda: specialists_with_container_only(tmp_path))

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    shown = lines(result.stdout)
    assert "Specialists" in shown
    assert "✓ infra-mapper enabled (adapters: dns, subfinder, crtsh, rdap)" in shown
    assert "✓ sub-only enabled (adapters: subfinder)" in shown
    assert "Everything selected can run." in shown


def test_doctor_honors_project_specialists_config_and_fails_on_unknown_specialist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, containers: FakeContainerCli
) -> None:
    monkeypatch.setenv("COLUMNS", "500")
    specs = specialists_with_container_only(tmp_path)
    monkeypatch.setattr(cli, "specialists_dir", lambda: specs)
    assert runner.invoke(app, ["init", "case"]).exit_code == 0
    project_toml = tmp_path / "case" / "vante.toml"
    project_toml.write_text('specialists = ["infra-mapper"]\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path / "case")

    ok = runner.invoke(app, ["doctor"])

    assert ok.exit_code == 0, ok.output
    shown = lines(ok.stdout)
    assert "✓ infra-mapper enabled (adapters: dns, subfinder, crtsh, rdap)" in shown
    assert (
        f"- sub-only disabled: not selected by specialists in project config {project_toml}"
    ) in shown
    assert "Everything selected can run." in shown

    project_toml.write_text('specialists = ["unknown-specialist"]\n', encoding="utf-8")
    bad = runner.invoke(app, ["doctor"])

    assert bad.exit_code == 1
    assert "unknown-specialist" in bad.stderr
    assert "infra-mapper" in bad.stderr


def test_doctor_reports_leftover_run_directories_without_removing_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, containers: FakeContainerCli
) -> None:
    monkeypatch.setenv("COLUMNS", "300")
    assert runner.invoke(app, ["init", "case"]).exit_code == 0
    project = tmp_path / "case"
    leftover = project / "artifacts" / ".runs" / "deadbeef"
    leftover.mkdir(parents=True)
    raw = leftover / "raw.txt"
    raw.write_text("raw", encoding="utf-8")
    monkeypatch.chdir(project)

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    shown = lines(result.stdout)
    assert "Leftovers" in shown
    assert (
        "! run directory deadbeef left alone under artifacts/.runs: a live run may still use "
        "it, or a killed run left it behind; the next writing command removes it"
    ) in shown
    assert "✓ leftovers none" not in shown
    assert raw.read_text(encoding="utf-8") == "raw"
