"""Owner-authorized failure of one exhausted Cargo attempt, never success or resume.

Called by the primary Grabowski operator on the installed Bureau runtime.
No CLI dispatch hook, caller-supplied evidence, new approval or task transition.
"""

from __future__ import annotations

import json
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from . import legacy, v2
from .read_only_state import ReadOnlyStateStore

RUN = "BUR-RUN-20261231T201234Z-bc200bf3f3"
COORDINATION = "9540581b415d5186de27c1d4f6bbb3f7fc63883afa69a69d68f10d701a14bd92"
ROW = "9843c4058459091475ea6f974b8471bccd2bfc0462fa19ee2786a3901543e381"
HISTORY = "9c3332d6f2f5fe7268e576276eed35b67223025d94694b88773f90a2de45ecb1"
JOURNAL = "8ffa2e7c364472a1db027418f93f97a55193b49ec84e64d0868cbcbe8502cce8"
SPEC = "7f134600bf674973d3ca3253ae930b26aa483321e7e408f928fd7849526743e4"
PROPOSAL = "f98e5d38c6b350ecde20dc36fba70c5ff7915fb5e7a9dc3f0b5325c1b7317af3"
RAW = "8ef8d4ef260afb0df7ab4f4cdf5d3c46b5db14ec5b4fd130fef7b1053d73b4ad"
CONTRAST = "e954ed2a767e8ee41f3b7715c717e587cb6bacfcd13729ac7bf287bbd9dc90f0"
ERROR = "Cargo contrast provider_failed without review receipt; no retry (orphan 28009)"
AUTHORITY = "owner 2027-01-02T06:44:00+01:00 / failure only / 28009"
CANDIDATES = (
    (
        "gac-codex-competitor-c7a6cf2a16-9971b522e5",
        "7a7a0d9cf0fc27e37ce78c8faf2ce5344f9df9fe02ab7fedce7cd56fb6153e04",
        "93798f401fa57091d4457d31606e1788372c527939f3645f9d54389933f453e1",
    ),
    (
        "gac-grok-contrast-23e21adcd7-0fa91be8d3",
        "ab1e6d814dac2e10a7b1ffc330e979958cca263d6edd1fd0b17d28bfd7d571c0",
        CONTRAST,
    ),
)


def _require(ok, reason):
    if not ok:
        raise legacy.StateError(f"Cargo failure refused: {reason}")


def _evidence(pickup, agent, attention, envelope):
    # The pinned original manifests bind requests, packets, repository, task
    # ids and baseline. Neither competition is re-keyed to the new envelope.
    directory = pickup._run_directory(RUN)
    files = ("request.json", "registry-binding.json", "commit-result.json",
             "orphan-scope-confirmed.json", "registry-binding-recovery.json")
    records = [pickup._read_bound_json(directory / name, label=name) for name in files]
    _require(legacy.sha256_json(records) == JOURNAL, "pickup journal")
    identity = pickup._journal_run_identity(directory, envelope["claim_intent"])
    _require(identity["envelope_sha256"] == legacy.sha256_json(envelope), "generation")
    for cid, expected, outcome in CANDIDATES:
        manifest = agent._validated_manifest(cid)
        _require(legacy.sha256_json(manifest) == expected, "competition manifest")
        packet = agent._validated_packet(cid)
        _require(packet["packet_sha256"] == manifest["packet_sha256"], "packet")
        status = agent.grabowski_agent_competition_status(cid)
        task = status["task"]
        failed = outcome == CONTRAST
        state = "failed" if failed else "completed"
        _require(task["task_id"] == manifest["task_id"] and task["attempt"] == 1
                 and task["state"] == state and task["resume_policy"] == "never"
                 and status["retry_blocked"] is True, "competition task")
        record = agent.tasks._row(task["task_id"])
        _require(record["lifecycle_receipt_sha256"] == outcome, "outcome binding")
        attention._read_valid_outcome(
            record, expected_receipt_sha256=outcome, allowed_states=frozenset({state})
        )
        if failed:
            raw = agent._competition_dir(cid) / "raw-output.json"
            _require(not raw.is_symlink() and raw.is_file()
                     and sha256(raw.read_bytes()).hexdigest() == RAW, "contrast output")
            _require(status["lifecycle_state"] == "provider_failed"
                     and status["candidate_ready"] is False
                     and status["receipt_present"] is False, "not a terminal contrast failure")
        else:
            receipt = agent._receipt(cid, manifest)
            _require(status["candidate_ready"] is True and status["receipt_present"] is True
                     and receipt["receipt_sha256"] == PROPOSAL, "proposal")


def _payload(timestamp):
    return {"state": "failed", "error": ERROR, "authority": AUTHORITY,
            "updated_at": timestamp, "coordination_sha256": COORDINATION,
            "proposal_receipt_sha256": PROPOSAL, "failed_task_receipt_sha256": CONTRAST,
            "journal_sha256": JOURNAL, "history_sha256": HISTORY, "review_receipt": None}


