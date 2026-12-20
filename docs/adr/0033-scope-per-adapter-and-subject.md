# Scope is decided per adapter and subject; fetching a subject host is active

This amends ADR-0031 and applies ADR-0001's definition: collection is active when it touches systems the subject owns. Reading a page on the subject's own web server does that, because their logs see the request. SpiderFoot, the closest comparable tool, likewise leaves its site spider out of its Passive use case. Fetching the same URL from a third party, such as a web archive, doesn't touch the subject.

**A manifest's scope can be `per-host`.** Such an adapter is active for a URL subject on a **subject host** and passive for any other. A subject host is a host that equals or falls under a Domain the project holds as a fact or a confirmed claim, or an IP the project holds. The rule errs toward active: a mail provider's host recorded as an MX target counts as a subject host too. Wrongly calling a fetch active costs one approval. Wrongly calling it passive breaks the analyst's stated scope.

**Scope is a property of an adapter on a subject.** A lead's scope is the widest over the adapter–subject pairs on its effective allowlist. In an investigation without active scope, pairs that would be active are left off the lead's effective allowlist. Previously such a lead was classified active as a whole and refused. A subject left with no adapter stays out of the lead, and the proposal shows why. So a `page-reader` lead on a subject host's URL in a passive investigation reads the archived copy only. ADR-0031 otherwise stands: vante rechecks at dispatch, and a lead whose scope has widened since approval, because the analyst enabled active scope or because the URL's host has since become a subject host, is held for review.

**Redirects keep the classification.** A run classified passive receives the project's subject hosts and refuses a redirect into one, reporting it instead of following it.

## Considered Options

- Treat every page fetch as passive, as ordinary browsing: simple, but against ADR-0001's own definition and against the analyst's choice of passive scope.
- Treat every page fetch as active: a passive investigation could never read third-party pages such as news articles or profiles, though reading them touches nothing the subject owns.
- Ask the analyst to mark subject hosts: accurate, but one more chore. A forgotten mark would silently make the fetch passive.
