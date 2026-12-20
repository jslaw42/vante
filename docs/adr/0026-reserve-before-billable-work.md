# Reserve against both budgets before billable work

Three specialists can each see $0.05 left and each start a $0.04 call. Charging only after a response would let them spend $0.12. Instead, the store admits one operation at a time in a short transaction. The calls themselves still run concurrently.

**One reservation, two checks.** Before dispatch, reserve an upper bound on one attempt's cost if it fits both the investigation's and, where applicable, the lead's available budget. Count the same amount against both, not twice against the investigation. A lead's estimated cost is a forecast for approval, never permission to spend. Missing prices or bounds block billable work under a cap. A cap applies to costs at vante's recorded rates, not to an external invoice it cannot observe.

**The store owns spend.** Record the operation ID, investigation, optional lead, cost category, quantities and applicable prices in the project store, not checkpoints. Settle once against observed usage and release the difference in one transaction. Duplicate delivery cannot charge twice. An actual charge above the bound is recorded in full and stops further billable work pending review; never truncate it to make the budget appear intact.

**A crash is not a refund.** Commit a dispatch marker before sending. Release unsent reservations on recovery, but keep the full amount unavailable if a dispatched attempt might have been charged. A late result or an explicit, audited reconciliation settles it. Do not retry an uncertain operation automatically. This may hold money for a call that never left the machine; automatically expiring reservations would silently authorise a second spend.

## Considered Options

- Reserve a lead's forecast at approval: a forecast can be wrong, approvals can sit unused, and chat and report turns have no lead.
- Keep reservations in the running session: losing a checkpoint or restarting vante would restore spending power without undoing provider charges.

## Superseded (2026-12-20)

Superseded by [ADR-0030](0030-token-usage-and-external-billing.md).
