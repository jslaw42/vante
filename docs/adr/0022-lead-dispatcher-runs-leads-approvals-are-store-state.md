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

## Amendment (2026-12-17): specialists don't propose, and how turns end

**Specialists don't propose leads.** A specialist runs adapters on its lead's subjects, queries the store and ends with `finish(report)`; it has no `propose_lead`. The blackboard already proposes from everything a lead found (ADR-0023), so a specialist proposing too would duplicate it. A specialist that sees a worthwhile next step says so in its report, and the lead agent, which keeps `propose_lead`, decides. Leads are proposed by the lead agent, the blackboard and the analyst.

**Finishing a lead is one transaction:** the lead's state, its report or error, the blackboard's proposals from its findings, any auto-approvals of those and every audit entry. The report turn comes after it, so it sees the new leads.

**A lead-agent turn either completes or leaves no trace in the thread.** A turn is complete when the thread ends with an answer from the model that calls no tools. Before every turn, chat or report, the lead agent checks that the thread's latest checkpoint is complete. If it isn't, because Ctrl-C cancelled a turn or vante died during one, the thread continues from the newest checkpoint that is, and the incomplete steps stay behind as a branch nothing reads. If no checkpoint is complete, the thread is deleted and starts fresh. One rule covers cancellation and crashes alike, and nothing has to be recorded before a turn. The analyst's message from a discarded turn stays in the prompt history to send again; leads the turn already proposed stay in the store with their audit entries, since the store is the record. Rejected: answering the dangling tool calls with placeholder results, which keeps half a turn in the conversation; and restoring a checkpoint recorded before each turn, which a crash would skip.

**A report turn's results land only when it completes.** The new brief, its audit entry and `reported_at` on every delivered lead are written to `vante.db` after the turn's last checkpoint, in one transaction. A turn that doesn't complete changes nothing in `vante.db`, and its reports are delivered again. A crash between the two writes delivers the reports a second time, which the thread then shows twice; that is accepted.

**Specialist threads.** A lead that was interrupted (*running* back to *approved*) resumes its `lead-l<n>` thread from the newest checkpoint in which every tool call has its result, keeping the work and tokens already spent. A *failed* lead that is approved again starts a fresh thread: continuing would meet the same step limit or dead end, and what the earlier attempt found is in the store.

## Superseded in part (2026-12-20)

Financial provisions superseded by [ADR-0030](0030-token-usage-and-external-billing.md).
