"""Tests for `.github/scripts/size_limits.py` (size and complexity limits, exception list)."""

import importlib.util
from pathlib import Path
from typing import Protocol, cast

import pytest

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "size_limits.py"

PYPROJECT = """\
[tool.ruff.lint.mccabe]
max-complexity = 3
[tool.ruff.lint.pylint]
max-args = 2
max-branches = 3
max-statements = 6
[tool.size-limits]
max-file-lines = 20
"""


class SizeLimits(Protocol):
    def main(self, argv: list[str], root: Path) -> int: ...


def load_script() -> SizeLimits:
    spec = importlib.util.spec_from_file_location("size_limits", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast(SizeLimits, module)


class Project:
    """A throwaway project with small limits, checked through the script's `main`."""

    def __init__(self, root: Path, capsys: pytest.CaptureFixture[str]) -> None:
        self.root = root
        self._capsys = capsys
        self._script = load_script()
        self.exceptions = root / ".github" / "size-exceptions.txt"
        self.exceptions.parent.mkdir()
        self.exceptions.write_text("")
        (root / "pyproject.toml").write_text(PYPROJECT)

    def write(self, path: str, text: str) -> None:
        (self.root / path).write_text(text)

    def run(self, *argv: str) -> tuple[int, str]:
        status = self._script.main(list(argv), self.root)
        return status, self._capsys.readouterr().out

    def entries(self) -> list[str]:
        lines = self.exceptions.read_text().splitlines()
        return [line for line in lines if line and not line.startswith("#")]


@pytest.fixture
def project(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Project:
    return Project(tmp_path, capsys)


def lines(count: int) -> str:
    return "x = 1\n" * count


def wide(args: int, name: str = "wide") -> str:
    return f"def {name}({', '.join(f'a{n}' for n in range(args))}):\n    pass\n"


def test_code_within_the_limits_passes(project: Project) -> None:
    project.write("a.py", lines(18) + wide(2))
    assert project.run() == (0, "")


def test_an_oversized_file_fails(project: Project) -> None:
    project.write("a.py", lines(21))
    status, out = project.run()
    assert status == 1
    assert "a.py: 21 lines, limit 20" in out


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (wide(3), "a.py::wide: 3 arguments, limit 2"),
        ("def f(x):\n" + "    x()\n" * 7, "a.py::f: 7 statements, limit 6"),
        ("def f(x):\n" + "    if x:\n        x()\n" * 3, "a.py::f: 4 complexity, limit 3"),
        (
            "def f(x):\n    if x:\n        x()\n"
            + "    elif x:\n        x()\n" * 2
            + "    else:\n        x()\n",
            "a.py::f: 4 branches, limit 3",
        ),
    ],
)
def test_an_oversized_function_fails(project: Project, source: str, expected: str) -> None:
    project.write("a.py", source)
    status, out = project.run()
    assert status == 1
    assert expected in out


def test_noqa_does_not_lift_a_limit(project: Project) -> None:
    project.write("a.py", "def f(a, b, c):  # noqa: PLR0913\n    pass\n")
    assert project.run()[0] == 1


def test_per_file_ignores_do_not_lift_a_limit(project: Project) -> None:
    ignores = '[tool.ruff.lint.per-file-ignores]\n"a.py" = ["PLR"]\n'
    project.write("pyproject.toml", PYPROJECT + ignores)
    project.write("a.py", wide(3))
    assert project.run()[0] == 1


def test_a_name_on_the_line_after_def_is_found(project: Project) -> None:
    project.write("a.py", "def \\\n    f(a, b, c):\n    pass\n")
    assert "a.py::f: 3 arguments, limit 2" in project.run()[1]


def test_a_listed_violation_passes_only_for_its_own_function(project: Project) -> None:
    project.write("a.py", "class A:\n    def f(self, a, b, c):\n        pass\n")
    project.exceptions.write_text("a.py::A.f arguments 3\n")
    assert project.run() == (0, "")
    project.write("a.py", "class B:\n    def f(self, a, b, c):\n        pass\n")
    status, out = project.run()
    assert status == 1
    assert "a.py::B.f: 3 arguments, limit 2" in out


def test_growth_past_the_recorded_size_fails(project: Project) -> None:
    project.write("a.py", lines(26) + wide(4))
    project.exceptions.write_text("a.py lines 25\na.py::wide arguments 3\n")
    status, out = project.run()
    assert status == 1
    assert "a.py: 28 lines, recorded 25" in out
    assert "a.py::wide: 4 arguments, recorded 3" in out


def test_shrinking_below_the_recorded_size_passes(project: Project) -> None:
    project.write("a.py", lines(22))
    project.exceptions.write_text("a.py lines 25\n")
    assert project.run() == (0, "")


def test_an_exception_no_longer_needed_fails(project: Project) -> None:
    project.write("a.py", lines(20))
    project.exceptions.write_text("a.py lines 25\ngone.py::f arguments 3\n")
    status, out = project.run()
    assert status == 1
    assert "a.py: exception for lines is no longer needed" in out
    assert "gone.py::f: exception for arguments is no longer needed" in out
    assert "size_limits.py --shrink" in out


def test_shrink_drops_and_lowers_but_never_adds_or_raises(project: Project) -> None:
    project.write("fixed.py", lines(1))
    project.write("grown.py", lines(30))
    project.write("new.py", lines(21))
    project.write("smaller.py", lines(22))
    project.exceptions.write_text("fixed.py lines 25\ngrown.py lines 25\nsmaller.py lines 25\n")
    status, out = project.run("--shrink")
    assert project.entries() == ["grown.py lines 25", "smaller.py lines 22"]
    assert status == 1
    assert "grown.py: 30 lines, recorded 25" in out
    assert "new.py: 21 lines, limit 20" in out


def test_regenerate_records_the_current_code(project: Project) -> None:
    project.write("b.py", lines(21))
    project.write("a.py", lines(21) + wide(3, "z") + wide(4, "y"))
    project.exceptions.write_text("<<<<<<< a list left broken by a merge\n")
    assert project.run("--regenerate")[0] == 0
    # A blank line between files keeps git from merging their entries as one hunk.
    assert project.exceptions.read_text().endswith(
        "\n\na.py lines 25\na.py::y arguments 4\na.py::z arguments 3\n\nb.py lines 21\n"
    )
    assert project.run() == (0, "")


@pytest.mark.parametrize("text", ["<<<<<<< HEAD\n", "a.py lines 25\na.py lines 24\n"])
def test_a_malformed_list_fails(project: Project, text: str) -> None:
    project.exceptions.write_text(text)
    with pytest.raises(SystemExit, match=r"size-exceptions\.txt:\d: "):
        project.run()


def test_a_syntax_error_does_not_make_exceptions_look_stale(project: Project) -> None:
    project.write("a.py", "def f(a, b, c:\n")
    project.exceptions.write_text("a.py::f arguments 3\n")
    with pytest.raises(SystemExit, match=r"a\.py"):
        project.run("--shrink")
    assert project.entries() == ["a.py::f arguments 3"]
