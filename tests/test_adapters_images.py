"""Reading `images.lock`: which image each adapter runs, pinned by digest (ADR-0009, ADR-0020)."""

import platform
from pathlib import Path

import pytest

from vante.adapters.images import (
    ImagesLockError,
    PinnedImage,
    download_size,
    host_platform,
    read_images_lock,
)

DIGEST = "sha256:" + "ab" * 32
SUBFINDER = f"ghcr.io/jslaw42/vante-adapter-subfinder:2.6.7-0123456789ab@{DIGEST}"


def write_lock(path: Path, *lines: str) -> Path:
    path.write_text("# a comment\n\n[images]\n" + "".join(f"{line}\n" for line in lines))
    return path


def test_a_lock_line_is_read_into_a_pinned_image(tmp_path: Path) -> None:
    lock = write_lock(tmp_path / "images.lock", f'subfinder = "{SUBFINDER}"')

    images = read_images_lock(lock)

    assert images == {
        "subfinder": PinnedImage(
            repository="ghcr.io/jslaw42/vante-adapter-subfinder",
            tag="2.6.7-0123456789ab",
            digest=DIGEST,
        )
    }


def test_the_version_is_the_tag_up_to_its_last_dash(tmp_path: Path) -> None:
    lock = write_lock(
        tmp_path / "images.lock",
        f'holehe = "ghcr.io/x/vante-adapter-holehe:1.61-rc-2-fedcba987654@{DIGEST}"',
    )

    image = read_images_lock(lock)["holehe"]

    assert image.version == "1.61-rc-2"
    assert image.by_digest == f"ghcr.io/x/vante-adapter-holehe@{DIGEST}"


def test_an_empty_lock_pins_nothing(tmp_path: Path) -> None:
    assert read_images_lock(write_lock(tmp_path / "images.lock")) == {}


def test_the_shipped_lock_is_readable() -> None:
    lock = Path(__file__).parents[1] / "src" / "vante" / "images.lock"

    read_images_lock(lock)


def test_a_lock_with_sizes_exposes_per_platform_download_sizes(tmp_path: Path) -> None:
    lock = tmp_path / "images.lock"
    lock.write_text(
        f'[images]\nsubfinder = "{SUBFINDER}"\n\n'
        "[sizes.subfinder]\namd64 = 31457280\narm64 = 29884416\n"
    )

    image = read_images_lock(lock)["subfinder"]

    assert image.size_for("amd64") == 31457280
    assert image.size_for("arm64") == 29884416
    assert image.size_for("riscv64") is None


def test_a_lock_without_sizes_or_missing_a_platform_returns_none(tmp_path: Path) -> None:
    without_sizes = write_lock(tmp_path / "no_sizes.lock", f'subfinder = "{SUBFINDER}"')
    one_platform = tmp_path / "one_platform.lock"
    one_platform.write_text(
        f'[images]\nsubfinder = "{SUBFINDER}"\n\n[sizes.subfinder]\namd64 = 31457280\n'
    )

    assert read_images_lock(without_sizes)["subfinder"].size_for("amd64") is None
    assert read_images_lock(without_sizes)["subfinder"].size_for("arm64") is None
    assert read_images_lock(one_platform)["subfinder"].size_for("amd64") == 31457280
    assert read_images_lock(one_platform)["subfinder"].size_for("arm64") is None


@pytest.mark.parametrize(
    "value",
    [
        "ghcr.io/x/vante-adapter-subfinder:2.6.7-0123456789ab",  # no digest
        "ghcr.io/x/vante-adapter-subfinder:2.6.7-0123456789ab@sha256:abc",  # short digest
        f"ghcr.io/x/vante-adapter-subfinder@{DIGEST}",  # no tag
        f"ghcr.io/x/vante-adapter-subfinder:2.6.7@{DIGEST}",  # no tree in the tag
        f"ghcr.io/x/vante-adapter-subfinder:2.6.7-0123456789AB@{DIGEST}",  # tree not hex
        f"ghcr.io/x/vante-adapter-subfinder:-0123456789ab@{DIGEST}",  # empty version
        f":2.6.7-0123456789ab@{DIGEST}",  # no repository
        f"r/x:junk:2.6.7-0123456789ab@{DIGEST}",  # a colon inside the repository
        f"ghcr.io/x/:2.6.7-0123456789ab@{DIGEST}",  # a trailing slash
        f"ghcr.io//x:2.6.7-0123456789ab@{DIGEST}",  # an empty path segment
        f"ghcr.io/x/vante-adapter-subfinder:2.6.7-0123456789ab@sha512:{'0' * 128}",  # not sha256
        f"ghcr.io/x/vante-adapter-subfinder:2.6.7-0123456789ab@{DIGEST.upper()}",  # uppercase
    ],
)
def test_a_malformed_pin_is_refused_naming_the_file_and_the_adapter(
    tmp_path: Path, value: str
) -> None:
    lock = write_lock(tmp_path / "images.lock", f'subfinder = "{value}"')

    with pytest.raises(ImagesLockError) as caught:
        read_images_lock(lock)

    message = str(caught.value)
    assert message.startswith(f"{lock}:\n  - images.subfinder: ")
    assert repr(value) in message


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        ("", "images: missing table"),
        ("[images]\nsubfinder = 3\n", "images.subfinder: expected a string"),
        ('[images]\n"Sub Finder" = "x"\n', "images.Sub Finder: not a valid adapter name"),
        ("[images]\n[other]\n", "other: unknown key"),
        ("[images\n", "not valid TOML"),
    ],
)
def test_a_malformed_lock_is_refused_naming_the_file_and_the_key(
    tmp_path: Path, content: str, problem: str
) -> None:
    lock = tmp_path / "images.lock"
    lock.write_text(content)

    with pytest.raises(ImagesLockError) as caught:
        read_images_lock(lock)

    assert str(caught.value).startswith(f"{lock}:\n  - {problem}")


