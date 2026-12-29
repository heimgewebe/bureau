"""Versioned StateStore observations for an independent coordinator.

A snapshot describes committed local rows. Null rows in an observation mean
absent from that view. An unavailable observation means the view is unknown.
Event pages are wake hints. Cursor continuity is scoped to the current StateStore
history. Reconcile on startup and after a gap or rewind before choosing a cursor.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import stat
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict, TypeVar

from . import __version__, legacy, state_events, task_specs
from .read_only_state import ReadOnlyStateStore
from .v2 import BASE_SCHEMA_VERSION, COORDINATED_CLAIM_ISSUED_EVENT, SCHEMA_VERSION

_MAX_EVENT_ID = (1 << 63) - 1
_TASK_ID = re.compile(r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+")
_RUN_ID = re.compile(r"BUR-RUN-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{10}")
_EVENT_TYPE = re.compile(r"[a-z][a-z0-9._-]{0,63}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TASK_STATES = {"inbox", "planned", "ready", "blocked", *legacy.TERMINAL_TASK_STATES}
_EXTERNAL_STATES = {"dispatching", "dispatch-uncertain", "running", "succeeded", "unknown"}
_NONCLAIMS = (
    "claim_or_dispatch_authority",
    "live_worker_or_lease_state",
    "live_github_or_ci_state",
    "acceptance_completion",
    "snapshot_freshness_after_read",
)
_Status = Literal["ok", "unavailable", "task_spec_missing", "cursor_gap", "cursor_rewound"]


class Source(TypedDict):
    system: Literal["bureau"]
    package_version: str
    state_schema_version: int | None


class ObservationResult(TypedDict):
    schema_version: Literal[1]
    kind: str
    source: Source
    read_only: Literal[True]
    dispatch_authorized: Literal[False]
    does_not_establish: list[str]
    status: _Status
    reason: str | None


class TaskRevision(TypedDict):
    revision: int
    spec_sha256: str
    declared_state: str | None


class TaskStatus(TypedDict):
    state: str | None
    task_sha256: str | None
    plan_sha256: str | None


class ActiveRun(TypedDict):
    run_id: str
    state: str
    attempt: int
    task_sha256: str | None
    plan_sha256: str | None
    envelope_sha256: str | None
    dispatch_request_recorded: bool
    external_binding_recorded: bool
    external_state: str | None
    latest_verification_successor_event_id: int | None


class RecordedAcceptance(TypedDict):
    status_receipt_sha256: str | None
    active_run_receipt_sha256: str | None
    latest_manual_authentication_event_id: int | None


class TaskObservation(TypedDict):
    task_id: str
    task_spec: TaskRevision | None
    task_status: TaskStatus | None
    active_run: ActiveRun | None
    next_claim_attempt: int
    recorded_acceptance: RecordedAcceptance


class CoordinationSnapshot(ObservationResult):
    task_id: str
    observation: TaskObservation | None
    operational_observation_sha256: str | None


class EventMetadata(TypedDict):
    event_id: int
    event_type: str | None
    task_id: str | None
    run_id: str | None
    created_at: str | None


class _EventWindow(TypedDict):
    through_event_id: int | None
    high_water_event_id: int | None
    first_retained_event_id: int | None
    first_missing_event_id: int | None
    next_after_event_id: int | None
    has_more: bool | None
    filtered_count: int | None
    anchor_verified: bool
    next_anchor_sha256: str | None
    events: list[EventMetadata]


class EventPage(ObservationResult, _EventWindow):
    after_event_id: int
    limit: int


class _CursorPage(_EventWindow):
    status: _Status
    reason: str | None


@dataclass(frozen=True)
class EventCursor:
    after: int = 0
    through: int | None = None
    limit: int = 50
    anchor_sha256: str | None = None

    def __post_init__(self) -> None:
        if type(self.after) is not int or not 0 <= self.after <= _MAX_EVENT_ID:
            raise ValueError("after must be a nonnegative SQLite event ID")
        if self.through is not None and (
            type(self.through) is not int or not self.after <= self.through <= _MAX_EVENT_ID
        ):
            raise ValueError("through must be a SQLite event ID at or after after")
        if type(self.limit) is not int or not 1 <= self.limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if self.anchor_sha256 is not None and (
            self.after == 0 or _matched(self.anchor_sha256, _DIGEST) is None
        ):
            raise ValueError("anchor must be a SHA-256 for a nonzero after cursor")


class _ReadFailure(Exception):
    """Fixed reason code, independent of database contents and filesystem paths."""


class _ExistingReadOnlyStateStore(ReadOnlyStateStore):
    """Read an existing file, including its live WAL, with no in-memory fallback."""

    def __init__(self, path: Path):
        self.path = path
        self.state_root = path.parent
        self.envelopes_dir = self.state_root / "envelopes"
        self.receipts_dir = self.state_root / "receipts"
        self.read_only = True

    def connect(self) -> sqlite3.Connection:
        # The URI escapes literal filenames, including '?' and '#'. Opening in
        # mode=ro also fails closed if the file disappears after the stat.
        connection = sqlite3.connect(
            f"{self.path.as_uri()}?mode=ro", uri=True, timeout=30, isolation_level=None
        )
        try:
            connection.execute("PRAGMA temp_store=MEMORY")
            return self._configure(connection, query_only=True)
        except sqlite3.Error:
            connection.close()
            raise


_ReadValue = TypeVar("_ReadValue")


def _read(
    path: Path, state_root: Path, observe: Callable[[sqlite3.Connection], _ReadValue]
) -> tuple[_ReadValue | None, str | None, int | None]:
    version = None
    try:
        database = path.expanduser().resolve()
        if database.parent != state_root.expanduser().resolve():
            raise _ReadFailure("state_path_invalid")
        if not stat.S_ISREG(database.stat().st_mode):
            raise _ReadFailure("state_path_invalid")
        with closing(_ExistingReadOnlyStateStore(database).connect()) as connection:
            connection.execute("BEGIN")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                raise _ReadFailure("database_uninitialized")
            if not BASE_SCHEMA_VERSION <= version <= SCHEMA_VERSION:
                raise _ReadFailure("schema_unsupported")
            state_events.validate_projection_schema(connection)
            return observe(connection), None, version
    except _ReadFailure as exc:
        return None, str(exc), version
    except state_events.StateEventError:
        return None, "schema_invalid", version
    except FileNotFoundError:
        return None, "database_missing", version
    except (OSError, RuntimeError, sqlite3.Error):
        return None, "database_unavailable", version


def _result(
    kind: str, version: int | None, status: _Status, reason: str | None
) -> ObservationResult:
    return {
        "schema_version": 1,
        "kind": kind,
        "source": {
            "system": "bureau",
            "package_version": __version__,
            "state_schema_version": version,
        },
        "read_only": True,
        "dispatch_authorized": False,
        "does_not_establish": list(_NONCLAIMS),
        "status": status,
        "reason": reason,
    }


def _matched(value: object, pattern: re.Pattern[str], max_length: int = 128) -> str | None:
    if isinstance(value, str) and len(value) <= max_length and pattern.fullmatch(value):
        return value
    return None


def _known_state(value: object, states: set[str]) -> str | None:
    return value if isinstance(value, str) and value in states else None


def _latest_run_event(connection: sqlite3.Connection, run_id: str, event_type: str) -> int | None:
    return connection.execute(
        "SELECT MAX(event_id) FROM events WHERE run_id=? AND event_type=? "
        "AND event_schema_version=?",
        (run_id, event_type, state_events.EVENT_SCHEMA_VERSION),
    ).fetchone()[0]


def _task_observation(connection: sqlite3.Connection, task_id: str) -> TaskObservation:
    try:
        spec = task_specs.get_current(connection, task_id)
    except (ValueError, TypeError, OverflowError) as exc:
        raise _ReadFailure("task_spec_invalid") from exc
    status = connection.execute(
        "SELECT state,task_sha256,plan_sha256,receipt_sha256 FROM task_status WHERE task_id=?",
        (task_id,),
    ).fetchone()
    # This predicate matches the native one_active_run_per_task partial index.
    runs = connection.execute(
        "SELECT run_id,state,attempt,task_sha256,plan_sha256,envelope_sha256,"
        "       COALESCE(dispatch_request_id <> '', 0) AS dispatch_request_recorded,"
        "       COALESCE(external_id <> '', 0) AS external_binding_recorded,external_state "
        "FROM runs WHERE task_id=? AND state IN ('assigned','running','verifying') LIMIT 2",
        (task_id,),
    ).fetchall()
    next_attempt = connection.execute(
        "SELECT COUNT(*) + 1 FROM runs WHERE task_id=?", (task_id,)
    ).fetchone()[0]
    acceptance: RecordedAcceptance = {
        "status_receipt_sha256": _matched(status["receipt_sha256"], _DIGEST) if status else None,
        "active_run_receipt_sha256": None,
        "latest_manual_authentication_event_id": None,
    }
    active_run = None
    if runs:
        run = runs[0]
        run_id = _matched(run["run_id"], _RUN_ID)
        attempt = run["attempt"]
        if len(runs) != 1 or run_id is None or type(attempt) is not int or attempt < 1:
            raise _ReadFailure("active_run_invalid")
        receipt = connection.execute(
            "SELECT receipt_sha256 FROM receipts WHERE run_id=?", (run_id,)
        ).fetchone()
        successors = (
            _latest_run_event(connection, run_id, event_type)
            for event_type in (
                state_events.VERIFICATION_SUCCESSOR_EVENT_TYPE,
                state_events.PR_HEAD_SUCCESSOR_EVENT_TYPE,
            )
        )
        acceptance["active_run_receipt_sha256"] = _matched(receipt[0], _DIGEST) if receipt else None
        acceptance["latest_manual_authentication_event_id"] = _latest_run_event(
            connection, run_id, state_events.MANUAL_ACCEPTANCE_AUTHENTICATION_EVENT_TYPE
        )
        active_run = {
            "run_id": run_id,
            "state": run["state"],
            "attempt": attempt,
            "task_sha256": _matched(run["task_sha256"], _DIGEST),
            "plan_sha256": _matched(run["plan_sha256"], _DIGEST),
            "envelope_sha256": _matched(run["envelope_sha256"], _DIGEST),
            "dispatch_request_recorded": bool(run["dispatch_request_recorded"]),
            "external_binding_recorded": bool(run["external_binding_recorded"]),
            "external_state": _known_state(run["external_state"], _EXTERNAL_STATES),
            "latest_verification_successor_event_id": max(
                (event for event in successors if event is not None), default=None
            ),
        }
    return {
        "task_id": task_id,
        "task_spec": {
            "revision": spec["revision"],
            "spec_sha256": spec["spec_sha256"],
            "declared_state": _known_state(spec["spec"].get("state"), _TASK_STATES),
        }
        if spec
        else None,
        "task_status": {
            "state": _known_state(status["state"], _TASK_STATES),
            "task_sha256": _matched(status["task_sha256"], _DIGEST),
            "plan_sha256": _matched(status["plan_sha256"], _DIGEST),
        }
        if status
        else None,
        "active_run": active_run,
        "next_claim_attempt": next_attempt,
        "recorded_acceptance": acceptance,
    }


def coordination_snapshot(path: Path, state_root: Path, task_id: str) -> CoordinationSnapshot:
    """Observe an exact task and its local operational state in one read transaction."""
    if _matched(task_id, _TASK_ID) is None:
        raise ValueError("task_id must be an exact Bureau task ID (at most 128 characters)")
    observation, reason, version = _read(
        path, state_root, lambda connection: _task_observation(connection, task_id)
    )
    status: _Status = "unavailable" if observation is None else "ok"
    if observation is not None and observation["task_spec"] is None:
        status, reason = "task_spec_missing", "no_current_task_spec"
    return {
        **_result("bureau.coordination_snapshot", version, status, reason),
        "task_id": task_id,
        "observation": observation,
        "operational_observation_sha256": legacy.sha256_json(observation)
        if observation is not None
        else None,
    }


# Only bounded, recognized payload shapes may contribute association metadata.
# No payload JSON, actor, activity ID, workspace, or external identifier is returned.
_EVENT_PAGE_SQL = """
WITH page AS (
    SELECT event_id,event_type,run_id,created_at,event_schema_version,
           (event_type = 'run-heartbeat' AND event_schema_version = :version
            AND run_id IS NOT NULL AND activity_id IS NULL AND payload_json = '{}') AS heartbeat,
           CASE WHEN event_type IN (:spec, :claim, :legacy, :projection, 'receipt_normalization')
                AND typeof(payload_json) = 'text'
                AND length(CAST(payload_json AS BLOB)) <= 65536
                THEN CASE WHEN json_valid(payload_json) THEN payload_json END
           END AS hint
    FROM events WHERE event_id > :after AND event_id <= :end
    ORDER BY event_id LIMIT :limit
)
SELECT e.event_id, e.event_type, e.run_id, e.created_at, r.task_id AS bound_task_id,
       CASE
           WHEN e.event_type = :spec AND e.event_schema_version = :version
                AND json_extract(e.hint, '$.task_id') = json_extract(e.hint, '$.spec.id')
               THEN json_extract(e.hint, '$.task_id')
           WHEN e.event_type = :claim AND e.event_schema_version = :version
                AND json_extract(e.hint, '$.run_id') = e.run_id
               THEN json_extract(e.hint, '$.task_id')
           WHEN e.event_type = :legacy AND e.event_schema_version = :version
                AND json_extract(e.hint, '$.kind') = 'bureau.legacy_verified_disposition'
               THEN json_extract(e.hint, '$.task_id')
           WHEN e.event_type = 'receipt_normalization' AND e.event_schema_version = 0
                AND json_extract(e.hint, '$.kind') = e.event_type
               THEN json_extract(e.hint, '$.task_id')
           WHEN e.event_type = :projection AND e.event_schema_version = :version
                AND json_extract(e.hint, '$.mode') = 'delta'
                AND json_type(e.hint, '$.changes.tasks') = 'object'
               THEN (SELECT CASE WHEN COUNT(*) = 1 THEN MIN(key) END
                     FROM (SELECT key FROM json_each(e.hint, '$.changes.tasks') LIMIT 2))
       END AS journal_task_id,
       CASE
           WHEN e.heartbeat THEN 1
           WHEN e.event_type = :projection AND e.event_schema_version = :version
                AND json_extract(e.hint, '$.mode') = 'delta'
                AND json_extract(e.hint, '$.trigger') = prior.event_type
                AND prior.event_schema_version = :version AND prior.run_id IS e.run_id
                AND ((e.run_id IS NOT NULL AND prior.event_type <> :projection)
                     OR prior.event_type = 'initiative-state-set')
               THEN 1
           ELSE 0
       END AS filtered
