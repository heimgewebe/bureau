from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from bureau import cli, legacy, state_events, task_specs
from bureau.coordination_read import EventCursor, coordination_events, coordination_snapshot
from bureau.v2 import COORDINATED_CLAIM_ISSUED_EVENT, StateStore

TASK = "PENNY-T001"
RUN = "BUR-RUN-20261229T000000Z-1234567890"
OTHER_RUN = "BUR-RUN-20261229T000000Z-0987654321"
PRIVATE = "fixture content outside the read contract"
PLAN = "a" * 64
ENVELOPE = "b" * 64
RECEIPT = "c" * 64


def _spec(task_id=TASK, *, state="ready"):
    return {
        "id": task_id,
        "schema_version": 1,
        "initiative": "INIT-PENNY",
        "title": PRIVATE,
        "state": state,
        "priority": {"lane": "later", "rank": 1},
        "depends_on": [],
        "execution": {"mode": "manual", "policy": "review-before-effect"},
        "claims": [],
        "required_capabilities": [],
        "acceptance": [
            {
                "id": "proof",
                "assertion": PRIVATE,
                "evidence_type": "object",
                "verifier": "manual_observation",
                "verifier_config": {"observation_scope": "test:penny:proof"},
            }
        ],
    }


@pytest.fixture
def store(tmp_path):
    return StateStore(tmp_path / "state#?%" / "bureau.sqlite3")


def _seed_run(store):
    revision = store.put_task_spec(
        _spec(), idempotency_key="seed", expected_revision=None, source="test"
    )
    now = legacy.utc_now()
    with store.immediate() as connection:
        connection.execute("INSERT INTO workers VALUES (?, 'test', '[]', ?)", (PRIVATE, now))
        connection.execute(
            "INSERT INTO runs (run_id,task_id,worker_id,attempt,state,task_sha256,plan_sha256,"
            "envelope_json,envelope_sha256,external_id,error,created_at,updated_at,heartbeat_at) "
            "VALUES (?,?,?,1,'running',?,?,?,?,?,?,?,?,?)",
            (
                RUN,
                TASK,
                PRIVATE,
                revision["spec_sha256"],
                PLAN,
                json.dumps({"prompt": PRIVATE}),
                ENVELOPE,
                PRIVATE,
                PRIVATE,
                now,
                now,
                now,
            ),
        )
        connection.execute(
            "INSERT INTO task_status (task_id,task_sha256,plan_sha256,state,updated_at) "
            "VALUES (?,?,?,'ready',?)",
            (TASK, revision["spec_sha256"], PLAN, now),
        )
    return revision["spec_sha256"]


def _snapshot(store, task_id=TASK):
    return coordination_snapshot(store.path, store.state_root, task_id)


def _events(store, *, after=0, through=None, limit=50):
    return coordination_events(store.path, store.state_root, EventCursor(after, through, limit))


def test_snapshot_reads_revision_run_status_and_acceptance_in_one_wal_snapshot(store, monkeypatch):
    first_digest = _seed_run(store)
    before = _snapshot(store)
    original = task_specs.get_current

    def publish_after_read(connection, task_id):
        current = original(connection, task_id)
        if not connection.execute("PRAGMA query_only").fetchone()[0]:
            return current
        assert connection.in_transaction
        with store.immediate() as writer:
            latest = task_specs.put(
                writer,
                _spec(state="blocked"),
                idempotency_key="next",
                expected_revision=1,
                source="test",
            )
            writer.execute(
                "UPDATE runs SET state='verifying', task_sha256=? WHERE run_id=?",
                (latest["spec_sha256"], RUN),
            )
            writer.execute(
                "UPDATE task_status SET state='blocked', task_sha256=?, receipt_sha256=? "
                "WHERE task_id=?",
                (latest["spec_sha256"], RECEIPT, TASK),
            )
            writer.execute(
                "INSERT INTO receipts VALUES (?,?,?,?)",
                (RUN, json.dumps({"evidence": PRIVATE}), RECEIPT, legacy.utc_now()),
            )
        return current

    with monkeypatch.context() as patches:
        patches.setattr(task_specs, "get_current", publish_after_read)
        assert _snapshot(store) == before

    old = before["observation"]
    assert old["task_spec"] == {
        "revision": 1,
        "spec_sha256": first_digest,
        "declared_state": "ready",
    }
    assert old["task_status"]["state"] == "ready"
    assert old["active_run"]["state"] == "running"
    assert old["next_claim_attempt"] == 2
    assert old["recorded_acceptance"]["active_run_receipt_sha256"] is None
    assert before["operational_observation_sha256"] == legacy.sha256_json(old)
    after = _snapshot(store)
    updated = after["observation"]
    assert updated["task_spec"]["revision"] == 2
    assert updated["task_status"]["state"] == "blocked"
    assert updated["active_run"]["state"] == "verifying"
    assert updated["recorded_acceptance"]["active_run_receipt_sha256"] == RECEIPT
    assert updated["recorded_acceptance"]["status_receipt_sha256"] == RECEIPT
    assert after["operational_observation_sha256"] != before["operational_observation_sha256"]
    assert after["read_only"] and not after["dispatch_authorized"]
    assert "acceptance_completion" in after["does_not_establish"]
    assert PRIVATE not in json.dumps(after)


