from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from bureau import cli as bureau_cli
from bureau import legacy, runtime_refresh, task_specs
from bureau.core import Dispatcher, Registry, StateError, StateStore, verification_stamp
from bureau.legacy import NoEligibleTask
from bureau.task_closeout import (
    BUNDLE_KIND,
    VERIFICATION_KIND,
    apply_task_no_run_closeout,
    preview_task_no_run_closeout,
)
from bureau.v2 import authoritative_task_registry, fail_run, plan_sha256, task_revision_sha256

NOW = "2026-08-24T04:00:00Z"
OBSERVED_AT = "2026-08-24T03:59:00Z"
REVIEWER = "controller:chatgpt:self-review"
OBSERVER = "controller:chatgpt:operator-observation"


def _setup(registry_factory, tmp_path: Path):
    root = registry_factory(task_count=1)
    registry = Registry.load(root)
    state_root = tmp_path / "state"
    store = StateStore(state_root / "bureau.sqlite3", state_root)
    task = registry.tasks["BUR-TEST-001-T001"]
    with store.immediate() as connection:
        task_specs.put(
            connection,
            task.raw,
            idempotency_key="seed-no-run-closeout-task",
            expected_revision=None,
            source="test-seed",
        )
    return root, registry, store, task.id


def _current_spec(store: StateStore, task_id: str):
    with store.connect() as connection:
        return task_specs.get_current(connection, task_id)


def _bound_context(registry: Registry, store: StateStore, task_id: str):
    effective, _, _ = authoritative_task_registry(registry, store)
    task = effective.tasks[task_id]
    return task, task_revision_sha256(task.raw), plan_sha256(effective, task.initiative)


def _evidence_path(
    tmp_path: Path,
    registry: Registry,
    store: StateStore,
    task_id: str,
    *,
    observer: str = OBSERVER,
) -> Path:
    task, task_sha256, current_plan_sha256 = _bound_context(registry, store, task_id)
    criterion = task.acceptance[0]
    scope = criterion["verifier_config"]["observation_scope"]
    criterion_id = criterion["id"]
    bundle = {
        "schema_version": 1,
        "kind": BUNDLE_KIND,
        "task_id": task_id,
        "task_sha256": task_sha256,
        "plan_sha256": current_plan_sha256,
        "evidence": {
            criterion_id: {
                "schema_version": 1,
                "kind": "bureau.acceptance_evidence",
                "criterion_id": criterion_id,
                "evidence_type": "manual_observation",
                "source": {
                    "authority": "manual",
                    "reference": f"direct-work:{task_id}:{criterion_id}",
                },
                "observed_at": OBSERVED_AT,
                "revision": {
                    "task_sha256": task_sha256,
                    "plan_sha256": current_plan_sha256,
                    "observation_scope": scope,
                },
                "facts": {
                    "accepted": True,
                    "observer": observer,
                    "observation": "direct work outcome independently reviewed",
                    "observation_scope": scope,
                },
            }
        },
    }
    path = tmp_path / "no-run-evidence.json"
    path.write_text(json.dumps(bundle), encoding="utf-8")
    return path


def test_preview_is_read_only_and_acceptance_bound(registry_factory, tmp_path: Path) -> None:
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    evidence = _evidence_path(tmp_path, registry, store, task_id)

    before = _current_spec(store, task_id)
    preview = preview_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW
    )
    after = _current_spec(store, task_id)

    assert preview["status"] == "ready-to-apply"
    assert preview["no_run_proven"] is True
    assert preview["target_state"] == "verified"
    assert preview["evaluation"]["state"] == "passed"
    assert len(preview["preview_sha256"]) == 64
    assert "bundle" not in preview
    assert "existing_verification" not in preview
    assert before == after


def test_apply_verifies_without_creating_run(
    registry_factory, tmp_path: Path
) -> None:
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    preview = preview_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW
    )

    receipt = apply_task_no_run_closeout(
        registry,
        store,
        task_id,
        evidence,
        reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
        now=NOW,
    )

    current = _current_spec(store, task_id)
    assert current is not None
    assert current["spec"]["state"] == "verified"
    verification = current["spec"]["metadata"]["verification"]
    assert verification["kind"] == VERIFICATION_KIND
    assert verification["receipt_sha256"] == receipt["receipt_sha256"]
    assert verification["receipt"]["evidence"]
    assert receipt["idempotent"] is False
    with store.connect() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM runs WHERE task_id=?", (task_id,)).fetchone()[
                0
            ]
            == 0
        )
        status = connection.execute(
            "SELECT task_sha256,plan_sha256,state,receipt_sha256 FROM task_status WHERE task_id=?",
            (task_id,),
        ).fetchone()
        assert status is not None
        assert status["task_sha256"] == receipt["task_sha256"]
        assert status["plan_sha256"] == receipt["plan_sha256"]
        assert status["state"] == "verified"
        assert status["receipt_sha256"] == receipt["receipt_sha256"]
    projection_replay = store.replay_projection()
    assert projection_replay["matches_current"] is True
    effective, _, _ = authoritative_task_registry(registry, store)
    stamp = verification_stamp(effective, store, task_id)
    assert stamp["receipt_sha256"] == receipt["receipt_sha256"]
    assert stamp["task_sha256"] == receipt["task_sha256"]
    assert stamp["plan_sha256"] == receipt["plan_sha256"]


def test_apply_blocks_claim_from_dispatcher_instantiated_before_closeout(
    registry_factory, tmp_path: Path
) -> None:
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    stale_dispatcher = Dispatcher(registry, store)
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    preview = preview_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW
    )
    apply_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"], now=NOW,
    )
    with pytest.raises(NoEligibleTask, match="state is verified"):
        stale_dispatcher.claim_next(
            "worker", ("repository",), reconcile_first=False
        )
    with store.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM runs WHERE task_id=?", (task_id,)
        ).fetchone()[0] == 0



