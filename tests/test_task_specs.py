from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from bureau import task_specs
from bureau.legacy import StateError
from bureau.v2 import StateStore


def _spec(task_id: str = "TEST-T001", *, title: str = "first", marker: str = "a") -> dict:
    return {
        "schema_version": 1,
        "id": task_id,
        "initiative": "TEST-V1",
        "title": title,
        "state": "planned",
        "priority": {"lane": "later", "rank": 1},
        "depends_on": [],
        "execution": {"mode": "manual", "policy": "review-before-effect"},
        "claims": [],
        "required_capabilities": [],
        "acceptance": [
            {
                "id": "proof",
                "assertion": "bound proof exists",
                "evidence_type": "object",
                "verifier": "manual_observation",
                "verifier_config": {"observation_scope": f"test:{task_id}:proof"},
            }
        ],
        "metadata": {"marker": marker, "nested": {"keep": [1, 2, 3]}},
    }


def _legacy_spec(task_id: str = "LEGACY-T001", **kwargs) -> dict:
    value = _spec(task_id, **kwargs)
    value["acceptance"] = [{"id": "legacy", "assertion": "legacy prose"}]
    return value


def _store(tmp_path: Path) -> StateStore:
    return StateStore(tmp_path / "bureau.sqlite3", state_root=tmp_path)


def test_schema_upgrade_exposes_task_spec_tables(tmp_path: Path) -> None:
    store = _store(tmp_path)
    integrity = store.integrity()
    assert integrity["schema_version"] == 6
    with store.connect() as connection:
        task_specs.validate_schema(connection)


