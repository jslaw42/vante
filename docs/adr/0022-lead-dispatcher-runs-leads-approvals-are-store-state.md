# A deterministic lead dispatcher runs leads; approvals are lead state in the store

This records how ADR-0006 and ADR-0007 are carried out on LangGraph (ADR-0005).

**The lead dispatcher** is plain code with no LLM, and it is the only thing that runs leads. It picks up *approved* leads, respects the concurrency caps (`concurrency.specialists`, default 3, and `concurrency.containers`, default 4) and starts each lead as a job: the lead's specialist runs as a LangGraph subgraph on the lead's subjects. When the job ends, the dispatcher marks the lead *done* with the specialist's report or *failed* with the error.

**Spawning is proposing.** ADR-0006's general spawn primitive is `propose_lead`. The lead agent, a specialist, the blackboard and the analyst (`/run`) all create leads the same way, and every lead goes through the same auto-approve policy and then the analyst. No LLM can start work that skips approval, because no LLM can start work at all: only the dispatcher can, and it starts only approved leads.

**Approvals are lead state, not LangGraph interrupts.** `/approve` moves a lead to *approved* in the store. LangGraph's `interrupt()` is not used for lead approvals; it stays available for pausing an agent mid-run, such as M4's "budget exhausted, ask the analyst". An approval therefore survives a lost checkpoint, and the backlog the analyst sees is the one the dispatcher works from.

**Report turns.** A specialist ends by calling `finish(report)`, and the report is stored on its lead. When no chat turn is running, the session then starts a report turn: the lead agent reads every report it hasn't seen yet, regenerates the brief, may propose leads and prints a short summary for the analyst. During a chat turn the report turn waits until that turn ends. Reports not yet delivered when the session ends are delivered when the investigation is next opened, before the prompt.

## Considered Options

- An `interrupt()` per lead: a second approval mechanism next to the backlog, and approvals would live in checkpoints, which are allowed to be lost (ADR-0005).
- The lead agent calling specialists directly as tools: the LLM would decide what runs, and supervised autonomy (ADR-0001) would depend on the prompt.
- Delivering reports only when the analyst next types: the brief and the backlog would go stale while the analyst waits on running work.