def test_snapshot_keeps_legacy_status_distinct_from_current_spec_and_ignores_heartbeat(store):
    _seed_run(store)
    before = _snapshot(store)
    store.heartbeat(RUN)
    assert _snapshot(store) == before
    unknown = _snapshot(store, "PENNY-T002")
    assert unknown["status"] == "task_spec_missing"
    assert unknown["observation"]["active_run"] is None
    with store.immediate() as connection:
        connection.execute("DELETE FROM task_specs WHERE task_id=?", (TASK,))
    legacy_status = _snapshot(store)
    assert legacy_status["observation"]["task_spec"] is None
    assert legacy_status["observation"]["task_status"]["state"] == "ready"
    assert legacy_status["status"] == "task_spec_missing"


def test_snapshot_attempt_changes_even_without_task_spec_edit(store):
    _seed_run(store)
    before = _snapshot(store)
    assert before["observation"]["next_claim_attempt"] == 2
    with store.immediate() as connection:
        connection.execute("UPDATE runs SET state='failed' WHERE run_id=?", (RUN,))
        connection.execute(
            "INSERT INTO runs (run_id,task_id,worker_id,attempt,state,task_sha256,plan_sha256,"
            "envelope_json,envelope_sha256,external_id,error,created_at,updated_at,heartbeat_at) "
            "SELECT ?,task_id,worker_id,2,'failed',task_sha256,plan_sha256,envelope_json,"
            "envelope_sha256,NULL,error,created_at,updated_at,heartbeat_at "
            "FROM runs WHERE run_id=?",
            (OTHER_RUN, RUN),
        )
    after = _snapshot(store)
    assert after["observation"]["task_spec"] == before["observation"]["task_spec"]
    assert after["observation"]["active_run"] is None
    assert after["observation"]["next_claim_attempt"] == 3
    assert after["operational_observation_sha256"] != before["operational_observation_sha256"]


def test_snapshot_fails_closed_when_current_pointer_is_corrupt(store):
    _seed_run(store)
    with store.immediate() as connection:
        connection.execute("UPDATE task_specs SET spec_sha256=?", (PRIVATE,))
    invalid = _snapshot(store)
    assert invalid["status"] == "unavailable"
    assert invalid["reason"] == "task_spec_invalid"
    assert invalid["observation"] is None
    assert invalid["operational_observation_sha256"] is None
    assert PRIVATE not in json.dumps(invalid)


def test_snapshot_observes_committed_manual_authentication_without_evidence_payload(store):
    task_digest = _seed_run(store)
    before = _snapshot(store)
    event_type = state_events.MANUAL_ACCEPTANCE_AUTHENTICATION_EVENT_TYPE
    with store.immediate() as writer:
        store.event(
            writer,
            event_type,
            {
                "schema_version": 1,
                "kind": state_events.MANUAL_ACCEPTANCE_AUTHENTICATION_KIND,
                "run_id": RUN,
                "task_id": TASK,
                "task_sha256": task_digest,
                "plan_sha256": PLAN,
                "envelope_sha256": ENVELOPE,
                "criterion_id": PRIVATE,
                "verifier": "manual_observation",
                "observation_scope": PRIVATE,
                "evidence_sha256": "d" * 64,
                "authority": "manual",
                "reviewer": PRIVATE,
                "observer": PRIVATE,
            },
            RUN,
        )
    after = _snapshot(store)
    (event,) = _events(store, after=1)["events"]
    assert event["event_type"] == event_type
    assert (
        after["observation"]["recorded_acceptance"]["latest_manual_authentication_event_id"]
        == (event["event_id"])
    )
    assert before["operational_observation_sha256"] != after["operational_observation_sha256"]
    assert PRIVATE not in json.dumps([event, after])


