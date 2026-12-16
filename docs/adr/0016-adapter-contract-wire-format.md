# The adapter contract is versioned JSONL generated from Pydantic models

The adapter contract (ADR-0002) is defined by Pydantic models in `src/vante/schema/`, and a JSON Schema generated from them is committed next to them, so container wrappers can be checked against it whatever language they're written in. Every adapter run's output starts with a header record that carries `contract_version` (`MAJOR.MINOR`) plus the adapter's name and version. vante rejects a major version it doesn't support before ingesting anything: images are pinned per release, but `vante tools update` can move them, and a mismatch has to fail loudly instead of corrupting the knowledge base. Records refer to new entities in the same run through batch-local `ref`s and to input entities through their vante IDs, because an adapter can't know database IDs or whether an entity already exists. The adapter declares the artifacts it wrote, and vante builds the adapter run's evidence record itself, since only vante knows the egress, the image digest and the exact command.

Native adapters yield the same records in-process instead of serializing them to JSONL. Both kinds go through one ingest path, so validation and the provenance rule (ADR-0003) are enforced in exactly one place.

## Considered Options

- A hand-written JSON Schema with generated Python types: two sources of truth to keep in step, and Pydantic is already a LangChain dependency.
- A contract version only in the adapter manifest: a manifest can disagree with the image it describes, and the stream itself can't.
