"""GLEIF's API, from recorded replies."""

from pathlib import Path

import httpx2

FIXTURES = Path(__file__).parent / "fixtures" / "gleif"


def fixture_name(request: httpx2.Request) -> str:
    path = request.url.path.removeprefix("/api/v1/lei-records")
    if not path:
        name = request.url.params["filter[entity.legalName]"]
        return "search-" + name.lower().replace(" ", "-")
    lei, parent = path.strip("/").split("/")
    return f"{lei}-{parent}"


def recorded(request: httpx2.Request) -> httpx2.Response:
    """GLEIF's recorded answer to `request`."""
    assert request.method == "GET"
    assert request.url.host == "api.gleif.org"
    return httpx2.Response(200, content=(FIXTURES / f"{fixture_name(request)}.json").read_bytes())