FROM page e LEFT JOIN runs r ON r.run_id = e.run_id
LEFT JOIN events prior ON e.event_type = :projection AND prior.event_id = e.event_id - 1
ORDER BY e.event_id
"""


def _event_metadata(row: sqlite3.Row) -> EventMetadata:
    created_at = row["created_at"]
    try:
        if (
            not isinstance(created_at, str)
            or len(created_at) > 40
            or (legacy.parse_time(created_at).utcoffset() is None)
        ):
            created_at = None
    except ValueError:
        created_at = None
    task_id = row["bound_task_id"] if row["bound_task_id"] is not None else row["journal_task_id"]
    return {
        "event_id": row["event_id"],
        "event_type": _matched(row["event_type"], _EVENT_TYPE),
        "task_id": _matched(task_id, _TASK_ID),
        "run_id": _matched(row["run_id"], _RUN_ID),
        "created_at": created_at,
    }


def _event_anchor(connection: sqlite3.Connection, event_id: int) -> str | None:
    """Bind the consumed cursor to the exact committed event, without returning payload."""
    if event_id == 0:
        return None
    row = connection.execute(
        "SELECT event_id,event_type,run_id,event_schema_version,activity_id,"
        "typeof(payload_json) AS payload_type,created_at "
        "FROM events WHERE event_id=?",
        (event_id,),
    ).fetchone()
    if row is None:
        return None
    if row["payload_type"] not in ("text", "blob"):
        raise _ReadFailure("cursor_payload_invalid")

    # Never parse opaque bytes or copy a large payload into canonical JSON.
    # Both reads belong to the same snapshot. A pre-upgrade anchor safely
    # triggers one cursor reconciliation under the existing rewind contract.
    digest = hashlib.sha256()
    block = 65536
    open_blob = getattr(connection, "blobopen", None)
    if open_blob is not None:
        with open_blob("events", "payload_json", event_id, readonly=True) as blob:
            while chunk := blob.read(block):
                digest.update(chunk)
    else:
        # Python 3.10 has no sqlite3.Blob. Offset in bytes, not codepoints.
        offset = 1
        while True:
            chunk = connection.execute(
                "SELECT substr(CAST(payload_json AS BLOB),?,?) FROM events WHERE event_id=?",
                (offset, block, event_id),
            ).fetchone()[0] or b""
            digest.update(chunk)
            if len(chunk) < block:
                break
            offset += block
    try:
        return legacy.sha256_json({**dict(row), "payload_sha256": digest.hexdigest()})
    except (TypeError, ValueError) as exc:
        raise _ReadFailure("cursor_metadata_invalid") from exc


def _event_page(connection: sqlite3.Connection, cursor: EventCursor) -> _CursorPage:
    columns = {row["name"]: row for row in connection.execute("PRAGMA table_info(events)")}
    if "activity_id" not in columns or (
        columns["event_id"]["pk"] != 1 or columns["event_id"]["type"].upper() != "INTEGER"
    ):
        raise _ReadFailure("schema_invalid")
    # The AUTOINCREMENT sequence retains the high water across deletes, including tail loss.
    sequences = connection.execute(
        "SELECT seq FROM sqlite_sequence WHERE name='events' LIMIT 2"
    ).fetchall()
    if len(sequences) != 1 or type(sequences[0][0]) is not int or sequences[0][0] < 0:
        raise _ReadFailure("schema_invalid")
    high_water = sequences[0][0]
    last_event_id = connection.execute("SELECT MAX(event_id) FROM events").fetchone()[0]
    if last_event_id is not None and last_event_id > high_water:
        raise _ReadFailure("schema_invalid")
    through = high_water if cursor.through is None else cursor.through
    page: _CursorPage = {
        "status": "ok",
        "reason": None,
        "through_event_id": through,
        "high_water_event_id": high_water,
        "first_retained_event_id": connection.execute(
            "SELECT MIN(event_id) FROM events WHERE event_id > 0"
        ).fetchone()[0],
        "first_missing_event_id": None,
        "next_after_event_id": None,
        "has_more": None,
        "filtered_count": None,
        "anchor_verified": False,
        "next_anchor_sha256": None,
        "events": [],
    }
    if max(cursor.after, through) > high_water:
        return {**page, "status": "cursor_rewound", "reason": "cursor_exceeds_high_water"}
    after_anchor = _event_anchor(connection, cursor.after)
    if cursor.after and after_anchor is None:
        return {
            **page,
            "status": "cursor_gap",
            "reason": "cursor_anchor_missing",
            "first_missing_event_id": cursor.after,
        }

    if cursor.anchor_sha256 is not None and cursor.anchor_sha256 != after_anchor:
        return {
            **page,
            "status": "cursor_rewound",
            "reason": "cursor_anchor_changed",
        }

    # Budget raw IDs before filtering. Ordinary holes and filtered rows are distinct.
    end = min(through, cursor.after + cursor.limit)
    rows = connection.execute(
        _EVENT_PAGE_SQL,
        {
            "after": cursor.after,
            "end": end,
            "limit": cursor.limit,
            "version": state_events.EVENT_SCHEMA_VERSION,
            "spec": task_specs.TASK_SPEC_EVENT_TYPE,
            "claim": COORDINATED_CLAIM_ISSUED_EVENT,
            "legacy": state_events.LEGACY_VERIFIED_DISPOSITION_EVENT_TYPE,
            "projection": state_events.PROJECTION_EVENT_TYPE,
        },
    ).fetchall()
    expected = cursor.after + 1
    for row in rows:
        if row["event_id"] != expected:
            break
        expected += 1
    if expected <= end:
        return {
            **page,
            "status": "cursor_gap",
            "reason": "event_id_missing",
            "first_missing_event_id": expected,
        }
    events = [_event_metadata(row) for row in rows if not row["filtered"]]
    return {
        **page,
        "events": events,
        "filtered_count": len(rows) - len(events),
        "has_more": end < through,
        "next_after_event_id": end,
        "next_anchor_sha256": (
            after_anchor if end == cursor.after else _event_anchor(connection, end)
        ),
        "anchor_verified": cursor.anchor_sha256 is not None,
    }


def coordination_events(path: Path, state_root: Path, cursor: EventCursor) -> EventPage:
    """Page committed event metadata, stopping at a lost anchor or a gap."""
    page, reason, version = _read(path, state_root, lambda conn: _event_page(conn, cursor))
    if page is None:
        page = {
            "status": "unavailable",
            "reason": reason,
            "through_event_id": cursor.through,
            "high_water_event_id": None,
            "first_retained_event_id": None,
            "first_missing_event_id": None,
            "next_after_event_id": None,
            "has_more": None,
            "filtered_count": None,
            "anchor_verified": False,
            "next_anchor_sha256": None,
            "events": [],
        }
    result = _result("bureau.coordination_events", version, page["status"], page["reason"])
    result["does_not_establish"].extend(
        ("event_delivery", "event_history_before_cursor", "stream_epoch")
    )
    if not page["anchor_verified"]:
        result["does_not_establish"].append("cursor_anchor_identity")
    return {**result, **page, "after_event_id": cursor.after, "limit": cursor.limit}
