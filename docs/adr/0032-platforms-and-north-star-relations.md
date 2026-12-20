# Platforms are entities; the vocabulary grows for the north-star pivots

This amends ADR-0017. The vocabulary stays closed and defined once in the schema code. Only vante extends it (ADR-0011).

**A sign-up without an account ID is a link to a Platform.** holehe reports that an email is registered on a platform but not which account. maigret reports that a handle exists on a platform, usually without the platform's account ID. An Account needs that stable ID, so neither fits. A new hard type, `platform`, names the service the way an Account's platform part does (`github`, `mastodon.social`). `has_account_on` links an Email, Phone or Username to it. The relation states what the source observed: the platform has an account tied to that identifier. It says nothing about who runs it. When a source exposes the account ID, the Account is recorded as well, and a Person `owns` it only through a claim.

**One alias table names platforms.** Tools name services differently (`Twitter`, `x`, `twitter.com`). Ingest maps Platform values and Account platform parts through one table in the schema code. Without that, the same service would split across two hard identifiers that ADR-0017 forbids merging by claim. A name missing from the table is normalized like an Account's platform part and kept.

**The relations the north-star needs:**

- `in_domain`: Email → Domain, the address's domain part. It is how an email pivots to infrastructure.
- `covers`: Certificate → Domain, a name in the certificate's subject or SANs.
- `in_netblock`: IP → Netblock, the registry allocation holding the address.
- `officer_of`: Person or Organization → Organization, a registered director, secretary or similar role. `employed_by` would claim employment that a registry doesn't show.

Adding types and relations is additive, so the adapter contract moves to 1.2. Platforms have no specialist and receive no leads. A platform shared by many emails is expected, and agent tools already page large neighbourhoods.

## Considered Options

- Registered platforms as attributes on the Email: no schema change, but graph queries, exports and the lead agent can't see them.
- An Account keyed by handle or by the email when the ID is unknown: a renamed handle would split one account in two, and ADR-0017 forbids merging Accounts by claim.
- Platforms as Domain entities (`github.com`): the blackboard would propose infrastructure leads on every service an email was found on.

## Amendment (2026-12-20) — Platform names never change

A platform's name is vante's own identifier, fixed when it first ships, for example `twitter`. When a service renames itself, the new name becomes an alias of the existing identifier, and the current brand name goes into a `display_name` attribute. Renaming the identifier would split one service into two hard identifiers and require a migration of every store. The alias table is append-only.
