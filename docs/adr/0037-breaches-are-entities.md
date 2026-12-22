# Breaches are entities; an email is exposed in one

This amends ADR-0017. The vocabulary stays closed.

A breach source reports that an email address appears in a named breach. A new hard type, `breach`, names it, and `exposed_in` (Email → Breach) links the address to it. The relation states only that the source lists the address in that breach. It doesn't show that the owner had an account there, because breaches include spam lists and data combined from elsewhere.

**Identity.** A Breach is keyed by the source's own name for it, lowercased, such as `adobe` or `doordash-2026`. As with platforms (ADR-0032), a name never changes once it has shipped. A second breach source would map its names to these through an append-only alias table, so one breach doesn't split into two hard identifiers.

**What is stored.** The breach's date, domain, size and the kinds of data exposed. vante never requests or stores leaked records, passwords included.

Breaches have no specialist and receive no leads.

## Considered Options

- A list of breaches in the email's attributes: graph queries, exports and the lead agent can't see them, the reason ADR-0032 made platforms entities.
- `has_account_on` to the breached service: claims an account the breach doesn't prove.
