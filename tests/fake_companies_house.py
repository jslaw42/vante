"""Companies House's company and officer registers, from recorded replies."""

import json
from pathlib import Path

import httpx2

FIXTURES = Path(__file__).parent / "fixtures/companies_house"
PEOPLE = json.loads((FIXTURES / "people.json").read_text())
COMPANY = json.loads((FIXTURES / "replies.json").read_text())


def company_register(request: httpx2.Request) -> httpx2.Response:
    """Companies House's company search, with one match, its profile and its two officers."""
    match request.url.path:
        case "/search/companies":
            return httpx2.Response(200, json={"items": COMPANY["search"]["items"][:1]})
        case "/company/01234567":
            return httpx2.Response(200, json=COMPANY["profile"])
        case path:
            assert path == "/company/01234567/officers"
            page = "current" if request.url.params["start_index"] == "0" else "resigned"
            return httpx2.Response(200, json=COMPANY[page])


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


def both_registers(request: httpx2.Request) -> httpx2.Response:
    """`company_register` for a company lookup, `officer_register` for a person's."""
    if request.url.path == "/search/companies" or request.url.path.startswith("/company/"):
        return company_register(request)
    return officer_register(request)