def test_idempotent_replay_backfills_historical_task_projection(
    registry_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    preview = preview_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW
    )
    real_append = store.append_task_projection_delta
    monkeypatch.setattr(
        store, "append_task_projection_delta", lambda *args, **kwargs: None
    )
    first = apply_task_no_run_closeout(
        registry,
        store,
        task_id,
        evidence,
        reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
        now=NOW,
    )
    assert first["idempotent"] is False
    with pytest.raises(StateError, match="replayed state projection does not match"):
        store.replay_projection()

    monkeypatch.setattr(store, "append_task_projection_delta", real_append)
    second = apply_task_no_run_closeout(
        registry,
        store,
        task_id,
        evidence,
        reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
        now=NOW,
    )
    assert second["idempotent"] is True
    assert store.replay_projection()["matches_current"] is True

    with store.connect() as connection:
        event_count = connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    third = apply_task_no_run_closeout(
        registry,
        store,
        task_id,
        evidence,
        reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
        now=NOW,
    )
    assert third["idempotent"] is True
    with store.connect() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            == event_count
        )


def test_idempotent_replay_refuses_unrelated_drift_while_backfilling(
    registry_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    preview = preview_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW
    )
    real_append = store.append_task_projection_delta
    monkeypatch.setattr(
        store, "append_task_projection_delta", lambda *args, **kwargs: None
    )
    apply_task_no_run_closeout(
        registry,
        store,
        task_id,
        evidence,
        reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
        now=NOW,
    )
    monkeypatch.setattr(store, "append_task_projection_delta", real_append)
    with store.immediate() as connection:
        connection.execute(
            "INSERT INTO task_status("
            "task_id,state,receipt_sha256,updated_at,task_sha256,plan_sha256"
            ") VALUES(?,?,?,?,?,?)",
            ("UNRELATED-TASK", "verified", "a" * 64, NOW, "b" * 64, "c" * 64),
        )

    with pytest.raises(StateError, match="refuses unrelated StateStore drift"):
        apply_task_no_run_closeout(
            registry,
            store,
            task_id,
            evidence,
            reviewer=REVIEWER,
            expected_preview_sha256=preview["preview_sha256"],
            now=NOW,
        )


def test_idempotent_replay_ignores_unrelated_drift_when_target_is_journaled(
    registry_factory, tmp_path: Path
) -> None:
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    preview = preview_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW
    )
    first = apply_task_no_run_closeout(
        registry,
        store,
        task_id,
        evidence,
        reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
        now=NOW,
    )
    assert first["idempotent"] is False
    with store.immediate() as connection:
        connection.execute(
            "INSERT INTO task_status("
            "task_id,state,receipt_sha256,updated_at,task_sha256,plan_sha256"
            ") VALUES(?,?,?,?,?,?)",
            ("UNRELATED-TASK", "verified", "a" * 64, NOW, "b" * 64, "c" * 64),
        )
    with store.connect() as connection:
        event_count = connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    second = apply_task_no_run_closeout(
        registry,
        store,
        task_id,
        evidence,
        reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
        now=NOW,
    )
    assert second["idempotent"] is True
    with store.connect() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            == event_count
        )




def test_idempotent_replay_skips_unrelated_root_mismatch_when_target_is_journaled(
    registry_factory, tmp_path: Path
) -> None:
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    preview = preview_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW
    )
    first = apply_task_no_run_closeout(
        registry,
        store,
        task_id,
        evidence,
        reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
        now=NOW,
    )
    assert first["idempotent"] is False

    store.set_initiative_state("INIT-A", "active")
    with store.immediate() as connection:
        connection.execute(
            "UPDATE initiative_status SET state='waiting' WHERE initiative_id='INIT-A'"
        )
    store.set_initiative_state("INIT-B", "active")
    with pytest.raises(StateError, match="projection replay root digest mismatch"):
        store.replay_projection()
    with store.connect() as connection:
        event_count = connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        repair_count = connection.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='state-projection-repair-v1'"
        ).fetchone()[0]

    second = apply_task_no_run_closeout(
        registry,
        store,
        task_id,
        evidence,
        reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
        now=NOW,
    )
    assert second["idempotent"] is True
    with store.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == event_count
        assert connection.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='state-projection-repair-v1'"
        ).fetchone()[0] == repair_count
    with pytest.raises(StateError, match="projection replay root digest mismatch"):
        store.replay_projection()


def test_idempotent_replay_backfills_multiple_historical_tasks_atomically(
    registry_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = registry_factory(task_count=2)
    registry = Registry.load(root)
    state_root = tmp_path / "multi-state"
    store = StateStore(state_root / "bureau.sqlite3", state_root)
    task_ids = sorted(registry.tasks)
    with store.immediate() as connection:
        for task_id in task_ids:
            task_specs.put(
                connection,
                registry.tasks[task_id].raw,
                idempotency_key=f"seed-no-run-closeout-{task_id}",
                expected_revision=None,
                source="test-seed",
            )
    real_append = store.append_task_projection_delta
    monkeypatch.setattr(
        store, "append_task_projection_delta", lambda *args, **kwargs: None
    )
    for task_id in task_ids:
        evidence = _evidence_path(tmp_path, registry, store, task_id)
        preview = preview_task_no_run_closeout(
            registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW
        )
        receipt = apply_task_no_run_closeout(
            registry,
            store,
            task_id,
            evidence,
            reviewer=REVIEWER,
            expected_preview_sha256=preview["preview_sha256"],
            now=NOW,
        )
        assert receipt["idempotent"] is False
    monkeypatch.setattr(store, "append_task_projection_delta", real_append)
    with pytest.raises(StateError, match="replayed state projection does not match"):
        store.replay_projection()

    target = task_ids[0]
    evidence = _evidence_path(tmp_path, registry, store, target)
    preview = preview_task_no_run_closeout(
        registry, store, target, evidence, reviewer=REVIEWER, now=NOW
    )
    with store.connect() as connection:
        before = connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    receipt = apply_task_no_run_closeout(
        registry,
        store,
        target,
        evidence,
        reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
        now=NOW,
    )
    assert receipt["idempotent"] is True
    assert store.replay_projection()["matches_current"] is True
    with store.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == before + 1

    other = task_ids[1]
    evidence = _evidence_path(tmp_path, registry, store, other)
    preview = preview_task_no_run_closeout(
        registry, store, other, evidence, reviewer=REVIEWER, now=NOW
    )
    with store.connect() as connection:
        before = connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    receipt = apply_task_no_run_closeout(
        registry,
        store,
        other,
        evidence,
        reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
        now=NOW,
    )
    assert receipt["idempotent"] is True
    with store.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == before


def test_idempotent_replay_repairs_later_root_mismatch(
    registry_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    preview = preview_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW
    )
    real_append = store.append_task_projection_delta
    monkeypatch.setattr(
        store, "append_task_projection_delta", lambda *args, **kwargs: None
    )
    apply_task_no_run_closeout(
        registry,
        store,
        task_id,
        evidence,
        reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
        now=NOW,
    )
    monkeypatch.setattr(store, "append_task_projection_delta", real_append)
    with store.immediate() as connection:
        connection.execute(
            "INSERT INTO initiative_status(initiative_id,state,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(initiative_id) DO UPDATE SET "
            "state=excluded.state,updated_at=excluded.updated_at",
            ("BUR-TEST-001", "active", NOW),
        )
        store.event(
            connection,
            "initiative-state-set",
            {"initiative_id": "BUR-TEST-001", "state": "active"},
            initiative_id="BUR-TEST-001",
        )
    with pytest.raises(StateError, match="projection replay root digest mismatch"):
        store.replay_projection()

    evidence = _evidence_path(tmp_path, registry, store, task_id)
    preview = preview_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW
    )
    receipt = apply_task_no_run_closeout(
        registry,
        store,
        task_id,
        evidence,
        reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
        now=NOW,
    )
    assert receipt["idempotent"] is True
    replay = store.replay_projection()
    assert replay["matches_current"] is True
    assert replay["repair_checkpoint_count"] == 1


