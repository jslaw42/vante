# Confirming a claim does not start work

Claims are shared across the project; seeds and leads belong to an investigation. Confirming an entity claim establishes a fact for every investigation. It neither adds a seed nor triggers the blackboard. Otherwise reviewing a claim in a different investigation could start paid work under that investigation's auto-approve policy.

A proposed entity from chat is an ordinary entity claim backed by the analyst's input, not a second review queue. Only the analyst can confirm it. To use the fact as a starting point, the analyst explicitly adds a seed.

## Amendment to ADR-0023

For seeds, the trigger is a **new seed in the investigation**, even if the entity was already known to the project. Apply this to both investigation creation and the session. Repeating a seed does nothing, and the existing specialist and subject set duplicate rule still applies. Adapter runs keep their existing project-wide new-entity rule. Otherwise a confirmed entity could never trigger a proposal through seeding because it would already exist.
