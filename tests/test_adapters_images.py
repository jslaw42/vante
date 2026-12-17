"""Reading `images.lock`: which image each adapter runs, pinned by digest (ADR-0009, ADR-0020)."""

from pathlib import Path

import pytest

from vante.adapters.images import ImagesLockError, PinnedImage, read_images_lock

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