def test_apply_is_idempotent_for_same_verified_receipt(registry_factory, tmp_path: Path) -> None:
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    preview = preview_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW
    )
    first = apply_task_no_run_closeout(
        registry,
        store,
        task_id,
        evidence,
        reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
        now=NOW,
    )
    revision = _current_spec(store, task_id)["revision"]

    second = apply_task_no_run_closeout(
        registry,
        store,
        task_id,
        evidence,
        reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
        now=NOW,
    )

    assert second["idempotent"] is True
    assert second["receipt_sha256"] == first["receipt_sha256"]
    assert _current_spec(store, task_id)["revision"] == revision


def test_preview_rejects_symlink_evidence(registry_factory, tmp_path: Path) -> None:
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    linked = tmp_path / "linked-evidence.json"
    linked.symlink_to(evidence)

    with pytest.raises(StateError, match="regular non-symlink"):
        preview_task_no_run_closeout(registry, store, task_id, linked, reviewer=REVIEWER, now=NOW)


def test_preview_rejects_any_existing_bureau_run(registry_factory, tmp_path: Path) -> None:
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    Dispatcher(registry, store).claim_next("worker", ("repository",))
    evidence = _evidence_path(tmp_path, registry, store, task_id)

    with pytest.raises(StateError, match="Bureau run"):
        preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW)


def _failed_run_rows(store, task_id):
    with store.connect() as connection:
        return [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM runs WHERE task_id=? ORDER BY run_id", (task_id,)
            )
        ]


def _bind_failed_history(evidence, store, task_id):
    bundle = json.loads(evidence.read_text())
    bundle["allow_terminal_failed_runs"] = True
    for item in bundle["evidence"].values():
        item["observed_at"] = legacy.utc_now()
    evidence.write_text(json.dumps(bundle))
    return [
        {
            "run_id": row["run_id"],
            "run_sha256": legacy.sha256_json(row),
            "run_hash_schema_version": 1,
        }
        for row in _failed_run_rows(store, task_id)
    ]


@pytest.mark.parametrize("repair_projection", [False, True])
def test_failed_run_history_explicit_closeout(
    registry_factory, tmp_path, monkeypatch, repair_projection
):
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    dispatcher = Dispatcher(registry, store)
    run_id = dispatcher.claim_next("worker", ("repository",))["run"]["run_id"]
    fail_run(store, run_id, "historical execution failed")
    if repair_projection:
        second = dispatcher.claim_next("worker", ("repository",))["run"]["run_id"]
        fail_run(store, second, "another historical execution failed")
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    with pytest.raises(StateError, match="Bureau run"):
        preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER)
    history = _bind_failed_history(evidence, store, task_id)
    before = _failed_run_rows(store, task_id)
    preview = preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER)
    assert preview["no_run_proven"] is False
    assert preview["terminal_failed_runs"] == history
    append_projection = store.append_task_projection_delta
    if repair_projection:
        monkeypatch.setattr(store, "append_task_projection_delta", lambda *_a, **_kw: None)
    result = apply_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
    )
    assert result["no_run_proven"] is False
    assert result["terminal_failed_runs"] == history
    assert _current_spec(store, task_id)["spec"]["state"] == "verified"
    assert _failed_run_rows(store, task_id) == before
    assert store.run(run_id)["reservations"] == []
    with store.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 0
    if repair_projection:
        with pytest.raises(StateError, match="replayed state projection does not match"):
            store.replay_projection()
    else:
        assert store.replay_projection()["matches_current"] is True
    monkeypatch.setattr(store, "append_task_projection_delta", append_projection)
    again = apply_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
    )
    assert again["idempotent"] is True
    assert again["receipt_sha256"] == result["receipt_sha256"]
    assert store.replay_projection()["matches_current"] is True
    assert _failed_run_rows(store, task_id) == before


@pytest.mark.parametrize("state", ["claimed", "cancelled", "orphaned", "succeeded"])
def test_failed_run_history_rejects_other_states(registry_factory, tmp_path, state):
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    run_id = Dispatcher(registry, store).claim_next("worker", ("repository",))["run"]["run_id"]
    if state != "claimed":
        # Deliberately model corrupt/unsupported history in this isolated test DB.
        with store.immediate() as connection:
            connection.execute("UPDATE runs SET state=? WHERE run_id=?", (state, run_id))
            connection.execute("DELETE FROM reservations WHERE run_id=?", (run_id,))
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    _bind_failed_history(evidence, store, task_id)
    with pytest.raises(StateError, match="terminal failed"):
        preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER)


