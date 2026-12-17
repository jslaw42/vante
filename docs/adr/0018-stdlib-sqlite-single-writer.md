# The store uses stdlib sqlite3 behind one module, with a single writer

The knowledge base is accessed with Python's stdlib `sqlite3` and hand-written SQL, and the schema is migrated with `PRAGMA user_version`. All SQL lives in the `Store` module; nothing else touches the connection. An ORM would add little: FTS5 virtual tables and the recursive queries behind graph tools such as `neighbors` are raw SQL in any library, and every extra dependency has to be listed as a resource in the planned Homebrew formula (ADR-0015). LangGraph's SQLite checkpointer shares the file but manages its own tables.

vante is asyncio throughout, because specialists and container runs execute in parallel and must be cancellable. SQLite allows one writer at a time, so all `Store` writes go through one serialized writer instead of competing for the lock. LangGraph's checkpointer writes its own tables through its own connection; the database runs in WAL mode with a busy timeout, so those short checkpoint writes wait for the lock instead of failing. Keeping SQL in one module is what makes the single writer and the provenance rule (ADR-0003) enforceable.

## Considered Options

- SQLAlchemy Core with Alembic, or SQLModel: heavier, with no help for the queries that matter.
- Synchronous code with threads: cancelling running specialist and container work is harder to get right.

## Amendment (2026-12-17): the checkpointer has its own file

LangGraph's checkpointer no longer shares `vante.db`; it writes `checkpoints.db` (see the amendment to ADR-0004). The single serialized writer is then the only writer to `vante.db`.
