"""Modules import each other only as the package layout allows (ADR-0041).

`LAYERS` is that layout as data. An import that breaks it fails here.
"""

from collections.abc import Collection, Mapping

import pytest
from source_imports import Import, file_imports, imports_in, source_files

# From the bottom up. A module may import its own area and the areas of lower layers, not the other
# areas of its own layer. The area `x` is `vante.x` and everything below it, plus the modules
# listed here that still sit beside it at the top level.
LAYERS: tuple[Mapping[str, tuple[str, ...]], ...] = (
    {"errors": ()},
    {"config": (), "schema": ()},
    {"redaction": ()},
    {"egress": (), "error_log": (), "keys": (), "store": ()},
    {
        "adapters": (),
        "export": ("vante.usage",),
        "providers": ("vante.approvals", "vante.llm_transport"),
    },
    {"claims": ("vante.claim_review",), "progress": ()},
    {"container_runner": ("vante.tools",)},
    {"specialists": ()},
    {"leads": ("vante.blackboard", "vante.lead_scope")},
    {"project": ()},
    {"llm": ("vante.telemetry",), "runner": ("vante.ingest",)},
    {"agents": ("vante.agent_tools",)},
    {
        "session": (
            "vante.agent_tabs",
            "vante.completions",
            "vante.panel",
            "vante.transcript",
        ),
        "setup": ("vante.doctor",),
    },
    {"cli": ("vante.__main__", "vante.inspect")},
)

TERMINAL_LIBRARIES = frozenset({"prompt_toolkit", "rich", "textual", "typer"})
TERMINAL_AREAS = frozenset({"cli", "session"})

_LAYER_OF = {area: number for number, layer in enumerate(LAYERS) for area in layer}
_AREA_OF_ROOT = {
    root: area
    for layer in LAYERS
    for area, modules in layer.items()
    for root in (f"vante.{area}", *modules)
}


def _area(module: str) -> str | None:
    """The area `module` belongs to, `None` for a module outside the layout."""
    return _AREA_OF_ROOT.get(".".join(module.split(".")[:2]))


def _targets(found: Import, modules: Collection[str]) -> set[str]:
    """The modules `found` imports: `from vante import config` means `vante.config`."""
    if not found.names:
        return {found.module}
    candidates = {f"{found.module}.{name}" for name in found.names}
    return {name if name in modules else found.module for name in candidates}


def _violation(importer: str, imported: str) -> str | None:
    """Why `importer` may not import `imported`, or `None` if it may."""
    area = _area(importer)
    if area is None:
        return "the importer belongs to no area"
    top_level = imported.split(".", 1)[0]
    if top_level in TERMINAL_LIBRARIES and area not in TERMINAL_AREAS:
        return f"{area} may not use a terminal library"
    if top_level != "vante" or imported == "vante":  # the root holds only `__version__`
        return None
    target = _area(imported)
    if target is None:
        return "the imported module belongs to no area"
    if area == target:
        return None
    if _LAYER_OF[target] >= _LAYER_OF[area]:
        return f"{area} may not import {target}"
    if any(part.startswith("_") for part in imported.split(".")):
        return f"the module is private to {target}"
    return None


def test_modules_import_only_what_the_layout_allows() -> None:
    files = source_files()
    violations = sorted(
        {
            f"{importer} -> {imported}: {reason}"
            for importer, path in files.items()
            if importer != "vante"
            for statement in file_imports(importer, path)
            for imported in _targets(statement, files)
            if (reason := _violation(importer, imported)) is not None
        }
    )

    assert violations == [], "Imports that break the package layout (ADR-0041):\n" + "\n".join(
        violations
    )


def test_every_module_belongs_to_an_area() -> None:
    homeless = [name for name in source_files() if name != "vante" and _area(name) is None]

    assert homeless == [], "Put these modules into an area's package (ADR-0041)"


def test_modules_listed_beside_their_area_exist() -> None:
    listed = {module for layer in LAYERS for modules in layer.values() for module in modules}

    assert sorted(listed - source_files().keys()) == []


def test_vante_is_imported_by_name() -> None:
    """`import vante.x` would reach any module as an attribute, unseen by these checks."""
    plain = [
        f"{module}:{found.line}"
        for module, path in source_files().items()
        for found in file_imports(module, path)
        if not found.names and found.module.split(".")[0] == "vante"
    ]

    assert plain == [], "Write `from vante.x import y`"


def test_the_package_root_imports_nothing_from_vante() -> None:
    imports = file_imports("vante", source_files()["vante"])

    assert [found for found in imports if found.module.split(".")[0] == "vante"] == []


@pytest.mark.parametrize(
    ("importer", "imported", "reason"),
    [
        ("vante.store.store", "vante.redaction", None),
        ("vante.store.store", "vante.store._db", None),
        ("vante.adapters.dns", "vante", None),
        ("vante.adapters.dns", "httpx2", None),
        ("vante.session", "rich.text", None),
        ("vante.store.store", "vante.session", "store may not import session"),
        ("vante.store", "vante.keys", "store may not import keys"),
        ("vante.claims.decisions", "vante.lead_scope", "claims may not import leads"),
        ("vante.project.locking", "vante.store._db", "the module is private to store"),
        ("vante.leads.decisions", "rich.text", "leads may not use a terminal library"),
        ("vante.helpers", "vante.config", "the importer belongs to no area"),
        ("vante.cli", "vante.helpers", "the imported module belongs to no area"),
    ],
)
def test_layout_rules(importer: str, imported: str, reason: str | None) -> None:
    assert _violation(importer, imported) == reason


@pytest.mark.parametrize(
    ("source", "targets"),
    [
        ("import vante.store.store\n", {"vante.store.store"}),
        ("from vante import __version__, config\n", {"vante", "vante.config"}),
        ("from vante.store import Store\n", {"vante.store"}),
        ("from . import store\n", {"vante.store"}),
        ("from .store import Store\n", {"vante.store"}),
        ("def late():\n    from vante.config import Config\n", {"vante.config"}),
        ('import_module("vante.config")\n', {"vante.config"}),
        ('import_module(".config", package="vante")\n', {"vante.config"}),
        ('import_module(".store", "vante.store")\n', {"vante.store.store"}),
    ],
)
def test_import_targets(source: str, targets: set[str]) -> None:
    modules = {"vante", "vante.config", "vante.store", "vante.store.store"}
    found = imports_in(source, "<test>", "vante")

    assert set().union(*(_targets(statement, modules) for statement in found)) == targets