@pytest.mark.parametrize(
    "condition", ["reservation", "external", "receipt", "envelope", "opt-in", "unbound-lease"]
)
def test_failed_run_history_rejects_ambiguous_evidence(registry_factory, tmp_path, condition):
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    run_id = Dispatcher(registry, store).claim_next("worker", ("repository",))["run"]["run_id"]
    fail_run(store, run_id, "historical failure")
    with store.immediate() as connection:
        if condition == "reservation":
            connection.execute(
                "INSERT INTO reservations VALUES(?,?,?,?,?)",
                (run_id, "repo.test", "write", 1, legacy.utc_now()),
            )
        elif condition == "external":
            connection.execute("UPDATE runs SET external_id=? WHERE run_id=?", ("unknown", run_id))
        elif condition == "receipt":
            connection.execute(
                "INSERT INTO receipts VALUES(?,?,?,?)", (run_id, "{}", "0" * 64, legacy.utc_now())
            )
        elif condition == "envelope":
            connection.execute(
                "UPDATE runs SET envelope_sha256=? WHERE run_id=?", ("0" * 64, run_id)
            )
        elif condition == "unbound-lease":
            envelope = json.loads(connection.execute(
                "SELECT envelope_json FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()[0])
            assert envelope.get("claim_intent") is None
            envelope["lease_binding"] = {"owner_id": "unbound"}
            connection.execute(
                "UPDATE runs SET envelope_json=?, envelope_sha256=? WHERE run_id=?",
                (json.dumps(envelope), legacy.sha256_json(envelope), run_id),
            )
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    _bind_failed_history(evidence, store, task_id)
    if condition == "opt-in":
        bundle = json.loads(evidence.read_text())
        bundle["allow_terminal_failed_runs"] = "true"
        evidence.write_text(json.dumps(bundle))
    with pytest.raises(StateError, match="terminal failed"):
        preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER)
    assert _current_spec(store, task_id)["spec"]["state"] == "ready"


def test_failed_run_history_blocks_concurrent_pickup(registry_factory, tmp_path):
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    dispatcher = Dispatcher(registry, store)
    first = dispatcher.claim_next("worker", ("repository",))["run"]["run_id"]
    fail_run(store, first, "historical failure")
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    _bind_failed_history(evidence, store, task_id)
    preview = preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER)
    second = dispatcher.claim_next("worker", ("repository",))["run"]["run_id"]
    assert second != first
    with pytest.raises(StateError, match="terminal failed"):
        apply_task_no_run_closeout(
            registry, store, task_id, evidence, reviewer=REVIEWER,
            expected_preview_sha256=preview["preview_sha256"],
        )
    assert _current_spec(store, task_id)["spec"]["state"] == "ready"


def test_failed_run_history_rejects_changed_failed_row_at_apply(registry_factory, tmp_path):
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    run_id = Dispatcher(registry, store).claim_next("worker", ("repository",))["run"]["run_id"]
    fail_run(store, run_id, "historical failure")
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    _bind_failed_history(evidence, store, task_id)
    preview = preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER)
    with store.immediate() as connection:
        connection.execute("UPDATE runs SET error=? WHERE run_id=?", ("changed error", run_id))
    with pytest.raises(StateError, match="preview changed before apply"):
        apply_task_no_run_closeout(
            registry, store, task_id, evidence, reviewer=REVIEWER,
            expected_preview_sha256=preview["preview_sha256"],
        )
    assert _current_spec(store, task_id)["spec"]["state"] == "ready"


