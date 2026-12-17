# One SQLite knowledge base per project, shared by its investigations

A project is a case workspace holding several investigations. Entities, relations, evidence and claims live at project level in a single SQLite file; seeds, leads, sessions and reports belong to an investigation. One database makes cross-investigation merging trivial (the graph is shared by construction) and keeps a project portable: zip the directory, hand it over. No database server is needed, and SQLite handles graph-style queries at OSINT scale.

## Considered Options

- One investigation = one directory = one DB: simpler, but investigations into the same subject couldn't share entities.
- Postgres or a graph database (Neo4j, Kùzu): rejected for v1. They need a server, lose portability and add nothing at this scale. A graph DB can be an export target later.

## Amendment (2026-12-17): checkpoints in their own file, and a project lock

LangGraph checkpoints live in `<project>/checkpoints.db`, next to `vante.db` and not inside it. LangGraph creates and migrates its own tables, so keeping them out of the knowledge base keeps vante's schema under vante's own migrations (ADR-0018). It also lets a project be handed over without the agent conversations, which hold everything the analyst typed: leaving `checkpoints.db` out loses conversations, never findings (ADR-0005).

Every command that writes the project (`vante open`, `vante inv new`, the `dev` commands) holds an exclusive lock on `<project>/.vante.lock`, and a second writer fails at once, naming the process that holds it. Read-only commands such as `vante export` take no lock; SQLite's write-ahead log lets them read alongside the writer. Whoever takes the lock first sets leads left *running* back to *approved*, since the lock proves nothing else is running them. Releasing the lock checkpoints both databases' write-ahead logs, so a project directory nobody has open is always a consistent copy.
