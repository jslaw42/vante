# Specialists are Markdown files with TOML front matter

ADR-0006 declares specialists in files. A specialist definition is one file, `specialists/<name>.md`: TOML front matter between `+++` lines, then the prompt as the Markdown body.

```
+++
name = "infra-mapper"
description = "Maps a domain's or IP's infrastructure"
accepts = ["domain", "ip"]
adapters = ["dns", "subfinder"]
# model = "anthropic:…"   optional, overrides the specialist role's model
# max_steps = 20          optional, the agent's step limit
+++
You map infrastructure. …
```

The front matter is validated by a strict model: unknown keys, entity types outside the closed vocabulary (ADR-0017) and adapters the registry doesn't know are errors that name the file and the key. The built-in specialists ship as package data under `vante/specialists/`. A project directory could hold files in the same format later, but v1 loads only the built-in ones (ADR-0011).

**Capabilities.** A specialist is enabled when the project config's `specialists` list includes it (by default every built-in one) and at least one adapter on its allowlist can run. Its effective allowlist is the subset that can run right now: an adapter whose image isn't pulled, whose required key is missing or which can't use the selected egress drops out. The lead agent is told the enabled specialists with their effective adapters, the blackboard proposes leads only for enabled specialists, and a specialist can only call adapters on its effective allowlist.

## Considered Options

- A TOML manifest plus a separate prompt file: two files per specialist that can drift apart.
- YAML front matter: a second config syntax next to the TOML that vante uses everywhere else.
- Specialists as Python classes: code instead of data, which would close the path to project-local specialists without loading plugin code (ADR-0011, ADR-0015).

## Amendment (2026-12-17): pullable adapters, and accepted types an adapter must take

**Three adapter states.** For capabilities, each adapter on a specialist's allowlist is *runnable*, *pullable* (pinned in `images.lock` but not pulled) or *unavailable* (no pin, a missing required key, or an egress it can't use). The effective allowlist depends on what it is for:

- **Proposing leads** (the blackboard, and the capabilities the lead agent is told): runnable and pullable adapters. The lead agent sees pullable ones marked as not pulled yet, with the analyst to be asked.
- **Starting a lead in the session:** runnable adapters, plus the pullable ones the analyst agrees to pull when asked (ADR-0020). One the analyst declines is unavailable for the rest of the session.
- **Starting a lead outside a session** (`vante dev lead`): runnable adapters only.

A specialist is enabled when at least one adapter is on its effective allowlist for proposing. This replaces "an adapter whose image isn't pulled drops out" above.

**Accepted types must be taken by an adapter.** Loading a specialist definition fails when an entity type in `accepts` isn't taken by any adapter on its allowlist, naming the file and the type. So infra-mapper accepts only Domain in M3: neither `dns` nor `subfinder` takes an IP, and IP returns with the adapters that do. The example above shows infra-mapper as it will be then.

**Subjects an adapter doesn't take.** A specialist's `run_adapter` call with subjects of a type the adapter doesn't take runs the adapter on the subjects it does take and tells the model which it skipped and why, rather than refusing the whole call.

## Amendment (2026-12-18): container-only specialists when no container runtime is running

A missing container CLI or a stopped container daemon leaves every container adapter *unavailable*, not *pullable*: vante cannot pull images without a running container runtime, and advertising them as pullable would mislead lazy-pull prompts in a session (ADR-0020) and contradict what *pullable* means.

As a result, a specialist whose allowlist contains only container adapters has an empty effective allowlist for proposing: it is disabled and proposes nothing (for seeds, after `vante dev run`, or when a lead finishes) until the container runtime is available.

To keep that silence visible rather than quiet, `vante doctor` — and session start in `vante open` — reports every disabled specialist and why.

## Amendment (2026-12-19) for the compact session header

With the bottom panel (ADR-0029), `vante open` shows the number of disabled specialists and points to `/status`. Both `/status` and `vante doctor` list each disabled specialist and the reason.
