# The package is divided into areas that import only downwards

Most of vante's modules sit side by side in `src/vante`, several of them over a thousand lines long, and nothing says which may use which. Splitting them one by one would let every split invent its own structure. So each module belongs to an **area**, the areas are stacked in layers, and a test checks the imports against them.

**An area is one import path.** The area `store` is `vante.store` and everything below it. Some areas also own modules that still sit beside them at the top level, such as `vante.panel` for `session`; `LAYERS` in `tests/test_package_layout.py` lists them. A new module goes into its area's package, never to the top level.

**Imports point down.** A module may import its own area and any area in a lower layer, but not another area in its own layer. The table lists the layers from the top.

| Layer | Area | What belongs in it |
| --- | --- | --- |
| 13 | `cli` | Commands: parse arguments, call other areas, print |
| 12 | `session` | The interactive session: turn loop, commands, questions, display |
| 12 | `setup` | Preparing and diagnosing a machine |
| 11 | `agents` | The lead agent, specialists, dispatcher and checkpoints, and the tools object they reach domain data through |
| 10 | `llm` | The chat model factory and tracing |
| 10 | `runner` | One adapter run, from egress to ingest |
| 9 | `project` | A project on disk: lock, recovery, creation, seeds |
| 8 | `leads` | Lead scope, proposals and the analyst's decisions on leads |
| 7 | `specialists` | Specialist definitions and what they can run here |
| 6 | `container_runner` | Containers and the images they run |
| 5 | `claims` | Reviewing and deciding claims |
| 5 | `progress` | What running jobs report about themselves |
| 4 | `adapters` | The adapter protocol, native adapters, manifests, the registry |
| 4 | `export` | Stored data as output: serialization, exports, usage totals |
| 4 | `providers` | Provider approvals, transport and summaries, without LangChain |
| 3 | `egress` | Routes and the HTTP transport that takes them |
| 3 | `error_log` | The error log file: its place, permissions and size |
| 3 | `keys` | API keys from config and keychain |
| 3 | `store` | The knowledge base: all SQL, models, artifacts |
| 2 | `redaction` | Removing secrets from text, bytes, logs and errors |
| 1 | `config` | Settings, their layers and paths |
| 1 | `schema` | Entity and relation vocabulary, IDs, the adapter contract |
| 0 | `errors` | `VanteError`, the base class of errors meant for the analyst. The errors themselves live in their own areas |

`vante` itself holds only `__version__`, which everything may import.

Three more rules:

- **Private modules:** a module whose name starts with `_` is imported only within its area.
- **Terminal libraries:** only `session` and `cli` import Rich, Textual, prompt_toolkit or Typer. Everything below them runs and is tested without a terminal.
- **The framework seam of ADR-0005 stands.** Only `vante.agents`, `vante.llm` and `vante.telemetry` import LangChain or LangGraph. `agent_tools` belongs to the `agents` area but stays outside its package, because it must not import them. `telemetry` belongs to `llm` but stays at `vante.telemetry` for good: `cli` imports it at startup to switch tracing off before anything loads LangChain (ADR-0010). `cli` imports the packages `agents`, `llm` and `session` only inside functions.

`claims` sits below `leads`, so confirming a claim can't start work (ADR-0027). `llm` sits above the domain areas, so only the agents and what builds on them reach a chat model.

## Where the planned splits go

A split turns the module into a package with the same import path. Its `__init__` is the interface: it exports what other areas use. Modules behind it that no other area needs start with `_`. They import each other directly, not through `__init__`. The names below are the target; a split may divide a listed module further, but not move its responsibility to another area.

