# vante — Design

Status: v1 design, agreed in the initial design session (2026-12-16).
Vocabulary follows [GLOSSARY.md](../GLOSSARY.md). Significant decisions are recorded in [docs/adr/](./adr/).

## 1. What vante is

vante (from *advantage*) is an open-source agent harness for OSINT work, licensed under Apache-2.0. It is a runnable CLI tool, not a library. An analyst starts a **project**, gives an **investigation** some **seeds**, and a **lead agent** hands collection work to **specialists**. Specialists drive **adapters**: external OSINT tools running in containers, or plain API calls. Everything found is stored as evidence-backed **entities** and **relations** in a persistent project knowledge base. After the first round of recon, the work becomes a loop: agents propose **leads**, and the analyst approves, dismisses or redirects them from the CLI.

An investigation is not a single LLM run. It is a long-lived, resumable, stateful piece of work.

### Who it is for

Open source, built first for the author's own investigations. Third-party integrations (external adapters, specialists or entity types) are **out of scope for v1** (ADR-0011).

### Scope (ADR-0001)

- **Domains:** infrastructure/technical, organizations/corporate, people/SOCMINT. There are no purpose or authorization guardrails.
- **Passive by default.** Active techniques that touch systems the subject owns must be enabled explicitly per investigation.
- **Autonomy:** supervised. Agents plan and pursue work on their own but stop at leads that need approval.
- **Platforms:** macOS and Linux. Windows via WSL2 only.

### North-star scenario

> Seed `email:jane@acme.com`. vante finds accounts registered to the email (holehe), derives candidate usernames and enumerates them (maigret), pivots from the email to `acme.com` (subdomains, hosting, certificates) and to the Acme organization (registry data, other employees), and links Jane ↔ Acme. The result is a sourced entity graph, a report, and an open lead backlog for the analyst to steer.

The scenario crosses all three domains on purpose. The point of the harness is cross-domain pivoting.

## 2. CLI and interaction

- `vante setup`: one-time global step. Checks the container runtime, pulls adapter images after showing their total size (`--minimal` skips this), and configures LLM providers and API keys.
- `vante init`: creates a project in the current directory, like `git init`, and offers to run `setup` first if needed.
- `vante inv new <name> --seed type:value …`, `vante open <investigation>`: create an investigation and open its session.
- Inspection and scripting subcommands: `vante ls`, `vante export`, `vante graph`, `vante doctor`, `vante tools pull|list|update|prune|info`.

### The session (REPL)

The main way of working is an interactive, line-based session. The analyst chats with the lead agent in plain text and uses slash commands:

| Command | Purpose |
|---|---|
| `/leads`, `/approve <ids>`, `/dismiss <ids>`, `/auto <policy>` | Work the lead backlog and set the auto-approve policy |
| `/run <specialist> <entity>` | Manual dispatch that skips the lead agent |
| `/jobs`, `/cancel <id>` | Running specialist and adapter work |
| `/entity <id>`, `/graph [query]` | Inspect the knowledge base |
| `/claims`, `/confirm <id>`, `/reject <id>` | Review claims |
| `/seed <type:value>` | Add a seed |
| `/report`, `/budget`, `/status` | Report, spend, overview |

There is no daemon. If the analyst exits while jobs are running, vante asks first. Running containers are then killed and their leads go back to *approved*, so they re-run in the next session.

Stack: Typer (subcommands), prompt_toolkit (REPL input, history, completion of commands and entity IDs), Rich (tables, live job progress). A full-screen TUI or GUI can come later.

### Starting data

- **Typed seeds** (CLI flag or `/seed`) enter the knowledge base directly, with analyst-supplied evidence.
- **Free text** in the session is turned by the lead agent into **proposed entities**. They only count once the analyst confirms them.
- File import is not part of v1.

## 3. Projects, investigations and storage (ADR-0004, ADR-0018)

A **project** is a case workspace holding several **investigations** that share one knowledge base.

```
<project>/
  vante.toml                 # project config (no secrets)
  vante.db                   # one SQLite DB: entities, relations, evidence, claims, leads,
                             # audit log, LangGraph checkpoints, FTS index
  artifacts/<hash>           # content-addressed raw captures
  investigations/<name>/
    vante.toml               # investigation config (no secrets)
    reports/
    notes/
```

- Entities, relations, evidence and claims are **project-level and shared**. Each evidence record notes which investigation produced it.
- Seeds, leads, agent sessions and reports belong to an **investigation**. An investigation can see the whole project graph but works its own lead backlog.

### Data model