def test_event_cursor_advances_across_filtered_pages_and_pins_high_water(store):
    assert _events(store)["high_water_event_id"] == 0
    _seed_run(store)
    store.heartbeat(RUN)
    with store.immediate() as connection:
        store.event(connection, "run-heartbeat", {"source": "pr-verification-owner-release"}, RUN)
    first = _events(store, limit=1)
    assert first["events"][0]["event_type"] == task_specs.TASK_SPEC_EVENT_TYPE
    assert first["events"][0]["task_id"] == TASK
    assert first["high_water_event_id"] == first["through_event_id"] == 5
    assert first["has_more"] is True

    store.set_initiative_state("INIT-PENNY", "active")
    quiet = _events(store, after=first["next_after_event_id"], through=5, limit=2)
    assert quiet["events"] == []
    assert quiet["filtered_count"] == 2
    assert quiet["next_after_event_id"] == 3
    assert quiet["has_more"] is True
    assert quiet["high_water_event_id"] == 7
    pinned = _events(store, after=quiet["next_after_event_id"], through=5)
    assert [(e["event_id"], e["event_type"], e["run_id"]) for e in pinned["events"]] == [
        (4, "run-heartbeat", RUN)
    ]
    assert pinned["next_after_event_id"] == 5
    assert pinned["has_more"] is False
    newest = _events(store, after=pinned["next_after_event_id"])
    assert [e["event_type"] for e in newest["events"]] == ["initiative-state-set"]
    assert newest["next_after_event_id"] == 7


@pytest.mark.parametrize("payload", [b'{"x":true}', b"", "ü" * 32768, "a" * 131073])
def test_anchor_binds_opaque_type_and_all_bytes_without_payload_export(store, payload):
    _seed_run(store)
    with store.immediate() as connection:
        connection.execute("UPDATE events SET payload_json=? WHERE event_id=1", (payload,))
    first = _events(store, limit=1)
    assert first["status"] == "ok" and "payload_json" not in json.dumps(first)
    cursor = EventCursor(1, None, 2, first["next_anchor_sha256"])
    assert coordination_events(store.path, store.state_root, cursor)["anchor_verified"]
    # Preserve bytes and change only storage type, or vary a byte after the first block.
    changed = payload.decode() if isinstance(payload, bytes) else payload + "!"
    with store.immediate() as connection:
        connection.execute("UPDATE events SET payload_json=? WHERE event_id=1", (changed,))
    result = coordination_events(store.path, store.state_root, cursor)
    assert result["status"] == "cursor_rewound"
    assert result["next_after_event_id"] is None


def test_event_anchor_detects_same_id_restore_and_survives_filtered_page(store):
    _seed_run(store)
    first = _events(store, limit=1)
    anchor = first["next_anchor_sha256"]
    assert isinstance(anchor, str) and len(anchor) == 64
    assert not first["anchor_verified"]
    store.heartbeat(RUN)
    page = coordination_events(store.path, store.state_root, EventCursor(1, None, 2, anchor))
    assert page["status"] == "ok" and page["anchor_verified"]
    assert page["events"] == [] and page["next_after_event_id"] == 3
    assert page["next_anchor_sha256"] != anchor
    # A replacement history can reuse IDs with no high-water rewind.
    with store.immediate() as connection:
        connection.execute(
            "UPDATE events SET payload_json=? WHERE event_id=3", ('{"different":true}',)
        )
    changed = coordination_events(
        store.path, store.state_root, EventCursor(3, None, 2, page["next_anchor_sha256"])
    )
    assert changed["status"] == "cursor_rewound"
    assert changed["reason"] == "cursor_anchor_changed"
    assert changed["next_after_event_id"] is None and not changed["anchor_verified"]