| Split | Target |
| --- | --- |
| Lead and claim decisions (#284) | `leads/decisions.py` for approving, dismissing and running, `claims/decisions.py` for confirming and rejecting. Each decision takes the store, writes its change and audit entry in one transaction, and returns a result. The session then starts the lead through the dispatcher. Cancelling stays in the dispatcher, which owns the running task and returns the lead to approved: it writes that change and the analyst's audit entry in one transaction, or only the entry if the lead was still queued. |
| Session (#285) | `session/`: `_commands.py`, `_turns.py` (turn loop and queue), `_questions.py`, `_rendering.py`. `__init__` exports `run_session` with the `SessionHost` that drives it, and `Session` for the north-star eval; the session class only coordinates. |
| Store (#287) | `store/`: `_investigations.py` (with seeds), `_evidence.py`, `_entities.py` with `_relations.py` and `_merging.py`, `_claims.py` with `_claim_decisions.py`, `_leads.py` with `_lead_lifecycle.py`, `_audit.py`, `_usage.py`, each with its reads and writes. `_inputs.py` holds what claims, leads, their transitions and usage records are written from, which `Transaction` and these modules share. `_values.py` holds the conversions and small helpers they share, `_snapshot.py` the reads that span domains. Together they replace `_rows.py` and `_writes.py`. `store.py` keeps `Store`, `_transaction.py` the transaction, `_redaction.py` how it redacts what it is given (ADR-0014), and `_reads.py` the reads both offer; `_db.py` keeps connection and migrations. |
| CLI (#292) | `cli/`: one module per command group (`_inv.py`, `_ls.py`, `_tools.py`, `_providers.py`, `_dev.py`), plus modules for the top-level commands. `__init__` assembles them and exports `app`. No other command module imports `_dev.py`. |
| Config (#293) | `config/`: `_sections.py` (each section with the layers that may set it), `_loading.py` (files and environment), `_providers.py`, `_paths.py`. |
| Project (#294) | `project/`: `_layout.py` (paths, finding a project or investigation, `ProjectError`), which the others import; `_locking.py` (with recovery), `_creation.py` (projects, investigations and their config templates), `_seeds.py`. |
| Container runner (#297) | `container_runner/`: `_run.py` (one adapter run), `_hardening.py` (the flags, limits and root refusal every container gets), `_client.py` (the `ContainerCli` interface and `DockerCli`), `_daemon.py` (what the daemon says about itself), `_process.py`, `_network.py` (forwarder and probes), `_mounts.py`, `_run_directories.py`, `_cleanup.py`, `_output.py`, `_interrupts.py`. `__init__` exports the run, the client and the checks other areas use. |
| Lead dispatcher (#300) | `agents/dispatcher.py` stays and coordinates `agents/_pulls.py`, `agents/_holds.py` (scope and provider checks) and `agents/_lead_run.py` (the lifecycle of one lead). It stays in `agents` because it runs specialists and their checkpoint threads. Lead state stays in the store (ADR-0005, ADR-0022). |
| Agent tools (#306) | `agent_tools/`: `_tools.py` (`AgentTools`, one method per query), `_requests.py` (reading and refusing what the agent asks for), `_answers.py` (how stored records are described), `_paging.py` (pages of a list and the notes about the rest). It stays outside `agents/`, because it must not import LangChain. |
| Redaction (#301) | `redaction/`: `_matching.py` (one algorithm for text and bytes), `_spelling.py` (how a secret can be escaped or encoded), `_redactor.py` (`Redactor`, the secrets and what they are redacted from), `_urls.py` (`redact_url`), `_hooks.py` (logging, warnings and uncaught errors), `_exceptions.py`, `_process.py` (the owner of the process-wide redactor). `_process` installs the hooks and passes them a function that returns the current redactor; the hooks never import `_process`. |
| Bottom panel (#306) | `panel/`: `_app.py` (the Textual app and the loops that read input, answers and searches), `_input_line.py` (drawing the input), `_editing.py` (line-editing keys), `_footer.py`, `_tab_selection.py` (which agent tab is open), `_run.py` (running a session in the app). |
| Transcript (#306) | `transcript/`: `_transcripts.py` (the `Transcript` interface and `Transcripts`), `_view.py` (on screen), `_saved.py` (in the file), `_search.py`, `_entries.py` (entries that lay themselves out at each width), `_reply.py` (streamed replies), `_header.py`. |
| rdap adapter (#306) | `adapters/rdap/`: `_adapter.py` (the run and one lookup), `_requests.py` (one request and its redirects), `_bootstrap.py` (IANA's bootstrap files and their cache), `_answers.py` (what a server answers), `_records.py` (the contract records built from it). |
| Entities (#306) | `schema/entities/`: `_types.py` (the entity types), `_hard_identifiers.py` (one normalizer per hard type), `_registry_identifiers.py` (one rule per scheme, ADR-0035), `_entity.py` (`Entity`). |
| Ingest (#306) | `ingest/`: `_ingest.py` (one ingest from the first record to the commit), `_records.py` (each record checked as it arrives), `_relations.py` and `_artifacts.py` (what is checked once all are there), `_writing.py` (the transaction), `_run.py` (what ingest takes and returns). |
| Doctor (#306) | `doctor/`: `_diagnosis.py` runs the groups of checks in order, one module each: `_runtime.py`, `_images.py`, `_leftovers.py`, `_mount.py`, `_egress.py`, `_adapters.py`, `_specialists.py`, `_llm.py`. `_checks.py` and `_report.py` hold what they return, `_surroundings.py` the machine and config they run against. It stays at `vante.doctor`, in the `setup` area. |
| Setup (#306) | `setup/`: `_run.py` (one run of setup), `_images.py` and `_llm.py` (the two steps), `_questions.py`, `_global_config.py` (writing the provider and lead model), `_prompter.py`. |

## How import paths change

- **Splits keep the path.** `from vante.config import Config` works before and after, so open branches keep working.
- **No mass move.** A top-level module moves into its area's package only in a change that rewrites it anyway. Until then the layout lists it under its area.
- **A name that changes area** takes all its callers along in the same PR. The old module re-exports it only while an open PR still uses the old path, and #306 removes what is left. Re-exports follow the import rules too.
- **Check open PRs first.** Before splitting a file, look for open PRs that change it. They merge first, or the later PR rebases.
- **Tests that replace a name** must do it in the module that looks the name up. Replacing it on a package's `__init__` doesn't reach the modules behind it. The PR that splits a module updates those tests.

## How the rules are checked

`tests/test_package_layout.py` holds the layers as data and parses every file in `src/vante`, including imports inside functions, `TYPE_CHECKING` blocks and `import_module` calls with a fixed name. It fails on an import the rules forbid and on a module without an area, without exceptions. It doesn't follow attributes, so use `from vante.x import y` instead of `import vante.x`, which it rejects. Review covers the rest: that modules skip their own package's `__init__` and that only `cli/__init__` imports `_dev.py`.

## Considered Options

- Group the areas into a few directories such as `core/` and `ui/`: fewer names at the top level, but every import path changes at once and breaks every open branch.
- List the allowed imports for each pair of areas: stricter, but every new edge needs a change to the list, and parallel PRs would collide there. Layers already rule out cycles between areas.
- import-linter: a new dependency and a second way to check imports, when the test for ADR-0005 already parses them.
- Rules in the ADR only: nothing would stop the next import in the wrong direction.
