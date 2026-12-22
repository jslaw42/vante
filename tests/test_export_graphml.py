"""The GraphML export: confirmed entities and relations for Gephi and graph tools."""

import json
import os
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import pytest
from test_adapters_dns import RESOLVER, replay_fixtures

import vante
from vante.export import export_graphml
from vante.project import init_project, new_investigation
from vante.runner import run_adapter
from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.store import AnalystInput, Relation, Store

GRAPHML_NS = "http://graphml.graphdrawing.org/xmlns"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
GRAPHML_SCHEMA_LOCATION = f"{GRAPHML_NS} http://graphml.graphdrawing.org/xmlns/1.0/graphml.xsd"


def tag(name: str) -> str:
    return f"{{{GRAPHML_NS}}}{name}"


def parse_xml(text: str) -> ET.Element:
    """Parse GraphML produced by vante in tests."""
    return ET.fromstring(text)  # noqa: S314


def data_map(element: ET.Element) -> dict[str, str]:
    """Direct `<data key=...>` children of a graph, node, or edge element."""
    return {child.attrib["key"]: child.text or "" for child in element.findall(tag("data"))}


def graph_of(text: str) -> ET.Element:
    graph = parse_xml(text).find(tag("graph"))
    assert graph is not None
    return graph


@pytest.fixture(autouse=True)
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate tests from global config and developer `VANTE_*` variables."""
    for name in os.environ:
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


@pytest.fixture
async def project(tmp_path: Path) -> Path:
    return await init_project(tmp_path / "case")


async def test_an_empty_project_exports_valid_graphml_with_schema_and_versions(
    project: Path,
) -> None:
    text = await export_graphml(project)

    assert text.startswith("<?xml version='1.0' encoding='utf-8'?>\n")
    assert text.endswith("\n")

    root = parse_xml(text)
    assert root.tag == tag("graphml")
    assert root.attrib == {f"{{{XSI_NS}}}schemaLocation": GRAPHML_SCHEMA_LOCATION}

    keys = root.findall(tag("key"))
    assert [
        (
            k.attrib["id"],
            k.attrib["for"],
            k.attrib["attr.name"],
            k.attrib["attr.type"],
            k.findtext(tag("default")),
        )
        for k in keys
    ] == [
        ("g_export_version", "graph", "export_version", "string", None),
        ("g_vante_version", "graph", "vante_version", "string", None),
        ("n_label", "node", "label", "string", None),
        ("n_type", "node", "type", "string", None),
        ("n_value", "node", "value", "string", None),
        ("n_normalized_key", "node", "normalized_key", "string", None),
        ("n_is_seed", "node", "is_seed", "boolean", "false"),
        ("n_seed_investigations", "node", "seed_investigations", "string", None),
        ("n_evidence", "node", "evidence", "string", None),
        ("n_evidence_count", "node", "evidence_count", "int", None),
        ("n_attributes", "node", "attributes", "string", None),
        ("n_identifiers", "node", "identifiers", "string", None),
        ("n_snapshots", "node", "snapshots", "string", None),
        ("e_label", "edge", "label", "string", None),
        ("e_type", "edge", "type", "string", None),
        ("e_evidence", "edge", "evidence", "string", None),
        ("e_evidence_count", "edge", "evidence_count", "int", None),
        ("e_attributes", "edge", "attributes", "string", None),
    ]

    graph = root.find(tag("graph"))
    assert graph is not None
    assert graph.attrib == {"id": "vante", "edgedefault": "directed"}
    assert data_map(graph) == {
        "g_export_version": "1",
        "g_vante_version": vante.__version__,
    }
    assert graph.findall(tag("node")) == []
    assert graph.findall(tag("edge")) == []


async def test_entities_export_hard_and_soft_types_with_evidence_and_attributes(
    project: Path,
) -> None:
    await new_investigation(project, "acme", ["domain:Example.COM"])
    async with await Store.open(project) as store, store.write() as tx:
        v2 = await tx.record_evidence(AnalystInput("acme", "first sighting"))
        v3 = await tx.record_evidence(AnalystInput("acme", "second sighting"))
        await tx.upsert_entity(
            Entity(
                type=EntityType.DOMAIN,
                value="example.com",
                attributes={"zeta": True, "alpha": {"y": 1, "b": [{"d": 1, "c": 2}]}},
            ),
            evidence=v2,
        )
        await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="Jane Doe"),
            evidence=v3,
        )

    graph = graph_of(await export_graphml(project))
    nodes = graph.findall(tag("node"))
    assert [node.attrib["id"] for node in nodes] == ["e1", "e2"]

    assert data_map(nodes[0]) == {
        "n_label": "Example.COM",
        "n_type": "domain",
        "n_value": "Example.COM",
        "n_normalized_key": "example.com",
        "n_is_seed": "true",
        "n_seed_investigations": "acme",
        "n_evidence": "v1,v2",
        "n_evidence_count": "2",
        "n_attributes": '{"alpha":{"b":[{"c":2,"d":1}],"y":1},"zeta":true}',
    }
    assert json.loads(data_map(nodes[0])["n_attributes"]) == {
        "alpha": {"b": [{"c": 2, "d": 1}], "y": 1},
        "zeta": True,
    }

    soft = data_map(nodes[1])
    assert "n_normalized_key" not in soft
    assert "n_seed_investigations" not in soft
    assert soft == {
        "n_label": "Jane Doe",
        "n_type": "person",
        "n_value": "Jane Doe",
        "n_is_seed": "false",
        "n_evidence": "v3",
        "n_evidence_count": "1",
        "n_attributes": "{}",
    }


async def test_seed_investigations_preserve_investigation_creation_order(
    project: Path,
) -> None:
    await new_investigation(project, "zeta", ["domain:example.com"])
    await new_investigation(project, "alpha", ["email:jane@example.com"])
    await new_investigation(project, "beta", ["domain:EXAMPLE.COM"])

    graph = graph_of(await export_graphml(project))
    nodes = {node.attrib["id"]: data_map(node) for node in graph.findall(tag("node"))}

    assert nodes["e1"]["n_is_seed"] == "true"
    assert nodes["e1"]["n_seed_investigations"] == "zeta,beta"
    assert nodes["e2"]["n_is_seed"] == "true"
    assert nodes["e2"]["n_seed_investigations"] == "alpha"


async def test_relations_export_as_directed_edges_including_multi_edges(
    project: Path,
) -> None:
    await new_investigation(project, "acme", ["domain:example.com", "domain:host.example.com"])
    e1, e2 = VanteId.parse("e1"), VanteId.parse("e2")
    async with await Store.open(project) as store, store.write() as tx:
        v3 = await tx.record_evidence(AnalystInput("acme", "dns mx lookup"))
        v4 = await tx.record_evidence(AnalystInput("acme", "second dns mx lookup"))
        v5 = await tx.record_evidence(AnalystInput("acme", "dns ns lookup"))
        await tx.upsert_relation(
            Relation(RelationType.MAIL_HANDLED_BY, e1, e2, {"ttl": 1800, "preference": 10}),
            evidence=v3,
        )
        await tx.upsert_relation(
            Relation(RelationType.MAIL_HANDLED_BY, e1, e2),
            evidence=v4,
        )
        await tx.upsert_relation(
            Relation(RelationType.NAME_SERVER, e1, e2),
            evidence=v5,
        )

    graph = graph_of(await export_graphml(project))
    edges = graph.findall(tag("edge"))
    assert [
        (edge.attrib["id"], edge.attrib["source"], edge.attrib["target"]) for edge in edges
    ] == [
        ("e1__mail_handled_by__e2", "e1", "e2"),
        ("e1__name_server__e2", "e1", "e2"),
    ]
    assert data_map(edges[0]) == {
        "e_label": "mail_handled_by",
        "e_type": "mail_handled_by",
        "e_evidence": "v3,v4",
        "e_evidence_count": "2",
        "e_attributes": '{"preference":10,"ttl":1800}',
    }
    assert data_map(edges[1]) == {
        "e_label": "name_server",
        "e_type": "name_server",
        "e_evidence": "v5",
        "e_evidence_count": "1",
        "e_attributes": "{}",
    }


async def test_confirmed_same_as_merges_entities_relations_and_seeds_and_excludes_claims(
    project: Path,
) -> None:
    await new_investigation(project, "first", ["person:Jane Doe", "organization:Acme"])
    await new_investigation(project, "second", ["person:J. Doe"])
    e1, e2, e3 = (VanteId.parse(text) for text in ("e1", "e2", "e3"))
    async with await Store.open(project) as store, store.write() as tx:
        v4 = await tx.record_evidence(AnalystInput("second", "press release"))
        await tx.upsert_relation(
            Relation(RelationType.EMPLOYED_BY, e3, e2, {"role": "CFO"}),
            evidence=v4,
        )
        same = await tx.propose_claim(
            Relation(RelationType.SAME_AS, e1, e3),
            investigation="second",
            confidence=0.95,
            rationale="same person",
            evidence=[v4],
        )
        await tx.confirm_claim(
            same.id, investigation="second", merge=await tx.merge_preview(same.id)
        )
        await tx.propose_claim(
            Entity(type=EntityType.EMAIL, value="jane@acme.com"),
            investigation="second",
            confidence=0.5,
            rationale="guessed email",
            evidence=[v4],
        )
        rejected = await tx.propose_claim(
            Relation(RelationType.OWNS, e1, e2),
            investigation="second",
            confidence=0.2,
            rationale="unlikely",
            evidence=[v4],
        )
        await tx.reject_claim(rejected.id, investigation="second")

    text = await export_graphml(project)
    graph = graph_of(text)

    nodes = {node.attrib["id"]: data_map(node) for node in graph.findall(tag("node"))}
    assert list(nodes) == ["e1", "e2"]
    assert nodes["e1"]["n_is_seed"] == "true"
    assert nodes["e1"]["n_seed_investigations"] == "first,second"
    assert nodes["e1"]["n_evidence"] == "v1,v3,v4,v5"
    assert nodes["e1"]["n_evidence_count"] == "4"

    edges = graph.findall(tag("edge"))
    assert len(edges) == 1
    assert edges[0].attrib == {
        "id": "e1__employed_by__e2",
        "source": "e1",
        "target": "e2",
    }
    assert {edges[0].attrib["source"], edges[0].attrib["target"]} <= set(nodes)
    assert data_map(edges[0])["e_type"] == "employed_by"
    assert data_map(edges[0])["e_attributes"] == '{"role":"CFO"}'

    assert "jane@acme.com" not in text
    assert "owns" not in text
    assert "same_as" not in text
    assert "c1" not in text
    assert "c2" not in text
    assert "c3" not in text


async def test_xml_special_chars_unicode_and_illegal_control_chars_round_trip(
    project: Path,
) -> None:
    await new_investigation(project, "acme", [])
    async with await Store.open(project) as store, store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput("acme", "scraped text"))
        await tx.upsert_entity(
            Entity(
                type=EntityType.PERSON,
                value='Jürgen <"A&B"> \t\n\r\x00\x0b\x0c\x1f\ufffe\uffff',
                attributes={
                    "bio": 'Tom & Jerry <tag> "quote" \x00\x0b\ufffe',
                    "emoji": "🔍",
                },
            ),
            evidence=evidence,
        )
        await tx.upsert_entity(
            Entity(
                type=EntityType.URL,
                value="https://Example.COM/search?a=1&b=2",
            ),
            evidence=evidence,
        )

    text = await export_graphml(project)
    person_node, url_node = graph_of(text).findall(tag("node"))
    fields = data_map(person_node)

    expected_value = 'Jürgen <"A&B"> \t\n\r\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd'
    assert fields["n_label"] == expected_value
    assert fields["n_value"] == expected_value
    assert json.loads(fields["n_attributes"]) == {
        "bio": 'Tom & Jerry <tag> "quote" \x00\x0b\ufffd',
        "emoji": "🔍",
    }

    url_fields = data_map(url_node)
    assert url_fields["n_label"] == "https://Example.COM/search?a=1&b=2"
    assert url_fields["n_value"] == "https://Example.COM/search?a=1&b=2"
    assert url_fields["n_normalized_key"] == "https://example.com/search?a=1&b=2"
    assert [child.attrib["key"] for child in url_node.findall(tag("data"))] == [
        "n_label",
        "n_type",
        "n_value",
        "n_normalized_key",
        "n_is_seed",
        "n_evidence",
        "n_evidence_count",
        "n_attributes",
    ]


async def test_graphml_export_is_deterministic_and_carries_no_secret(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VANTE_DNS__RESOLVER", f"{RESOLVER}?key=s3cret")
    await new_investigation(project, "acme", ["domain:example.com"])
    await run_adapter(
        project,
        "dns",
        VanteId.parse("e1"),
        "acme",
        transport=httpx.MockTransport(replay_fixtures),
    )

    first = await export_graphml(project)
    second = await export_graphml(project)

    assert first == second
    assert "s3cret" not in first
    assert first.endswith("</graphml>\n")
    graph = graph_of(first)
    assert len(graph.findall(tag("node"))) == 6
    assert len(graph.findall(tag("edge"))) == 5
