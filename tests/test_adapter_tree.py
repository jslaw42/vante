"""Tests for `.github/scripts/adapter_tree.py`: image tags cover the shared code (ADR-0040)."""

import importlib.util
import re
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "adapter_tree.py"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("adapter_tree", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


adapter_tree = load()


def git(root: Path, *arguments: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "commit.gpgsign=false")
    return subprocess.run(  # noqa: S603
        ["git", *identity, *arguments],  # noqa: S607
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def write(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "change")


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    write(
        tmp_path,
        {
            "adapters/shared/contract.py": "one\n",
            "adapters/sharing/Dockerfile": "FROM base\nCOPY --from=shared *.py /opt/\n",
            "adapters/alone/Dockerfile": "FROM base\n# not COPY --from=shared *.py\n",
        },
    )
    return tmp_path


def test_a_change_to_the_shared_code_changes_the_tree_of_the_images_that_take_it(
    repository: Path,
) -> None:
    sharing = adapter_tree.image_tree(repository, "adapters/sharing")
    alone = adapter_tree.image_tree(repository, "adapters/alone")

    write(repository, {"adapters/shared/contract.py": "two\n"})

    changed = adapter_tree.image_tree(repository, "adapters/sharing")
    assert changed[0] != sharing[0]
    assert changed[1] is sharing[1] is True
    assert re.fullmatch(r"[0-9a-f]{12}", changed[0])
    assert adapter_tree.image_tree(repository, "adapters/alone") == alone


def test_a_change_to_the_adapter_changes_its_tree(repository: Path) -> None:
    before = adapter_tree.image_tree(repository, "adapters/sharing")

    write(repository, {"adapters/sharing/wrapper.py": "new\n"})

    assert adapter_tree.image_tree(repository, "adapters/sharing")[0] != before[0]


def test_an_image_without_the_shared_code_keeps_its_directorys_tree_hash(repository: Path) -> None:
    tree = git(repository, "rev-parse", "HEAD:adapters/alone")

    assert adapter_tree.image_tree(repository, "adapters/alone") == (tree[:12], False)


@pytest.mark.parametrize(
    ("line", "takes"),
    [
        ("COPY --from=shared *.py /opt/", True),
        ('COPY --chown=1:1 --from="shared" *.py /opt/', True),
        ("RUN --mount=type=bind,from=shared,target=/s cp /s/*.py /opt/", True),
        ("FROM shared AS code", True),
        ("COPY --from=shared-tool /out /opt/", False),
        ("FROM shared/python:3", False),
        ("  # COPY --from=shared *.py /opt/", False),
    ],
)
def test_every_way_to_use_the_shared_context_is_recognised(line: str, takes: bool) -> None:
    assert adapter_tree.takes_shared(f"FROM base\n{line}\n") is takes


def test_every_wrapper_that_imports_the_shared_code_takes_it_from_the_build_context() -> None:
    importing = {
        path.relative_to(ROOT / "adapters").parts[0]
        for path in ROOT.glob("adapters/*/**/*.py")
        if "adapters.shared" in path.read_text()
    } - {"shared"}
    taking = {
        path.parent.name
        for path in ROOT.glob("adapters/*/Dockerfile")
        if adapter_tree.takes_shared(path.read_text())
    }

    assert importing == taking >= {"archive-page", "fetch-page"}
