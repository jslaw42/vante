"""Test modules import nothing from each other.

Fixtures that several modules use live in `conftest.py`, other shared code in modules without the
`test_` prefix, such as `session_support` and the `fake_*` modules.
"""

from pathlib import Path

import pytest
from source_imports import Import, imports_in

TESTS_ROOT = Path(__file__).parent


def _test_modules(found: Import) -> list[str]:
    """The test modules `found` imports: `from tests import test_store` means `tests.test_store`."""
    targets = [found.module]
    if found.module == "tests":
        targets = [f"tests.{name}" for name in found.names]
    return [t for t in targets if t.removeprefix("tests.").startswith("test_")]


def test_no_module_imports_a_test_module() -> None:
    violations = [
        f"{path.relative_to(TESTS_ROOT)}:{found.line} imports {target}"
        for path in sorted(TESTS_ROOT.rglob("*.py"))
        for found in imports_in(path.read_text(encoding="utf-8"), str(path), "tests")
        for target in _test_modules(found)
    ]

    assert violations == [], (
        "Move what test modules share to conftest.py (fixtures) or to a module without the "
        "`test_` prefix:\n" + "\n".join(violations)
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("from test_store import store\n", ["test_store"]),
        ("import test_store\n", ["test_store"]),
        ("from tests.test_store import store\n", ["tests.test_store"]),
        ("from tests import fake_llm, test_store\n", ["tests.test_store"]),
        ("from . import test_store\n", ["tests.test_store"]),
        ("from .test_store import store\n", ["tests.test_store"]),
        ("def late():\n    from test_store import store\n", ["test_store"]),
        ('import_module("test_store")\n', ["test_store"]),
        ("from session_support import review\n", []),
        ("from vante.llm import test_chat_model\n", []),
    ],
)
def test_the_check_finds_every_form_of_import(source: str, expected: list[str]) -> None:
    found = imports_in(source, "<test>", "tests")

    assert [target for statement in found for target in _test_modules(statement)] == expected
