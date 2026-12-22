"""Evidence records: adapter runs and analyst input."""

import json
import sqlite3
from collections.abc import Sequence

from vante.redaction import Redactor
from vante.schema import IdKind, SubjectOutcomeRecord, VanteId
from vante.store import _values
from vante.store.artifacts import ArtifactDirectory
from vante.store.models import (
    AdapterRun,
    AnalystInput,
    ArtifactRef,
    Evidence,
    EvidenceKind,
    EvidenceRecord,
    StoreError,
    UnknownIdError,
)


def read_evidence(conn: sqlite3.Connection, row_number: int) -> Evidence:
    return read_evidence_records(conn, [row_number])[0]


def read_evidence_records(conn: sqlite3.Connection, row_numbers: Sequence[int]) -> list[Evidence]:
    """The evidence with these IDs, in this order."""
    if not row_numbers:
        return []
    wanted = _values.id_list(row_numbers)
    rows = {
        _values.row_id(row): row
        for row in conn.execute(
            """
            SELECT evidence.*, investigations.name AS investigation
            FROM evidence JOIN investigations ON investigations.id = evidence.investigation_id
            WHERE evidence.id IN (SELECT value FROM json_each(?))
            """,
            (wanted,),
        )
    }
    for n in row_numbers:
        if n not in rows:
            raise UnknownIdError(f"no evidence {VanteId(IdKind.EVIDENCE, n)}")
    artifacts: dict[int, list[ArtifactRef]] = {n: [] for n in rows}
    for item in conn.execute(
        """
        SELECT evidence_id, sha256, media_type FROM evidence_artifacts
        WHERE evidence_id IN (SELECT value FROM json_each(?)) ORDER BY evidence_id, position
        """,
        (wanted,),
    ):
        artifacts[_values.row_id(item, "evidence_id")].append(
            ArtifactRef(item["sha256"], item["media_type"])
        )
    return [_evidence_from_row(rows[n], tuple(artifacts[n])) for n in row_numbers]


def _evidence_from_row(row: sqlite3.Row, artifacts: tuple[ArtifactRef, ...]) -> Evidence:
    record: EvidenceRecord
    if row["kind"] == "analyst_input":
        record = AnalystInput(row["investigation"], row["description"])
    else:
        record = AdapterRun(
            investigation=row["investigation"],
            adapter=row["adapter"],
            adapter_version=row["adapter_version"],
            contract_version=row["contract_version"],
            image_digest=row["image_digest"],
            command=row["command"],
            started_at=_values.from_text(row["started_at"]),
            ended_at=_values.from_text(row["ended_at"]),
            egress=row["egress"],
            endpoint=row["endpoint"],
            exit_status=row["exit_status"],
            outcomes=tuple(
                SubjectOutcomeRecord.model_validate(o) for o in json.loads(row["outcomes"])
            ),
            subjects=tuple(VanteId.parse(s) for s in json.loads(row["subjects"])),
            artifacts=artifacts,
        )
    return Evidence(
        id=VanteId(IdKind.EVIDENCE, row["id"]),
        recorded_at=_values.from_text(row["recorded_at"]),
        record=record,
    )


def list_evidence(
    conn: sqlite3.Connection,
    *,
    investigation: str | None = None,
    kind: EvidenceKind | None = None,
    limit: int | None = None,
) -> list[Evidence]:
    if limit is not None:
        _values.check_positive("limit", limit)
    clauses: list[str] = []
    params: list[object] = []
    if investigation is not None:
        clauses.append("investigation_id = ?")
        params.append(_values.investigation_number(conn, investigation))
    if kind is not None:
        clauses.append("kind = ?")
        params.append(EvidenceKind(kind).value)
    sql = "SELECT id FROM evidence"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    return read_evidence_records(conn, [_values.row_id(row) for row in rows])


def require_evidence(conn: sqlite3.Connection, evidence: Sequence[VanteId]) -> list[int]:
    """The row numbers of the evidence, in order without repeats. There must be some."""
    if not evidence:
        raise StoreError("knowledge must rest on at least one piece of evidence (ADR-0003)")
    return list(dict.fromkeys(_evidence_number(conn, e) for e in evidence))


def _evidence_number(conn: sqlite3.Connection, evidence: VanteId) -> int:
    row_number = _values.number(evidence, IdKind.EVIDENCE)
    if conn.execute("SELECT 1 FROM evidence WHERE id = ?", (row_number,)).fetchone() is None:
        raise UnknownIdError(f"no evidence {evidence}")
    return row_number