@pytest.mark.parametrize("repair_projection", [False, True])
@pytest.mark.parametrize("helper", [False, True])
def test_failed_run_history_rejects_live_pickup_lease(
    registry_factory, tmp_path, monkeypatch, repair_projection, helper
):
    from test_v2 import coordinated_lease_database, prepare_coordinated_registry, setup

    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    with store.immediate() as connection:
        task_specs.put(
            connection, registry.tasks[task_id].raw,
            idempotency_key="seed-failed-history-coordinated",
            expected_revision=None, source="test-seed",
        )
    dispatcher = Dispatcher(registry, store)
    intent = dispatcher.claim_intent(
        "operator", ("repository",), task_id=task_id,
        base_dir=tmp_path / "worktrees", approved=True,
    )["intent"]
    binding, database = coordinated_lease_database(tmp_path / "leases", intent)
    dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    reason = "historical failed execution"
    if helper:
        store.bind(intent["run_id"], "grabowski", "a" * 24)
        reason += " receipt " + "b" * 64
    fail_run(store, intent["run_id"], reason)
    from bureau.task_closeout import _terminal_failed_history

    # A valid intent/envelope must also bind the current historical run row.
    # Restore the fixture within the same transaction so replay history is unchanged.
    with store.immediate() as connection:
        connection.execute(
            "UPDATE runs SET plan_sha256=? WHERE run_id=?", ("0" * 64, intent["run_id"])
        )
        with pytest.raises(StateError, match="claim binding mismatch"):
            _terminal_failed_history(connection, task_id, allow_failed=True)
        connection.execute(
            "UPDATE runs SET plan_sha256=? WHERE run_id=?",
            (intent["plan_sha256"], intent["run_id"]),
        )
    # The committed lease binding selects the authoritative DB, not a process default.
    _, wrong_default = coordinated_lease_database(
        tmp_path / "other-store", intent, omit=set(intent["required_resource_keys"])
    )
    monkeypatch.setattr(runtime_refresh, "DEFAULT_GRABOWSKI_RESOURCE_DB", wrong_default)
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    _bind_failed_history(evidence, store, task_id)
    with pytest.raises(StateError, match="live or ambiguous pickup leases"):
        preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER)
    with sqlite3.connect(database) as connection:
        connection.execute("DELETE FROM leases")
    if helper:
        import datetime

        monkeypatch.setattr(runtime_refresh, "DEFAULT_GRABOWSKI_RESOURCE_DB", database)
        row = _failed_run_rows(store, task_id)[0]
        created = datetime.datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        started = int(created.timestamp())
        tasks = database.with_name("tasks.sqlite3")
        with pytest.raises(StateError, match="external executor receipt unavailable"):
            preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER)
        assert not tasks.exists()
        with sqlite3.connect(database) as db:
            db.execute("CREATE TABLE task_terminalizations(task_id, attempt, terminal_state, "
                       "phase, lease_owner_id, requested_resource_keys_json, transition_sha256, "
                       "lifecycle_receipt_sha256, projected_at_unix)")
            db.execute("INSERT INTO task_terminalizations VALUES (?,1,'failed','projected',"
                       "?,'[]',?,?,?)", ("a" * 24, "task:" + "a" * 24, "c" * 64, "b" * 64, started))
        with sqlite3.connect(tasks) as db:
            db.execute("CREATE TABLE tasks(task_id, attempt, state, lease_owner_id, "
                       "resource_keys_json, terminalization_sha256, lifecycle_receipt_sha256, "
                       "created_at_unix, terminalized_at_unix, external_run_id, "
                       "execution_envelope_sha256, chronik_context_json)")
            db.execute("INSERT INTO tasks VALUES (?,1,'failed',?,'[]',?,?,?,?,NULL,NULL,?)",
                       ("a" * 24, "task:" + "a" * 24, "c" * 64, "b" * 64, started, started,
                        json.dumps({"bureau_task_id": task_id})))
        for change in (
            "attempt=2", "state='running'", "lifecycle_receipt_sha256='wrong'",
            "chronik_context_json='{}'", "external_run_id='bound'",
        ):
            with sqlite3.connect(tasks) as db:
                db.execute("UPDATE tasks SET " + change)
            with pytest.raises(StateError, match="terminal receipt mismatch"):
                preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER)
            with sqlite3.connect(tasks) as db:
                db.execute("UPDATE tasks SET attempt=1,state='failed',lifecycle_receipt_sha256=?,"
                           "chronik_context_json=?,external_run_id=NULL",
                           ("b" * 64, json.dumps({"bureau_task_id": task_id})))
    preview = preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER)
    unavailable = database.with_suffix(".unavailable")
    database.rename(unavailable)
    try:
        with pytest.raises(StateError, match="live or ambiguous pickup leases"):
            apply_task_no_run_closeout(
                registry, store, task_id, evidence, reviewer=REVIEWER,
                expected_preview_sha256=preview["preview_sha256"],
            )
    finally:
        unavailable.rename(database)
    before = _failed_run_rows(store, task_id)
    append_projection = store.append_task_projection_delta
    if repair_projection:
        monkeypatch.setattr(store, "append_task_projection_delta", lambda *_a, **_kw: None)
    result = apply_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
    )
    assert result["status"] == "verified"
    assert _failed_run_rows(store, task_id) == before
    if repair_projection:
        with pytest.raises(StateError, match="replayed state projection does not match"):
            store.replay_projection()
    else:
        assert store.replay_projection()["matches_current"] is True
    monkeypatch.setattr(store, "append_task_projection_delta", append_projection)
    # A committed receipt must remain replayable after the historical external
    # lease database is lost. No new closeout may be authorized in that state.
    database.rename(unavailable)
    try:
        again = apply_task_no_run_closeout(
            registry, store, task_id, evidence, reviewer=REVIEWER,
            expected_preview_sha256=preview["preview_sha256"],
        )
        assert again["idempotent"] is True
        assert again["receipt_sha256"] == result["receipt_sha256"]
        assert store.replay_projection()["matches_current"] is True
        assert _failed_run_rows(store, task_id) == before
    finally:
        unavailable.rename(database)


