"""Ingest: one adapter run's contract records into the store, all or nothing (ADR-0016).

This is the one place adapter output enters the knowledge base, so the
provenance rule (ADR-0003) is enforced here and nowhere else. Every record is
read and checked before anything is written; then the whole adapter run is
written in one store transaction, and every entity, relation and claim from
it rests on one adapter run evidence record that vante builds itself.

The rules, in the order the records meet them:

- The first record is the only header. Its contract version has vante's
  major (ADR-0016), and it names the manifest's adapter and version.
- An entity record's ref is unique in the run, whether it is a fact or a
  claimed entity, and its type is one the manifest produces.
- A snapshot attribute is written only by the adapter whose manifest names it,
  and only as a fact (ADR-0039).
- A relation endpoint is a ref defined anywhere in the run, earlier or later,
  or the vante ID of one of the run's input entities. Any other vante ID is
  refused, so an adapter can't write onto arbitrary entities in the project.
  A fact relation can't point to a claimed entity: a fact can't rest on a
  claim. The relation's entity types must be allowed for its type, as a
  claim for a claimed relation.
- An artifact's file is under the artifact directory, also after following
  symlinks, and its SHA-256 is the declared one.

Artifacts vante captured itself, such as a container adapter's stderr, come
with the run metadata (`RunnerArtifact`). No record declares them, so they are
stored as they are and listed on the evidence after the adapter's own.

A hard identifier that is already known is upserted onto the known entity,
which is the automatic merge of ADR-0008 and ADR-0017.
"""

from vante.ingest._ingest import ingest
from vante.ingest._run import (
    AdapterRunMetadata,
    AdapterRunSummary,
    AfterIngest,
    IngestError,
    RunnerArtifact,
)

__all__ = [
    "AdapterRunMetadata",
    "AdapterRunSummary",
    "AfterIngest",
    "IngestError",
    "RunnerArtifact",
    "ingest",
]
