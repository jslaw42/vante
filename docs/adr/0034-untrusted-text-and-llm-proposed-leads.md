# Collected text is untrusted; leads an LLM proposes wait for the analyst

This amends ADR-0031 and the auto-approve policy it describes.

**Untrusted text.** Page text, search snippets, profile bios, registry names and every other free text an adapter returns are written by people vante doesn't know, possibly the subject. This covers artifact text, attribute values and soft entity values from adapters. A page can contain instructions aimed at the model that reads it, the prompt injection described in OWASP's guidance on LLM applications. Prompts present untrusted text delimited and labelled as data, never as instructions. Labelling reduces the risk but is no boundary, so the boundary is set by what such text can cause.

**What untrusted text can cause.** A specialist that reads it can propose claims, which only the analyst decides (ADR-0003). It can run its own allowlisted adapters only on its lead's subjects (ADR-0023). It can't approve leads, change scope or reach other entities. Its report reaches the lead agent, and the lead agent proposes leads. These leads now **always wait for the analyst, under every auto-approve policy**. The policy applies to blackboard proposals only, which follow a fixed rule without an LLM. A hostile page can therefore suggest work but never start it.

Once untrusted text reaches the lead agent's conversation, the checkpoint keeps it for the rest of the investigation. Tracking which turns are tainted would mark nearly all of them, so the rule doesn't try.

## Considered Options

- Taint tracking per turn: precise in theory, but the persisted conversation taints every later turn. The result matches the simple rule while being harder to explain and audit.
- Withhold the policy only after a page-reading lead: snippets, bios and registry names carry the same risk.
- An injection classifier: probabilistic, not a boundary.
- A quarantined model that may only extract: strong isolation, but the lead agent couldn't reason over what specialists found.
