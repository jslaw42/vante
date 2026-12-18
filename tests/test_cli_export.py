"""`vante export` (`--format json` and `--format graphml`), and the walking skeleton."""

import asyncio
import hashlib
import json
import os
import re
from pathlib import Path

import httpx
import pytest
from fake_containers import FakeContainerCli
from test_adapters_dns import RESOLVER, replay_fixtures
from test_export_graphml import data_map, graph_of, parse_xml, tag
from typer.testing import CliRunner

import vante
from vante import cli
from vante.cli import app
from vante.store import Store

runner = CliRunner()

_EXPECTED_DNS_RELATIONS = [
    ("resolves_to", "example.com", "192.0.2.1"),
    ("resolves_to", "example.com", "2001:db8::1"),
    ("mail_handled_by", "example.com", "mail.example.com"),
    ("name_server", "example.com", "ns1.example.com"),
    ("name_server", "example.com", "ns2.example.com"),
]


@pytest.fixture(autouse=True)
def fake_containers(monkeypatch: pytest.MonkeyPatch) -> None:
    """`inv new` asks the container CLI which specialists can propose: a fake answers."""
    monkeypatch.setattr(cli, "container_cli", FakeContainerCli)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "case"
    directory.mkdir()
    monkeypatch.chdir(directory)
    assert runner.invoke(app, ["init"]).exit_code == 0
    return directory


@pytest.mark.usefixtures("project")
def test_export_prints_the_json_document_to_stdout() -> None:
    result = runner.invoke(app, ["export", "--format", "json"])

    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["export_version"] == "1"
    assert document["vante_version"] == vante.__version__


@pytest.mark.usefixtures("project")
def test_export_prints_the_graphml_document_to_stdout() -> None:
    result = runner.invoke(app, ["export", "--format", "graphml"])

    assert result.exit_code == 0, result.output
    root = parse_xml(result.stdout)
    assert root.tag == tag("graphml")
    assert data_map(graph_of(result.stdout)) == {
        "g_export_version": "1",
        "g_vante_version": vante.__version__,
    }


@pytest.mark.parametrize(
    ("export_format", "filename"),
    [("json", "graph.json"), ("graphml", "graph.graphml")],
)
def test_output_writes_the_document_to_a_file_instead(
    project: Path, export_format: str, filename: str
) -> None:
    stdout_export = runner.invoke(app, ["export", "--format", export_format]).stdout

    result = runner.invoke(app, ["export", "--format", export_format, "--output", filename])

    assert result.exit_code == 0, result.output
    assert (project / filename).read_text(encoding="utf-8") == stdout_export
    assert result.stdout == f"Exported the knowledge base to {filename}\n"


@pytest.mark.usefixtures("project")
def test_output_into_a_missing_directory_is_an_error() -> None:
    result = runner.invoke(app, ["export", "--format", "json", "--output", "nope/graph.json"])

    assert result.exit_code == 1
    assert result.stderr.startswith("error: ")
    assert "nope/graph.json" in result.stderr


def test_export_outside_a_project_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["export", "--format", "json"])

    assert result.exit_code == 1
    assert result.stderr.startswith("error: no vante project in ")
    assert not (tmp_path / "vante.db").exists()


@pytest.mark.usefixtures("project")
def test_unsupported_formats_are_refused() -> None:
    result = runner.invoke(app, ["export", "--format", "yaml"])

    assert result.exit_code == 2
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.stderr)
    message = " ".join(line.strip(" │") for line in plain.splitlines())
    assert "'yaml' is not one of 'json', 'graphml'" in message


def artifact(project: Path, sha256: str) -> bytes:
    async def read() -> bytes:
        async with await Store.open(project) as store:
            return store.artifact_path(sha256).read_bytes()

    return asyncio.run(read())


def _run_walking_skeleton(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in os.environ:
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_DNS__RESOLVER", f"{RESOLVER}?key=s3cret")
    monkeypatch.setattr(cli, "dev_run_transport", lambda: httpx.MockTransport(replay_fixtures))
    project = tmp_path / "case"
    project.mkdir()
    monkeypatch.chdir(project)

    for args in (
        ["init"],
        ["inv", "new", "acme", "--seed", "domain:example.com"],
        ["dev", "run", "dns", "e1"],
    ):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
    return project


def test_the_walking_skeleton_from_init_to_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _run_walking_skeleton(tmp_path, monkeypatch)
    result = runner.invoke(app, ["export", "--format", "json"])

    assert result.exit_code == 0, result.output
    assert "s3cret" not in result.stdout
    document = json.loads(result.stdout)
    values = {entity["id"]: entity["value"] for entity in document["entities"]}
    assert [
        (relation["type"], values[relation["source"]], values[relation["target"]])
        for relation in document["relations"]
    ] == _EXPECTED_DNS_RELATIONS
    seed_input, run = document["evidence"]
    assert document["investigations"][0]["seeds"] == ["e1"]
    assert seed_input["kind"] == "analyst_input"
    assert seed_input["description"] == "the analyst gave domain:example.com as a seed"
    assert run["kind"] == "adapter_run"
    assert run["adapter"] == "dns"
    assert run["egress"] == "direct"
    assert run["endpoint"] == f"{RESOLVER}?***"
    assert run["image_digest"] is None
    [dns_json] = run["artifacts"]
    capture = artifact(project, dns_json["sha256"])
    assert hashlib.sha256(capture).hexdigest() == dns_json["sha256"]
    assert json.loads(capture)["resolver"] == f"{RESOLVER}?***"
    evidence_ids = {evidence["id"] for evidence in document["evidence"]}
    cited = [*document["entities"], *document["relations"]]
    assert all(item["evidence"] and set(item["evidence"]) <= evidence_ids for item in cited)
    assert {tuple(e["evidence"]) for e in document["entities"]} == {
        (seed_input["id"],),
        (run["id"],),
    }


def test_the_walking_skeleton_from_init_to_graphml_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_walking_skeleton(tmp_path, monkeypatch)
    result = runner.invoke(app, ["export", "--format", "graphml"])

    assert result.exit_code == 0, result.output
    assert "s3cret" not in result.stdout
    graph = graph_of(result.stdout)
    nodes = {node.attrib["id"]: data_map(node) for node in graph.findall(tag("node"))}
    assert nodes["e1"]["n_is_seed"] == "true"
    assert nodes["e1"]["n_seed_investigations"] == "acme"
    assert [
        (
            data_map(edge)["e_type"],
            nodes[edge.attrib["source"]]["n_value"],
            nodes[edge.attrib["target"]]["n_value"],
        )
        for edge in graph.findall(tag("edge"))
    ] == _EXPECTED_DNS_RELATIONS