@pytest.mark.parametrize("condition", [
    "released", "live", "expired", "missing_event", "no_opt_in",
    "concurrent_pickup", "replay_without_db", "projection_repair", "mixed",
])
def test_canonical_released_orphan_history_closeout(
    registry_factory, tmp_path, monkeypatch, condition,
):
    from test_v2 import coordinated_lease_database, prepare_coordinated_registry, setup

    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    with store.immediate() as connection:
        task_specs.put(
            connection, registry.tasks[task_id].raw,
            idempotency_key="seed-orphan-history-coordinated",
            expected_revision=None, source="test-seed",
        )
    dispatcher = Dispatcher(registry, store)
    intent = dispatcher.claim_intent(
        "operator", ("repository",), task_id=task_id,
        base_dir=tmp_path / "worktrees", approved=True,
    )["intent"]
    binding, database = coordinated_lease_database(tmp_path / "leases", intent)
    dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    run_id = intent["run_id"]
    with store.immediate() as connection:
        connection.execute(
            "UPDATE runs SET heartbeat_at='2000-01-01T00:00:00Z' WHERE run_id=?",
            (run_id,),
        )
    assert dispatcher.reconcile(stale_after=1)["orphaned"] == [run_id]
    assert store.run(run_id)["state"] == "orphaned"
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    _bind_failed_history(evidence, store, task_id)
    bundle = json.loads(evidence.read_text())
    if condition != "no_opt_in":
        bundle["allow_terminal_orphaned_runs"] = True
    evidence.write_text(json.dumps(bundle))
    if condition == "missing_event":
        with store.immediate() as connection:
            connection.execute(
                "DELETE FROM events WHERE run_id=? AND event_type='run-orphaned'", (run_id,)
            )
    if condition != "live":
        with sqlite3.connect(database) as connection:
            if condition == "expired":
                connection.execute(
                    "UPDATE leases SET acquired_at_unix=1, updated_at_unix=1, expires_at_unix=2"
                )
            else:
                connection.execute("DELETE FROM leases")
    if condition in {"live", "expired", "missing_event", "no_opt_in"}:
        with pytest.raises(StateError):
            preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER)
        assert _current_spec(store, task_id)["spec"]["state"] == "ready"
        return
    def claim_other():
        other_intent = dispatcher.claim_intent(
            "other", ("repository",), task_id=task_id,
            base_dir=tmp_path / "worktrees", approved=True,
        )["intent"]
        other_binding, other_db = coordinated_lease_database(
            tmp_path / "other-leases", other_intent,
        )
        other = dispatcher.commit_claim_intent(
            other_intent, other_binding, resource_db=other_db,
        )
        return other["run"]["run_id"], other_db

    if condition == "mixed":
        other_id, other_db = claim_other()
        fail_run(store, other_id, "historical execution failed")
        with sqlite3.connect(other_db) as connection:
            connection.execute("DELETE FROM leases")
        _bind_failed_history(evidence, store, task_id)
    before = _failed_run_rows(store, task_id)
    preview = preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER)
    assert preview["no_run_proven"] is False
    if condition == "mixed":
        failed = next(row for row in before if row["run_id"] == other_id)
        assert preview["terminal_failed_runs"] == [{
            "run_id": other_id, "run_sha256": legacy.sha256_json(failed),
            "run_hash_schema_version": 1,
        }]
    else:
        assert "terminal_failed_runs" not in preview
    assert preview["terminal_orphaned_runs"] == [{
        "run_id": run_id, "run_sha256": legacy.sha256_json(
            next(row for row in before if row["run_id"] == run_id)
        ),
        "run_hash_schema_version": 1, "run_state": "orphaned",
    }]
    if condition == "concurrent_pickup":
        other_id, _ = claim_other()
        assert other_id != run_id
        with pytest.raises(StateError):
            apply_task_no_run_closeout(
                registry, store, task_id, evidence, reviewer=REVIEWER,
                expected_preview_sha256=preview["preview_sha256"],
            )
        return
    real_append = store.append_task_projection_delta
    if condition == "projection_repair":
        monkeypatch.setattr(store, "append_task_projection_delta", lambda *_a, **_kw: None)
    result = apply_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
    )
    assert result["status"] == "verified"
    assert result["terminal_orphaned_runs"] == preview["terminal_orphaned_runs"]
    assert _failed_run_rows(store, task_id) == before
    assert _current_spec(store, task_id)["spec"]["state"] == "verified"
    monkeypatch.setattr(store, "append_task_projection_delta", real_append)
    unavailable = database.with_suffix(".unavailable")
    if condition == "replay_without_db":
        database.rename(unavailable)
    try:
        again = apply_task_no_run_closeout(
            registry, store, task_id, evidence, reviewer=REVIEWER,
            expected_preview_sha256=preview["preview_sha256"],
        )
        assert again["idempotent"] is True
        assert again["receipt_sha256"] == result["receipt_sha256"]
        assert again["terminal_orphaned_runs"] == result["terminal_orphaned_runs"]
        assert _failed_run_rows(store, task_id) == before
        assert store.replay_projection()["matches_current"] is True
    finally:
        if condition == "replay_without_db":
            unavailable.rename(database)


def test_failed_run_history_schema_extension_preserves_receipt(registry_factory, tmp_path):
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    run_id = Dispatcher(registry, store).claim_next("worker", ("repository",))["run"]["run_id"]
    fail_run(store, run_id, "historical failure")
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    _bind_failed_history(evidence, store, task_id)
    before = _failed_run_rows(store, task_id)
    preview = preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER)
    first = apply_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
    )
    with store.immediate() as connection:
        connection.execute("ALTER TABLE runs ADD COLUMN later_optional TEXT")
    second = apply_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"],
    )
    assert second["idempotent"] is True
    assert second["receipt_sha256"] == first["receipt_sha256"]
    assert store.replay_projection()["matches_current"] is True
    assert _failed_run_rows(store, task_id) == [
        dict(row, later_optional=None) for row in before
    ]


def test_failed_run_history_requires_post_failure_acceptance(registry_factory, tmp_path):
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    run_id = Dispatcher(registry, store).claim_next("worker", ("repository",))["run"]["run_id"]
    fail_run(store, run_id, "historical failure")
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    _bind_failed_history(evidence, store, task_id)
    bundle = json.loads(evidence.read_text())
    from datetime import datetime, timedelta, timezone
    before_failure = datetime.fromisoformat(
        _failed_run_rows(store, task_id)[0]["updated_at"].replace("Z", "+00:00")
    ) - timedelta(seconds=1)
    for item in bundle["evidence"].values():
        item["observed_at"] = before_failure.astimezone(timezone.utc).isoformat()
    evidence.write_text(json.dumps(bundle))
    with pytest.raises(StateError, match="observed after the last failure"):
        preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER)


def test_preview_rejects_reviewer_equal_to_evidence_producer(
    registry_factory, tmp_path: Path
) -> None:
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    evidence = _evidence_path(tmp_path, registry, store, task_id, observer=REVIEWER)

    with pytest.raises(StateError, match="reviewer must differ"):
        preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW)


def test_preview_rejects_whitespace_padded_reviewer_identity(
    registry_factory, tmp_path: Path
) -> None:
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    evidence = _evidence_path(
        tmp_path, registry, store, task_id, observer=f"  {REVIEWER}  "
    )
    with pytest.raises(StateError, match="reviewer must differ"):
        preview_task_no_run_closeout(
            registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW
        )


def test_rejects_caller_supplied_github_acceptance(registry_factory, tmp_path: Path) -> None:
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    current = _current_spec(store, task_id)
    assert current is not None
    mutated = json.loads(json.dumps(current["spec"]))
    mutated["acceptance"] = [
        {
            "id": "proof",
            "assertion": "PR merged",
            "evidence_type": "object",
            "verifier": "code_merged",
            "verifier_config": {
                "repository": "heimgewebe/example",
                "pull_request": 1,
                "head_sha": "1" * 40,
                "base_ref": "main",
            },
        }
    ]
    with store.immediate() as connection:
        task_specs.put(
            connection,
            mutated,
            idempotency_key="change-to-non-manual",
            expected_revision=current["revision"],
            source="test",
        )
    _task, task_sha256, current_plan_sha256 = _bound_context(registry, store, task_id)
    bundle = {
        "schema_version": 1,
        "kind": BUNDLE_KIND,
        "task_id": task_id,
        "task_sha256": task_sha256,
        "plan_sha256": current_plan_sha256,
        "evidence": {"proof": {}},
    }
    evidence = tmp_path / "non-manual-evidence.json"
    evidence.write_text(json.dumps(bundle), encoding="utf-8")

    with pytest.raises(StateError, match="supports only manual_observation"):
        preview_task_no_run_closeout(registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW)