def _inspect(db, run_id):
    _require(run_id == RUN, "foreign run")
    row = db.execute("SELECT * FROM runs WHERE run_id=?", (RUN,)).fetchone()
    _require(row and row["attempt"] == 1 and row["state"] in ("orphaned", "failed"),
             "inactive original attempt required")
    failed = row["state"] == "failed"
    original = dict(row)
    if failed:
        original.update(state="orphaned", error="stale worker without external executor",
                        updated_at="2027-01-01T20:17:50.678632Z")
    _require(legacy.sha256_json(original) == ROW, "changed run or executor")
    events = [dict(r) for r in db.execute(
        "SELECT * FROM events WHERE run_id=? ORDER BY event_id", (RUN,)
    )]
    _require(legacy.sha256_json([e for e in events if e["event_id"] <= 28010]) == HISTORY,
             "claim, heartbeat or orphan history changed")
    tail = [e for e in events if e["event_id"] > 28010]
    if failed:
        _require(row["error"] == ERROR and len(tail) == 2
                 and tail[0]["event_type"] == "run-failed"
                 and tail[0]["payload_json"] == legacy.canonical_json(_payload(row["updated_at"]))
                 and tail[1]["event_type"] == "state-projection-v1", "unrelated terminal event")
        projection = json.loads(tail[1]["payload_json"])
        v2.state_events.validate_projection_event_payload(projection)
        projected = projection["changes"]["runs"][RUN]
        _require(projection["trigger"] == "run-failed" and projected["state"] == "failed"
                 and projected["error"] == ERROR and projected["attempt"] == 1
                 and all(value == row[key] for key, value in projected.items()),
                 "failure projection")
    else:
        _require(not tail, "unexpected later event")
    _require(not db.execute("SELECT 1 FROM receipts WHERE run_id=?", (RUN,)).fetchone(),
             "completion evidence present")
    _require(not db.execute("SELECT 1 FROM reservations WHERE run_id=?", (RUN,)).fetchone(),
             "reservation present")
    _require(not db.execute(
        "SELECT 1 FROM runs WHERE run_id<>? AND (task_id=? OR "
        "(worker_id=? AND state IN ('assigned','running','verifying')))",
        (RUN, row["task_id"], row["worker_id"]),
    ).fetchone(), "competing owner or attempt")
    spec = v2.task_specs.get_revision(db, row["task_id"], 1)
    current = db.execute("SELECT * FROM task_specs WHERE task_id=?", (row["task_id"],)).fetchone()
    _require(current and current["current_revision"] == 1 and current["spec_sha256"] == SPEC
             and spec and spec["spec_sha256"] == SPEC, "TaskSpec drift")
    return failed


def _commit(store, db, run_id):
    if _inspect(db, run_id):
        return "already-failed"
    now = legacy.utc_now()
    changed = db.execute(
        "UPDATE runs SET state='failed',error=?,updated_at=? "
        "WHERE run_id=? AND attempt=1 AND state='orphaned'",
        (ERROR, now, run_id),
    )
    _require(changed.rowcount == 1, "CAS")
    store.event(db, "run-failed", _payload(now), run_id)
    _require(_inspect(db, run_id), "terminal readback")
    return "failed"


def close(run_id: str, expected_coordination: str, *, apply: bool = False) -> str:
    """Preview by default. Only the original owner-approved preimage may fail."""
    _require(run_id == RUN and expected_coordination == COORDINATION, "wrong target")
    _require(type(apply) is bool, "explicit mode required")
    import grabowski_agent_competition as agent
    import grabowski_bureau_pickup as pickup
    import grabowski_task_attention as attention

    root = Path.home() / ".local/state/bureau"
    if apply:
        pickup.operator._require_operator_mutation("bureau_mutation", path=str(root))
    reader = ReadOnlyStateStore(root / "bureau.sqlite3", root)
    with pickup._own_pr_convergence_attempt_lock(
        pickup._run_directory(RUN), operation="cargo-failure"
    ):
        with closing(reader.connect()) as db:
            if _inspect(db, RUN):
                return "already-failed"
        status = pickup.grabowski_bureau_pickup_status(RUN)
        _require(status["coordination_sha256"] == COORDINATION
                 and status["root_binding_source"] == "journal-bound"
                 and status["coordination_root"] == str(root)
                 and status["journal_available"] is True, "coordination")
        envelope = v2._claim_bound_envelope(
            reader, RUN, status["coordination"]["run"]["envelope_sha256"]
        )
        resources = v2.runtime_refresh.DEFAULT_GRABOWSKI_RESOURCE_DB
        store = v2.StateStore(reader.path, root) if apply else reader
        with v2._runtime_closeout_resource_write_barrier(resources, run_id=RUN) as leases:
            _require(not leases.execute(
                "SELECT 1 FROM leases WHERE (owner_id=? OR resource_key=?) "
                "AND expires_at_unix>CAST(strftime('%s','now') AS INTEGER)",
                ("bureau-run:" + RUN, "repo:" + str(Path.home() / "repos/grabowski")),
            ).fetchone(), "active lease")
            _evidence(pickup, agent, attention, envelope)
            observed = v2.coordinated_claim_status(reader, RUN)
            _require(pickup._coordination_cas_sha256(observed) == COORDINATION
                     and observed["lease"]["status"] == "terminal-released-or-expired",
                     "coordination changed")
            if not apply:
                with closing(reader.connect()) as db:
                    _require(not _inspect(db, RUN), "preview changed")
                return "eligible-for-failure"
            with store.immediate() as db:
                return _commit(store, db, RUN)