def test_a_pin_may_name_a_registry_with_a_port(tmp_path: Path) -> None:
    lock = write_lock(
        tmp_path / "images.lock",
        f'subfinder = "localhost:5000/x/subfinder:2.6.7-0123456789ab@{DIGEST}"',
    )

    assert read_images_lock(lock)["subfinder"].repository == "localhost:5000/x/subfinder"


@pytest.mark.parametrize(
    ("sizes_toml", "problem"),
    [
        ('sizes = "bad"\n', "sizes: expected a table"),
        ("[sizes.holehe]\namd64 = 100\n", "sizes.holehe: not pinned in [images]"),
        ("[sizes]\nsubfinder = 100\n", "sizes.subfinder: expected a table"),
        ("[sizes.subfinder]\n386 = 100\n", "sizes.subfinder.386: unknown platform"),
        ("[sizes.subfinder]\namd64 = 0\n", "sizes.subfinder.amd64: expected a positive integer"),
        ("[sizes.subfinder]\namd64 = -1\n", "sizes.subfinder.amd64: expected a positive integer"),
        ("[sizes.subfinder]\narm64 = 1.5\n", "sizes.subfinder.arm64: expected a positive integer"),
        (
            '[sizes.subfinder]\namd64 = "100"\n',
            "sizes.subfinder.amd64: expected a positive integer",
        ),
        ("[sizes.subfinder]\namd64 = true\n", "sizes.subfinder.amd64: expected a positive integer"),
        (
            "[sizes.subfinder]\narm64 = false\n",
            "sizes.subfinder.arm64: expected a positive integer",
        ),
    ],
)
def test_a_malformed_sizes_section_is_refused_naming_the_file_and_key(
    tmp_path: Path, sizes_toml: str, problem: str
) -> None:
    lock = tmp_path / "images.lock"
    if sizes_toml.startswith("sizes ="):
        lock.write_text(f'{sizes_toml}\n[images]\nsubfinder = "{SUBFINDER}"\n')
    else:
        lock.write_text(f'[images]\nsubfinder = "{SUBFINDER}"\n\n{sizes_toml}')

    with pytest.raises(ImagesLockError) as caught:
        read_images_lock(lock)

    assert str(caught.value).startswith(f"{lock}:\n  - {problem}")


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        ("x86_64", "amd64"),
        ("AMD64", "amd64"),
        ("aarch64", "arm64"),
        ("arm64", "arm64"),
        ("ARM64", "arm64"),
        ("riscv64", None),
        ("armv7l", None),
        ("", None),
    ],
)
def test_host_platform_maps_machine_architectures(machine: str, expected: str | None) -> None:
    assert host_platform(machine) == expected


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        ("x86_64", 31457280),
        ("aarch64", 29884416),
        ("arm64", 29884416),
        ("riscv64", None),
    ],
)
def test_download_size_uses_the_hosts_architecture(
    monkeypatch: pytest.MonkeyPatch, machine: str, expected: int | None
) -> None:
    image = PinnedImage(
        repository="ghcr.io/jslaw42/vante-adapter-subfinder",
        tag="2.6.7-0123456789ab",
        digest=DIGEST,
        sizes={"amd64": 31457280, "arm64": 29884416},
    )
    monkeypatch.setattr(platform, "machine", lambda: machine)

    assert download_size(image) == expected


def test_download_size_is_none_when_the_lock_has_no_size_for_the_host_architecture() -> None:
    image = PinnedImage(
        repository="ghcr.io/jslaw42/vante-adapter-subfinder",
        tag="2.6.7-0123456789ab",
        digest=DIGEST,
        sizes={"amd64": 31457280},
    )

    assert download_size(image, machine="arm64") is None
    assert download_size(image, machine="x86_64") == 31457280