def test_revision_cas_and_idempotent_replay(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = store.put_task_spec(
        _spec(), idempotency_key="create-1", expected_revision=None, source="test"
    )
    assert first["revision"] == 1
    assert first["changed"] is True

    replay = store.put_task_spec(
        _spec(), idempotency_key="create-1", expected_revision=None, source="test"
    )
    assert replay["revision"] == 1
    assert replay["idempotent_replay"] is True

    second_spec = _spec(title="second", marker="b")
    second = store.put_task_spec(
        second_spec, idempotency_key="update-2", expected_revision=1, source="test"
    )
    assert second["revision"] == 2
    assert second["parent_revision"] == 1
    assert store.task_spec("TEST-T001")["spec"] == second_spec

    with pytest.raises(StateError, match="stale TaskSpec revision baseline"):
        store.put_task_spec(
            _spec(title="stale"),
            idempotency_key="stale-3",
            expected_revision=1,
            source="test",
        )


def test_current_projection_is_bound_and_has_constant_sql_count(tmp_path: Path) -> None:
    store = _store(tmp_path)
    for task_id in ("TEST-T003", "TEST-T001", "TEST-T002"):
        store.put_task_spec(
            _spec(task_id), idempotency_key=f"seed-{task_id}",
            expected_revision=None, source="test",
        )
    store.put_task_spec(
        _spec("TEST-T001", title="second"), idempotency_key="r2",
        expected_revision=1, source="test",
    )
    with store.connect() as connection:
        expected = {}
        for task_id in ("TEST-T001", "TEST-T002", "TEST-T003"):
            item = task_specs.get_current(connection, task_id)
            expected[task_id] = {
                "revision": item["revision"],
                "spec_sha256": item["spec_sha256"],
                "spec": item["spec"],
            }
        statements = []
        connection.set_trace_callback(statements.append)
        try:
            actual = task_specs.current_projection(connection)
        finally:
            connection.set_trace_callback(None)
    assert actual["tasks"] == expected
    assert list(actual["tasks"]) == list(expected)
    assert actual["tasks"]["TEST-T001"]["revision"] == 2
    assert len(statements) == 4  # three schema checks and one projection query


def test_current_projection_encodes_each_canonical_revision_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _store(tmp_path)
    spec = _spec(title="Unicode ä and nested values")
    spec["metadata"]["nested"]["keep"].append({"z": True, "a": None})
    stored = store.put_task_spec(
        spec, idempotency_key="seed", expected_revision=None, source="test",
    )
    canonical_text = task_specs.legacy.canonical_json(spec)
    original_encode = task_specs.legacy.canonical_json
    original_decode = task_specs.json.loads
    encodes = []
    decodes = []

    def counted_encode(value):
        if isinstance(value, dict) and value.get("id") == spec["id"]:
            encodes.append(value["id"])
        return original_encode(value)

    def counted_decode(value, *args, **kwargs):
        if value == canonical_text:
            decodes.append(value)
        return original_decode(value, *args, **kwargs)

    monkeypatch.setattr(task_specs.legacy, "canonical_json", counted_encode)
    monkeypatch.setattr(task_specs.json, "loads", counted_decode)
    with store.connect() as connection:
        projected = task_specs.current_projection(connection)["tasks"][spec["id"]]
    assert projected["spec"] == spec
    assert projected["spec_sha256"] == stored["spec_sha256"]
    assert encodes == [spec["id"]]
    assert decodes == [canonical_text]


def test_current_projection_normalizes_noncanonical_revision(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    spec = _spec(title="Unicode ä and nested values")
    spec["metadata"]["nested"]["keep"].append({"z": True, "a": None})
    stored = store.put_task_spec(
        spec, idempotency_key="seed", expected_revision=None, source="test",
    )
    raw = json.dumps(spec, ensure_ascii=True, indent=2)
    canonical_text = task_specs.legacy.canonical_json(spec)
    assert raw != canonical_text
    with store.connect() as connection:
        connection.execute(
            "UPDATE task_spec_revisions SET spec_json=? WHERE task_id=?",
            (raw, spec["id"]),
        )
        projected = task_specs.current_projection(connection)["tasks"][spec["id"]]
    assert projected["spec"] == spec
    assert projected["spec_sha256"] == stored["spec_sha256"]
    rendered = json.dumps(projected["spec"], ensure_ascii=False, separators=(",", ":"))
    assert rendered == canonical_text


def test_current_projection_empty(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.connect() as connection:
        assert task_specs.current_projection(connection) == {
            "schema_version": task_specs.TASK_SPEC_PROJECTION_SCHEMA_VERSION,
            "tasks": {},
        }


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        (
            "UPDATE task_specs SET current_revision=999 WHERE task_id='TEST-T001'",
            "unknown TaskSpec revision",
        ),
        (
            "UPDATE task_specs SET spec_sha256='" + "f" * 64 + "' WHERE task_id='TEST-T001'",
            "current pointer digest mismatch",
        ),
        (
            "UPDATE task_spec_revisions SET spec_json='{}' WHERE task_id='TEST-T001'",
            "TaskSpec id must be",
        ),
        (
            "UPDATE task_spec_revisions SET spec_sha256='"
            + "f" * 64 + "' WHERE task_id='TEST-T001'",
            "revision digest mismatch",
        ),
        (
            "UPDATE task_spec_revisions SET parent_revision=42 WHERE task_id='TEST-T001'",
            "revision lineage is invalid",
        ),
    ],
)
def test_current_projection_fails_closed_on_corrupt_revision_or_pointer(
    tmp_path: Path, sql: str, message: str,
) -> None:
    store = _store(tmp_path)
    store.put_task_spec(
        _spec(), idempotency_key="seed", expected_revision=None, source="test",
    )
    with store.connect() as connection:
        # Corrupt only the disposable database, never the active StateStore.
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute(sql)
        with pytest.raises(task_specs.TaskSpecError, match=message):
            task_specs.current_projection(connection)


def test_task_spec_by_digest_reads_historical_revision_without_mutation(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    original = _spec()
    first = store.put_task_spec(
        original, idempotency_key="digest-r1", expected_revision=None, source="test"
    )
    store.put_task_spec(
        _spec(title="second", marker="b"),
        idempotency_key="digest-r2",
        expected_revision=1,
        source="test",
    )

    historical = store.task_spec_by_digest("TEST-T001", first["spec_sha256"])

    assert historical is not None
    assert historical["revision"] == 1
    assert historical["spec_sha256"] == first["spec_sha256"]
    assert historical["spec"] == original
    assert store.task_spec_by_digest("TEST-T001", "f" * 64) is None
    assert store.task_spec("TEST-T001")["revision"] == 2


def test_reserved_runtime_closeout_namespace_and_receipt_are_typed(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    store.put_task_spec(
        _spec(),
        idempotency_key="seed-closeout",
        expected_revision=None,
        source="test",
    )
    closeout_spec = _spec(title="verified")
    closeout_spec["metadata"]["runtime_closeout"] = {
        "kind": "bureau_runtime_refresh_no_run_closeout",
        "status": "verified",
        "task_id": "TEST-T001",
        "runtime_result_sha256": "a" * 64,
    }
    key = "runtime-refresh-no-run-closeout:TEST-T001:" + "a" * 64

    with pytest.raises(StateError, match="namespace is reserved"):
        store.put_task_spec(
            closeout_spec,
            idempotency_key=key,
            expected_revision=1,
            source="runtime-refresh-no-run-closeout",
        )

    written = store.put_runtime_refresh_no_run_closeout_task_spec(
        closeout_spec,
        idempotency_key=key,
        expected_revision=1,
    )
    receipt = store.task_spec_mutation_receipt(key)
    assert receipt is not None
    assert receipt["task_id"] == "TEST-T001"
    assert receipt["requested_sha256"] == written["spec_sha256"]
    assert receipt["resulting_revision"] == written["revision"]
    assert receipt["resulting_task_spec"]["spec"] == closeout_spec
    assert receipt["resulting_task_spec"]["source"] == "runtime-refresh-no-run-closeout"
    assert store.task_spec_mutation_receipt("missing") is None


def test_reverting_to_prior_content_creates_a_new_revision(tmp_path: Path) -> None:
    store = _store(tmp_path)
    original = _spec()
    store.put_task_spec(original, idempotency_key="rev-1", expected_revision=None, source="test")
    store.put_task_spec(
        _spec(title="changed"), idempotency_key="rev-2", expected_revision=1, source="test"
    )
    reverted = store.put_task_spec(
        original, idempotency_key="rev-3", expected_revision=2, source="test"
    )
    assert reverted["revision"] == 3
    assert reverted["spec_sha256"] == task_specs.task_spec_digest(original)


def test_idempotency_key_conflict_fails_closed(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_task_spec(_spec(), idempotency_key="same", expected_revision=None, source="test")
    with pytest.raises(StateError, match="idempotency key"):
        store.put_task_spec(
            _spec(title="different"),
            idempotency_key="same",
            expected_revision=1,
            source="test",
        )


def test_identical_semantics_do_not_create_revision(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_task_spec(_spec(), idempotency_key="a", expected_revision=None, source="test")
    result = store.put_task_spec(_spec(), idempotency_key="b", expected_revision=1, source="test")
    assert result["changed"] is False
    assert result["revision"] == 1
    with store.connect() as connection:
        count = connection.execute("SELECT COUNT(*) FROM task_spec_revisions").fetchone()[0]
    assert count == 1


def test_concurrent_changes_serialize_through_cas(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_task_spec(_spec(), idempotency_key="seed", expected_revision=None, source="test")
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def worker(name: str) -> None:
        barrier.wait()
        try:
            store.put_task_spec(
                _spec(title=name, marker=name),
                idempotency_key=f"worker-{name}",
                expected_revision=1,
                source="concurrency-test",
            )
            outcomes.append("ok")
        except StateError as exc:
            outcomes.append(str(exc))

    threads = [threading.Thread(target=worker, args=(name,)) for name in ("one", "two")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert outcomes.count("ok") == 1
    assert sum("stale TaskSpec revision baseline" in value for value in outcomes) == 1
    assert store.task_spec("TEST-T001")["revision"] == 2


def test_crash_rolls_back_revision_projection_and_event(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(RuntimeError, match="crash"), store.immediate() as connection:
        task_specs.put(
            connection,
            _spec(),
            idempotency_key="rollback",
            expected_revision=None,
            source="test",
        )
        raise RuntimeError("crash")
    assert store.task_spec("TEST-T001") is None
    with store.connect() as connection:
        events = connection.execute(
            "SELECT COUNT(*) FROM events WHERE event_type=?", (task_specs.TASK_SPEC_EVENT_TYPE,)
        ).fetchone()[0]
    assert events == 0


def test_replay_after_multiple_revisions_matches_projection(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_task_spec(_spec(), idempotency_key="r1", expected_revision=None, source="test")
    store.put_task_spec(
        _spec(title="two"), idempotency_key="r2", expected_revision=1, source="test"
    )
    store.put_task_spec(
        _spec(title="three"), idempotency_key="r3", expected_revision=2, source="test"
    )
    replay = store.replay_projection()
    assert replay["matches_current"] is True
    assert replay["task_specs"]["matches_current"] is True
    assert replay["task_specs"]["event_count"] == 3
    assert replay["authoritative_root_sha256"] == replay["current_authoritative_root_sha256"]


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("operation", ["replay", "repair_candidate"])
def test_replay_uses_one_read_snapshot_during_concurrent_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read_only: bool, operation: str
) -> None:
    from bureau.read_only_state import ReadOnlyStateStore

    store = _store(tmp_path)
    store.put_task_spec(_spec(), idempotency_key="r1", expected_revision=None, source="test")
    reader = ReadOnlyStateStore(store.path, tmp_path) if read_only else store
    original = task_specs.split_event_rows
    committed = False

    def commit_after_event_read(rows):
        nonlocal committed
        result = original(rows)
        if not committed:
            committed = True
            store.put_task_spec(
                _spec(title="two"), idempotency_key="r2", expected_revision=1, source="test"
            )
        return result

    with monkeypatch.context() as patch:
        patch.setattr(task_specs, "split_event_rows", commit_after_event_read)
        if operation == "replay":
            replay = reader.replay_projection()
            assert replay["matches_current"] is True
            assert replay["task_specs"]["projection"]["tasks"]["TEST-T001"]["revision"] == 1
        else:
            # There is no actual corruption, so no repair candidate is warranted.
            with pytest.raises(
                StateError, match="state projection has no unrepaired root mismatch"
            ):
                reader.projection_repair_candidate()

    assert committed
    assert (
        reader.replay_projection()["task_specs"]["projection"]["tasks"]["TEST-T001"]["revision"]
        == 2
    )


def test_unknown_task_spec_event_version_is_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_task_spec(_spec(), idempotency_key="v1", expected_revision=None, source="test")
    with store.connect() as connection:
        connection.execute(
            "UPDATE events SET event_schema_version=99 WHERE event_type=?",
            (task_specs.TASK_SPEC_EVENT_TYPE,),
        )
    with pytest.raises(StateError, match="unsupported TaskSpec event schema version"):
        store.replay_projection()


def test_unknown_event_type_still_fails_t002_replay(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.connect() as connection:
        connection.execute(
            "INSERT INTO events(run_id,event_type,event_schema_version,payload_json,created_at) "
            "VALUES(NULL,'unknown-t003-event',1,'{}','now')"
        )
    with pytest.raises(StateError, match="unknown Bureau state event type"):
        store.replay_projection()


def test_schema_drift_is_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.connect() as connection:
        connection.execute("DROP TABLE task_spec_mutations")
    with pytest.raises(StateError, match="TaskSpec schema drift"):
        store.replay_projection()


def test_digest_tampering_is_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_task_spec(_spec(), idempotency_key="tamper", expected_revision=None, source="test")
    with store.connect() as connection:
        connection.execute(
            "UPDATE task_spec_revisions SET spec_json=? WHERE task_id='TEST-T001' AND revision=1",
            (json.dumps(_spec(title="tampered")),),
        )
    with pytest.raises(StateError, match="digest mismatch"):
        store.task_spec("TEST-T001")


def test_legacy_import_is_lossless_idempotent_and_detects_divergence(tmp_path: Path) -> None:
    store = _store(tmp_path)
    raw = _legacy_spec("LEGACY-T001", title="legacy", marker="preserve")
    registry = SimpleNamespace(tasks={"LEGACY-T001": SimpleNamespace(raw=raw)})
    first = store.import_registry_task_specs(registry)
    assert first["imported"] == 1
    assert first["unchanged"] == 0
    assert store.task_spec("LEGACY-T001")["spec"] == raw

    second = store.import_registry_task_specs(registry)
    assert second["imported"] == 0
    assert second["unchanged"] == 1

    changed = _legacy_spec("LEGACY-T001", title="git changed")
    divergent = SimpleNamespace(tasks={"LEGACY-T001": SimpleNamespace(raw=changed)})
    with pytest.raises(StateError, match="legacy TaskSpec divergence"):
        store.import_registry_task_specs(divergent)


def test_registration_seeds_missing_legacy_specs_and_preserves_state_store_divergence(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    state_owned = _spec("LEGACY-B")
    state_owned["state"] = "ready"
    store.put_task_spec(
        state_owned,
        idempotency_key="state-owned",
        expected_revision=None,
        source="lifecycle-reconcile",
    )
    registry = SimpleNamespace(
        tasks={
            "LEGACY-A": SimpleNamespace(raw=_legacy_spec("LEGACY-A")),
            "LEGACY-B": SimpleNamespace(raw=_legacy_spec("LEGACY-B")),
        }
    )

    result = store.register_task_spec_with_legacy_import(
        registry,
        _spec("NEW-TASK"),
        idempotency_key="reviewed-new-task",
        expected_revision=None,
        source="reviewed",
    )

    seeded = result["legacy_task_spec_import"]
    assert seeded["mode"] == "seed-missing-preserve-state-store"
    assert seeded["imported"] == 1
    assert seeded["unchanged"] == 0
    assert seeded["divergent_preserved_count"] == 1
    assert seeded["divergent_preserved_sample"] == ["LEGACY-B"]
    assert seeded["divergent_preserved_truncated"] is False
    assert store.task_spec("LEGACY-A")["spec"]["state"] == "planned"
    assert store.task_spec("LEGACY-B")["spec"] == state_owned
    assert store.task_spec("NEW-TASK")["spec"]["state"] == "planned"

    with pytest.raises(StateError, match="legacy TaskSpec divergence"):
        store.import_registry_task_specs(registry)


def test_exact_missing_seed_imports_only_requested_task_and_replays(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first_spec = _legacy_spec("EXACT-A", marker="first")
    registry = SimpleNamespace(
        tasks={
            "EXACT-A": SimpleNamespace(raw=first_spec),
            "EXACT-B": SimpleNamespace(raw=_legacy_spec("EXACT-B", marker="unrelated")),
        }
    )

    first = store.seed_missing_registry_task_spec(registry, "EXACT-A")
    assert first["mode"] == "seed-exact-missing-preserve-state-store"
    assert first["changed"] is True
    assert first["revision"] == 1
    assert store.task_spec("EXACT-A")["spec"] == first_spec
    assert store.task_spec("EXACT-B") is None

    replay = store.seed_missing_registry_task_spec(registry, "EXACT-A")
    assert replay["changed"] is False
    assert replay["idempotent_replay"] is True
    assert replay["revision"] == 1
    assert replay["spec_sha256"] == first["spec_sha256"]
    assert store.task_spec("EXACT-B") is None


def test_exact_missing_seed_refuses_unknown_or_divergent_task(tmp_path: Path) -> None:
    store = _store(tmp_path)
    registry = SimpleNamespace(
        tasks={"EXACT-A": SimpleNamespace(raw=_legacy_spec("EXACT-A", title="git"))}
    )

    with pytest.raises(StateError, match="unknown exact Registry TaskSpec"):
        store.seed_missing_registry_task_spec(registry, "EXACT-MISSING")

    state_owned = _legacy_spec("EXACT-A", title="state")
    with store.immediate() as connection:
        task_specs._put_legacy_registry_import(
            connection,
            state_owned,
            idempotency_key="state-owned-exact-a",
            expected_revision=None,
            source="test-state-owned",
        )
    with pytest.raises(StateError, match="exact TaskSpec divergence"):
        store.seed_missing_registry_task_spec(registry, "EXACT-A")
    assert store.task_spec("EXACT-A")["spec"] == state_owned


def test_registration_and_legacy_import_share_one_transaction(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_task_spec(
        _spec("BOUND-TASK"),
        idempotency_key="conflicting-key",
        expected_revision=None,
        source="seed",
    )
    registry = SimpleNamespace(tasks={"LEGACY-A": SimpleNamespace(raw=_spec("LEGACY-A"))})
    with pytest.raises(StateError, match="idempotency key"):
        store.register_task_spec_with_legacy_import(
            registry,
            _spec("NEW-TASK"),
            idempotency_key="conflicting-key",
            expected_revision=None,
            source="reviewed",
        )
    assert store.task_spec("LEGACY-A") is None
    assert store.task_spec("NEW-TASK") is None


def test_failed_import_rolls_back_all_tasks(tmp_path: Path) -> None:
    store = _store(tmp_path)
    existing = _spec("B-TASK", title="state")
    store.put_task_spec(existing, idempotency_key="existing", expected_revision=None, source="test")
    registry = SimpleNamespace(
        tasks={
            "A-TASK": SimpleNamespace(raw=_spec("A-TASK")),
            "B-TASK": SimpleNamespace(raw=_spec("B-TASK", title="divergent")),
        }
    )
    with pytest.raises(StateError, match="legacy TaskSpec divergence"):
        store.import_registry_task_specs(registry)
    assert store.task_spec("A-TASK") is None


def test_revision_row_missing_or_corrupt_fails_closed(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_task_spec(_spec(), idempotency_key="missing", expected_revision=None, source="test")
    with store.connect() as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("DELETE FROM task_spec_revisions WHERE task_id='TEST-T001'")
    with pytest.raises(StateError, match="unknown TaskSpec revision"):
        store.task_spec("TEST-T001")


def test_regular_put_rejects_untyped_acceptance_regardless_of_source(tmp_path: Path) -> None:
    store = _store(tmp_path)

    for source in ("test", "legacy-git-import", "legacy-git-seed"):
        with pytest.raises(
            StateError,
            match=r"task LEGACY-T001 criterion legacy at \$\.acceptance\[0\]\.evidence_type",
        ):
            store.put_task_spec(
                _legacy_spec(),
                idempotency_key=f"regular-{source}",
                expected_revision=None,
                source=source,
            )

    assert store.task_spec("LEGACY-T001") is None


def test_legacy_import_remains_readable_and_replayable(tmp_path: Path) -> None:
    store = _store(tmp_path)
    legacy_spec = _legacy_spec("LEGACY-REPLAY")
    registry = SimpleNamespace(
        tasks={"LEGACY-REPLAY": SimpleNamespace(raw=legacy_spec)}
    )

    store.import_registry_task_specs(registry)

    assert store.task_spec("LEGACY-REPLAY")["spec"] == legacy_spec
    replay = store.replay_projection()
    assert replay["task_specs"]["matches_current"] is True
    assert replay["task_specs"]["projection"]["tasks"]["LEGACY-REPLAY"]["spec"] == legacy_spec



def test_reserved_runtime_closeout_cannot_bless_preexisting_identical_revision(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    store.put_task_spec(
        _spec(),
        idempotency_key="seed-reserved-origin",
        expected_revision=None,
        source="test",
    )
    closeout_spec = _spec(title="verified")
    closeout_spec["metadata"]["runtime_closeout"] = {
        "kind": "bureau_runtime_refresh_no_run_closeout",
        "status": "verified",
        "task_id": "TEST-T001",
        "runtime_result_sha256": "b" * 64,
    }
    ordinary = store.put_task_spec(
        closeout_spec,
        idempotency_key="ordinary-preexisting-closeout",
        expected_revision=1,
        source="ordinary-writer",
    )
    assert ordinary["changed"] is True
    key = "runtime-refresh-no-run-closeout:TEST-T001:" + "b" * 64

    with pytest.raises(StateError, match="must create its authenticated TaskSpec revision"):
        store.put_runtime_refresh_no_run_closeout_task_spec(
            closeout_spec,
            idempotency_key=key,
            expected_revision=ordinary["revision"],
        )

    assert store.task_spec_mutation_receipt(key) is None


@pytest.mark.parametrize("target_state", ["superseded", "cancelled"])
def test_legacy_import_can_terminalize_state_only(tmp_path: Path, target_state: str) -> None:
    store = _store(tmp_path)
    legacy_spec = _legacy_spec("LEGACY-TERM")
    store.import_registry_task_specs(
        SimpleNamespace(tasks={"LEGACY-TERM": SimpleNamespace(raw=legacy_spec)})
    )
    revised = json.loads(json.dumps(legacy_spec))
    revised["state"] = target_state
    revised.setdefault("metadata", {})["bureau_cleanup"] = {
        "schema_version": 1, "reason": "duplicate"
    }
    written = store.put_task_spec(
        revised,
        idempotency_key=f"legacy-terminal:{target_state}",
        expected_revision=1,
        source="operator-intake-reviewed-proposal",
    )
    assert written["revision"] == 2
    assert store.task_spec("LEGACY-TERM")["spec"]["state"] == target_state
    assert store.task_spec("LEGACY-TERM")["spec"]["acceptance"] == legacy_spec["acceptance"]


def test_legacy_terminalization_rejects_operational_change(tmp_path: Path) -> None:
    store = _store(tmp_path)
    legacy_spec = _legacy_spec("LEGACY-TERM")
    store.import_registry_task_specs(
        SimpleNamespace(tasks={"LEGACY-TERM": SimpleNamespace(raw=legacy_spec)})
    )
    revised = json.loads(json.dumps(legacy_spec))
    revised["state"] = "superseded"
    revised["title"] = "different work"
    with pytest.raises(StateError, match="may change only state and audit metadata"):
        store.put_task_spec(
            revised,
            idempotency_key="legacy-terminal:scope-change",
            expected_revision=1,
            source="operator-intake-reviewed-proposal",
        )


def test_legacy_terminalization_does_not_exempt_verified(tmp_path: Path) -> None:
    store = _store(tmp_path)
    legacy_spec = _legacy_spec("LEGACY-TERM")
    store.import_registry_task_specs(
        SimpleNamespace(tasks={"LEGACY-TERM": SimpleNamespace(raw=legacy_spec)})
    )
    revised = json.loads(json.dumps(legacy_spec))
    revised["state"] = "verified"
    with pytest.raises(StateError, match="evidence_type"):
        store.put_task_spec(
            revised,
            idempotency_key="legacy-terminal:verified",
            expected_revision=1,
            source="operator-intake-reviewed-proposal",
        )

def test_legacy_terminal_replay_survives_later_typed_revision(tmp_path: Path) -> None:
    store = _store(tmp_path)
    legacy_spec = _legacy_spec("LEGACY-REPLAY")
    store.import_registry_task_specs(
        SimpleNamespace(tasks={"LEGACY-REPLAY": SimpleNamespace(raw=legacy_spec)})
    )
    terminal = json.loads(json.dumps(legacy_spec))
    terminal["state"] = "superseded"
    terminal.setdefault("metadata", {})["bureau_cleanup"] = {
        "schema_version": 1, "reason": "duplicate"
    }
    first = store.put_task_spec(
        terminal,
        idempotency_key="legacy-terminal:replay",
        expected_revision=1,
        source="operator-intake-reviewed-proposal",
    )
    assert first["revision"] == 2

    later = _spec("LEGACY-REPLAY", title="typed later", marker="typed")
    store.put_task_spec(
        later,
        idempotency_key="typed-later",
        expected_revision=2,
        source="test",
    )

    replay = store.put_task_spec(
        terminal,
        idempotency_key="legacy-terminal:replay",
        expected_revision=1,
        source="operator-intake-reviewed-proposal",
    )
    assert replay["revision"] == 2
    assert replay["idempotent_replay"] is True
    assert replay["changed"] is False
    assert store.task_spec("LEGACY-REPLAY")["revision"] == 3


def test_already_terminal_legacy_task_rejects_fresh_terminal_revision(tmp_path: Path) -> None:
    store = _store(tmp_path)
    legacy_spec = _legacy_spec("LEGACY-TERM-ONCE")
    store.import_registry_task_specs(
        SimpleNamespace(tasks={"LEGACY-TERM-ONCE": SimpleNamespace(raw=legacy_spec)})
    )
    terminal = json.loads(json.dumps(legacy_spec))
    terminal["state"] = "superseded"
    terminal.setdefault("metadata", {})["bureau_cleanup"] = {
        "schema_version": 1, "reason": "duplicate"
    }
    store.put_task_spec(
        terminal,
        idempotency_key="legacy-terminal:first",
        expected_revision=1,
        source="operator-intake-reviewed-proposal",
    )

    fresh = json.loads(json.dumps(terminal))
    fresh.setdefault("metadata", {})["operator_intake"] = {"review": "fresh mutation"}
    with pytest.raises(StateError, match="already terminal"):
        store.put_task_spec(
            fresh,
            idempotency_key="legacy-terminal:fresh",
            expected_revision=2,
            source="operator-intake-reviewed-proposal",
        )
    assert store.task_spec("LEGACY-TERM-ONCE")["revision"] == 2
