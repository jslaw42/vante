"""Companies House's officer register, from recorded replies."""

import json
from pathlib import Path

import httpx2

PEOPLE = json.loads((Path(__file__).parent / "fixtures/companies_house/people.json").read_text())


def officer_register(request: httpx2.Request) -> httpx2.Response:
    """Companies House's officer search and appointments, as recorded for three officers."""
    path, start = request.url.path, request.url.params.get("start_index", "0")
    if path == "/search/officers":
        limit = int(request.url.params["items_per_page"])
        return httpx2.Response(
            200, json=PEOPLE["search"] | {"items": PEOPLE["search"]["items"][:limit]}
        )
    pages = {str(page["start_index"]): page for page in PEOPLE[path.split("/")[2]]}
    return httpx2.Response(200, json=pages[start])