- **Entities:** a fixed set of core types: Person, Organization, Username, Account, Email, Phone, Domain, IP, Netblock/ASN, Certificate, URL, Location, Document. Aligned with STIX 2.1 cyber-observables where it fits.
- **Relations:** typed and directed, from a closed vocabulary with allowed source and target types (`owns`, `registered`, `resolves_to`, `uses_alias`, `employed_by`, …). `same_as` is only valid inside a claim and only between two soft-type entities of the same type (ADR-0017).
- **Provenance rule (ADR-0003):** every entity and relation must point to evidence: an adapter run with its artifact, an analyst input, or a note. LLM inferences and anything an LLM extracts from page text are **claims** with a confidence score and the evidence they rest on. Claims become facts only when the analyst confirms them.
- **Merging (ADR-0008, ADR-0017):** automatic only on normalized hard identifiers (lowercased email, punycode/lowercased domain, canonical IP, bare username handle, platform plus account ID). The store keeps one entity per hard identifier, so ingesting a known one adds evidence to it. Soft identity matches are claims. Person ↔ person or organization ↔ organization is a `same_as` claim; confirming one merges the two soft-type entities and leaves a redirect from the merged-away ID. "The same human behind these two accounts" never merges the Accounts, since each keeps its own hard identifier; it is a claim that one Person `owns` both.
- **IDs:** per-project integers with a kind prefix (`e42` entity, `v103` evidence, `c7` claim, `l12` lead), short enough to type in the session and cite in reports (ADR-0017).
- **Store access:** stdlib `sqlite3` behind one store module, with a single serialized writer for vante's asyncio code (ADR-0018).

## 4. Agents

### Topology (ADR-0006)

- One **lead agent**. It talks with the analyst, keeps the **brief**, triages leads and delegates. It never calls collection adapters itself.
- **Specialists** defined declaratively in files (prompt, accepted entity types, adapter allowlist, optional model override). v1 ships built-in specialists only, in the same file format a project directory could use later:
  - `email-recon`: holehe, HIBP. Accepts Email.
  - `username-hunter`: maigret. Accepts Username.
  - `infra-mapper`: subfinder, DNS, crt.sh, RDAP, Shodan. Accepts Domain, IP.
  - `corp-registry`: OpenCorporates and registries. Accepts Organization, Person.
  - `web-researcher`: web_search, fetch_page. Accepts anything and works from a brief.
- **Blackboard:** when an entity of a type a specialist accepts enters the knowledge base, that specialist gets a cheap, rule-based chance to propose a lead. The lead agent and the analyst decide what runs.
- **Recursion-ready delegation:** "spawn a subagent" is one general primitive, so a specialist could later spawn sub-specialists (a hierarchical topology). v1 caps the depth at 1 in config.

### Leads (ADR-0007)

Leads are persistent objects in the knowledge base. Each records the subject entity, the proposed specialist or adapter, a rationale, an estimated cost and a scope (passive or active). Lifecycle: proposed → approved → running → done or dismissed. Supervised autonomy happens here: an **auto-approve policy** (for example "passive leads under 0.10 USD") approves routine work, and everything else waits for the analyst.

### Framework boundary (ADR-0005)

Agents run on **LangGraph** behind a thin internal seam.