def record_evidence(
    conn: sqlite3.Connection,
    artifacts: ArtifactDirectory,
    record: EvidenceRecord,
    redactor: Redactor,
) -> VanteId:
    investigation = _values.investigation_number(conn, record.investigation)
    recorded_at = _values.to_text(_values.now())
    match record:
        case AdapterRun():
            cursor = _insert_adapter_run(
                conn, artifacts, record, investigation, recorded_at, redactor
            )
        case AnalystInput(description=description):
            if not description.strip():
                raise ValueError("an analyst input's description must not be blank")
            cursor = conn.execute(
                """
                INSERT INTO evidence (kind, investigation_id, recorded_at, description)
                VALUES ('analyst_input', ?, ?, ?)
                """,
                (investigation, recorded_at, redactor.redact_text(description)),
            )
    return VanteId(IdKind.EVIDENCE, _values.inserted_id(cursor))


def record_analyst_message(
    conn: sqlite3.Connection,
    artifacts: ArtifactDirectory,
    investigation: str,
    key: str,
    text: str,
    redactor: Redactor,
) -> VanteId:
    """Store a chat message as analyst input once per key; return its evidence."""
    if not key.strip():
        raise ValueError("a message key must not be blank")
    record = AnalystInput(investigation, text)
    investigation_number = _values.investigation_number(conn, investigation)
    row = conn.execute(
        """
        SELECT evidence.id, evidence.description FROM analyst_messages
        JOIN evidence ON evidence.id = analyst_messages.evidence_id
        WHERE analyst_messages.investigation_id = ? AND analyst_messages.key = ?
        """,
        (investigation_number, key),
    ).fetchone()
    if row is not None:
        if row["description"] != redactor.redact_text(text):
            raise StoreError(f"message key {key!r} already stores a different message")
        return VanteId(IdKind.EVIDENCE, row["id"])
    evidence = record_evidence(conn, artifacts, record, redactor)
    conn.execute(
        "INSERT INTO analyst_messages (investigation_id, key, evidence_id) VALUES (?, ?, ?)",
        (investigation_number, key, evidence.number),
    )
    return evidence


def _insert_adapter_run(
    conn: sqlite3.Connection,
    artifacts: ArtifactDirectory,
    run: AdapterRun,
    investigation: int,
    recorded_at: str,
    redactor: Redactor,
) -> sqlite3.Cursor:
    for name in ("adapter", "adapter_version", "contract_version", "command", "egress"):
        if not getattr(run, name).strip():
            raise ValueError(f"an adapter run's {name} must not be blank")
    if run.ended_at < run.started_at:
        raise ValueError("an adapter run can't end before it starts")
    for artifact in run.artifacts:
        artifacts.path(artifact.sha256)  # raises UnknownIdError unless it is stored
    cursor = conn.execute(
        """
        INSERT INTO evidence (
            kind, investigation_id, recorded_at, adapter, adapter_version, contract_version,
            image_digest, command, started_at, ended_at, egress, endpoint, exit_status, outcomes,
            subjects
        )
        VALUES ('adapter_run', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            investigation,
            recorded_at,
            redactor.redact_text(run.adapter),
            redactor.redact_text(run.adapter_version),
            redactor.redact_text(run.contract_version),
            redactor.redact_text(run.image_digest) if run.image_digest is not None else None,
            redactor.redact_text(run.command),
            _values.to_text(run.started_at),
            _values.to_text(run.ended_at),
            redactor.redact_text(run.egress),
            redactor.redact_text(run.endpoint) if run.endpoint is not None else None,
            run.exit_status,
            json.dumps([o.model_dump(mode="json") for o in run.outcomes]),
            json.dumps([str(subject) for subject in run.subjects]),
        ),
    )
    try:
        conn.executemany(
            """
            INSERT INTO evidence_artifacts (evidence_id, sha256, media_type, position)
            VALUES (?, ?, ?, ?)
            """,
            [
                (
                    cursor.lastrowid,
                    artifact.sha256,
                    redactor.redact_text(artifact.media_type),
                    position,
                )
                for position, artifact in enumerate(run.artifacts)
            ],
        )
    except sqlite3.IntegrityError as error:
        raise ValueError("an adapter run lists the same artifact twice") from error
    return cursor
