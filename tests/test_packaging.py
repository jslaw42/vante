"""vante's wheel ships the container adapters' manifests, and the registry finds them there.

The wheel is built in-process with the build backend from `pyproject.toml`, the way `uv build`
builds it: an sdist first, then the wheel from the unpacked sdist. The source tree is a copy of
this checkout with the fixture adapters and lock plus the page manifests required by page-reader.
"""

import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
from hatchling.builders.sdist import SdistBuilder
from hatchling.builders.wheel import WheelBuilder

ROOT = Path(__file__).parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "registry"


@pytest.fixture(scope="module")
def wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    source = tmp_path_factory.mktemp("source")
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copy(ROOT / name, source / name)
    shutil.copytree(
        ROOT / "src", source / "src", ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
    )
    shutil.copytree(FIXTURES / "adapters", source / "adapters")
    for name in ("archive-page", "fetch-page", "user-scanner"):
        directory = source / "adapters" / name
        directory.mkdir()
        shutil.copy(ROOT / "adapters" / name / "manifest.toml", directory)
    (source / "adapters" / "subfinder" / "wrapper.py").write_text("print('not shipped')\n")
    shutil.copytree(ROOT / "adapters" / "shared", source / "adapters" / "shared")
    (source / "adapters" / "AGENTS.md").write_text("Not shipped either.\n")
    shutil.copy(FIXTURES / "images.lock", source / "src" / "vante" / "images.lock")

    dist = tmp_path_factory.mktemp("dist")
    sdist = Path(next(SdistBuilder(str(source)).build(directory=str(dist))))
    with tarfile.open(sdist) as archive:
        archive.extractall(dist, filter="data")
    unpacked = dist / sdist.name.removesuffix(".tar.gz")
    return Path(next(WheelBuilder(str(unpacked)).build(directory=str(dist))))


def test_the_wheel_ships_each_manifest_and_nothing_else_from_adapters(wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        shipped = sorted(n for n in archive.namelist() if n.startswith("vante/_adapters/"))

    assert shipped == [
        "vante/_adapters/archive-page/manifest.toml",
        "vante/_adapters/fetch-page/manifest.toml",
        "vante/_adapters/holehe/manifest.toml",
        "vante/_adapters/maigret/manifest.toml",
        "vante/_adapters/subfinder/manifest.toml",
        "vante/_adapters/user-scanner/manifest.toml",
    ]


def test_the_installed_wheel_lists_its_container_adapters(wheel: Path, tmp_path: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(tmp_path / "site")  # noqa: S202 - the wheel we just built
    script = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "from vante.adapters.registry import bundled_registry;"
        "print([(a.name, a.kind.value, a.runnable) for a in bundled_registry()]);"
        "print(bundled_registry().get('subfinder').manifest.version)"
    )

    listed = subprocess.run(  # noqa: S603 - our own interpreter on our own script
        [sys.executable, "-I", "-c", script, str(tmp_path / "site")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    assert listed == (
        "[('archive-page', 'container', False), "
        "('companies-house', 'native', True), ('crtsh', 'native', True), "
        "('dns', 'native', True), ('email-domain', 'native', True), "
        "('fetch-page', 'container', False), ('gleif', 'native', True), "
        "('gravatar', 'native', True), ('holehe', 'container', False), "
        "('maigret', 'container', True), "
        "('rdap', 'native', True), ('recherche-entreprises', 'native', True), "
        "('shodan', 'native', True), "
        "('subfinder', 'container', True), "
        "('user-scanner', 'container', False), ('web-search', 'native', True), "
        "('xposedornot', 'native', True)]\n"
        "2.6.7\n"
    )


def test_the_installed_wheel_loads_the_shared_mail_domains(wheel: Path, tmp_path: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        shipped = sorted(
            n for n in archive.namelist() if n.startswith("vante/adapters/shared_mail_domains/")
        )
        archive.extractall(tmp_path / "site")  # noqa: S202 - the wheel we just built
    script = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "from vante.adapters.email_domain import load_shared_mail_domains;"
        "print(load_shared_mail_domains().find('gmail.com').name)"
    )

    found = subprocess.run(  # noqa: S603 - our own interpreter on our own script
        [sys.executable, "-I", "-c", script, str(tmp_path / "site")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    assert shipped == [
        "vante/adapters/shared_mail_domains/NOTICE",
        "vante/adapters/shared_mail_domains/disposable-email-domains.txt",
        "vante/adapters/shared_mail_domains/public-email-providers-domains.txt",
    ]
    assert found == "public-email-providers-domains\n"


def test_the_wheel_ships_the_builtin_specialist_files(wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        shipped = sorted(
            n
            for n in archive.namelist()
            if n.startswith("vante/specialists/") and n.endswith(".md")
        )

    assert shipped == sorted(
        f"vante/specialists/{path.name}" for path in (ROOT / "src/vante/specialists").glob("*.md")
    )


def test_the_installed_wheel_loads_its_builtin_specialists(wheel: Path, tmp_path: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(tmp_path / "site")  # noqa: S202 - the wheel we just built
    script = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "from vante.adapters.registry import bundled_registry;"
        "from vante.specialists import bundled_specialists;"
        "specs = bundled_specialists(bundled_registry());"
        "print([(s.name, sorted(t.value for t in s.accepts), s.adapters) for s in specs.values()])"
    )

    loaded = subprocess.run(  # noqa: S603 - our own interpreter on our own script
        [sys.executable, "-I", "-c", script, str(tmp_path / "site")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    assert (
        "('email-recon', ['email'], "
        "('user-scanner', 'email-domain', 'web-search', 'xposedornot', 'gravatar'))" in loaded
    )
    assert (
        "('infra-mapper', ['domain', 'ip'], ('dns', 'subfinder', 'crtsh', 'rdap', 'shodan'))"
        in loaded
    )
    assert "('page-reader', ['url'], ('archive-page', 'fetch-page'))" in loaded
    assert (
        "('org-profiler', ['organization'], "
        "('gleif', 'companies-house', 'recherche-entreprises', 'web-search'))" in loaded
    )
    assert "('person-profiler', ['person'], ('companies-house', 'recherche-entreprises'))" in loaded
    assert "('username-hunter', ['username'], ('maigret', 'web-search'))" in loaded
