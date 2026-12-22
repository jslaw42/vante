"""Read the GraphML that vante exports."""

import xml.etree.ElementTree as ET

GRAPHML_NS = "http://graphml.graphdrawing.org/xmlns"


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
