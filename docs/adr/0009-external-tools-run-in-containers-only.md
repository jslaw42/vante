# External tools run only in vante-maintained containers

The analyst never installs OSINT tools; vante runs each one in a vante-maintained image with `docker run --rm`, pulled at `vante setup` and pinned by digest per vante release. The only prerequisite is a container runtime, which suits a Homebrew-installed vante. It also isolates tools that talk to hundreds of untrusted sites from the host (non-root, read-only root filesystem, no capabilities, only the run's artifact directory mounted), and digests make results reproducible. Plain HTTP APIs are native adapters inside vante under the same contract, because a container would add nothing for them.

## Considered Options

- Tools installed on the host by the analyst: fragile and inconsistent.
- `uvx` isolated environments for Python tools plus containers for the rest: two execution paths, and it doesn't cover non-Python tools.
- One big toolbox image that vante runs inside: monolithic, and awkward for host integration.

## Amendment (2026-12-17): pulled by `vante tools pull` until setup lands

Until `vante setup` exists (M3), images are pulled explicitly with `vante tools pull`. The container runner never pulls; it runs only the digest pinned in `images.lock` (ADR-0020).
