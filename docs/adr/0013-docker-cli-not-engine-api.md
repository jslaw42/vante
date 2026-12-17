# Talk to the container runtime through the docker CLI

vante shells out to the `docker` CLI (binary configurable, for example `podman`) instead of using the Docker Engine API. This uses the analyst's Docker context automatically (Docker Desktop, OrbStack, Colima, remote hosts), supports Podman without extra code, and lets every evidence record carry the exact command that produced it.

## Amendment (2026-12-17): remote contexts wait

A container adapter run bind-mounts its run directory from the analyst's machine (ADR-0020), which a remote Docker host can't see. Remote contexts are therefore unsupported until vante can move artifacts another way; `vante doctor` names a remote context instead of failing obscurely. The evidence carries the exact command with the analyst's local paths and IDs replaced by placeholders, and the egress forwarder's command isn't recorded (ADR-0020, ADR-0021).
