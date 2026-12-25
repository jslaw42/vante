# vante — Design

Status: v1 design, agreed in the initial design session (2026-12-16).
Vocabulary follows [GLOSSARY.md](../GLOSSARY.md). Significant decisions are recorded in [docs/adr/](./adr/).

Each section lists its rules first and background after. Every rule has an ID: link to one as `design.md#egress-4`, give a new rule the next free number for its prefix, and never reuse or renumber an ID.

## 1. What vante is

- <a id="what-1"></a>**what-1** vante is a runnable CLI tool, not a library, licensed under Apache-2.0.
- <a id="what-2"></a>**what-2** Everything found is stored as evidence-backed **entities** and **relations** in a persistent project knowledge base.
- <a id="what-3"></a>**what-3** An investigation is not a single LLM run. It is a long-lived, resumable, stateful piece of work.

vante (from *advantage*) is an open-source agent harness for OSINT work. An analyst starts a **project**, gives an **investigation** some **seeds**, and a **lead agent** hands collection work to **specialists**. Specialists drive **adapters**: external OSINT tools running in containers, or plain API calls. After the first round of recon, the work becomes a loop: agents propose **leads**, and the analyst approves, dismisses or redirects them from the CLI.

### Who it is for

- <a id="third-party-1"></a>**third-party-1** Third-party integrations (external adapters, specialists or entity types) are **out of scope for v1** (ADR-0011).

Open source, built first for the author's own investigations.

### Scope (ADR-0001)

- <a id="scope-1"></a>**scope-1** **Domains:** infrastructure/technical, organizations/corporate, people/SOCMINT.
- <a id="scope-2"></a>**scope-2** There are no purpose or authorization guardrails.
- <a id="scope-3"></a>**scope-3** **Passive by default.** Active techniques that touch systems the subject owns must be enabled explicitly per investigation.
- <a id="scope-4"></a>**scope-4** **Autonomy:** supervised. Agents plan and pursue work on their own but stop at leads that need approval.
- <a id="scope-5"></a>**scope-5** **Platforms:** macOS and Linux. Windows via WSL2 only.

### North-star scenario

- <a id="north-star-1"></a>**north-star-1** The north-star scenario crosses all three domains on purpose. The point of the harness is cross-domain pivoting.

> Seed `email:jane@acme.com`. vante finds accounts registered to the email (user-scanner), derives candidate usernames and enumerates them (maigret), pivots from the email to `acme.com` (subdomains, hosting, certificates) and to the Acme organization (registry data, other employees), and links Jane ↔ Acme. The result is a sourced entity graph, a report, and an open lead backlog for the analyst to steer.

### Package structure (ADR-0041)

This section is a summary: [ADR-0041](adr/0041-package-areas-and-import-layers.md) lists every area with its layer and holds the import rules. The Python package `src/vante/` is divided into **areas**, each one import path such as `vante.store`, stacked in layers that import only downwards. At the top are the commands (`cli`), then the interactive `session` and `setup`, then the `agents`, then `llm` and the `runner` of adapter runs. The domain areas follow, such as `project`, `leads` and `specialists`, then `container_runner`, `claims` and `adapters`. At the bottom are `store`, `redaction`, `config` and `schema`. A split module is a package whose `__init__` is its interface.

## 2. CLI and interaction

`vante setup`:

