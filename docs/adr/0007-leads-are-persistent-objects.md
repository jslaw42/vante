# Leads are persistent objects with a lifecycle

Next steps are not chat messages but stored leads (subject entity, proposed specialist or adapter, rationale, estimated cost, scope) with the lifecycle proposed → approved → running → done or dismissed. Supervised autonomy happens here: an auto-approve policy lets routine passive work through, and everything else waits for the analyst. Because leads persist, an investigation can be quit and resumed, and running leads that are interrupted go back to *approved*.

## Amendment (2026-12-17): subject sets and a failed state

A lead has one or more subject entities, and its lifecycle gains *failed* (ADR-0023). A lead always names a specialist: the lead dispatcher starts only specialists (ADR-0022), and an analyst who wants a single adapter run uses `vante dev run`.

## Superseded in part (2026-12-20)

Financial provisions superseded by [ADR-0030](0030-token-usage-and-external-billing.md).