def test_events_are_committed_only_and_preserve_grounded_metadata(store):
    _seed_run(store)
    with store.immediate() as writer:
        store.event(
            writer,
            COORDINATED_CLAIM_ISSUED_EVENT,
            {
                "run_id": OTHER_RUN,
                "task_id": TASK,
                "intent": PRIVATE,
            },
            OTHER_RUN,
        )
        store.event(
            writer,
            "run-heartbeat",
            {
                "source": "verification-producer-progress",
                "criterion_id": PRIVATE,
            },
            RUN,
        )
        store.append_task_projection_delta(writer, trigger="task-no-run-closeout", task_id=TASK)
        writer.execute(
            "INSERT INTO events(event_type,created_at,payload_json) VALUES ('future-event',?,?)",
            (legacy.utc_now(), json.dumps({"task_id": TASK, "run_id": RUN, "note": PRIVATE})),
        )
        uncommitted = _events(store)
        assert uncommitted["high_water_event_id"] == 1
        assert [e["event_id"] for e in uncommitted["events"]] == [1]

    events = _events(store, after=1)["events"]
    assert [(e["event_type"], e["task_id"], e["run_id"]) for e in events] == [
        (COORDINATED_CLAIM_ISSUED_EVENT, TASK, OTHER_RUN),
        ("run-heartbeat", TASK, RUN),
        (state_events.PROJECTION_EVENT_TYPE, TASK, None),
        ("future-event", None, None),
    ]
    fields = {"event_id", "event_type", "task_id", "run_id", "created_at"}
    assert all(set(e) == fields for e in events)
    assert all(legacy.parse_time(e["created_at"]).utcoffset() is not None for e in events)
    assert PRIVATE not in json.dumps(events)


def test_cursor_reports_rewind_and_retention_without_advancing(store):
    _seed_run(store)
    store.heartbeat(RUN)
    store.heartbeat(RUN)
    prior = _events(store)
    assert prior["next_after_event_id"] == 5
    with store.immediate() as connection:
        connection.execute("DELETE FROM events WHERE event_id IN (1,3,5)")
    for after, missing, reason in (
        (0, 1, "event_id_missing"),
        (1, 1, "cursor_anchor_missing"),
        (2, 3, "event_id_missing"),
        (4, 5, "event_id_missing"),
    ):
        page = _events(store, after=after)
        assert page["status"] == "cursor_gap"
        assert page["reason"] == reason
        assert page["first_missing_event_id"] == missing
        assert page["first_retained_event_id"] == 2
        assert page["high_water_event_id"] == 5
        assert page["next_after_event_id"] is None
        assert page["events"] == []

    with store.immediate() as connection:
        connection.execute("DELETE FROM events WHERE event_id > 2")
        connection.execute("UPDATE sqlite_sequence SET seq=2 WHERE name='events'")
    for cursor in (EventCursor(after=5), EventCursor(after=2, through=5)):
        page = coordination_events(store.path, store.state_root, cursor)
        assert page["status"] == "cursor_rewound"
        assert page["high_water_event_id"] == 2
        assert page["next_after_event_id"] is None


@pytest.mark.parametrize(
    "cursor",
    [(-1, None, 1), (2, 1, 1), (0, 2**63, 1), (0, None, 0), (0, None, 101), (True, None, 1)],
)
def test_cursor_rejects_out_of_bounds_inputs(cursor):
    with pytest.raises(ValueError):
        EventCursor(*cursor)


def test_cursor_budget_is_raw_ids_and_task_id_is_exact(store):
    _seed_run(store)
    with store.immediate() as connection:
        for _ in range(60):
            store.event(connection, "run-heartbeat", {}, RUN)
    page = _events(store, after=1, limit=100)
    assert page["high_water_event_id"] == 121
    assert page["next_after_event_id"] == 101
    assert page["has_more"] is True
    assert page["filtered_count"] == 100
    assert page["events"] == []
    for task_id in ("", "PENNY-*", "A-" + "B" * 127):
        with pytest.raises(ValueError, match="exact Bureau task ID"):
            _snapshot(store, task_id)