def test_apply_rejects_changed_preview(registry_factory, tmp_path: Path) -> None:
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    preview = preview_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW
    )
    current = _current_spec(store, task_id)
    assert current is not None
    mutated = json.loads(json.dumps(current["spec"]))
    mutated["title"] = "Changed after preview"
    with store.immediate() as connection:
        task_specs.put(
            connection,
            mutated,
            idempotency_key="preview-drift",
            expected_revision=current["revision"],
            source="test",
        )

    with pytest.raises(StateError, match=r"binding mismatch|preview changed"):
        apply_task_no_run_closeout(
            registry,
            store,
            task_id,
            evidence,
            reviewer=REVIEWER,
            expected_preview_sha256=preview["preview_sha256"],
            now=NOW,
        )


def test_cli_preview_is_read_only_and_apply_is_coordination_mutation() -> None:
    preview = bureau_cli.parser().parse_args(
        [
            "task-no-run-closeout",
            "BUR-TEST-001-T001",
            "--evidence",
            "/tmp/evidence.json",
            "--reviewer",
            REVIEWER,
        ]
    )
    apply = bureau_cli.parser().parse_args(
        [
            "task-no-run-closeout",
            "BUR-TEST-001-T001",
            "--evidence",
            "/tmp/evidence.json",
            "--reviewer",
            REVIEWER,
            "--apply",
            "--expected-preview-sha256",
            "a" * 64,
        ]
    )

    assert bureau_cli._command_mutates(preview) is False
    assert bureau_cli._command_effect_scope(preview) == "read_only"
    assert bureau_cli._command_mutates(apply) is True
    assert bureau_cli._command_effect_scope(apply) == "coordination_state_mutation"



def test_reopened_no_run_verification_is_historical_not_current(
    registry_factory, tmp_path: Path,
) -> None:
    from bureau.status_projection import status_projection

    root, registry, store, task_id = _setup(registry_factory, tmp_path)
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    preview = preview_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER, now=NOW
    )
    receipt = apply_task_no_run_closeout(
        registry, store, task_id, evidence, reviewer=REVIEWER,
        expected_preview_sha256=preview["preview_sha256"], now=NOW,
    )
    verified = _current_spec(store, task_id)
    revised = json.loads(json.dumps(verified["spec"]))
    revised["state"] = "ready"
    revised["title"] = "Reopened with genuinely new acceptance work"
    revised["metadata"].pop("verification")
    if not revised["metadata"]:
        revised.pop("metadata")
    store.put_task_spec(
        revised, idempotency_key="native-reopen-after-closeout",
        expected_revision=verified["revision"], source="test-reopen",
    )
    current = _current_spec(store, task_id)
    effective, _, _ = authoritative_task_registry(registry, store)

    def state_dump():
        with store.connect() as connection:
            return list(connection.iterdump())

    before = state_dump()
    with store.connect() as connection:
        assert store.overlays(connection, effective)[task_id] == "ready"
        historical = task_specs.get_revision(connection, task_id, verified["revision"])
        assert historical["spec"] == verified["spec"]
    for selector in (None, "repo.alpha", "repo.beta"):
        projection = status_projection(root, state_root=store.state_root,
                                       repository_scope=selector)
        assert projection["healthy"] is True
        item = next(x for x in projection["tasks"] if x["task_id"] == task_id)
        assert item["effective_state"] == "ready"
        assert not item["stale_reasons"]
        finding = next(x for x in item["findings"]
                       if x["code"] == "historical-verification-reopened")
        proof = finding["historical_verification"]
        assert proof["receipt_sha256"] == receipt["receipt_sha256"]
        assert proof["task_spec_revision"] == verified["revision"]
        assert proof["current_task_spec_revision"] == current["revision"]
    with pytest.raises(StateError, match="no current verification"):
        verification_stamp(effective, store, task_id)
    assert state_dump() == before

    # Negative fixture only: syntactically valid but unrelated receipt digest.
    with store.immediate() as connection:
        connection.execute("UPDATE task_status SET receipt_sha256=? WHERE task_id=?",
                           ("a" * 64, task_id))
    for selector in (None, "repo.alpha", "repo.beta"):
        projection = status_projection(root, state_root=store.state_root,
                                       repository_scope=selector)
        assert projection["healthy"] is False
        item = next(x for x in projection["tasks"] if x["task_id"] == task_id)
        assert item["effective_state"] == "stale"
    with store.immediate() as connection:
        connection.execute(
            "UPDATE task_status SET receipt_sha256=?,plan_sha256=? WHERE task_id=?",
            (receipt["receipt_sha256"], "b" * 64, task_id),
        )
    assert status_projection(root, state_root=store.state_root)["healthy"] is False


