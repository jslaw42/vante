# Lead agent + declarative specialists + blackboard proposals

A single lead agent talks with the analyst, keeps the brief and delegates; it never calls collection adapters. Specialists are declared in files (prompt, accepted entity types, adapter allowlist). Whenever an entity of a type a specialist accepts appears in the knowledge base, that specialist may propose a lead by a cheap rule. This gives the thoroughness of event-driven modules without their combinatorial explosion, and the predictability of fixed roles without relying on the lead agent to remember every tool. Delegation is one general spawn primitive, capped at depth 1 in v1, so a hierarchical topology (lead → domain managers → workers) can come later without a redesign.

## Considered Options

A single agent with all tools; generic workers given ad-hoc tool subsets; SpiderFoot-style deterministic module chains; a hierarchical topology right away.

## Amendment (2026-12-17): how this is carried out

The spawn primitive is proposing a lead, and only the lead dispatcher runs leads (ADR-0022). Leads have subject sets, and the blackboard groups and caps its proposals (ADR-0023). The specialist file format is ADR-0024.
