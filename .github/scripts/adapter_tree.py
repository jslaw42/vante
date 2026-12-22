"""Print an adapter image's `<tree>` tag part, and whether it takes the shared wrapper code.

    adapter_tree.py adapters/<name>   ->   <12 hex digits> <true|false>

`<tree>` identifies everything an image is built from (ADR-0040). For most images that is the
git tree hash of their own directory. An image whose Dockerfile uses the `shared` build
context is also built from `adapters/shared/`, so its `<tree>` is a hash of both tree hashes and
changes with either. `.github/workflows/images.yml` passes the `shared` context only to the
images reported here, so an image can't take the shared code without its tag covering it.

Reads the committed trees at `HEAD`, from the repository's root; stdlib-only.
"""

import hashlib
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

SHARED = "adapters/shared"
_USES_SHARED = re.compile(
    # `COPY --from=shared`, `RUN --mount=from=shared,...` or `FROM shared`, outside comments.
    r"""^(?!\s*\#)(?:.*\bfrom=["']?|\s*from\s+(?:--platform=\S+\s+)?)shared(?![\w./:@-])""",
    re.MULTILINE | re.IGNORECASE,
)


def takes_shared(dockerfile: str) -> bool:
    """Whether a Dockerfile uses the `shared` build context."""
    return _USES_SHARED.search(dockerfile) is not None


def _git(root: Path, *arguments: str) -> str:
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git not found on PATH")
    result = subprocess.run(  # noqa: S603
        [git, *arguments], cwd=root, check=True, capture_output=True, text=True
    )
    return result.stdout


def image_tree(root: Path, directory: str) -> tuple[str, bool]:
    """The image's `<tree>`, and whether it takes the shared code."""
    shared = takes_shared(_git(root, "show", f"HEAD:{directory}/Dockerfile"))
    tree = _git(root, "rev-parse", f"HEAD:{directory}").strip()
    if shared:
        both = f"{tree}\n{_git(root, 'rev-parse', f'HEAD:{SHARED}').strip()}\n"
        tree = hashlib.sha256(both.encode()).hexdigest()
    return tree[:12], shared


def main(argv: Sequence[str]) -> int:
    if len(argv) != 2:
        sys.stderr.write("usage: adapter_tree.py adapters/<name>\n")
        return 2
    tree, shared = image_tree(Path.cwd(), argv[1])
    print(tree, "true" if shared else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