def _mixed_target(registry_factory, tmp_path, monkeypatch):
    # Reduced gh pr view 2530 (validate run 48933070355), with its actual merge identity.
    detail = {
        "baseRefName": "main",
        "headRefOid": "5dc9c06019ab32c991c8fa0d2ef31b363a227e3d",
        "isDraft": False,
        "mergeCommit": {"oid": "19a58d56b16bd30b8b78c6f9cdc0b143c1af78f2"},
        "mergedAt": "2026-12-12T05:18:29Z",
        "number": 2530,
        "state": "MERGED",
        "statusCheckRollup": [
            {"name": "validate (3.10)", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "validate (3.12)", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ],
        "url": "https://github.com/heimgewebe/bureau/pull/2530",
    }
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    current = _current_spec(store, task_id)
    spec = current["spec"]
    target = {
        "repository": "heimgewebe/bureau",
        "pull_request": detail["number"],
        "head_sha": detail["headRefOid"],
        "base_ref": detail["baseRefName"],
    }
    spec["acceptance"].extend(
        [
            {
                "id": "merged",
                "assertion": "Exact PR merged",
                "evidence_type": "object",
                "verifier": "code_merged",
                "verifier_config": target,
            },
            {
                "id": "green",
                "assertion": "Both checks green",
                "evidence_type": "object",
                "verifier": "required_ci_green",
                "verifier_config": {
                    **target,
                    "required_checks": ["validate (3.10)", "validate (3.12)"],
                },
            },
        ]
    )
    with store.immediate() as connection:
        task_specs.put(
            connection,
            spec,
            idempotency_key="mixed-criteria",
            expected_revision=current["revision"],
            source="test",
        )
    evidence = _evidence_path(tmp_path, registry, store, task_id)
    evidence.write_text(evidence.read_text().replace(OBSERVED_AT, "2026-12-12T09:59:00Z"))
    reads = []

    def github(args):
        assert args[:5] == ["pr", "view", "2530", "--repo", "heimgewebe/bureau"]
        reads.append(args)
        return detail

    monkeypatch.setattr(runtime_refresh, "gh_json", github)
    return (registry, store, task_id, evidence), reads, detail


def test_mixed_closeout_one_read_per_target_and_fresh_apply(
    registry_factory, tmp_path, monkeypatch
):
    args, reads, detail = _mixed_target(registry_factory, tmp_path, monkeypatch)
    now = "2026-12-12T10:00:00Z"
    preview = preview_task_no_run_closeout(*args, reviewer=REVIEWER, now=now)
    assert len(reads) == 1
    assert set(preview["authentications"]) >= {"merged", "green"}
    digest = preview["preview_sha256"]
    result = apply_task_no_run_closeout(
        *args, reviewer=REVIEWER, now="2026-12-12T10:00:01Z", expected_preview_sha256=digest
    )
    assert len(reads) == 2
    receipt = result["verification"]["receipt"]
    generated = receipt["generated_evidence"]
    assert generated["merged"]["facts"]["merge_commit_sha"] == detail["mergeCommit"]["oid"]
    assert set(receipt["evidence"]).isdisjoint(generated)
    assert result["status"] == "verified"
    again = apply_task_no_run_closeout(
        *args, reviewer=REVIEWER, now="2026-12-12T10:00:02Z", expected_preview_sha256=digest
    )
    assert again["idempotent"] and again["receipt_sha256"] == result["receipt_sha256"]


@pytest.mark.parametrize("change", ["head", "merge", "missing", "failed", "provider", "foreign"])
def test_mixed_closeout_rejects_drift(registry_factory, tmp_path, monkeypatch, change):
    args, _, detail = _mixed_target(registry_factory, tmp_path, monkeypatch)
    now = "2026-12-12T10:00:00Z"
    preview = preview_task_no_run_closeout(*args, reviewer=REVIEWER, now=now)
    if change == "head":
        detail["headRefOid"] = "b" * 40
    elif change == "foreign":
        detail["url"] = "https://github.com/other/bureau/pull/2530"
    elif change == "merge":
        detail["mergeCommit"]["oid"] = "a" * 40
    elif change == "missing":
        detail["statusCheckRollup"].pop()
    elif change == "failed":
        detail["statusCheckRollup"][0]["conclusion"] = "FAILURE"
    else:
        monkeypatch.setattr(runtime_refresh, "gh_json", lambda _args: None)
    with pytest.raises(StateError):
        apply_task_no_run_closeout(
            *args, reviewer=REVIEWER, now=now, expected_preview_sha256=preview["preview_sha256"]
        )
    assert _current_spec(args[1], args[2])["spec"]["state"] == "ready"


def test_reuse_disjoint_only_and_no_partial_authority(registry_factory, tmp_path):
    _, registry, store, task_id = _setup(registry_factory, tmp_path)
    current = _current_spec(store, task_id)
    spec = current["spec"]
    spec["acceptance"].append(
        {
            **spec["acceptance"][0],
            "id": "second",
            "verifier_config": {"observation_scope": "independent-second"},
        }
    )
    with store.immediate() as connection:
        task_specs.put(
            connection,
            spec,
            idempotency_key="two-parts",
            expected_revision=current["revision"],
            source="test",
        )
    path = _evidence_path(tmp_path, registry, store, task_id)
    original = json.loads(path.read_text())
    first = next(iter(original["evidence"].values()))
    second = {
        **first,
        "criterion_id": "second",
        "revision": {**first["revision"], "observation_scope": "independent-second"},
        "facts": {**first["facts"], "observation_scope": "independent-second"},
        "source": {"authority": "manual", "reference": "direct-work:second"},
    }
    part = tmp_path / "second.json"
    part.write_text(json.dumps({**original, "evidence": {"second": second}}))
    full = tmp_path / "complete.json"
    full.write_text(
        json.dumps({**original, "evidence": {**original["evidence"], "second": second}})
    )
    args = (registry, store, task_id)
    kwargs = {"reviewer": REVIEWER, "now": NOW}
    progress = preview_task_no_run_closeout(*args, path, **kwargs, progress=True)
    assert progress["status"] == "observation-only"
    assert "preview_sha256" not in progress
    with pytest.raises(StateError, match="criterion set mismatch"):
        preview_task_no_run_closeout(*args, path, **kwargs)
    normal = preview_task_no_run_closeout(*args, full, **kwargs)
    combined = preview_task_no_run_closeout(*args, path, **kwargs, reuse=(part,))
    assert combined["preview_sha256"] == normal["preview_sha256"]
    with pytest.raises(StateError, match="duplicate"):
        preview_task_no_run_closeout(*args, path, **kwargs, reuse=(path,))
    part.write_text(
        json.dumps({**original, "evidence": {"second": second}, "plan_sha256": "0" * 64})
    )
    with pytest.raises(StateError, match="binding mismatch"):
        apply_task_no_run_closeout(
            *args, path, **kwargs, reuse=(part,), expected_preview_sha256=combined["preview_sha256"]
        )
