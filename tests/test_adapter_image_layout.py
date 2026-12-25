"""Each adapter image's program runs from what its Dockerfile copies, as its entrypoint runs it.

CI builds and runs the images. This finds a module the Dockerfile forgets, or an import that only
works in the repository, without a container runtime.
"""

import io
import json
import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
WRAPPERS = sorted(path.parent.name for path in ROOT.glob("adapters/*/wrapper.py"))

RUN_IMAGE = """
import runpy, sys
from pathlib import Path
image, artifacts = sys.argv.pop(1), sys.argv.pop(1)
sys.path.insert(0, image)
from adapters.shared import contract
contract.ARTIFACTS = Path(artifacts)
runpy.run_path(image, run_name="__main__")
"""
"""Runs the image's directory as its entrypoint does, with another directory as `/artifacts`."""


def assemble(adapter: str, image: Path) -> None:
    """Copy into `image` what the final stage of the Dockerfile copies into `/opt/vante`."""
    dockerfile = (ROOT / "adapters" / adapter / "Dockerfile").read_text()
    final_stage = dockerfile[dockerfile.rindex("\nFROM ") :]
    copies = re.findall(r"^COPY (--from=shared )?(\S+) /opt/vante/(\S+)$", final_stage, re.M)
    assert copies, adapter
    for shared, source, target in copies:
        context = ROOT / "adapters" / ("shared" if shared else adapter)
        files = sorted(context.glob(source))
        assert files, f"{adapter}: nothing matches {source}"
        for file in files:
            destination = image / target / file.name if target.endswith("/") else image / target
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(file, destination)


@pytest.mark.parametrize("adapter", WRAPPERS)
def test_the_files_an_image_copies_replay_its_smoke_test(adapter: str, tmp_path: Path) -> None:
    image, artifacts = tmp_path / "image", tmp_path / "artifacts"
    artifacts.mkdir()
    assemble(adapter, image)
    smoke = json.loads((FIXTURES / adapter / "smoke.json").read_text())

    ran = subprocess.run(  # noqa: S603 - our own interpreter on our own files
        [sys.executable, "-I", "-B", "-c", RUN_IMAGE, str(image), str(artifacts)],
        input=json.dumps(smoke["input"]),
        env={
            "ADAPTER_VERSION": "1.0",
            "ADAPTER_REPLAY": str(FIXTURES / adapter / smoke["replay"]),
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert ran.returncode == 0, ran.stderr
    records = [json.loads(line) for line in ran.stdout.splitlines()]
    assert records[0]["adapter"] == {"name": adapter, "version": "1.0"}
    assert "entity" in {record["kind"] for record in records}
    assert {r["path"] for r in records if r["kind"] == "artifact"} == {
        path.name for path in artifacts.iterdir()
    }


@pytest.mark.parametrize("adapter", WRAPPERS)
def test_the_program_reports_a_run_it_cant_do_and_exits_with_1(
    adapter: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ADAPTER_VERSION", "1.0")
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))

    with pytest.raises(SystemExit) as exited:
        runpy.run_path(str(ROOT / "adapters" / adapter / "wrapper.py"), run_name="__main__")

    assert exited.value.code == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.startswith(f"{adapter} adapter: stdin is not an AdapterInput")