- <a id="setup-1"></a>**setup-1** `vante setup` is a one-time global step, safe to run again: it shows what is done already and asks only about the rest (`--yes` answers for scripts).
- <a id="setup-2"></a>**setup-2** `vante setup` checks the container runtime with `vante doctor`'s checks.
- <a id="setup-3"></a>**setup-3** `vante setup` pulls the adapter images that aren't pulled after showing their total download size (`--minimal` skips this).
- <a id="setup-4"></a>**setup-4** `vante setup` walks the analyst through one **provider**: an alias, the API base URL, whether it needs authentication, the key when it does, and a model ID typed by hand, which becomes the `lead` model.
- <a id="setup-5"></a>**setup-5** The **provider key** goes into the OS keychain, bound to that endpoint. Without a usable keychain, setup says to set the `VANTE_*` variable instead and writes the key nowhere.
- <a id="setup-6"></a>**setup-6** An optional **connection check**, the same one as `vante doctor --test-llm`, runs only if the analyst asks for it (`--test-llm`, or a yes to setup's question, whose default is no).
- <a id="setup-7"></a>**setup-7** Setup saves the provider even when the connection check fails. A key the endpoint refuses is stored only if the analyst answers yes to keeping it anyway, whose default is no (ADR-0028).
- <a id="setup-8"></a>**setup-8** More providers, role overrides and the other provider settings are written in the global config or the environment.

Other commands:

- <a id="cli-1"></a>**cli-1** `vante init` creates a project in the current directory, like `git init`, and offers to run `setup` first when no `lead` model is configured.
- <a id="cli-2"></a>**cli-2** `vante init` checks that it can create the project before offering, and nothing in the offer, a setup error or Ctrl-C included, stops it creating the project.
- <a id="cli-3"></a>**cli-3** `vante inv new <name> --seed <type:value|entity-id> … [--purpose TEXT]` creates an investigation, optionally recording its purpose (ADR-0001), and `vante open <investigation>` opens its session.
- <a id="cli-4"></a>**cli-4** Inspection and scripting subcommands: `vante ls`, `vante export`, `vante graph`, `vante doctor [--test-llm]`, `vante tools pull|list|info` (`update` and `prune` come later), `vante providers list|approvals|approve <name>|revoke <name>`.
- <a id="cli-5"></a>**cli-5** Commands that run no LLM work without any provider or model configured.

### The session (REPL)

Opening, running and leaving a session:

- <a id="session-1"></a>**session-1** `vante open` requires a terminal on stdin and stdout.
- <a id="session-2"></a>**session-2** Textual runs on the alternate screen and pins the **bottom panel** below the **transcript** ([ADR-0036](adr/0036-textual-session.md)).
- <a id="session-3"></a>**session-3** A session resolves its providers, models and trusted providers once, when it opens; config changes take effect in the next session.
- <a id="session-4"></a>**session-4** Provider approvals are read before each request, so an approval or revocation made in another terminal applies at once.
- <a id="session-5"></a>**session-5** On resume a session says which models changed since the conversation was last used, and when the same model reference now points at another endpoint.
- <a id="session-6"></a>**session-6** On resume a session asks for a provider approval before sending the conversation to a new endpoint.
- <a id="session-7"></a>**session-7** On resume a session keeps the history the new model can use and reports, without deleting anything, what it can't (ADR-0028).
- <a id="session-8"></a>**session-8** The analyst chats with the lead agent in plain text and uses [slash commands](#slash-commands).
- <a id="session-9"></a>**session-9** During a turn, slash commands run immediately and chat messages queue for the next turn.
- <a id="session-10"></a>**session-10** With empty input, `?` shows shortcuts, including `@` and `$` for IDs and Ctrl-F to search.
- <a id="session-11"></a>**session-11** With empty input, Esc interrupts a chat turn just like Ctrl-C (ADR-0022), unless it first closes an agent view.
- <a id="session-12"></a>**session-12** There is no daemon. If the analyst exits while jobs are running, vante asks first. Running containers are then killed and their leads go back to *approved*, so they re-run in the next session.
- <a id="session-13"></a>**session-13** Leaving the session, by `/quit`, Ctrl-D, the quit question or an error after startup, restores the shell and prints the **session summary** on the normal screen.
- <a id="session-14"></a>**session-14** The session summary shows the investigation, the session token total across all roles, the investigation's proposed leads and the project's proposed claims, with non-zero proposal counts in yellow, followed by the path of the **saved transcript**. It is redacted and follows `NO_COLOR`.
- <a id="session-15"></a>**session-15** A non-empty `NO_COLOR` disables colour.
- <a id="session-16"></a>**session-16** The session uses the terminal's palette and background except for the shaded input and analyst messages, the input's cursor, white reply text, gray marks and notices and the open completions.

Stack: Typer (subcommands), Textual (session screen and scrolling), prompt_toolkit (input buffer, history, completion of commands and vante IDs), Rich (tables and Markdown in the transcript).

[M4 — Analyst control and knowledge management](m4.md) adds evidence-backed claims from chat, review, explicit seeding, scope checks and offline usage inspection. [M5 — North-star collection](m5.md) adds the people, web, certificate, registration and corporate adapters the [north-star scenario](#north-star-scenario) needs. [M6 — More sources](m6.md) adds breach, open-port and profile lookups, more company registers and person searches. [M7 — Reports and graph view](m7.md) adds reports for readers without vante and a view to walk the graph in the session. The CLI already supports `vante graph` and GraphML export.

#### Slash commands

| Command | Purpose |
|---|---|
| <a id="command-1"></a>**command-1** `/leads [state]`, `/approve <ids>`, `/dismiss <ids>`, `/auto [off\|passive\|on]` | Work the lead backlog and set the auto-approve policy |
| <a id="command-2"></a>**command-2** `/run <specialist> <ids>` | Manual dispatch that skips the lead agent: an approved lead proposed by the analyst |
| <a id="command-3"></a>**command-3** `/jobs`, `/cancel <lead-id>` | Show a snapshot of jobs or cancel a job |
| <a id="command-4"></a>**command-4** `/jobs <lead-id>` | Print steps so far, adapter runs with exit status and egress, evidence count and any failure in the transcript |
| <a id="command-5"></a>**command-5** `/entity <entity-id>`, `/graph [query]` | Inspect the knowledge base |
| <a id="command-6"></a>**command-6** `/claims [all\|confirmed\|rejected\|<claim-id>\|<lead-id>]`, `/confirm <claim-id>`, `/reject <ids> [reason]` | Review project claims |
| <a id="command-7"></a>**command-7** `/seed <type:value\|entity-id>` | Add a seed |
| <a id="command-8"></a>**command-8** `/usage [models\|adapters\|<lead-id>]`, `/status` | Investigation usage, proposed claims and role endpoints |
| <a id="command-9"></a>**command-9** `/find [text]` | Search the transcript, like Ctrl-F |
| <a id="command-10"></a>**command-10** `/report` | Write a report |

- <a id="command-11"></a>**command-11** Every command that takes `<ids>` accepts the same forms: single IDs, comma-separated lists and inclusive ranges, such as `l1 l4,l6 l8-l12`.
- <a id="command-12"></a>**command-12** `/approve` and `/dismiss` take lead IDs, `/reject` claim IDs and `/run` entity IDs.

#### Transcript

- <a id="transcript-1"></a>**transcript-1** The transcript starts at the top of the terminal with an ASCII banner beside the vante version, project, investigation, lead model, purpose, each model the session may call with the roles that use it, where its requests go and how they travel, and any disabled-specialist count pointing to `/status`.
- <a id="transcript-2"></a>**transcript-2** Below the header appear a prominent warning when local and remote providers are mixed and, on resume, a notice when the conversation continues with another lead model or at another endpoint (ADR-0028).
- <a id="transcript-3"></a>**transcript-3** The mouse wheel and PgUp/PgDn scroll as far up as the session header, or the trimmed-entries line once older entries are dropped.
- <a id="transcript-4"></a>**transcript-4** At the bottom, the transcript follows new output. Scrolled up, the view stays where it is and a dim `↓ N new` line above the bottom panel counts the entries that arrived since.
- <a id="transcript-5"></a>**transcript-5** Scrolling back to the bottom or sending a message clears the `↓ N new` line and follows new output again.
- <a id="transcript-6"></a>**transcript-6** Only the most recent 500 entries stay in the transcript, never trimmed from under a held view, and a dim `earlier messages trimmed` line marks the top once older ones are dropped.
- <a id="transcript-7"></a>**transcript-7** Each entry rewraps on resize.
- <a id="transcript-8"></a>**transcript-8** Selecting text takes the terminal's modifier-drag: Option in iTerm2 and Terminal.app, Shift in most others (ADR-0036).
- <a id="transcript-9"></a>**transcript-9** Chat messages and slash commands appear on a shaded block with a blank row above and below the text, and one blank line separates it from the entries around it. On screen, wrapped rows line up with the text after the `›` mark.
- <a id="transcript-10"></a>**transcript-10** Replies and reports use Markdown. Streaming replies append completed blocks without redrawing earlier text.
- <a id="transcript-11"></a>**transcript-11** Each lead agent turn ends after one blank line with a gray `Worked for 3s · 12:00` line, indented to line up with the reply.
- <a id="transcript-12"></a>**transcript-12** A finished lead's own `Worked for` line stays indented below its notice.
- <a id="transcript-13"></a>**transcript-13** Each claim the lead agent stores appears once in the transcript when stored or, if streaming has begun, after the turn ends, as `Proposed c7 for review: person: Jane Doe` cut to one line.
- <a id="transcript-14"></a>**transcript-14** Retries, equivalent claims and claims already decided don't appear again.

#### Saved transcript

- <a id="saved-transcript-1"></a>**saved-transcript-1** Each session appends its transcript to `investigations/<name>/transcript.txt` as plain text without colour, wrapped at 100 columns, below a `=== Session opened 2026-12-21 14:03:00 +0100 ===` line.
- <a id="saved-transcript-2"></a>**saved-transcript-2** The saved transcript holds what the transcript shows, redacted again on the way to disk, including timing lines such as `✻ Thought for 6s`, but never reasoning, which only the busy indicator and the agent view show.
- <a id="saved-transcript-3"></a>**saved-transcript-3** The saved transcript's entries are written as they appear, so the file survives a crash.
- <a id="saved-transcript-4"></a>**saved-transcript-4** The saved transcript gets the same permissions as the investigation's other files.
- <a id="saved-transcript-5"></a>**saved-transcript-5** If a write to the saved transcript fails, saving stops for the rest of the session, a yellow notice in the transcript gives the reason and the summary on quit repeats it in place of the path; the session itself carries on.

#### Bottom panel

- <a id="panel-1"></a>**panel-1** From top to bottom, the panel shows the agent tabs while there are jobs, the input and the footer.
- <a id="panel-2"></a>**panel-2** While there are jobs, one line of **agent tabs** shows the lead agent, then each job with its state (a spinner while running, `○` queued, `✓` done, `✗` failed), lead ID and specialist.
- <a id="panel-3"></a>**panel-3** When the names don't all fit, tabs show only lead IDs. When those don't fit either, the line keeps the open tab in view and marks the rest with `…`.
- <a id="panel-4"></a>**panel-4** A finished job keeps its tab until the lead agent has reported on it, or until the analyst leaves the tab if it is open. `/jobs <lead-id>` still covers it afterwards.
- <a id="panel-5"></a>**panel-5** The input sits on a shaded block with a blank row above and below the text, wrapped drafts included.
- <a id="panel-6"></a>**panel-6** The input wraps between words, and wrapped rows line up with the text after the `❯` prompt.
- <a id="panel-7"></a>**panel-7** While empty, the input shows a gray placeholder.
- <a id="panel-8"></a>**panel-8** Short terminals drop the block's blank rows to save space, but one blank line always separates the panel from the transcript.
- <a id="panel-9"></a>**panel-9** With `NO_COLOR`, horizontal rules mark the input instead of the shading.
- <a id="panel-10"></a>**panel-10** Questions about pulling images or quitting temporarily replace the input in the same style, then restore the draft.
- <a id="panel-11"></a>**panel-11** Once the first prompt or question appears, the input and footer stay on screen, including while a message is sent.
- <a id="panel-12"></a>**panel-12** ↑/↓ browse input history while no completions are open, and Home/End move within the input.
- <a id="panel-13"></a>**panel-13** A two-line footer, indented to line up with the text after the input's `❯` prompt, shows the lead model, investigation, auto-approve policy and session token total across all roles, then counts of running jobs, queued jobs and proposed leads and a shortcut hint.
- <a id="panel-14"></a>**panel-14** The `?` shortcuts take the footer's place with the same indent.
- <a id="panel-15"></a>**panel-15** Narrow terminals truncate the footer.
- <a id="panel-16"></a>**panel-16** Claims get no panel rows: `/status` counts the project's proposed claims.

#### Agent view

- <a id="agent-view-1"></a>**agent-view-1** With empty input, ←/→ switch between the tabs, and Ctrl-J opens the next one even with a draft.
- <a id="agent-view-2"></a>**agent-view-2** A job's tab covers the transcript with its **agent view**: subjects, rationale, job steps with their times, exit status and egress, the specialist's live reasoning when [thinking](#thinking) is enabled and, once finished, the outcome.
- <a id="agent-view-3"></a>**agent-view-3** The agent view follows the newest step, and PgUp/PgDn scroll it.
- <a id="agent-view-4"></a>**agent-view-4** The transcript keeps its place underneath and returns on Esc, when the analyst sends a line or searches, when a question appears and when the job is cancelled.

#### Completions

- <a id="completion-1"></a>**completion-1** Completions for slash commands, their arguments and vante IDs overlay the transcript and any panel rows directly above the input. The input and footer stay in place.
- <a id="completion-2"></a>**completion-2** Slash command arguments complete IDs directly. In chat text, only `@` opens entity IDs (`@e1` offers `e12`) and `$` lead IDs (`$l` offers `l3`), so plain words never open completion.
- <a id="completion-3"></a>**completion-3** Accepting an ID after `@` or `$` replaces the `@` or `$` and the partial ID with the bare vante ID, so the lead agent receives the ID alone.
- <a id="completion-4"></a>**completion-4** Text sent without accepting a completion arrives unchanged.
- <a id="completion-5"></a>**completion-5** Each completion row shows the entry on the left and its gray summary on the right, cut with `…` when it doesn't fit. A blue bar with a `›` marker highlights one row.
- <a id="completion-6"></a>**completion-6** Up to eight completion rows show, fewer when a wrapped draft leaves less room, and they scroll with the highlight.

While completions are open, these keys act on them instead of the input:

- <a id="completion-7"></a>**completion-7** While completions are open, ↑/↓ move the highlight and wrap around at either end.
- <a id="completion-8"></a>**completion-8** The completion highlight starts on the first match, or on the entry already typed in full.
- <a id="completion-9"></a>**completion-9** An ID that is typed in full but not offered, such as `c1` beside `c12`, highlights nothing, so Enter never swaps it for another.
- <a id="completion-10"></a>**completion-10** When no part of an argument is typed yet, nothing is highlighted until an arrow key is pressed, so Enter runs `/claims ` as it stands.
- <a id="completion-11"></a>**completion-11** While completions are open, Enter accepts the highlighted entry. An accepted command runs at once, unless it still needs an argument: then the input waits for one and shows its completions.
- <a id="completion-12"></a>**completion-12** An accepted argument or ID stays in the input for the next Enter, unless it was already typed in full, in which case the line is sent.
- <a id="completion-13"></a>**completion-13** While completions are open, Tab writes the highlighted entry, or the first one, into the input without running anything.
- <a id="completion-14"></a>**completion-14** While completions are open, Esc closes the completions until the draft changes.
- <a id="completion-15"></a>**completion-15** Accepting an argument or ID and browsing input history close the completions too, so ↑/↓ keep browsing past a recalled command.

#### Transcript search

- <a id="find-1"></a>**find-1** `/find [text]` or Ctrl-F searches the transcript (ADR-0036).
- <a id="find-2"></a>**find-2** While searching, the input becomes a `find:` prompt, and editing it searches again.
- <a id="find-3"></a>**find-3** Matching ignores case, and whitespace in the text matches any whitespace, so a phrase wrapped across lines is still found.
- <a id="find-4"></a>**find-4** The newest match is current. ↑ or Enter steps to the previous match and ↓ to the next, wrapping around, and each scrolls into view.
- <a id="find-5"></a>**find-5** The current match is in reverse video and the others are underlined, so both show under `NO_COLOR`, and the highlights rewrap on resize.
- <a id="find-6"></a>**find-6** While searching, the footer shows `match k of n` or `no matches`, and says when trimmed entries could not be searched.
- <a id="find-7"></a>**find-7** The busy indicator is never searched.
- <a id="find-8"></a>**find-8** Esc or Ctrl-C ends the search, removes the highlights and returns to the input with the draft intact, leaving the view at the last match.
- <a id="find-9"></a>**find-9** A `/find` line stays out of the transcript, so later searches don't match it.

#### Busy indicator

- <a id="busy-1"></a>**busy-1** A busy indicator with elapsed time for the lead agent's turn appears in the transcript below the analyst’s message, above the streamed reply.
- <a id="busy-2"></a>**busy-2** During a report turn, the busy indicator names the leads being reported on.
- <a id="busy-3"></a>**busy-3** When [thinking](#thinking) is enabled, the indicator shows up to three dim rows of the lead agent's reasoning the provider returns, after streaming redaction.
- <a id="busy-4"></a>**busy-4** A specialist's reasoning shows in its agent view instead.
- <a id="busy-5"></a>**busy-5** Each model call has a separate reasoning buffer. Completion, failure or interruption clears it.
- <a id="busy-6"></a>**busy-6** Of the reasoning, only a timing line such as `✻ Thought for 6s` remains in the transcript. It measures elapsed time from the request to the last reasoning delta.

### Starting data

- <a id="starting-data-1"></a>**starting-data-1** **Typed seeds** (CLI flag or `/seed`) enter the knowledge base directly, with analyst-supplied evidence.
- <a id="starting-data-2"></a>**starting-data-2** **Free text** in the session is turned by the lead agent into **proposed entities**.
- <a id="starting-data-3"></a>**starting-data-3** Confirming a proposed entity establishes a fact without starting work. Adding it as a seed is a separate choice, even when the project already knows the entity (ADR-0027).
- <a id="starting-data-4"></a>**starting-data-4** File import is not part of v1.

## 3. Projects, investigations and storage (ADR-0004, ADR-0018)

- <a id="project-1"></a>**project-1** A **project** is a case workspace holding several **investigations** that share one knowledge base.
- <a id="project-2"></a>**project-2** A project directory has this layout:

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

- <a id="project-3"></a>**project-3** Entities, relations, evidence and claims are **project-level and shared**. Each evidence record notes which investigation produced it.
- <a id="project-4"></a>**project-4** Seeds, the purpose, leads, the brief, agent sessions and reports belong to an **investigation**.
- <a id="project-5"></a>**project-5** An investigation can see the whole project graph but works its own lead backlog.
- <a id="project-6"></a>**project-6** Only one command writes a project at a time; a second one fails at once, while read-only commands such as `vante export` still work.
- <a id="project-7"></a>**project-7** A project nobody has open is a consistent copy and can be zipped and handed over, with or without `checkpoints.db` (ADR-0004).
- <a id="project-8"></a>**project-8** **Provider approvals** live in the analyst's user-local state (`$XDG_STATE_HOME/vante/approvals.json`), not in the project, so a project that is handed over carries none and can't approve an endpoint for its recipient (ADR-0028).

The error log:

- <a id="error-log-1"></a>**error-log-1** The **error log** lives in the analyst's user-local state too (`$XDG_STATE_HOME/vante/vante.log`).
- <a id="error-log-2"></a>**error-log-2** An unexpected error that vante only shows as a message is written to the error log with its traceback, redacted (ADR-0014).
- <a id="error-log-3"></a>**error-log-3** An error meant for the analyst, such as an invalid config, isn't written to the error log, and a command that ends with an unexpected error prints the traceback instead.
- <a id="error-log-4"></a>**error-log-4** The error log is readable only by its owner and becomes a backup at 1 MB; two backups are kept.
- <a id="error-log-5"></a>**error-log-5** A broad `except` logs the error, raises it again or gives a reason for doing neither; lint rejects one without.

### Data model

- <a id="data-1"></a>**data-1** **Entities:** a fixed set of core types: Person, Organization, Username, Account, Platform, Breach, Email, Phone, Domain, IP, Netblock/ASN, Certificate, URL, Location, Document. Aligned with STIX 2.1 cyber-observables where it fits.
- <a id="data-2"></a>**data-2** **Relations:** typed and directed, from a closed vocabulary with allowed source and target types (`owns`, `registered`, `resolves_to`, `subdomain_of`, `uses_alias`, `employed_by`, `has_account_on`, `exposed_in`, …; ADR-0032, ADR-0037).
- <a id="data-3"></a>**data-3** `subdomain_of` (Domain → Domain) links a host to the input domain it was found under, not to an intermediate label.
- <a id="data-4"></a>**data-4** `same_as` is only valid inside a claim and only between two soft-type entities of the same type (ADR-0017).
- <a id="data-5"></a>**data-5** **Provenance rule (ADR-0003):** every entity and relation must point to evidence: an adapter run with its artifact, an analyst input, or a note.
- <a id="data-6"></a>**data-6** LLM inferences and anything an LLM extracts from page text are **claims** with a confidence score and the evidence they rest on.
- <a id="data-7"></a>**data-7** Claims become facts only when the analyst confirms them.
- <a id="data-8"></a>**data-8** **Merging (ADR-0008, ADR-0017)** is automatic only on normalized hard identifiers (lowercased email, punycode/lowercased domain, canonical IP, bare username handle, platform name, breach name, platform plus account ID), and on a registry identifier such as an LEI that a Person or Organization carries (ADR-0035).
- <a id="data-9"></a>**data-9** The store keeps one entity per hard identifier, so ingesting a known one adds evidence to it.
- <a id="data-10"></a>**data-10** Soft identity matches are claims. Person ↔ person or organization ↔ organization is a `same_as` claim; confirming one merges the two soft-type entities and leaves a redirect from the merged-away ID.
- <a id="data-11"></a>**data-11** "The same human behind these two accounts" never merges the Accounts, since each keeps its own hard identifier; it is a claim that one Person `owns` both.
- <a id="data-12"></a>**data-12** **IDs:** per-project integers with a kind prefix (`e42` entity, `v103` evidence, `c7` claim, `l12` lead), short enough to type in the session and cite in reports (ADR-0017).
- <a id="data-13"></a>**data-13** **Store access:** stdlib `sqlite3` behind one store module, with a single serialized writer for vante's asyncio code (ADR-0018).

## 4. Agents

### Topology (ADR-0006)

- <a id="topology-1"></a>**topology-1** One **lead agent**. It talks with the analyst, keeps the **brief**, triages leads and delegates.
- <a id="topology-2"></a>**topology-2** The lead agent never calls collection adapters itself.

Specialists:

- <a id="specialist-1"></a>**specialist-1** **Specialists** are defined declaratively in Markdown files with TOML front matter (accepted entity types, adapter allowlist, optional model override, step limit and limits on blackboard proposals, then the prompt; ADR-0024).
- <a id="specialist-2"></a>**specialist-2** v1 ships built-in specialists only, in the same file format a project directory could use later.
- <a id="specialist-3"></a>**specialist-3** A specialist runs only with the adapters on its allowlist that can run right now (or, in the session, that the analyst agrees to pull), and one with none is disabled.
- <a id="specialist-4"></a>**specialist-4** Specialists whose adapters are unavailable are disabled and propose nothing, and the lead agent is told what its current capabilities are, including adapters whose images aren't pulled yet (ADR-0024).
- <a id="specialist-5"></a>**specialist-5** A specialist gets its lead's rationale, its subjects' values and its tool results delimited and labelled as untrusted data (ADR-0034).
- <a id="specialist-6"></a>**specialist-6** A specialist works only on its lead's subjects.
- <a id="specialist-7"></a>**specialist-7** Every specialist can propose claims, which the analyst decides.
- <a id="specialist-8"></a>**specialist-8** `email-recon`: user-scanner, email-domain, web search, XposedOrNot, Gravatar. Accepts Email.
- <a id="specialist-9"></a>**specialist-9** `username-hunter`: maigret, web search. Accepts Username.
- <a id="specialist-10"></a>**specialist-10** `infra-mapper`: subfinder, DNS, crt.sh, RDAP, Shodan. Accepts Domain, IP.
- <a id="specialist-11"></a>**specialist-11** `org-profiler`: GLEIF, Companies House, the French register, web search. Accepts Organization.
- <a id="specialist-12"></a>**specialist-12** `page-reader`: archived and live page capture. Accepts URL.
- <a id="specialist-13"></a>**specialist-13** `person-profiler`: Companies House and the French register, by person name. Accepts Person, and starts only from people someone chose (ADR-0038).

[M5](m5.md#specialists) and [M6](m6.md#specialists) list the specialists' allowlists.

Blackboard and delegation:

- <a id="blackboard-1"></a>**blackboard-1** When entities of a type a specialist accepts enter the knowledge base, that specialist gets a cheap, rule-based chance to propose a lead.
- <a id="blackboard-2"></a>**blackboard-2** When a lead finishes, the new entities it found become one lead per specialist that accepts them, and proposals stop a configured number of hops from the seeds (ADR-0023).
- <a id="blackboard-3"></a>**blackboard-3** A specialist definition can limit its proposals to seeds, and keep what the specialist finds from proposing anything (ADR-0038).
- <a id="blackboard-4"></a>**blackboard-4** The lead agent and the analyst decide what runs.
- <a id="blackboard-5"></a>**blackboard-5** The auto-approve policy applies to blackboard proposals only; leads the lead agent proposes always wait for the analyst (ADR-0034).
- <a id="delegation-1"></a>**delegation-1** **Delegation is proposing a lead** (ADR-0022). The lead agent, the blackboard and the analyst all propose leads the same way, and only the **lead dispatcher** runs them, once approved.
- <a id="delegation-2"></a>**delegation-2** Specialists suggest next steps in their reports instead of proposing leads.
- <a id="delegation-3"></a>**delegation-3** v1 caps the delegation depth at 1 in config.

### Leads (ADR-0007)

- <a id="lead-1"></a>**lead-1** Leads are persistent objects in the knowledge base.
- <a id="lead-2"></a>**lead-2** Each lead records one or more subject entities, the specialist to run, a rationale, a scope (passive or active), who proposed it and how many hops it is from a seed (ADR-0023).
- <a id="lead-3"></a>**lead-3** Lifecycle: proposed → approved → running → done or failed, or dismissed before it runs; a failed lead can be approved again.
- <a id="lead-4"></a>**lead-4** An **auto-approve policy** approves routine work, and everything else waits for the analyst.
- <a id="lead-5"></a>**lead-5** The [policy table](m4.md#scope-and-approval) describes how `/auto` affects new proposals within investigation scope (ADR-0031).
- <a id="lead-6"></a>**lead-6** Every lead state change goes into the audit log.
- <a id="lead-7"></a>**lead-7** The **lead dispatcher** runs approved leads, within the concurrency caps, and nothing else starts work (ADR-0022).
- <a id="lead-8"></a>**lead-8** A specialist ends with a report stored on its lead.
- <a id="lead-9"></a>**lead-9** When a specialist has ended, the lead agent takes a **report turn**: it reads the new reports, updates the brief, may propose leads and tells the analyst what changed.
- <a id="lead-10"></a>**lead-10** If the analyst is mid-conversation, the report turn waits for the reply to finish; reports from a session that ended are delivered when the investigation is next opened.

### Framework boundary (ADR-0005)

- <a id="boundary-1"></a>**boundary-1** Agents run on **LangGraph** behind a thin internal seam: only `vante.agents`, `vante.llm` and `vante.telemetry` import LangChain or LangGraph.
- <a id="boundary-2"></a>**boundary-2** **LangGraph owns execution state:** agent loops, conversation history and checkpoints, stored in `checkpoints.db` through the SQLite checkpointer.
- <a id="boundary-3"></a>**boundary-3** Each investigation has one lead agent thread, and each lead run its own specialist thread. Specialists are subgraphs.
- <a id="boundary-4"></a>**boundary-4** Lead approvals persist in the store independently of LangGraph checkpoints. LangGraph’s `interrupt()` remains available for pausing a running agent (ADR-0022).
- <a id="boundary-5"></a>**boundary-5** **The vante store owns domain truth:** entities, relations, evidence, claims, leads and the brief.
- <a id="boundary-6"></a>**boundary-6** Agents read and write domain data only through vante tools, never through graph state.
- <a id="boundary-7"></a>**boundary-7** If a checkpoint is lost, conversations are lost, never findings: the next session starts a fresh conversation from the stored brief.
- <a id="boundary-8"></a>**boundary-8** A turn that Ctrl-C or a crash cut short leaves nothing in the conversation: the next turn continues from the last complete one (ADR-0022).

### Lead agent context (ADR-0012)

- <a id="context-1"></a>**context-1** The lead agent gets the **purpose**, if the analyst gave one, and the enabled specialists with the adapters they can use right now.
- <a id="context-2"></a>**context-2** The lead agent gets the **brief**: a rolling summary regenerated in each report turn and stored in `vante.db`.
- <a id="context-3"></a>**context-3** With the brief, the lead agent gets only the most recent messages of its conversation (40 by default); the brief is its long-term memory.
- <a id="context-4"></a>**context-4** **Graph query tools:** `find_entities`, `neighbors`, `evidence_for`, `open_leads`, `get_lead`. They answer in compact JSON that cites vante IDs, follow redirects and say when they truncated a result.
- <a id="context-5"></a>**context-5** **`search_evidence`:** full-text search over all artifact text and notes using SQLite FTS5.
- <a id="context-6"></a>**context-6** Later: semantic search with `sqlite-vec` and a **local** embedding model, so no text goes to an embedding API.

### Models and providers (ADR-0025, ADR-0028)

Providers and roles:

- <a id="provider-1"></a>**provider-1** vante talks to LLMs over the OpenAI Chat Completions protocol only, through `langchain-openai`.
- <a id="provider-2"></a>**provider-2** A **provider** is a configured LLM endpoint: an alias in the global config (or `VANTE_PROVIDERS__<ALIAS>__*`) with a `base_url` that includes the API prefix, and `auth`, `streaming` and `allow_insecure` switches.
- <a id="provider-3"></a>**provider-3** vante ships no providers, no default model and no provider-specific code, and leaves routing behind the endpoint to it.
- <a id="provider-4"></a>**provider-4** A gateway such as OpenRouter, OpenAI itself, a local Ollama or LM Studio and a self-hosted server are all configured the same way.
- <a id="provider-5"></a>**provider-5** A provider with `auth` on gets a Bearer key from `VANTE_PROVIDERS__<ALIAS>__API_KEY`, the global config or the OS keychain, in that order.
- <a id="provider-6"></a>**provider-6** A keychain entry is bound to the alias and the normalized endpoint, so changing `base_url` never sends the old key to the new server.
- <a id="provider-7"></a>**provider-7** A provider with `auth` off sends no `Authorization` header and refuses a configured key.
- <a id="provider-8"></a>**provider-8** The OpenAI SDK's own environment variables, such as `OPENAI_API_KEY` and `OPENAI_BASE_URL`, are ignored.
- <a id="role-1"></a>**role-1** Models are configured per role (`[models] lead`, `specialist`, `report`) as `provider:model` references, and a specialist definition can override its own.
- <a id="role-2"></a>**role-2** Only `lead` is required. Role settings from all config layers are merged first, and a missing `specialist` or `report` then takes the effective `lead`.
- <a id="role-3"></a>**role-3** The lead agent uses `lead` for every turn; `report` is for the report agent.
- <a id="role-4"></a>**role-4** The model ID after the first colon is passed to the provider unchanged, so any ID it accepts works.

The [provider guide](providers.md) has configurations to copy.

Where requests go:

- <a id="llm-egress-1"></a>**llm-egress-1** Remote endpoints take the global `llm.egress` profile, `direct` by default, not the investigation's adapter egress, and need HTTPS unless the provider sets `allow_insecure`.
- <a id="llm-egress-2"></a>**llm-egress-2** A **local provider**, at `localhost` or a literal loopback IP, is reached directly, past any proxy, and may use plain HTTP. A private network address is remote.
- <a id="llm-egress-3"></a>**llm-egress-3** Through a proxy profile, vante checks the endpoint's certificate itself, against certifi's CA bundle; without a proxy the operating system's check applies (ADR-0021).
- <a id="llm-egress-4"></a>**llm-egress-4** Redirects are never followed.

The trust boundary:

- <a id="trust-1"></a>**trust-1** The providers that the global role defaults select are **trusted providers**.
- <a id="trust-2"></a>**trust-2** Before a project or investigation override, or a specialist definition, first sends anything to another provider, vante shows the setting's source, the alias, the endpoint, the model and a warning about what will be shared, and needs the analyst's yes.
- <a id="trust-3"></a>**trust-3** Denying a provider blocks only that operation.
- <a id="trust-4"></a>**trust-4** Unattended work without an approval fails closed, and neither the auto-approve policy nor setup flags approve a provider.
- <a id="trust-5"></a>**trust-5** A **provider approval** is stored outside the project, keyed by the project's resolved path, the alias and the normalized endpoint: moving the project or changing the endpoint asks again, a model change on the same endpoint doesn't, and a different project later created at the same path inherits it.
- <a id="trust-6"></a>**trust-6** `vante providers approve <name>` approves ahead of time for unattended work, and `vante providers revoke <name>` withdraws an approval.

Agent behaviour:

- <a id="tool-call-1"></a>**tool-call-1** The lead agent and specialists need native tool calling.
- <a id="tool-call-2"></a>**tool-call-2** Streamed tool calls are assembled before anything runs, and arguments that aren't one complete JSON object (a reply cut off at the output limit) make the call malformed rather than being repaired.
- <a id="tool-call-3"></a>**tool-call-3** A malformed call or an unknown tool is never executed: the model gets a short validation error and one **corrective turn** within its step limit, and a second invalid reply in a row fails the turn.
- <a id="tool-call-4"></a>**tool-call-4** The corrective-turn budget is one per run of invalid replies: a valid reply in between earns the next mistake its own corrective turn.
- <a id="llm-call-1"></a>**llm-call-1** With `streaming = false` a provider is called for complete responses.
- <a id="llm-call-2"></a>**llm-call-2** vante retries at most twice, only on clearly transient failures: rate limiting (429), an overloaded server (503) or a connection that couldn't be established.
- <a id="llm-call-3"></a>**llm-call-3** vante waits as a `Retry-After` asks, up to 30 seconds, and fails at once if asked to wait longer.
- <a id="llm-call-4"></a>**llm-call-4** vante never retries after the response has started, after an ambiguous timeout or by replaying a failed stream without streaming, and the SDK's own retries are off.
- <a id="llm-call-5"></a>**llm-call-5** A context-limit error is shown with advice on what to change.

### Usage and concurrency

- <a id="usage-1"></a>**usage-1** Record each LLM call's configured and reported models, endpoint, input and output tokens, role, investigation and optional lead.
- <a id="usage-2"></a>**usage-2** Missing counts remain unknown. Mark partial totals in cumulative usage views.
- <a id="usage-3"></a>**usage-3** Gateways, providers and external API services handle billing and financial limits ([ADR-0030](adr/0030-token-usage-and-external-billing.md)).
- <a id="concurrency-1"></a>**concurrency-1** Concurrency caps: 3 parallel specialists and 4 parallel containers by default.

### Telemetry (ADR-0010)

- <a id="telemetry-1"></a>**telemetry-1** LangSmith/LangChain tracing is forced off at process start unless it is explicitly enabled in vante's own config (`tracing.langsmith`), whatever the `LANGCHAIN_*`/`LANGSMITH_*` environment variables say.
- <a id="telemetry-2"></a>**telemetry-2** vante sends no telemetry of its own.
- <a id="telemetry-3"></a>**telemetry-3** Observability comes from local logs or an optional self-hosted tracing backend.

## 5. Adapters and tool execution

### One contract, two kinds (ADR-0002, ADR-0016)

- <a id="contract-1"></a>**contract-1** Every adapter returns **JSONL in vante's entity/relation/evidence schema**. vante validates it, enforces the provenance rule, merges and stores it.
- <a id="contract-2"></a>**contract-2** Agents never read raw tool output; they get a summary and query the store.
- <a id="contract-3"></a>**contract-3** The stream starts with a header carrying the `contract_version`, and vante rejects a major version it doesn't support.
- <a id="contract-4"></a>**contract-4** New entities are referenced by batch-local refs, input entities by their vante IDs.
- <a id="contract-5"></a>**contract-5** vante, not the adapter, writes the adapter run's evidence record (ADR-0016).
- <a id="contract-6"></a>**contract-6** Batching is part of the contract, so tiny lookups (DNS for hundreds of names) don't pay container start-up per item.
- <a id="contract-7"></a>**contract-7** **Container adapters** run external tools (user-scanner, maigret, subfinder, …) in vante-maintained images. The image contains the tool plus a small wrapper.
- <a id="contract-8"></a>**contract-8** A container adapter receives input entities as JSON on stdin, writes JSONL to stdout, and writes raw output to the mounted run directory.
- <a id="contract-9"></a>**contract-9** Parsing is deterministic and happens inside the image, so no host-side code is needed per tool.
- <a id="contract-10"></a>**contract-10** **Native adapters** query plain HTTP APIs (RDAP/WHOIS, DNS, crt.sh, GLEIF, the UK and French company registers, Shodan, XposedOrNot, Gravatar, Wayback, web search, page fetch) inside vante, under the same contract, proxy and scope rules.
- <a id="contract-11"></a>**contract-11** Native adapters yield the same records in-process and go through the same ingest path.
- <a id="contract-12"></a>**contract-12** DNS uses DNS over HTTPS so it follows the egress (ADR-0019).
- <a id="contract-13"></a>**contract-13** A native adapter may also derive its records from its input alone, as `email-domain` does, and then sends no network traffic at all (see [Egress](#egress-adr-0021)).

The manifest:

- <a id="manifest-1"></a>**manifest-1** Each adapter has a **manifest**: accepted and produced entity types, passive/active, snapshot attributes (ADR-0039), required API keys, batch support, timeout, whether it can run behind a proxy, whether it sends network traffic at all (native adapters only), and optionally the source's terms of use (shown by `vante tools info`, gating nothing).
- <a id="manifest-2"></a>**manifest-2** A container adapter's manifest adds the image, the resource limits and the config settings it receives.
- <a id="manifest-3"></a>**manifest-3** A container adapter's manifest is `adapters/<name>/manifest.toml`, shipped in the wheel; its version comes from the image tag (ADR-0020).
- <a id="manifest-4"></a>**manifest-4** One registry and one `run_adapter` serve both kinds.

### Containers (ADR-0009, ADR-0013, ADR-0020)

Runtime and run:

- <a id="container-1"></a>**container-1** **Containers only** for external tools. The analyst never installs user-scanner, maigret and so on; the only prerequisite is a container runtime (Docker Desktop, OrbStack, Colima or Podman).
- <a id="container-2"></a>**container-2** Remote Docker contexts and rootless Docker aren't supported yet.
- <a id="container-3"></a>**container-3** vante calls the **`docker` CLI** (the global-only `container.cli` can name another, for example `podman`), which uses the analyst's Docker context.
- <a id="container-4"></a>**container-4** The exact command is logged with the evidence, with only the run directory, the UID and GID, and the egress network replaced by placeholders.
- <a id="container-5"></a>**container-5** Each run is `docker run --rm -i --pull never …` with the image's digest: the container starts, does one batch of work, exits and is removed. Images stay cached.
- <a id="container-6"></a>**container-6** The container reads an `AdapterInput` (contract version, inputs and non-secret settings) on stdin and streams JSONL on stdout, capped at 64 MiB by default.
- <a id="container-7"></a>**container-7** A non-zero exit, a malformed line or going over the cap fails the run; on success stderr is kept as an artifact.
- <a id="container-8"></a>**container-8** On timeout or cancellation vante kills the container and ingests nothing.
- <a id="container-9"></a>**container-9** Everything vante starts for a run carries a `vante.run` label and a `vante.expires` lease, and the next run removes what is left past its lease (ADR-0021).
- <a id="container-10"></a>**container-10** The run directory is `<project>/artifacts/.runs/<run-id>/`, mounted at `/artifacts` and removed after ingest. It lives under the project, not the system temp directory (ADR-0020).

Images:

- <a id="image-1"></a>**image-1** **Images** are maintained by vante on a registry (`ghcr.io/<org>/vante-adapter-<tool>:<tool-version>-<tree>`).
- <a id="image-2"></a>**image-2** Adapter images are multi-arch (amd64/arm64), and their stdlib-only Python wrappers share one digest-pinned Python base; vante publishes no base image of its own.
- <a id="image-3"></a>**image-3** Each vante release pins every built-in image **by digest** in `images.lock`, and vante runs only `image@sha256:<digest>`; the digest is the trust anchor, so the host doesn't verify signatures.
- <a id="image-4"></a>**image-4** The container runner never pulls: only `vante tools pull` and `vante setup` touch the registry, and a missing image fails with a hint to run `vante tools pull`.
- <a id="image-5"></a>**image-5** Inside a session, a lead that needs an image that isn't pulled asks before pulling it, showing the download size `images.lock` records (M3, ADR-0020).
- <a id="image-6"></a>**image-6** Each evidence record stores the digest it came from.
- <a id="image-7"></a>**image-7** Each image must comply with the license of the tool it wraps; this is checked per adapter.

Wrapped tools don't affect vante's own license because they run as separate processes.

Hardening by default:

- <a id="hardening-1"></a>**hardening-1** An adapter's container runs as a non-root user (the analyst's UID and GID; vante refuses to run a container as UID 0).
- <a id="hardening-2"></a>**hardening-2** An adapter's container gets a read-only root filesystem with a size-limited `/tmp`, all capabilities dropped and `no-new-privileges`.
- <a id="hardening-3"></a>**hardening-3** Only the run directory is mounted (never `$HOME`, never the Docker socket).
- <a id="hardening-4"></a>**hardening-4** Pids/memory/CPU/timeout limits come from the manifest. The limits, the size of `/tmp` included, can be overridden in config, per adapter too.
- <a id="hardening-5"></a>**hardening-5** The hardening flags can't be overridden in config, and the global `container.extra_args` only accepts flags that can't weaken them.
- <a id="hardening-6"></a>**hardening-6** Hardening exceptions must be declared in the manifest and are shown by `vante doctor` and `vante tools info`.

Graceful degradation:

- <a id="doctor-1"></a>**doctor-1** `vante doctor` reports which adapters can run, and which specialists are enabled or disabled and why.
- <a id="doctor-2"></a>**doctor-2** `vante doctor` reports the configured providers, role models and where each provider key comes from, never the key. A missing `lead` model or key is a warning pointing at `vante setup`, since adapters and the `dev` commands run without one.
- <a id="doctor-3"></a>**doctor-3** `vante doctor` reports all this without contacting a provider. Only `--test-llm` sends a GET to the `/models` of each trusted or approved provider in use, reports any other as needing approval, and never sends an inference request.
- <a id="doctor-4"></a>**doctor-4** `vante doctor` names missing images and unsupported Docker setups (remote contexts, rootless Docker), and cleans up containers and networks left over from earlier runs.

### v1 adapter set

| Domain | Adapters |
|---|---|
| <a id="adapter-set-1"></a>**adapter-set-1** People | user-scanner (email), maigret (username), Gravatar (email, no key) |
| <a id="adapter-set-2"></a>**adapter-set-2** Infra | subfinder, DNS (batched), crt.sh, RDAP/WHOIS, Shodan InternetDB (no key) |
| <a id="adapter-set-3"></a>**adapter-set-3** Corporate | GLEIF (no key), UK Companies House (free key), the French register (no key) |
| <a id="adapter-set-4"></a>**adapter-set-4** Web | `web-search` (the analyst's SearXNG instance), `fetch-page` (live capture plus extracted text), `archive-page` (Internet Archive capture) |
| <a id="adapter-set-5"></a>**adapter-set-5** Breach metadata | XposedOrNot (no key) |

- <a id="adapter-set-6"></a>**adapter-set-6** Germany is covered by GLEIF only; OpenRegister isn't built, because it isn't confirmed that its terms allow storing results.
- <a id="adapter-set-7"></a>**adapter-set-7** Specialists that work on emails, usernames or organizations can search the web.
- <a id="adapter-set-8"></a>**adapter-set-8** Page fetch takes URLs, so result pages reach a page-reading specialist through leads (ADR-0023).
- <a id="adapter-set-9"></a>**adapter-set-9** Fetching a page on a subject host is active, and reading its archived copy is passive (ADR-0033).
- <a id="adapter-set-10"></a>**adapter-set-10** Facts an LLM extracts from page text are claims that cite the capture.

[M5](m5.md#adapters) builds the adapters the north-star scenario needs, and [M6](m6.md#adapters) adds Shodan, XposedOrNot, Gravatar and the French register, and lets the UK and French registers accept a Person.

### Egress (ADR-0021)

Profiles:

- <a id="egress-1"></a>**egress-1** Named **egress profiles** are defined in the global config: the built-in `direct` (the default) or a proxy URL, for example Tor at `socks5h://127.0.0.1:9050`.
- <a id="egress-2"></a>**egress-2** Any config layer selects a profile by name, and the project can pin a profile per adapter; the pin wins over every layer's `egress.profile` selection (ADR-0021).
- <a id="egress-3"></a>**egress-3** Proxy URLs exist only in the global config.
- <a id="egress-4"></a>**egress-4** A proxy profile fails closed: an unreachable proxy refuses the run, and there is no fallback to direct.
- <a id="egress-5"></a>**egress-5** Profile URLs may use `http`, `https` or `socks5h`, and `socks5://` is refused in favour of `socks5h`.
- <a id="egress-6"></a>**egress-6** Under `direct`, vante still refuses to run while `HTTP(S)_PROXY` or `ALL_PROXY` is set, in either case; under a proxy profile it ignores them.
- <a id="egress-7"></a>**egress-7** The evidence records the egress profile name and the proxy scheme, never the proxy's host or port.
- <a id="egress-8"></a>**egress-8** Adapters that can't run behind a proxy are refused under a proxy profile.
- <a id="egress-9"></a>**egress-9** VPN orchestration is left to the analyst.

Native adapters:

- <a id="egress-10"></a>**egress-10** Native adapters use the proxy directly.
- <a id="egress-11"></a>**egress-11** A native adapter whose manifest says it sends no network traffic, such as `email-domain`, takes the built-in egress `none` instead of an egress profile. No profile, pin or proxy variable concerns it, its HTTP client refuses every request, and the evidence records `none`.
- <a id="egress-12"></a>**egress-12** A proxy named `none` still records its scheme, for example `none (http)`.

Container adapters:

- <a id="forwarder-1"></a>**forwarder-1** A proxied container run sits on a per-run internal Docker network whose only other member is the **egress forwarder**, which relays its traffic to the proxy.
- <a id="forwarder-2"></a>**forwarder-2** The tool gets the proxy as `ADAPTER_PROXY` and no DNS of its own.
- <a id="forwarder-3"></a>**forwarder-3** A proxy at `127.0.0.1` or `localhost` is reached from the forwarder as `host.docker.internal`. With Docker Desktop, OrbStack and Colima that reaches the host's loopback.
- <a id="forwarder-4"></a>**forwarder-4** With a native Linux daemon `host.docker.internal` is the bridge's address, so a proxy bound only to loopback must also listen there, for example `SocksPort 172.17.0.1:9050` for Tor, or the run is refused.
- <a id="forwarder-5"></a>**forwarder-5** Before the tool starts, a probe from the forwarder checks that the proxy is reachable and refuses the run if it isn't.
- <a id="forwarder-6"></a>**forwarder-6** The forwarder and the network are removed however the run ends.
- <a id="forwarder-7"></a>**forwarder-7** The egress network has no gateway to the host.
- <a id="forwarder-8"></a>**forwarder-8** An `https://` profile is refused for container adapters for now.

## 6. Configuration (ADR-0014)

- <a id="config-1"></a>**config-1** Precedence, lowest to highest:

  ```
  built-in defaults < global ~/.config/vante/config.toml < project vante.toml
    < investigation vante.toml < VANTE_* env < CLI flags
  ```

- <a id="config-2"></a>**config-2** **Global:** providers (`[providers.<alias>] base_url`, `auth`, `streaming`, `allow_insecure`) and their keys (`api_key`, or the OS keychain; ADR-0028), adapter keys (`[keys] <name>`, or the OS keychain), models per role (`[models]`), the LLM egress (`llm.egress`, global only; ADR-0025), container CLI and extra arguments, egress profile definitions and the default egress selection, and the SearXNG instance for web search (`[search] url`, global only, since it can carry credentials).
- <a id="config-3"></a>**config-3** **Project:** model overrides that name the analyst's own providers (never provider definitions; ADR-0028), enabled specialists (`specialists`), the egress profile and per-adapter egress pins (`[egress.adapters]`, [egress-2](#egress-2)), the auto-approve policy (`auto_approve`), the blackboard's depth cap (`[blackboard] max_depth`), concurrency caps (`[concurrency] specialists`, `containers`).
- <a id="config-4"></a>**config-4** **Investigation:** description, seeds, model overrides, the egress profile, its own auto-approve policy and explicit investigation scope (passive by default).
- <a id="config-5"></a>**config-5** Investigation scope is set only in the investigation's `vante.toml` with `allow_active = true` (default false).
- <a id="config-6"></a>**config-6** The global config lives at `$XDG_CONFIG_HOME/vante/config.toml`, which is `~/.config/vante/config.toml` when `XDG_CONFIG_HOME` is unset.
- <a id="config-7"></a>**config-7** Environment variables are spelled `VANTE_<SECTION>__<KEY>`, with `__` between nesting levels: `dns.resolver` is `VANTE_DNS__RESOLVER`.
- <a id="config-8"></a>**config-8** Settings other than investigation scope may come from the environment, and an unknown `VANTE_*` variable is an error.
- <a id="config-9"></a>**config-9** `vante.config` is the only module that reads config files or `VANTE_*` variables.

Secrets:

- <a id="secret-1"></a>**secret-1** vante **refuses to load secrets** from project or investigation configs, so a project directory can be zipped and handed over safely.
- <a id="secret-2"></a>**secret-2** Every configured secret is also redacted from anything vante stores, logs or shows in an error, in case a tool or API echoes it back (ADR-0014).
- <a id="secret-3"></a>**secret-3** The refusal is structural: each setting is declared once with the layers that may set it, each config file is checked against a model derived from that which lists exactly the keys allowed at that layer, only the global config and `VANTE_*` may set secret fields, and unknown keys are errors.
- <a id="secret-4"></a>**secret-4** A secret or other disallowed key in a `vante.toml` stops vante with an error that names the file and the key.
- <a id="secret-5"></a>**secret-5** To redact a key held only in the OS keychain, every command except `vante --help` and `vante --version` reads each authenticated provider's and each adapter's key from the keychain at start, so on macOS even `vante ls` can raise a keychain prompt.
- <a id="secret-6"></a>**secret-6** An invalid global config stops only the commands that load it; the rest run, with the secrets vante can read from it as written still redacted (ADR-0014).

### Thinking

- <a id="thinking-1"></a>**thinking-1** Set `[thinking]` alongside `[models]` in any config layer, or use an environment override such as `VANTE_THINKING__LEAD=medium`. Each role defaults to `"off"`.

  ```toml
  [thinking]
  lead = "medium"     # chat, report turns and brief regeneration
  specialist = "low"  # also applies to a specialist’s model override
  report = "off"      # reserved for the report agent (ADR-0025)
  ```

- <a id="thinking-2"></a>**thinking-2** With `off`, vante sends no reasoning setting, so the endpoint's default applies, and shows nothing even if the endpoint returns reasoning.
- <a id="thinking-3"></a>**thinking-3** With `low`, `medium` or `high`, the Chat Completions request carries that `reasoning_effort`, and vante shows the reasoning text the endpoint returns in a `reasoning_content` or `reasoning` field, streamed or complete.
- <a id="thinking-4"></a>**thinking-4** Reasoning lives only for its model call. vante never sends it back to the provider, not even within a tool loop, and checkpoints and retained transcript entries never hold it.
- <a id="thinking-5"></a>**thinking-5** Tracing is off for a call with thinking enabled, since the trace would see the reasoning before redaction.
- <a id="thinking-6"></a>**thinking-6** Report summaries still print as one Markdown reply.

Neither the parameter nor the fields are part of every OpenAI-compatible API: whether an endpoint honours `reasoning_effort`, rejects it or ignores it, and whether it returns reasoning, depends on the endpoint and the model ([providers](providers.md#thinking)). Effort can affect cost and latency, and sets no fixed token budget.

## 7. Outputs

- <a id="output-1"></a>**output-1** **Markdown reports** are written by a report agent **only from the store**.
- <a id="output-2"></a>**output-2** Every statement in a report cites evidence or claim IDs, and confirmed facts are kept visibly separate from unconfirmed claims.
- <a id="output-3"></a>**output-3** **`vante export`** writes JSON (full graph plus evidence) and GraphML (for Gephi and similar).
- <a id="output-4"></a>**output-4** Later export formats: STIX, Maltego, PDF.

## 8. Distribution (ADR-0015)

- <a id="distribution-1"></a>**distribution-1** **PyPI** (`uv tool install vante`) for Linux, Kali and developers.
- <a id="distribution-2"></a>**distribution-2** **Homebrew** formula with a bundled Python virtualenv (`brew install vante`).
- <a id="distribution-3"></a>**distribution-3** A frozen single binary isn't built in v1.
- <a id="distribution-4"></a>**distribution-4** Python 3.12+, packaged with `uv`.

## 9. Testing

- <a id="testing-1"></a>**testing-1** **Adapters:** golden tests that check recorded raw tool output → expected JSONL, plus a CI smoke test per image.
- <a id="testing-2"></a>**testing-2** **Store and orchestration:** unit tests with a fake LLM (scripted responses).
- <a id="testing-3"></a>**testing-3** **Agent quality:** an eval suite that runs the north-star scenario against a **controlled test persona owned by the author** (throwaway email, usernames, domain) with known ground truth, measuring coverage and false merges.
- <a id="testing-4"></a>**testing-4** The eval suite runs outside pytest and CI, with the ground truth kept outside the repository ([M5](m5.md#eval)).

## 10. Planned beyond v1

- <a id="later-1"></a>**later-1** Third-party and project-local adapters and specialists ([third-party-1](#third-party-1))
- <a id="later-2"></a>**later-2** Hierarchical delegation (depth > 1; [delegation-3](#delegation-3))
- <a id="later-3"></a>**later-3** Semantic search over evidence with local embeddings ([context-6](#context-6))
- <a id="later-4"></a>**later-4** File import of starting data ([starting-data-4](#starting-data-4))
- <a id="later-5"></a>**later-5** STIX/Maltego/PDF export ([output-4](#output-4))
- <a id="later-6"></a>**later-6** GUI
- <a id="later-7"></a>**later-7** Frozen single-binary distribution ([distribution-3](#distribution-3))
