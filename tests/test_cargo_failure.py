"""Failure-only migration. All state in these tests is local to tmp_path."""

import json
from unittest.mock import Mock

import pytest

from bureau import cargo_failure as cf
from bureau import legacy, v2


@pytest.fixture
def store(tmp_path, monkeypatch):
    state = v2.StateStore(state_root=tmp_path)
    with state.immediate() as db:
        db.execute("INSERT INTO workers VALUES ('owner','operator','[]','now')")
        db.execute(
            """INSERT INTO runs
               (run_id,task_id,worker_id,attempt,state,error,created_at,updated_at,heartbeat_at,
                task_sha256,envelope_json,envelope_sha256)
               VALUES (?,'test','owner',1,'orphaned','stale worker without external executor',
                       'now','2027-01-01T20:17:50.678632Z','now','task','{}','digest')""",
            (cf.RUN,),
        )
        for event, kind in [(27949, "run-orphaned"), (28001, "run-orphan-resumed"),
                            (28009, "run-orphaned"), (28010, "state-projection-v1")]:
            db.execute(
                "INSERT INTO events(event_id,run_id,event_type,payload_json,created_at)"
                " VALUES (?,?,?,'{}','now')", (event, cf.RUN, kind),
            )
        db.execute(
            "INSERT INTO task_spec_revisions VALUES ('test',1,NULL,?,'{}','fixture','now')",
            (cf.SPEC,),
        )
        db.execute("INSERT INTO task_specs VALUES ('test',1,?,'now')", (cf.SPEC,))
        row = dict(db.execute("SELECT * FROM runs").fetchone())
        events = [dict(r) for r in db.execute(
            "SELECT * FROM events WHERE run_id=? ORDER BY event_id", (cf.RUN,)
        )]
        monkeypatch.setattr(cf, "ROW", legacy.sha256_json(row))
        monkeypatch.setattr(cf, "HISTORY", legacy.sha256_json(events))
    monkeypatch.setattr(v2.task_specs, "get_revision", lambda *_: {"spec_sha256": cf.SPEC})
    return state


def test_only_failure_once(store):
    with store.immediate() as db:
        row = db.execute("SELECT * FROM runs").fetchone()
        assert v2._historical_orphaned_closeout_precondition_reason(db, row)
        assert cf._commit(store, db, cf.RUN) == "failed"
    with store.immediate() as db:
        assert cf._commit(store, db, cf.RUN) == "already-failed"
        assert db.total_changes == 0
        events = list(db.execute("SELECT * FROM events WHERE event_id>28010 ORDER BY event_id"))
        assert [r["event_type"] for r in events] == ["run-failed", "state-projection-v1"]
        assert json.loads(events[0]["payload_json"])["review_receipt"] is None
        assert not db.execute("SELECT 1 FROM receipts").fetchone()
    assert store.run(cf.RUN)["state"] == "failed"


@pytest.mark.parametrize("change", [
    "UPDATE runs SET state='assigned'",
    "UPDATE runs SET state='running'",
    "UPDATE runs SET state='verifying'",
    "UPDATE runs SET state='failed'",
    "UPDATE runs SET attempt=2",
    "UPDATE runs SET external_id='executor'",
    "UPDATE runs SET envelope_sha256='other'",
    "UPDATE runs SET plan_sha256='changed'",
    "UPDATE runs SET heartbeat_at='later'",
    "UPDATE runs SET run_id='other'",
    "UPDATE events SET payload_json='null' WHERE event_id=28001",
    "DELETE FROM events WHERE event_id=27949",
    "INSERT INTO reservations SELECT run_id,'repo.test','write',1,'now' FROM runs",
])
def test_changed_preimage_cannot_fail(store, change):
    with store.immediate() as db:
        db.execute(change)
        before = db.total_changes
        with pytest.raises(legacy.StateError):
            cf._commit(store, db, cf.RUN)
        assert db.total_changes == before


def test_wrong_run_or_hash_rejected_before_io():
    with pytest.raises(legacy.StateError):
        cf.close("other", cf.COORDINATION, apply=True)
    with pytest.raises(legacy.StateError):
        cf.close(cf.RUN, "0" * 64, apply=True)


def test_lost_event_rolls_back(store, monkeypatch):
    monkeypatch.setattr(store, "event", Mock(side_effect=RuntimeError("event lost")))
    with pytest.raises(RuntimeError, match="event lost"), store.immediate() as db:
        cf._commit(store, db, cf.RUN)
    assert store.run(cf.RUN)["state"] == "orphaned"


def test_replay_requires_own_event(store):
    with store.immediate() as db:
        cf._commit(store, db, cf.RUN)
        db.execute("DELETE FROM events WHERE event_type='run-failed'")
        with pytest.raises(legacy.StateError):
            cf._commit(store, db, cf.RUN)


def test_missing_pickup_evidence():
    pickup = Mock()
    pickup._run_directory.return_value = cf.Path("/unused")
    pickup._read_bound_json.return_value = {}
    with pytest.raises(legacy.StateError, match="pickup journal"):
        cf._evidence(pickup, Mock(), Mock(), {})


@pytest.mark.parametrize("reason", [
    "proposal", "packet", "lifecycle", "retry", "verdict", "output", "status",
])
def test_evidence_is_mandatory(monkeypatch, tmp_path, reason):
    pickup, agent, attention = Mock(), Mock(), Mock()
    pickup._run_directory.return_value = tmp_path
    pickup._read_bound_json.return_value = {}
    monkeypatch.setattr(cf, "JOURNAL", legacy.sha256_json([{}] * 5))
    pickup._journal_run_identity.return_value = {
        "envelope_sha256": legacy.sha256_json({"claim_intent": {}})
    }
    manifests = [{"task_id": k, "packet_sha256": "p"} for k in ("codex", "grok")]
    monkeypatch.setattr(cf, "CANDIDATES", tuple(
        (m["task_id"], legacy.sha256_json(m), h)
        for m, h in zip(manifests, ["ok", cf.CONTRAST], strict=True)
    ))
    agent._validated_manifest.side_effect = manifests
    agent._validated_packet.return_value = {"packet_sha256": "x" if reason == "packet" else "p"}
    agent.tasks._row.side_effect = [
        {"lifecycle_receipt_sha256": "ok"},
        {"lifecycle_receipt_sha256": None if reason == "lifecycle" else cf.CONTRAST},
    ]
    agent._receipt.return_value = {
        "receipt_sha256": None if reason == "proposal" else cf.PROPOSAL
    }
    agent.grabowski_agent_competition_status.side_effect = [
        {"task": {"task_id": "codex", "attempt": 1, "resume_policy": "never",
                  "state": "completed"}, "candidate_ready": True, "receipt_present": True,
         "retry_blocked": True},
        {"task": {"task_id": "grok", "attempt": 1, "resume_policy": "never",
                  "state": "failed"}, "candidate_ready": False,
         "receipt_present": reason == "verdict", "retry_blocked": reason != "retry",
         "lifecycle_state": "unknown" if reason == "status" else "provider_failed"},
    ]
    agent._competition_dir.return_value = tmp_path
    if reason != "output":
        (tmp_path / "raw-output.json").write_bytes(b"test")
    monkeypatch.setattr(cf, "RAW", cf.sha256(b"test").hexdigest())
    with pytest.raises(legacy.StateError):
        cf._evidence(pickup, agent, attention, {"claim_intent": {}})