@pytest.mark.parametrize(
    "damage,reason",
    [
        ("missing", "database_missing"),
        ("empty", "database_uninitialized"),
        ("old", "schema_unsupported"),
        ("future", "schema_unsupported"),
        ("partial", "schema_invalid"),
        ("invalid-file", "database_unavailable"),
    ],
)
def test_unavailable_state_is_explicit_and_never_initialized(tmp_path, monkeypatch, damage, reason):
    root = tmp_path / "state"
    database = root / "bureau.sqlite3"
    if damage != "missing":
        root.mkdir()
        if damage == "invalid-file":
            database.write_text(PRIVATE)
        else:
            version = {"empty": 0, "old": 5, "future": 999, "partial": 6}[damage]
            with closing(sqlite3.connect(database)) as connection:
                connection.execute(f"PRAGMA user_version={version}")
        original_bytes = database.read_bytes()

    def forbidden(*_args, **_kwargs):
        pytest.fail("reader tried to initialize StateStore")

    monkeypatch.setattr(StateStore, "_initialize", forbidden)
    snapshot = coordination_snapshot(database, root, TASK)
    events = coordination_events(database, root, EventCursor(after=3))
    for result in (snapshot, events):
        assert result["status"] == "unavailable"
        assert result["reason"] == reason
        assert result["read_only"] is True
    assert snapshot["observation"] is None
    assert events["high_water_event_id"] is None
    assert events["next_after_event_id"] is None
    if damage == "missing":
        assert not root.exists()
    else:
        assert database.read_bytes() == original_bytes
        assert list(root.iterdir()) == [database]


def test_reads_open_sqlite_readonly_and_ignore_registry(store, monkeypatch, capsys, tmp_path):
    _seed_run(store)

    def forbidden(*_args, **_kwargs):
        pytest.fail("read requested initialization, mutation or generic runtime identity")

    connect = sqlite3.connect
    connections = []

    def connect_readonly(database_uri, **kwargs):
        assert kwargs["uri"] and database_uri.endswith("?mode=ro")
        connection = connect(database_uri, **kwargs)
        with pytest.raises(sqlite3.OperationalError, match="readonly database"):
            connection.execute("DELETE FROM task_status")
        connections.append(connection)
        return connection

    monkeypatch.setattr(StateStore, "_initialize", forbidden)
    monkeypatch.setattr(StateStore, "immediate", forbidden)
    monkeypatch.setattr(cli, "bureau_runtime_identity", forbidden)
    monkeypatch.setattr(sqlite3, "connect", connect_readonly)
    for args in (["coordination-snapshot", TASK], ["coordination-events"]):
        assert (
            cli.main(
                [
                    "--state-db",
                    str(store.path),
                    "--root",
                    str(tmp_path / "absent"),
                    "--json-envelope",
                    *args,
                ]
            )
            == 0
        )
        result = json.loads(capsys.readouterr().out)
        assert result["runtime_identity"]["command_effect_scope"] == "read_only"
        assert result["result"]["status"] == "ok"
    assert len(connections) == 2
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            connection.execute("SELECT 1")


def test_real_cli_round_trip_against_temporary_fixture(store, tmp_path):
    _seed_run(store)
    repo = Path(__file__).resolve().parents[1]
    # A rollback-journal fixture makes any sidecar creation visible. The tests
    # above separately exercise concurrent, uncheckpointed WAL commits.
    with closing(sqlite3.connect(store.path)) as writer:
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    before = {p.name: p.read_bytes() if p.is_file() else None for p in store.state_root.iterdir()}
    env = {**os.environ, "PYTHONPATH": str(repo / "src"), "PYTHONDONTWRITEBYTECODE": "1"}

    def invoke(*args):
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "bureau.cli",
                "--state-root",
                str(store.state_root),
                "--json-envelope",
                *args,
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    snapshot = invoke("coordination-snapshot", TASK)
    events = invoke("coordination-events", "--limit", "1")
    rewound = invoke("coordination-events", "--after", "10")
    assert snapshot.returncode == events.returncode == 0
    assert rewound.returncode == 2
    assert json.loads(snapshot.stdout)["result"]["observation"]["active_run"]["run_id"] == RUN
    assert json.loads(events.stdout)["result"]["events"][0]["task_id"] == TASK
    assert json.loads(rewound.stdout)["result"]["status"] == "cursor_rewound"
    after = {p.name: p.read_bytes() if p.is_file() else None for p in store.state_root.iterdir()}
    assert before == after
