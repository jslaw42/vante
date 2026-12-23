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

> Seed `email:jane@acme.com`. vante finds accounts registered to the email (user-scanner), derives candidate usernames and enumerates them (maigret), pivots from the email to `acme.com` (subdomains, hosting, certificates) and to the Acme organization (registry data, other employees), and links Jane ↔ Acme. The result is a sourced entity graph, a report, and an open lead backlog for the analyst to steer.

The scenario crosses all three domains on purpose. The point of the harness is cross-domain pivoting.

## 2. CLI and interaction

- `vante setup`: one-time global step, safe to run again: it shows what is done already and asks only about the rest (`--yes` answers for scripts). Checks the container runtime with `vante doctor`'s checks, pulls the adapter images that aren't pulled after showing their total download size (`--minimal` skips this), and walks the analyst through one **provider**: an alias, the API base URL, whether it needs authentication, the key when it does, and a model ID typed by hand, which becomes the `lead` model. The key goes into the OS keychain, bound to that endpoint; without a usable keychain setup says to set the `VANTE_*` variable instead and writes the key nowhere. An optional **connection check**, the same one as `vante doctor --test-llm`, runs only if the analyst asks for it (`--test-llm`, or a yes to setup's question, whose default is no), and setup saves the provider even when it fails; a key the endpoint refuses is stored only if the analyst answers yes to keeping it anyway, whose default is no (ADR-0028). More providers, role overrides and the other provider settings are written in the global config or the environment. Inside a session, a lead that needs an image that isn't pulled asks before pulling it.
- `vante init`: creates a project in the current directory, like `git init`, and offers to run `setup` first when no `lead` model is configured. It checks that it can create the project before offering, and nothing in the offer, a setup error or Ctrl-C included, stops it creating the project.
- `vante inv new <name> --seed <type:value|entity-id> … [--purpose TEXT]`, `vante open <investigation>`: create an investigation, optionally recording its purpose (ADR-0001), and open its session.
- Inspection and scripting subcommands: `vante ls`, `vante export`, `vante graph`, `vante doctor [--test-llm]`, `vante tools pull|list|info` (`update` and `prune` come later), `vante providers list|approvals|approve <name>|revoke <name>`. Commands that run no LLM work without any provider or model configured.

### The session (REPL)

`vante open` requires a terminal on stdin and stdout. Textual runs on the alternate screen and pins the **bottom panel** below the **transcript** ([ADR-0036](adr/0036-textual-session.md)). Leaving the session, by `/quit`, Ctrl-D, the quit question or an error after startup, restores the shell and prints the **session summary** on the normal screen: the investigation, the session token total across all roles, the investigation's proposed leads and the project's proposed claims, with non-zero proposal counts in yellow, followed by the path of the **saved transcript**. It is redacted and follows `NO_COLOR`.

Each session appends its transcript to `investigations/<name>/transcript.txt` as plain text without colour, wrapped at 100 columns, below a `=== Session opened 2026-12-21 14:03:00 +0100 ===` line. It holds what the transcript shows, redacted again on the way to disk, including timing lines such as `✻ Thought for 6s`, but never reasoning, which only the busy indicator and the agent view show. Entries are written as they appear, so the file survives a crash, and it gets the same permissions as the investigation's other files. If a write fails, saving stops for the rest of the session, a yellow notice in the transcript gives the reason and the summary on quit repeats it in place of the path; the session itself carries on.

The mouse wheel and PgUp/PgDn scroll as far up as the session header, or the trimmed-entries line once older entries are dropped. At the bottom, the transcript follows new output. Scrolled up, the view stays where it is and a dim `↓ N new` line above the bottom panel counts the entries that arrived since. Scrolling back to the bottom or sending a message clears it and follows new output again. Only the most recent 500 entries stay in the transcript, never trimmed from under a held view, and a dim `earlier messages trimmed` line marks the top once older ones are dropped. Each entry rewraps on resize. Since the session captures the mouse, selecting text takes the terminal's modifier-drag: Option in iTerm2 and Terminal.app, Shift in most others. ↑/↓ browse input history while no completions are open, and Home/End move within the input. The session uses the terminal's palette and background except for the shaded input and analyst messages, the input's cursor, white reply text, gray marks and notices and the open completions. A non-empty `NO_COLOR` disables colour.

The transcript starts at the top of the terminal with an ASCII banner beside the vante version, project, investigation, lead model, purpose, each model the session may call with the roles that use it and how its requests travel, and any disabled-specialist count pointing to `/status`. Below the header appear a prominent warning when local and remote providers are mixed and, on resume, a notice when the conversation continues with another lead model or at another endpoint (ADR-0028). Chat messages and slash commands appear on a shaded block with a blank row above and below the text, and one blank line separates it from the entries around it. On screen, wrapped rows line up with the text after the `›` mark. Replies and reports use Markdown. Streaming replies append completed blocks without redrawing earlier text. Each lead agent turn ends after one blank line with a gray `Worked for 3s · 12:00` line, indented to line up with the reply. A finished lead's own `Worked for` line stays indented below its notice.

From top to bottom, the panel shows:

- While there are jobs, one line of **agent tabs**: the lead agent, then each job with its state (a spinner while running, `○` queued, `✓` done, `✗` failed), lead ID and specialist. When the names don't all fit, tabs show only lead IDs. When those don't fit either, the line keeps the open tab in view and marks the rest with `…`. A finished job keeps its tab until the lead agent has reported on it, or until the analyst leaves the tab if it is open. `/jobs <lead-id>` still covers it afterwards.
- The input on a shaded block with a blank row above and below the text, wrapped drafts included. It wraps between words, and wrapped rows line up with the text after the `❯` prompt. While empty, it shows a gray placeholder. Short terminals drop the block's blank rows to save space, but one blank line always separates the panel from the transcript. With `NO_COLOR`, horizontal rules mark the input instead of the shading. Questions about pulling images or quitting temporarily replace it in the same style, then restore the draft. Once the first prompt or question appears, the input and footer stay on screen, including while a message is sent.
- A two-line footer, indented to line up with the text after the input's `❯` prompt, with the lead model, investigation, auto-approve policy and session token total across all roles, then counts of running jobs, queued jobs and proposed leads and a shortcut hint. The `?` shortcuts take its place with the same indent. Narrow terminals truncate it.

With empty input, ←/→ switch between the tabs, and Ctrl-J opens the next one even with a draft. A job's tab covers the transcript with its **agent view**: subjects, rationale, job steps with their times, exit status and egress, the specialist's live reasoning when [thinking](#thinking) is enabled and, once finished, the outcome. It follows the newest step, and PgUp/PgDn scroll it. The transcript keeps its place underneath and returns on Esc, when the analyst sends a line or searches, when a question appears and when the job is cancelled.

Completions for slash commands, their arguments and vante IDs overlay the transcript and any panel rows directly above the input. Slash command arguments complete IDs directly. In chat text, only `@` opens entity IDs (`@e1` offers `e12`) and `$` lead IDs (`$l` offers `l3`), so plain words never open completion. Accepting one replaces the `@` or `$` and the partial ID with the bare vante ID, so the lead agent receives the ID alone. Text sent without accepting a completion arrives unchanged. Each row shows the entry on the left and its gray summary on the right, cut with `…` when it doesn't fit. A blue bar with a `›` marker highlights one row. Up to eight rows show, fewer when a wrapped draft leaves less room, and they scroll with the highlight. The input and footer stay in place.

While completions are open, these keys act on them instead of the input:

- ↑/↓ move the highlight and wrap around at either end. The highlight starts on the first match, or on the entry already typed in full. An ID that is typed in full but not offered, such as `c1` beside `c12`, highlights nothing, so Enter never swaps it for another. When no part of an argument is typed yet, nothing is highlighted until an arrow key is pressed, so Enter runs `/claims ` as it stands.
- Enter accepts the highlighted entry. An accepted command runs at once, unless it still needs an argument: then the input waits for one and shows its completions. An accepted argument or ID stays in the input for the next Enter, unless it was already typed in full, in which case the line is sent.
- Tab writes the highlighted entry, or the first one, into the input without running anything.
- Esc closes the completions until the draft changes. Accepting an argument or ID and browsing input history close them too, so ↑/↓ keep browsing past a recalled command.

During a turn, slash commands run immediately and chat messages queue for the next turn. Each claim the lead agent stores appears once in the transcript when stored or, if streaming has begun, after the turn ends, as `Proposed c7 for review: person: Jane Doe` cut to one line. Retries, equivalent claims and claims already decided don't appear again. Claims get no panel rows: `/status` counts the project's proposed claims. With empty input, `?` shows shortcuts, including `@` and `$` for IDs and Ctrl-F to search, and Esc interrupts a chat turn just like Ctrl-C (ADR-0022), unless it first closes an agent view.

`/find [text]` or Ctrl-F searches the transcript, since the terminal's own search only covers what the alternate screen shows. The input becomes a `find:` prompt, and editing it searches again. Matching ignores case, and whitespace in the text matches any whitespace, so a phrase wrapped across lines is still found. The newest match is current. ↑ or Enter steps to the previous match and ↓ to the next, wrapping around, and each scrolls into view. The current match is in reverse video and the others are underlined, so both show under `NO_COLOR`, and the highlights rewrap on resize. The footer shows `match k of n` or `no matches`, and says when trimmed entries could not be searched. The busy indicator is never searched. Esc or Ctrl-C ends the search, removes the highlights and returns to the input with the draft intact, leaving the view at the last match. A `/find` line stays out of the transcript, so later searches don't match it.

A busy indicator with elapsed time for the lead agent's turn appears in the transcript below the analyst’s message, above the streamed reply. Report turns name the leads being reported on. When [thinking](#thinking) is enabled, the indicator shows up to three dim rows of the lead agent's reasoning the provider returns, after streaming redaction. A specialist's reasoning shows in its agent view instead. Each call has a separate buffer. Completion, failure or interruption clears it. Only a timing line such as `✻ Thought for 6s` remains in the transcript. It measures elapsed time from the request to the last reasoning delta.

The analyst chats with the lead agent in plain text and uses slash commands:

| Command | Purpose |
|---|---|
| `/leads [state]`, `/approve <ids>`, `/dismiss <ids>`, `/auto [off\|passive\|on]` | Work the lead backlog and set the auto-approve policy |
| `/run <specialist> <ids>` | Manual dispatch that skips the lead agent: an approved lead proposed by the analyst |
| `/jobs`, `/cancel <lead-id>` | Show a snapshot of jobs or cancel a job |
| `/jobs <lead-id>` | Print steps so far, adapter runs with exit status and egress, evidence count and any failure in the transcript |
| `/entity <entity-id>`, `/graph [query]` | Inspect the knowledge base |
| `/claims [all\|confirmed\|rejected\|<claim-id>\|<lead-id>]`, `/confirm <claim-id>`, `/reject <ids> [reason]` | Review project claims |
| `/seed <type:value\|entity-id>` | Add a seed |
| `/usage [models\|adapters\|<lead-id>]`, `/status` | Investigation usage, proposed claims and role endpoints |
| `/find [text]` | Search the transcript, like Ctrl-F |
| `/report` | Write a report |

Every command that takes `<ids>` accepts the same forms: single IDs, comma-separated lists and inclusive ranges, such as `l1 l4,l6 l8-l12`. `/approve` and `/dismiss` take lead IDs, `/reject` claim IDs and `/run` entity IDs.

[M4 — Analyst control and knowledge management](m4.md) adds evidence-backed claims from chat, review, explicit seeding, scope checks and offline usage inspection. [M5 — North-star collection](m5.md) adds the people, web, certificate, registration and corporate adapters the [north-star scenario](#north-star-scenario) needs. [M6 — More sources](m6.md) adds breach, open-port and profile lookups, more company registers and person searches. M7 adds interactive graph exploration and reporting. The CLI already supports `vante graph` and GraphML export.

A session resolves its providers, models and trusted providers once, when it opens; config changes take effect in the next session. Provider approvals are read before each request instead, so an approval or revocation made in another terminal applies at once. It starts by showing each role's model and where its requests go, and warns prominently when local and remote providers are mixed. On resume it says which models changed since the conversation was last used, and when the same model reference now points at another endpoint, asks for a provider approval before sending the conversation to a new endpoint, keeps the history the new model can use and reports, without deleting anything, what it can't (ADR-0028).

There is no daemon. If the analyst exits while jobs are running, vante asks first. Running containers are then killed and their leads go back to *approved*, so they re-run in the next session.

Stack: Typer (subcommands), Textual (session screen and scrolling), prompt_toolkit (input buffer, history, completion of commands and vante IDs), Rich (tables and Markdown in the transcript).

### Starting data

- **Typed seeds** (CLI flag or `/seed`) enter the knowledge base directly, with analyst-supplied evidence.
- **Free text** in the session is turned by the lead agent into **proposed entities**. Confirmation establishes a fact without starting work. Adding it as a seed is a separate choice, even when the project already knows the entity (ADR-0027).
- File import is not part of v1.

## 3. Projects, investigations and storage (ADR-0004, ADR-0018)

A **project** is a case workspace holding several **investigations** that share one knowledge base.

```
<project>/
  vante.toml                 # project config (no secrets)
  vante.db                   # one SQLite DB: entities, relations, evidence, claims, leads,
                             # audit log, briefs, LLM usage, FTS index
  checkpoints.db             # LangGraph checkpoints: agent conversations (ADR-0004)
  .vante.lock                # held by the one command writing the project
  artifacts/<hash>           # content-addressed captures, stored redacted
  investigations/<name>/
    vante.toml               # investigation config (no secrets)
    transcript.txt           # saved transcript, appended by each session, redacted
    reports/
    notes/
```

- Entities, relations, evidence and claims are **project-level and shared**. Each evidence record notes which investigation produced it.
- Seeds, the purpose, leads, the brief, agent sessions and reports belong to an **investigation**. An investigation can see the whole project graph but works its own lead backlog.
- Only one command writes a project at a time; a second one fails at once, while read-only commands such as `vante export` still work. A project nobody has open is a consistent copy and can be zipped and handed over, with or without `checkpoints.db` (ADR-0004).
- **Provider approvals** live in the analyst's user-local state (`$XDG_STATE_HOME/vante/approvals.json`), not in the project, so a project that is handed over carries none and can't approve an endpoint for its recipient (ADR-0028).
- The **error log** lives there too (`$XDG_STATE_HOME/vante/vante.log`). An unexpected error that vante only shows as a message is written to it with its traceback, redacted (ADR-0014). An error meant for the analyst, such as an invalid config, isn't, and a command that ends with an unexpected error prints the traceback instead. The file is readable only by its owner and becomes a backup at 1 MB; two backups are kept. A broad `except` logs the error, raises it again or gives a reason for doing neither; lint rejects one without.

### Data model

- **Entities:** a fixed set of core types: Person, Organization, Username, Account, Platform, Breach, Email, Phone, Domain, IP, Netblock/ASN, Certificate, URL, Location, Document. Aligned with STIX 2.1 cyber-observables where it fits.
- **Relations:** typed and directed, from a closed vocabulary with allowed source and target types (`owns`, `registered`, `resolves_to`, `subdomain_of`, `uses_alias`, `employed_by`, `has_account_on`, `exposed_in`, …; ADR-0032, ADR-0037). `subdomain_of` (Domain → Domain) links a host to the input domain it was found under, not to an intermediate label. `same_as` is only valid inside a claim and only between two soft-type entities of the same type (ADR-0017).
- **Provenance rule (ADR-0003):** every entity and relation must point to evidence: an adapter run with its artifact, an analyst input, or a note. LLM inferences and anything an LLM extracts from page text are **claims** with a confidence score and the evidence they rest on. Claims become facts only when the analyst confirms them.
- **Merging (ADR-0008, ADR-0017):** automatic only on normalized hard identifiers (lowercased email, punycode/lowercased domain, canonical IP, bare username handle, platform name, breach name, platform plus account ID), and on a registry identifier such as an LEI that a Person or Organization carries (ADR-0035). The store keeps one entity per hard identifier, so ingesting a known one adds evidence to it. Soft identity matches are claims. Person ↔ person or organization ↔ organization is a `same_as` claim; confirming one merges the two soft-type entities and leaves a redirect from the merged-away ID. "The same human behind these two accounts" never merges the Accounts, since each keeps its own hard identifier; it is a claim that one Person `owns` both.
- **IDs:** per-project integers with a kind prefix (`e42` entity, `v103` evidence, `c7` claim, `l12` lead), short enough to type in the session and cite in reports (ADR-0017).
- **Store access:** stdlib `sqlite3` behind one store module, with a single serialized writer for vante's asyncio code (ADR-0018).

## 4. Agents

### Topology (ADR-0006)

- One **lead agent**. It talks with the analyst, keeps the **brief**, triages leads and delegates. It never calls collection adapters itself.
- **Specialists** defined declaratively in Markdown files with TOML front matter (accepted entity types, adapter allowlist, optional model override, step limit and limits on blackboard proposals, then the prompt; ADR-0024). v1 ships built-in specialists only, in the same file format a project directory could use later. A specialist runs only with the adapters on its allowlist that can run right now (or, in the session, that the analyst agrees to pull), and one with none is disabled. Its lead's rationale, its subjects' values and its tool results reach it delimited and labelled as untrusted data (ADR-0034). It works only on its lead's subjects:
  - `email-recon`: user-scanner, email-domain, web search, XposedOrNot, Gravatar. Accepts Email.
  - `username-hunter`: maigret, web search. Accepts Username.
  - `infra-mapper`: subfinder, DNS, crt.sh, RDAP, Shodan. Accepts Domain, IP.
  - `org-profiler`: GLEIF, Companies House, the French register, web search. Accepts Organization.
  - `page-reader`: archived and live page capture. Accepts URL.
  - `person-profiler`: Companies House and the French register, by person name. Accepts Person, and starts only from people someone chose (ADR-0038).
  - [M5](m5.md#specialists) and [M6](m6.md#specialists) list their allowlists. Every specialist can propose claims, which the analyst decides.
- **Blackboard:** when entities of a type a specialist accepts enter the knowledge base, that specialist gets a cheap, rule-based chance to propose a lead. When a lead finishes, the new entities it found become one lead per specialist that accepts them, and proposals stop a configured number of hops from the seeds (ADR-0023). A specialist definition can limit its proposals to seeds, and keep what the specialist finds from proposing anything (ADR-0038). The lead agent and the analyst decide what runs. The auto-approve policy applies to blackboard proposals only; leads the lead agent proposes always wait for the analyst, because its context holds untrusted text from collected sources (ADR-0034).
- **Delegation is proposing a lead** (ADR-0022). The lead agent, the blackboard and the analyst all propose leads the same way, and only the **lead dispatcher** runs them, once approved. Specialists suggest next steps in their reports instead. Because "spawn a subagent" is this one primitive, a specialist could later spawn sub-specialists (a hierarchical topology). v1 caps the depth at 1 in config.

### Leads (ADR-0007)

Leads are persistent objects in the knowledge base. Each records one or more subject entities, the specialist to run, a rationale, a scope (passive or active), who proposed it and how many hops it is from a seed (ADR-0023). Lifecycle: proposed → approved → running → done or failed, or dismissed before it runs; a failed lead can be approved again. Supervised autonomy happens here: an **auto-approve policy** approves routine work, and everything else waits for the analyst. The [policy table](m4.md#scope-and-approval) describes how `/auto` affects new proposals within investigation scope (ADR-0031). Every lead state change goes into the audit log.

The **lead dispatcher** runs approved leads, within the concurrency caps, and nothing else starts work (ADR-0022). A specialist ends with a report stored on its lead. The lead agent then takes a **report turn**: it reads the new reports, updates the brief, may propose leads and tells the analyst what changed. If the analyst is mid-conversation, the report turn waits for the reply to finish; reports from a session that ended are delivered when the investigation is next opened.

### Framework boundary (ADR-0005)

Agents run on **LangGraph** behind a thin internal seam: only `vante.agents`, `vante.llm` and `vante.telemetry` import LangChain or LangGraph.

- **LangGraph owns execution state:** agent loops, conversation history and checkpoints, stored in `checkpoints.db` through the SQLite checkpointer. Each investigation has one lead agent thread, and each lead run its own specialist thread. Specialists are subgraphs. Lead approvals persist in the store independently of LangGraph checkpoints. LangGraph’s `interrupt()` remains available for pausing a running agent (ADR-0022).
- **The vante store owns domain truth:** entities, relations, evidence, claims, leads and the brief. Agents read and write domain data only through vante tools, never through graph state.

If a checkpoint is lost, conversations are lost, never findings: the next session starts a fresh conversation from the stored brief. A turn that Ctrl-C or a crash cut short leaves nothing in the conversation: the next turn continues from the last complete one (ADR-0022).

### Lead agent context (ADR-0012)

- The **purpose**, if the analyst gave one, and the enabled specialists with the adapters they can use right now.
- The **brief**: a rolling summary regenerated in each report turn and stored in `vante.db`. With it, the lead agent gets only the most recent messages of its conversation (40 by default); the brief is its long-term memory.
- **Graph query tools:** `find_entities`, `neighbors`, `evidence_for`, `open_leads`, `get_lead`. They answer in compact JSON that cites vante IDs, follow redirects and say when they truncated a result.
- **`search_evidence`:** full-text search over all artifact text and notes using SQLite FTS5.
- Later: semantic search with `sqlite-vec` and a **local** embedding model, so no text goes to an embedding API.

### Models and providers (ADR-0025, ADR-0028)

vante talks to LLMs over the OpenAI Chat Completions protocol only, through `langchain-openai`. A **provider** is a configured LLM endpoint: an alias in the global config (or `VANTE_PROVIDERS__<ALIAS>__*`) with a `base_url` that includes the API prefix, and `auth`, `streaming` and `allow_insecure` switches. A gateway such as OpenRouter, OpenAI itself, a local Ollama or LM Studio and a self-hosted server are all configured the same way; vante ships no providers, no default model and no provider-specific code, and leaves routing behind the endpoint to it. The [provider guide](providers.md) has configurations to copy.

Models are configured per role (`[models] lead`, `specialist`, `report`) as `provider:model` references, and a specialist definition can override its own. Only `lead` is required. Role settings from all config layers are merged first, and a missing `specialist` or `report` then takes the effective `lead`. The lead agent uses `lead` for every turn; `report` is for the report agent. The model ID after the first colon is passed to the provider unchanged, so any ID it accepts works.

A provider with `auth` on gets a Bearer key from `VANTE_PROVIDERS__<ALIAS>__API_KEY`, the global config or the OS keychain, in that order; a keychain entry is bound to the alias and the normalized endpoint, so changing `base_url` never sends the old key to the new server. A provider with `auth` off sends no `Authorization` header and refuses a configured key. The OpenAI SDK's own environment variables, such as `OPENAI_API_KEY` and `OPENAI_BASE_URL`, are ignored.

**Where requests go.** Remote endpoints take the global `llm.egress` profile, `direct` by default, not the investigation's adapter egress, and need HTTPS unless the provider sets `allow_insecure`. A **local provider**, at `localhost` or a literal loopback IP, is reached directly, past any proxy, and may use plain HTTP. A private network address is remote. Through a proxy profile, vante checks the endpoint's certificate itself, against certifi's CA bundle; without a proxy the operating system's check applies (ADR-0021). Redirects are never followed.

**The trust boundary.** The providers that the global role defaults select are **trusted providers**. Before a project or investigation override, or a specialist definition, first sends anything to another provider, vante shows the setting's source, the alias, the endpoint, the model and a warning about what will be shared, and needs the analyst's yes. Denying blocks only that operation. Unattended work without an approval fails closed, and neither the auto-approve policy nor setup flags approve a provider. A **provider approval** is stored outside the project, keyed by the project's resolved path, the alias and the normalized endpoint: moving the project or changing the endpoint asks again, a model change on the same endpoint doesn't, and a different project later created at the same path inherits it. `vante providers approve <name>` approves ahead of time for unattended work, and `vante providers revoke <name>` withdraws an approval.

**Agent behaviour.** The lead agent and specialists need native tool calling. Streamed tool calls are assembled before anything runs, and arguments that aren't one complete JSON object (a reply cut off at the output limit) make the call malformed rather than being repaired. A malformed call or an unknown tool is never executed: the model gets a short validation error and one **corrective turn** within its step limit, and a second invalid reply in a row fails the turn. The budget is one per run of invalid replies: a valid reply in between earns the next mistake its own corrective turn. With `streaming = false` a provider is called for complete responses. vante retries at most twice, only on clearly transient failures: rate limiting (429), an overloaded server (503) or a connection that couldn't be established. It waits as a `Retry-After` asks, up to 30 seconds, and fails at once if asked to wait longer; it never retries after the response has started, after an ambiguous timeout or by replaying a failed stream without streaming, and the SDK's own retries are off. A context-limit error is shown with advice on what to change.

### Usage and concurrency

- Record each LLM call's configured and reported models, endpoint, input and output tokens, role, investigation and optional lead. Missing counts remain unknown. Mark partial totals in cumulative usage views.
- Gateways, providers and external API services handle billing and financial limits ([ADR-0030](adr/0030-token-usage-and-external-billing.md)).
- Concurrency caps: 3 parallel specialists and 4 parallel containers by default.

### Telemetry (ADR-0010)

LangSmith/LangChain tracing is forced off at process start unless it is explicitly enabled in vante's own config (`tracing.langsmith`), whatever the `LANGCHAIN_*`/`LANGSMITH_*` environment variables say. vante sends no telemetry of its own. Observability comes from local logs or an optional self-hosted tracing backend.

## 5. Adapters and tool execution

### One contract, two kinds (ADR-0002, ADR-0016)

Every adapter returns **JSONL in vante's entity/relation/evidence schema**. vante validates it, enforces the provenance rule, merges and stores it. Agents never read raw tool output; they get a summary and query the store.

The stream starts with a header carrying the `contract_version`, and vante rejects a major version it doesn't support. New entities are referenced by batch-local refs, input entities by their vante IDs. vante, not the adapter, writes the adapter run's evidence record (ADR-0016).

- **Container adapters** run external tools (user-scanner, maigret, subfinder, …) in vante-maintained images. The image contains the tool plus a small wrapper. It receives input entities as JSON on stdin, writes JSONL to stdout, and writes raw output to the mounted run directory. Parsing is deterministic and happens inside the image, so no host-side code is needed per tool.
- **Native adapters** query plain HTTP APIs (RDAP/WHOIS, DNS, crt.sh, GLEIF, the UK and French company registers, Shodan, XposedOrNot, Gravatar, Wayback, web search, page fetch) inside vante, under the same contract, proxy and scope rules. They yield the same records in-process and go through the same ingest path. DNS uses DNS over HTTPS so it follows the egress (ADR-0019). A native adapter may also derive its records from its input alone, as `email-domain` does, and then sends no network traffic at all (§5, "Egress").

Each adapter has a **manifest**: accepted and produced entity types, passive/active, snapshot attributes (ADR-0039), required API keys, batch support, timeout, whether it can run behind a proxy, whether it sends network traffic at all (native adapters only), optionally the source's terms of use (shown by `vante tools info`, gating nothing) and (for container adapters) the image, the resource limits and the config settings it receives. A container adapter's manifest is `adapters/<name>/manifest.toml`, shipped in the wheel; its version comes from the image tag (ADR-0020). One registry and one `run_adapter` serve both kinds.

### Containers (ADR-0009, ADR-0013, ADR-0020)

- **Containers only** for external tools. The analyst never installs user-scanner, maigret and so on; the only prerequisite is a container runtime (Docker Desktop, OrbStack, Colima or Podman). Remote Docker contexts and rootless Docker aren't supported yet.
- vante calls the **`docker` CLI** (the global-only `container.cli` can name another, for example `podman`). That way it uses the analyst's Docker context, and the exact command is logged with the evidence, with only the run directory, the UID and GID, and the egress network replaced by placeholders.
- Each run is `docker run --rm -i --pull never …` with the image's digest: the container starts, does one batch of work, exits and is removed. Images stay cached. It reads an `AdapterInput` (contract version, inputs and non-secret settings) on stdin and streams JSONL on stdout, capped at 64 MiB by default. A non-zero exit, a malformed line or going over the cap fails the run; on success stderr is kept as an artifact. On timeout or cancellation vante kills the container and ingests nothing.
- The run directory is `<project>/artifacts/.runs/<run-id>/`, mounted at `/artifacts` and removed after ingest. It lives under the project, not the system temp directory, because Colima and Lima only mount `~`. The container runs as the analyst's UID and GID.
- **Images** are maintained by vante on a registry (`ghcr.io/<org>/vante-adapter-<tool>:<tool-version>-<tree>`). They are multi-arch (amd64/arm64), and their stdlib-only Python wrappers share one digest-pinned Python base; vante publishes no base image of its own.
- **Versioning:** each vante release pins every built-in image **by digest** in `images.lock`, and vante runs only `image@sha256:<digest>`; the digest is the trust anchor, so the host doesn't verify signatures. The container runner never pulls: only `vante tools pull` and `vante setup` touch the registry, and a missing image fails with a hint to run `vante tools pull`. Inside a session, a lead that needs an image that isn't pulled asks first, showing the download size `images.lock` records (M3, ADR-0020); `vante tools update` comes later. Each evidence record stores the digest it came from.
- **Hardening by default:** non-root user (the analyst's UID and GID; vante refuses to run a container as UID 0), read-only root filesystem with a size-limited `/tmp`, all capabilities dropped, `no-new-privileges`, only the run directory mounted (never `$HOME`, never the Docker socket), and pids/memory/CPU/timeout limits from the manifest. The limits can be overridden in config, per adapter too; the hardening flags can't, and the global `container.extra_args` only accepts flags that can't weaken them. Exceptions must be declared in the manifest and are shown by `vante doctor` and `vante tools info`.
- **Graceful degradation:** `vante doctor` reports which adapters can run, which specialists are enabled or disabled and why, the configured providers, role models and where each provider key comes from (never the key; a missing `lead` model or key is a warning pointing at `vante setup`, since adapters and the `dev` commands run without one), all without contacting a provider (only `--test-llm` sends a GET to the `/models` of each trusted or approved provider in use, reports any other as needing approval, and never sends an inference request), names missing images and unsupported Docker setups (remote contexts, rootless Docker), and cleans up containers and networks left over from earlier runs. Specialists whose adapters are unavailable are disabled and propose nothing, and the lead agent is told what its current capabilities are, including adapters whose images aren't pulled yet (ADR-0024).
- Batching is part of the contract, so tiny lookups (DNS for hundreds of names) don't pay container start-up per item.
- Each image must comply with the license of the tool it wraps; this is checked per adapter. Wrapped tools don't affect vante's own license because they run as separate processes.

### v1 adapter set

| Domain | Adapters |
|---|---|
| People | user-scanner (email), maigret (username), Gravatar (email, no key) |
| Infra | subfinder, DNS (batched), crt.sh, RDAP/WHOIS, Shodan InternetDB (no key) |
| Corporate | GLEIF (no key), UK Companies House (free key), the French register (no key). Germany is covered by GLEIF only; OpenRegister isn't built, because it isn't confirmed that its terms allow storing results |
| Web | `web-search` (the analyst's SearXNG instance), `fetch-page` (live capture plus extracted text), `archive-page` (Internet Archive capture) |
| Breach metadata | XposedOrNot (no key) |

Specialists that work on emails, usernames or organizations can search the web. Page fetch takes URLs, so result pages reach a page-reading specialist through leads (ADR-0023). Fetching a page on a subject host is active, and reading its archived copy is passive (ADR-0033). Facts an LLM extracts from page text are claims that cite the capture. [M5](m5.md#adapters) builds the adapters the north-star scenario needs, and [M6](m6.md#adapters) adds Shodan, XposedOrNot, Gravatar and the French register, and lets the UK and French registers accept a Person.

### Egress (ADR-0021)

Named **egress profiles** are defined in the global config: the built-in `direct` (the default) or a proxy URL, for example Tor at `socks5h://127.0.0.1:9050`. Any config layer selects a profile by name, and the project can pin a profile per adapter; the pin wins over every layer's selection (ADR-0021). Proxy URLs exist only in the global config. A proxy profile fails closed: an unreachable proxy refuses the run, there is no fallback to direct, profile URLs may use `http`, `https` or `socks5h`, and `socks5://` is refused in favour of `socks5h`. Under `direct`, vante still refuses to run while `HTTP(S)_PROXY` or `ALL_PROXY` is set, in either case; under a proxy profile it ignores them. The evidence records the profile name and the proxy scheme, never the proxy's host or port.

Native adapters use the proxy directly. A proxied container run sits on a per-run internal Docker network whose only other member is the **egress forwarder**, which relays its traffic to the proxy; the tool gets the proxy as `ADAPTER_PROXY` and no DNS of its own. A proxy at `127.0.0.1` or `localhost` is reached from the forwarder as `host.docker.internal`. With Docker Desktop, OrbStack and Colima that reaches the host's loopback; with a native Linux daemon it is the bridge's address, so a proxy bound only to loopback must also listen there, for example `SocksPort 172.17.0.1:9050` for Tor, or the run is refused. Before the tool starts, a probe from the forwarder checks that the proxy is reachable and refuses the run if it isn't. The forwarder and the network are removed however the run ends; everything vante starts for a run carries a `vante.run` label and a `vante.expires` lease, and the next run removes what is left past its lease. The egress network has no gateway to the host. An `https://` profile is refused for container adapters for now. Adapters that can't run behind a proxy are refused under a proxy profile. VPN orchestration is left to the analyst.

A native adapter whose manifest says it sends no network traffic, such as `email-domain`, takes the built-in egress `none` instead. No profile, pin or proxy variable concerns it, its HTTP client refuses every request, and the evidence records `none`. A proxy named `none` still records its scheme, for example `none (http)`.

## 6. Configuration (ADR-0014)

Precedence, lowest to highest:

```
built-in defaults < global ~/.config/vante/config.toml < project vante.toml
  < investigation vante.toml < VANTE_* env < CLI flags
```

- **Global:** providers (`[providers.<alias>] base_url`, `auth`, `streaming`, `allow_insecure`) and their keys (`api_key`, or the OS keychain; ADR-0028), adapter keys (`[keys] <name>`, or the OS keychain), models per role (`[models]`), the LLM egress (`llm.egress`, global only; ADR-0025), container CLI and extra arguments, egress profile definitions and the default egress selection, and the SearXNG instance for web search (`[search] url`, global only, since it can carry credentials).
- **Project:** model overrides that name the analyst's own providers (never provider definitions; ADR-0028), enabled specialists (`specialists`), the egress profile and per-adapter egress pins (which win over every layer's `egress.profile` selection, ADR-0021), the auto-approve policy (`auto_approve`), the blackboard's depth cap (`[blackboard] max_depth`), concurrency caps (`[concurrency] specialists`, `containers`).
- **Investigation:** description, seeds, model overrides, the egress profile, its own auto-approve policy and explicit investigation scope (passive by default).

vante **refuses to load secrets** from project or investigation configs, so a project directory can be zipped and handed over safely. Every configured secret is also redacted from anything vante stores, logs or shows in an error, in case a tool or API echoes it back (ADR-0014). The refusal is structural: each setting is declared once with the layers that may set it, each config file is checked against a model derived from that which lists exactly the keys allowed at that layer, only the global config and `VANTE_*` may set secret fields, and unknown keys are errors. A secret or other disallowed key in a `vante.toml` stops vante with an error that names the file and the key.

To redact a key held only in the OS keychain, every command except `vante --help` and `vante --version` reads each authenticated provider's and each adapter's key from the keychain at start, so on macOS even `vante ls` can raise a keychain prompt, say after a Python upgrade. An invalid global config stops only the commands that load it; the rest run, with the secrets vante can read from it as written still redacted (ADR-0014).

The global config lives at `$XDG_CONFIG_HOME/vante/config.toml`, which is `~/.config/vante/config.toml` when `XDG_CONFIG_HOME` is unset. Environment variables are spelled `VANTE_<SECTION>__<KEY>`, with `__` between nesting levels: `dns.resolver` is `VANTE_DNS__RESOLVER`. Investigation scope is set only in the investigation's `vante.toml` with `allow_active = true` (default false). Other settings may come from the environment, and an unknown `VANTE_*` variable is an error. `vante.config` is the only module that reads config files or `VANTE_*` variables.

### Thinking

Set `[thinking]` alongside `[models]` in any config layer, or use an environment override such as `VANTE_THINKING__LEAD=medium`. Each role defaults to `"off"`.

```toml
[thinking]
lead = "medium"     # chat, report turns and brief regeneration
specialist = "low"  # also applies to a specialist’s model override
report = "off"      # reserved for the report agent (ADR-0025)
```

With `off`, vante sends no reasoning setting, so the endpoint's default applies, and shows nothing even if the endpoint returns reasoning. With `low`, `medium` or `high`, the Chat Completions request carries that `reasoning_effort`, and vante shows the reasoning text the endpoint returns in a `reasoning_content` or `reasoning` field, streamed or complete. Neither the parameter nor the fields are part of every OpenAI-compatible API: whether an endpoint honours `reasoning_effort`, rejects it or ignores it, and whether it returns reasoning, depends on the endpoint and the model ([providers](providers.md#thinking)). Effort can affect cost and latency, and sets no fixed token budget.

Reasoning lives only for its model call. vante never sends it back to the provider, not even within a tool loop, and checkpoints and retained transcript entries never hold it. Tracing is off for a call with thinking enabled, since the trace would see the reasoning before redaction. Report summaries still print as one Markdown reply.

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
- **Agent quality:** an eval suite that runs the north-star scenario against a **controlled test persona owned by the author** (throwaway email, usernames, domain) with known ground truth, measuring coverage and false merges. It runs outside pytest and CI, with the ground truth kept outside the repository ([M5](m5.md#eval)).

## 10. Planned beyond v1

- Third-party and project-local adapters and specialists
- Hierarchical delegation (depth > 1)
- Semantic search over evidence with local embeddings
- File import of starting data
- STIX/Maltego/PDF export
- GUI
- Frozen single-binary distribution
