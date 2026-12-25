"""A stand-in for the container CLI, and the image it knows."""

import sys

from vante.container_runner import DockerCli

REAL_START = DockerCli._start

KNOWN_IMAGE = "ghcr.io/jslaw42/vante-adapter-subfinder@sha256:" + "ab" * 32

KNOWN_SIZE = 42_123_456


STAND_IN = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

calls = Path(__file__).with_name("calls.jsonl")
stdin = sys.stdin.read() if sys.argv[1] == "run" else ""
with calls.open("a") as log:
    log.write(json.dumps({{"argv": sys.argv[1:], "stdin": stdin}}) + "\\n")
if sys.argv[1] == "printenv":
    print(os.environ.get(sys.argv[2], "<unset>"))
    sys.stderr.write("[INF] printed\\n")
    sys.exit(4)
known = sys.argv[-1] == {KNOWN_IMAGE!r}
if sys.argv[1] == "image":
    if known and "{{{{.Size}}}}" in sys.argv:
        print({KNOWN_SIZE})
    sys.exit(0 if known else 1)
if sys.argv[1] == "pull":
    if known:
        print("ab12: Pulling fs layer", flush=True)
        print("ab12: Pull complete", flush=True)
    if not known:
        print("Error response from daemon: manifest unknown", file=sys.stderr)
    sys.exit(0 if known else 1)
if sys.argv[1] == "run":
    sys.stdout.write(stdin)
    for flag, name in zip(sys.argv, sys.argv[1:]):
        if flag == "-e":
            sys.stderr.write(f"{{name}}={{os.environ.get(name, '<unset>')}}\\n")
    sys.stderr.write("[INF] done\\n")
    sys.exit(3)
"""
