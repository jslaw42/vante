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
