# LangGraph owns execution state; the vante store owns domain truth

Agents run on LangGraph, chosen for checkpointing/resume, `interrupt()` for human approval, and subgraphs (which fit a future hierarchical topology). LangGraph state holds only execution concerns: agent loops, conversation history, interrupts and checkpoints (stored in the project's SQLite). Entities, evidence, claims and leads are read and written only through vante tools against the vante store, never kept in graph state. That way the knowledge base isn't tied to LangGraph's internals, and a lost checkpoint loses a conversation, never findings.

## Considered Options

pydantic-ai (lighter, typed), LiteLLM plus a custom loop, OpenAI Agents SDK, and Claude Agent SDK (Claude-only, needs the Claude Code runtime). LangGraph was chosen for its interrupt and checkpoint model.

## Amendment (2026-12-17): the seam, threads and the brief

Only `vante.agents`, `vante.llm` and `vante.telemetry` import LangChain or LangGraph, and a test enforces it. Agents reach domain data only through a tools object that has no LangChain imports and is bound to one store and one investigation; `vante.agents` wraps it as LangChain tools. Chat models come from one factory (ADR-0025), and tests swap in a scripted fake model. vante adds no agent framework of its own on top of LangGraph. Lead approvals don't use `interrupt()`: they are lead state in the store (ADR-0022).

Checkpoints are stored in `checkpoints.db` (see the amendment to ADR-0004). Each investigation has one lead agent thread, which `vante open` resumes, and each lead run has its own specialist thread (`lead-l12`).

The brief is domain state: it is stored in `vante.db`, not only in a checkpoint. Each call to the lead agent sends its instructions (role, purpose, enabled specialists, brief) plus the most recent messages (40 by default). Older messages stay in the checkpoint but aren't sent; the brief is the long-term memory. If `checkpoints.db` is lost, the next session starts a fresh conversation from the stored brief.
