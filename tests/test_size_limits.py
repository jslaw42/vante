"""Tests for the pre-commit hooks that check the size and complexity limits."""

import shlex
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
SCRIPT = Path(".github/scripts/file_length.py")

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


class Project:
    """A throwaway project with small limits, checked by the hooks of this repository."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.write("pyproject.toml", PYPROJECT)
        self.write(SCRIPT, (ROOT / SCRIPT).read_text())
        config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())
        self._commands = {
            hook["id"]: hook["entry"]
            for repo in config["repos"]
            for hook in repo["hooks"]
            if "entry" in hook
        }

    def write(self, path: str | Path, text: str) -> None:
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def run(self, hook: str, *files: str) -> tuple[int, str]:
        """Run `hook` on `files` as pre-commit does, in this environment."""
        uv, run, *command = shlex.split(self._commands[hook])
        assert (uv, run) == ("uv", "run")
        result = subprocess.run(  # noqa: S603 - this repository's own hook
            [*command, *files], cwd=self.root, check=False, capture_output=True, text=True
        )
        assert result.stderr == ""
        return result.returncode, result.stdout


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return Project(tmp_path)


WIDE = "def f(a, b, c):\n    pass\n"


def test_a_file_within_the_limit_passes(project: Project) -> None:
    project.write("a.py", "x = 1\n" * 20)
    assert project.run("file-length", "a.py") == (0, "")


def test_every_oversized_file_fails(project: Project) -> None:
    project.write("a.py", "x = 1\n" * 21)
    project.write("b.py", "x = 1\n")
    project.write("c.py", "# ruff: noqa\n" + "x = 1\n" * 21)
    status, out = project.run("file-length", "a.py", "b.py", "c.py")
    assert status == 1
    assert out.splitlines() == [
        "a.py: 21 lines, limit 20; split it by responsibility",
        "c.py: 22 lines, limit 20; split it by responsibility",
    ]


def test_a_function_within_the_limits_passes(project: Project) -> None:
    project.write("a.py", "def f(a, b):\n    if a:\n        b()\n")
    assert project.run("function-size", "a.py")[0] == 0


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (WIDE, "PLR0913 Too many parameters in function definition (3 > 2)"),
        ("def f(x):\n" + "    x()\n" * 7, "PLR0915 Too many statements (7 > 6)"),
        ("def f(x):\n" + "    if x:\n        x()\n" * 3, "C901 `f` is too complex (4 > 3)"),
        (
            "def f(x):\n    if x:\n        x()\n"
            + "    elif x:\n        x()\n" * 2
            + "    else:\n        x()\n",
            "PLR0912 Too many branches (4 > 3)",
        ),
    ],
)
def test_an_oversized_function_fails(project: Project, source: str, expected: str) -> None:
    project.write("a.py", source)
    status, out = project.run("function-size", "a.py")
    assert status == 1
    assert expected in out


@pytest.mark.parametrize(
    "source",
    [
        "def f(a, b, c):  # noqa: PLR0913\n    pass\n",
        "# ruff: noqa\n" + WIDE,
        "# ruff: disable[PLR0913]\n" + WIDE + "# ruff: enable[PLR0913]\n",
    ],
)
def test_a_comment_does_not_lift_a_limit(project: Project, source: str) -> None:
    project.write("a.py", source)
    assert project.run("function-size", "a.py")[0] == 1


def test_per_file_ignores_do_not_lift_a_limit(project: Project) -> None:
    ignores = '[tool.ruff.lint.per-file-ignores]\n"a.py" = ["PLR"]\n'
    project.write("pyproject.toml", PYPROJECT + ignores)
    project.write("a.py", WIDE)
    assert project.run("function-size", "a.py")[0] == 1


def test_an_exclude_does_not_lift_a_limit(project: Project) -> None:
    project.write("pyproject.toml", '[tool.ruff]\nextend-exclude = ["a.py"]\n' + PYPROJECT)
    project.write("a.py", WIDE)
    assert project.run("function-size", "a.py")[0] == 1


def test_a_nested_configuration_does_not_lift_a_limit(project: Project) -> None:
    project.write("sub/ruff.toml", "[lint.pylint]\nmax-args = 9\n")
    project.write("sub/a.py", WIDE)
    assert project.run("function-size", "sub/a.py")[0] == 1
