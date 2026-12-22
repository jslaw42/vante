# Container adapters run from a pinned image under fixed hardening, through one runner

This records how ADR-0009 and ADR-0013 are carried out.

**Manifest and version.** A container adapter's manifest is `adapters/<name>/manifest.toml`. It is the single source of truth and ships in the wheel. The git tree hash in the image tag covers it, so changing the manifest gives a new tag. The manifest has no `version`: the Dockerfile's `ARG TOOL_VERSION`, bumped by Renovate, is the only source. The image exposes it as `ENV ADAPTER_VERSION` for the wrapper's header, and vante reads it from the `images.lock` tag `<TOOL_VERSION>-<tree>` by splitting at the last `-`. `AdapterManifest` gains `image`, `resources` (CPU, memory, pids, tmpfs size), `required_keys` and `proxy` (whether the adapter can run behind a proxy). One registry and one `run_adapter` dispatch on the kind (native or container) and share the checks, config loading, ingest and the run result.

**Images.** Wrappers are stdlib-only Python on one shared, digest-pinned Python base that Renovate keeps in step across adapters. The tool binary comes in through a multi-stage build. vante publishes no base image of its own. vante pulls and runs only `image@sha256:<digest>` from `images.lock`, and doesn't verify cosign signatures on the host, because the digest already guarantees the bytes; CI keeps signing. The container runner never pulls: it runs with `--pull never`, and a missing image fails with "run `vante tools pull <name>`". Until `vante setup` lands in M3, `vante tools pull` is the only command that touches the registry; with no names it pulls every pinned image, the egress forwarder included. A lazy pull after a prompt (with `vante setup` in M3) and `vante tools update` come later.

**The run.** Each run is

```
docker run --rm -i --pull never --name vante-<token> --read-only \
  --tmpfs /tmp:rw,nosuid,nodev,size=<tmpfs> --cap-drop ALL --security-opt no-new-privileges \
  --user <uid>:<gid> --pids-limit <pids> --memory <memory> --cpus <cpus> \
  --mount type=bind,src=<run dir>,dst=/artifacts --network <bridge|egress network> \
  <image>@sha256:<digest>
```

where `<token>` is random hex per run. The run directory is `<project>/artifacts/.runs/<run-id>/`, not the system temp directory, because Colima and Lima mount only `~` into their VM; it is removed after ingest. A project the runtime can't mount (with Colima or Lima, one outside `~`) fails the run with a hint to move the project or share its path, and `vante doctor` checks this for the current project. The container runs as the host's UID and GID (plus `--userns=keep-id` on Podman), so the files it writes belong to the analyst, and images work under any UID (`HOME=/tmp`). vante refuses to start a container adapter run as UID 0, so running vante as root can't turn the container's user into root. Remote Docker contexts and rootless Docker aren't supported in M2, and `vante doctor` names them.

**What can be configured.** The resource knobs `memory`, `cpus`, `pids`, `tmpfs_size` and `timeout` can be set at any config layer and per adapter (`[adapters.<name>.limits]`), overriding the manifest's defaults. `container.cli` (default `docker`) and `container.extra_args` are global-only. `extra_args` is checked against an allowlist of flags that can't weaken the hardening (`--runtime`, `--platform`, `--security-opt seccomp=<profile>` or `apparmor=<profile>` naming a profile, never `unconfined`, `--ulimit`, `--label`), and any other flag is refused with an error naming it. The hardening flags (`--read-only`, `--cap-drop`, `--user`, the mounts, `--network`, `--pull`, `--dns`) can't be overridden by config at all; the only way around them is a hardening exception declared in the manifest.

**Input and output.** Stdin carries an `AdapterInput` model from `vante.schema`, which is in the generated JSON Schema and versioned with the contract (ADR-0016): `{"contract_version", "inputs": [{"id", "type", "value"}], "settings": {}}`, where `settings` holds the adapter's non-secret settings. Secrets, once an adapter needs them, go only through `-e NAME`, never on stdin or in argv. Stdout is streamed with a cap (64 MiB by default). Going over the cap, a malformed line or a non-zero exit fails the run. On success, stderr is stored as an artifact that vante declares itself on the run's evidence; on failure, the error shows the last 20 lines of stderr. On the timeout or a task cancellation, vante runs `docker kill vante-<token>` and ingests nothing (`AdapterRunError`).

**The recorded command** is exact, except that the run directory, the UID and GID, and the egress network are replaced with `<artifacts>`, `<uid>:<gid>` and `<egress-network>`, so evidence doesn't carry the analyst's local paths or IDs. The container name `vante-<token>` stays: it is random and identifies nothing.

**Testing.** pytest never runs Docker. It fakes a small `ContainerCli` seam that records the argv and replays canned stdout, stderr and exit status. Wrapper golden tests (recorded tool output to expected JSONL) run in host pytest, and image smoke tests run in `images.yml`.

## Considered Options

- A `version` in the manifest: a second source that could disagree with the Dockerfile's `TOOL_VERSION`.
- Verifying cosign signatures on the host: adds nothing to a digest pin, which already fixes the bytes.
- Pulling on demand inside the runner: an adapter run would reach the registry without the analyst asking for it.
- A run directory under the system temp directory: Colima and Lima don't mount it into their VM.
- Input or secrets in argv: they would end up in the recorded command and the process list.
- Free-form `extra_args`: one flag such as `--privileged` or `--network host` would undo the hardening.

## Amendment (2026-12-17): pulling after a prompt, and image sizes in `images.lock`

The lazy pull lands in M3, in the session only. Before the lead dispatcher starts a lead, it checks the images of the specialist's container adapters. For each one that isn't pulled, the session asks the analyst, naming the adapter and its download size, and pulls it through `vante tools pull`'s code on yes. That applies to leads the auto-approve policy approved too: approving a lead is not consent to contact the registry. A no makes the adapter unavailable for that lead and stops the question for the rest of the session. The image check runs again before every lead, so an image pulled meanwhile with `vante tools pull` is used without being asked about. Outside a session (`vante dev …`) nobody can answer, so a missing image keeps failing with the `vante tools pull` hint. The container runner itself still never pulls (`--pull never`). ADR-0024 says how this shows up in a specialist's capabilities.

**Download sizes.** `vante setup` and the session's question show how much a pull downloads, and vante can't know that offline. So `images.lock` gains a `[sizes.<adapter>]` table per image, with the compressed download size in bytes for each published platform (`amd64`, `arm64`), written by the images workflow next to the pins. vante shows the size for the host's architecture, and "size unknown" when a lock has none. Asking the registry when the question comes up was rejected: it would contact the registry before the analyst agreed to, and it fails offline.

## Amendment (2026-12-22): the image tag covers shared wrapper code

Wrappers may share code from `adapters/shared/`. For an image that takes it, `<tree>` in the tag covers that directory as well as the adapter's own (ADR-0040).

## Amendment (2026-12-22): the manifest declares an adapter's settings

A container adapter's manifest names the config settings the adapter receives, `settings = ["top_sites"]`, and the runner sends exactly those plus its own `timeout_seconds`. Before, the runner knew the adapters by name. An adapter can declare only keys of its own config section, and only plain strings, numbers and booleans: a field typed as a secret or a URL, which can carry credentials, is refused when the registry loads. This keeps secrets off stdin as long as the config types them as such (ADR-0014).

A table in the registry would have avoided new image tags for the adapters that declare settings. It was rejected because the manifest is the single source of truth for a container adapter. vante reads the manifest it ships with and not the image's, so the declaration works with the images pinned before the change.