- **LangGraph owns execution state:** agent loops, conversation history, `interrupt()` for approvals, checkpoints (stored in the project's SQLite via the SQLite checkpointer). Specialists are subgraphs.
- **The vante store owns domain truth:** entities, relations, evidence, claims, leads. Agents read and write domain data only through vante tools, never through graph state.

If a checkpoint is lost, conversations are lost, never findings.

### Lead agent context (ADR-0012)

- The **brief**: a rolling summary regenerated after each specialist reports back.
- **Graph query tools:** `find_entities`, `neighbors`, `evidence_for`, `open_leads`.
- **`search_evidence`:** full-text search over all artifact text and notes using SQLite FTS5.
- Later: semantic search with `sqlite-vec` and a **local** embedding model, so no text goes to an embedding API.

### Models

Models are configured per role (lead agent, each specialist, report writer). By default the lead agent gets a strong model and specialists a cheaper, faster one. The default provider is Anthropic; others are reachable through LangChain chat-model integrations. Exact default model IDs are settled during implementation.

### Budgets and concurrency

- Cost = LLM tokens + paid API calls + adapter runs.
- Budgets per investigation, with an optional cap per lead. When a budget runs out, agents pause and ask the analyst.
- Concurrency caps: 3 parallel specialists and 4 parallel containers by default.

### Telemetry (ADR-0010)

LangSmith/LangChain tracing is forced off unless it is explicitly enabled in vante's own config, whatever the `LANGCHAIN_*`/`LANGSMITH_*` environment variables say. vante sends no telemetry of its own. Observability comes from local logs or an optional self-hosted tracing backend.

## 5. Adapters and tool execution

### One contract, two kinds (ADR-0002, ADR-0016)

Every adapter returns **JSONL in vante's entity/relation/evidence schema**. vante validates it, enforces the provenance rule, merges and stores it. Agents never read raw tool output; they get a summary and query the store.

The stream starts with a header carrying the `contract_version`, and vante rejects a major version it doesn't support. New entities are referenced by batch-local refs, input entities by their vante IDs. vante, not the adapter, writes the adapter run's evidence record (ADR-0016).

- **Container adapters** run external tools (holehe, maigret, subfinder, …) in vante-maintained images. The image contains the tool plus a small wrapper. It receives input entities as JSON on stdin, writes JSONL to stdout, and writes raw output to a mounted artifact directory. Parsing is deterministic and happens inside the image, so no host-side code is needed per tool.
- **Native adapters** query plain HTTP APIs (RDAP/WHOIS, DNS, crt.sh, Shodan, HIBP, Wayback, web search, page fetch) inside vante, under the same contract, proxy and scope rules. They yield the same records in-process and go through the same ingest path. DNS uses DNS over HTTPS so it follows the egress (ADR-0019).

Each adapter has a **manifest**: accepted and produced entity types, passive/active, required API keys, batch support, timeout, resource limits and (for container adapters) the image digest.

### Containers (ADR-0009, ADR-0013)

- **Containers only** for external tools. The analyst never installs holehe, maigret and so on; the only prerequisite is a container runtime (Docker Desktop, OrbStack, Colima or Podman).
- vante calls the **`docker` CLI** (binary configurable, for example `podman`). That way it uses the analyst's Docker context, and the exact command is logged with the evidence.
- Each run is `docker run --rm …`: the container starts, does one batch of work, exits and is removed. Images stay cached.
- **Images** are maintained by vante on a registry (for example `ghcr.io/<org>/vante-adapter-<tool>:<tool-version>`). They are multi-arch (amd64/arm64), share one base image, and are pulled at `vante setup`, or lazily on first use after a prompt.
- **Versioning:** each vante release pins every built-in image **by digest**. `vante tools update` moves to newer images explicitly. Each evidence record stores the digest it came from.
- **Hardening by default:** non-root user, read-only root filesystem, all capabilities dropped, only the run's artifact directory mounted (never `$HOME`, never the Docker socket), CPU/memory/timeout limits from the manifest. Exceptions must be declared in the manifest and are shown by `vante doctor` and `vante tools info`.
- **Graceful degradation:** `vante doctor` reports which adapters can run. Specialists whose adapters are unavailable are disabled, and the lead agent is told what its current capabilities are.
- Batching is part of the contract, so tiny lookups (DNS for hundreds of names) don't pay container start-up per item.
- Each image must comply with the license of the tool it wraps; this is checked per adapter. Wrapped tools don't affect vante's own license because they run as separate processes.

### v1 adapter set

| Domain | Adapters |
|---|---|
| People | holehe, maigret |
| Infra | subfinder, DNS (batched), crt.sh, RDAP/WHOIS, Shodan (optional key) |
| Corporate | OpenCorporates (API key) and/or priority national registries |
| Web | `web_search` (search API, e.g. Brave), `fetch_page` (page capture plus extracted text) |
| Breach metadata | HIBP (optional key) |

All specialists can use web search and page fetch. Facts an LLM extracts from page text are claims that cite the capture.

### Egress

A global proxy setting (HTTP/SOCKS, including Tor) plus per-adapter overrides. Container runners pass it in via environment variables; native adapters honour it directly. The egress used is recorded in the evidence. VPN orchestration is left to the analyst.

## 6. Configuration (ADR-0014)

Precedence, lowest to highest:

```
built-in defaults < global ~/.config/vante/config.toml < project vante.toml
  < investigation vante.toml < VANTE_* env < CLI flags
```

- **Global:** LLM providers and models, API keys (or OS keychain references), container CLI, default proxy.
- **Project:** enabled specialists, proxy overrides, auto-approve policy, budgets.
- **Investigation:** description, seeds, model overrides, its own auto-approve policy.

vante **refuses to load secrets** from project or investigation configs, so a project directory can be zipped and handed over safely.

## 7. Outputs

- **Markdown reports**, written by a report agent **only from the store**. Every statement cites evidence or claim IDs, and confirmed facts are kept visibly separate from unconfirmed claims.
- **`vante export`** to JSON (full graph plus evidence) and GraphML (for Gephi and similar).
- Later: STIX, Maltego, PDF.

## 8. Distribution (ADR-0015)

- **PyPI** (`uv tool install vante`) for Linux, Kali and developers.
- **Homebrew** formula with a bundled Python virtualenv (`brew install vante`).
- A frozen single binary isn't built in v1. It stays possible because v1 loads no plugin code on the host side.

Python 3.12+, packaged with `uv`.

## 9. Testing

- **Adapters:** golden tests that check recorded raw tool output → expected JSONL, plus a CI smoke test per image.
- **Store and orchestration:** unit tests with a fake LLM (scripted responses).
- **Agent quality:** an eval suite that runs the north-star scenario against a **controlled test persona owned by the author** (throwaway email, usernames, domain) with known ground truth, measuring coverage and false merges.

## 10. Planned beyond v1

- Third-party and project-local adapters and specialists
- Hierarchical delegation (depth > 1)
- Semantic search over evidence with local embeddings
- File import of starting data
- STIX/Maltego/PDF export
- Full-screen TUI or GUI
- Frozen single-binary distribution
