from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

from bureau import cli as bureau_cli
from bureau import closure_observer, legacy, registry_snapshot, task_specs
from bureau import v2 as bureau_v2
from bureau.adapters import AdapterRegistry, Observation
from bureau.bound_activity import (
    BOUND_ACTIVITY_KIND,
    BOUND_ACTIVITY_OUTCOME,
    BOUND_ACTIVITY_SOURCE,
    BOUND_ACTIVITY_UNBOUND_EVIDENCE_SOURCE,
    run_heartbeat_projection,
)
from bureau.core import (
    Dispatcher,
    NoEligibleTask,
    Registry,
    StateError,
    StateStore,
    ValidationError,
    cleanup_workspace,
    close_ready_initiatives,
    fail_run,
    lifecycle_diagnostics,
    verification_stamp,
    workspace_status,
)
from bureau.v2 import (
    _complete_run_after_typed_evaluation as complete_run,
)
from bureau.v2 import (
    coordinated_claim_status,
    plan_sha256,
    runtime_drift_check,
    task_revision_sha256,
)


@pytest.mark.parametrize(
    ("state", "initiative_state", "commitment", "mode", "policy"),
    [
        ("verified", "completed", "completed", "interactive-agent", "review-before-effect"),
        ("cancelled", "completed", "completed", "interactive-agent", "review-before-effect"),
        ("superseded", "completed", "completed", "interactive-agent", "review-before-effect"),
        ("ready", "completed", "completed", "interactive-agent", "review-before-effect"),
        ("stale", "completed", "completed", "interactive-agent", "review-before-effect"),
        ("planned", "active", "completed", "interactive-agent", "review-before-effect"),
        ("planned", "completed", "now", "interactive-agent", "review-before-effect"),
        ("planned", "completed", "completed", "manual", "review-before-effect"),
        ("planned", "completed", "completed", "interactive-agent", "autonomous"),
    ],
)
def test_ineligible_closure_bridge_does_not_read_plan(
    monkeypatch, state, initiative_state, commitment, mode, policy
):
    from types import SimpleNamespace

    task = SimpleNamespace(id="TEST-T001", mode=mode, policy=policy)
    initiative = SimpleNamespace(state=initiative_state, commitment=commitment)

    def unexpected_plan_read():
        pytest.fail("ineligible closure bridge must not read the plan")

    monkeypatch.setattr(bureau_v2, "closure_bridge_task_ids", unexpected_plan_read)
    assert not bureau_v2._closure_bridge_contract_applies(task, state, initiative)


@pytest.mark.parametrize("initiative_state", ["completion-ready", "completed"])
@pytest.mark.parametrize("selected", [True, False])
def test_eligible_closure_bridge_preserves_plan_membership(
    monkeypatch, initiative_state, selected
):
    from types import SimpleNamespace

    task = SimpleNamespace(
        id="TEST-T001", mode="interactive-agent", policy="review-before-effect"
    )
    initiative = SimpleNamespace(state=initiative_state, commitment="completed")
    task_ids = {task.id} if selected else set()
    reads = []

    def read_plan():
        reads.append(True)
        return task_ids

    monkeypatch.setattr(bureau_v2, "closure_bridge_task_ids", read_plan)
    assert bureau_v2._closure_bridge_contract_applies(task, "planned", initiative) is selected
    assert reads == [True]
    assert bureau_v2._closure_bridge_contract_applies(
        task, "planned", initiative, task_ids=task_ids
    ) is selected
    assert reads == [True]


class FakeAdapter:
    system = "grabowski-task"

    def __init__(self, state: str = "running"):
        self.state = state
        self.dispatched: list[dict] = []

    def dispatch(self, request: dict) -> str:
        self.dispatched.append(request)
        return "external-1"

    def recover(self, request_id: str) -> str | None:
        return "external-1" if self.dispatched else None

    def observe(self, external_id: str) -> Observation:
        return Observation(self.state, {"external_id": external_id, "state": self.state})

    def cancel(self, external_id: str) -> dict:
        return {"task_id": external_id, "state": "cancelled"}

    def resume(self, external_id: str) -> dict:
        return {"task_id": external_id, "state": "running"}




def git_output(root: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *arguments],
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout.strip()


def init_clean_origin_main(root: Path) -> str:
    git_output(root, "init", "-b", "main")
    git_output(root, "config", "user.email", "bureau-test@example.invalid")
    git_output(root, "config", "user.name", "Bureau Test")
    git_output(root, "add", ".")
    git_output(root, "commit", "-m", "initial")
    head = git_output(root, "rev-parse", "HEAD")
    git_output(root, "update-ref", "refs/remotes/origin/main", head)
    return head



def remove_from_queue(root: Path, task_id: str) -> None:
    queue_path = root / "registry/queue.json"
    queue = json.loads(queue_path.read_text())
    for lane in queue["lanes"].values():
        while task_id in lane:
            lane.remove(task_id)
    queue_path.write_text(json.dumps(queue))

def mark_registry_task_superseded(
    root: Path, task_id: str, successor_task_id: object
) -> None:
    task_path = root / f"registry/tasks/{task_id}.json"
    task = json.loads(task_path.read_text())
    task["state"] = "superseded"
    metadata = dict(task.get("metadata", {}))
    metadata["superseded_by"] = successor_task_id
    task["metadata"] = metadata
    task_path.write_text(json.dumps(task))
    remove_from_queue(root, task_id)


def setup(root: Path, tmp_path: Path, monkeypatch, adapters: AdapterRegistry | None = None):
    state = tmp_path / "state"
    monkeypatch.setenv("BUREAU_STATE_DIR", str(state))
    registry = Registry.load(root)
    store = StateStore(state / "bureau.sqlite3")
    return registry, store, Dispatcher(registry, store, adapters)


class TracingStateStore(StateStore):
    def __init__(self, path: Path):
        self.statements: list[str] = []
        super().__init__(path)

    def connect(self) -> sqlite3.Connection:
        connection = super().connect()
        connection.set_trace_callback(self.statements.append)
        return connection


def claim_and_complete(root: Path, tmp_path: Path, monkeypatch):
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    receipt = complete_run(
        registry,
        store,
        run["run_id"],
        {"proof": {"result": "passed"}},
    )
    return registry, store, run, receipt


def test_claim_coordination_status_ignores_unrelated_newer_task_spec(
    registry_factory, tmp_path, monkeypatch, capsys
):
    root = registry_factory(2)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    store.import_registry_task_specs(registry)
    other = next(task_id for task_id in registry.tasks if task_id != run["task_id"])
    current = store.task_spec(other)
    spec = json.loads(json.dumps(current["spec"]))
    spec["claims"][0]["resource"] = "repo.newer"
    with store.immediate() as connection:
        task_specs._put_validated_material(
            connection,
            spec,
            idempotency_key="test-newer-resource",
            expected_revision=current["revision"],
            source="test-newer-registry",
        )
    with pytest.raises(StateError, match=r"unknown resource repo\.newer"):
        Dispatcher(registry, store)

    state_db = tmp_path / "state" / "bureau.sqlite3"
    args = ["--root", str(root), "--state-db", str(state_db), "--json", "--json-envelope"]
    code = bureau_cli.main([*args, "claim-coordination-status", run["run_id"]])
    output = json.loads(capsys.readouterr().out)
    assert code == 0, output
    assert output["result"]["run"]["run_id"] == run["run_id"]
    assert output["result"]["status"] == "uncoordinated"

    code = bureau_cli.main([*args, "claim-coordination-status", "missing-run"])
    output = json.loads(capsys.readouterr().out)
    assert code != 0
    assert "unknown run missing-run" in json.dumps(output)
    assert "repo.newer" not in json.dumps(output)


def test_registry_reads_each_document_once_and_uses_validated_object(
    registry_factory, monkeypatch
):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    original_read = legacy.read_json
    seen = []

    def counted_read(path):
        seen.append(path)
        return original_read(path)

    original_validate = bureau_v2.SchemaSet.validate

    def change_file_after_validation(schemas, kind, value, source):
        original_validate(schemas, kind, value, source)
        if source == task_path:
            changed = dict(value)
            changed["title"] = "Unvalidated replacement"
            changed["surprise"] = True
            task_path.write_text(json.dumps(changed))

    expected = original_read(task_path)
    monkeypatch.setattr(legacy, "read_json", counted_read)
    monkeypatch.setattr(bureau_v2.SchemaSet, "validate", change_file_after_validation)
    registry = Registry.load(root)
    assert registry.tasks[expected["id"]].raw == expected
    assert registry.tasks[expected["id"]].sha256 == task_revision_sha256(expected)
    assert seen.count(task_path) == 1
    assert len(seen) == len(set(seen))
    with pytest.raises(ValidationError, match="surprise"):
        Registry.load(root)


def test_registry_schema_errors_precede_semantic_loading_errors(registry_factory):
    root = registry_factory(1)
    resources = root / "registry/resources"
    resource = next(resources.glob("*.json"))
    (resources / "zz-duplicate.json").write_text(resource.read_text())
    task_path = next((root / "registry/tasks").glob("*.json"))
    original = task_path.read_text()
    invalid = json.loads(original)
    invalid["surprise"] = True
    task_path.write_text(json.dumps(invalid))

    # V2 has always schema-validated all documents before constructing
    # objects. A later schema error must still outrank a duplicate ID.
    with pytest.raises(ValidationError, match="surprise"):
        Registry.load(root)
    task_path.write_text(original)
    with pytest.raises(ValidationError, match="duplicate id"):
        Registry.load(root)


@pytest.mark.parametrize("metadata", [None, {}, {"verification": {"proof": "x"}},
    {"verification": {"proof": "x"}, "nested": {"ä": [True, None, 1, 1.25]}}])
def test_decoded_task_revision_digest_preserves_material(metadata):
    raw = {"id": "T-TEST", "state": "ready", "title": "Ü", "nested": [1, {"b": 2}]}
    if metadata is not None:
        raw["metadata"] = metadata
    before = json.dumps(raw, ensure_ascii=False, sort_keys=True)
    reference = json.loads(before)
    reference.pop("state")
    if isinstance(reference.get("metadata"), dict):
        reference["metadata"].pop("verification", None)
        if not reference["metadata"]:
            reference.pop("metadata")
    assert bureau_v2._decoded_task_revision_sha256(raw) == legacy.sha256_json(reference)
    assert task_revision_sha256(raw) == legacy.sha256_json(reference)
    assert json.dumps(raw, ensure_ascii=False, sort_keys=True) == before


def test_schema_contract_rejects_missing_goal(registry_factory):
    root = registry_factory(1)
    initiative = root / "registry/initiatives/main.json"
    value = json.loads(initiative.read_text())
    del value["goal"]
    initiative.write_text(json.dumps(value))
    with pytest.raises(ValidationError, match="goal"):
        Registry.load(root)


def test_schema_contract_rejects_unknown_task_property(registry_factory):
    root = registry_factory(1)
    task = next((root / "registry/tasks").glob("*.json"))
    value = json.loads(task.read_text())
    value["surprise"] = True
    task.write_text(json.dumps(value))
    with pytest.raises(ValidationError, match="surprise"):
        Registry.load(root)


def test_legacy_untyped_task_is_visible_but_not_claimable(
    registry_factory, tmp_path, monkeypatch
) -> None:
    root = registry_factory(1)
    task_path = root / "registry/tasks/BUR-TEST-001-T001.json"
    task = json.loads(task_path.read_text(encoding="utf-8"))
    task["acceptance"] = [{"id": "legacy", "assertion": "legacy prose"}]
    task_path.write_text(json.dumps(task), encoding="utf-8")
    registry, store, _dispatcher = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    dispatcher = Dispatcher(registry, store)

    item = dispatcher.frontier({"repository"})[0]

    assert registry.tasks[task["id"]].acceptance[0]["assertion"] == "legacy prose"
    assert item["eligible"] is False
    assert item["claim_reasons"] == [
        f"invalid acceptance contract: task {task['id']} criterion legacy at "
        "$.acceptance[0].evidence_type: evidence_type is required and must be exactly "
        "'object'; missing=evidence_type; "
        "repair the TaskSpec acceptance contract before claim"
    ]
    with pytest.raises(NoEligibleTask):
        dispatcher.claim_next("worker", ("repository",))


def test_coordinated_claim_intent_rejects_legacy_untyped_task_before_issuance(
    registry_factory, tmp_path, monkeypatch
) -> None:
    root = registry_factory(1)
    task_path = root / "registry/tasks/BUR-TEST-001-T001.json"
    task = json.loads(task_path.read_text(encoding="utf-8"))
    task["acceptance"] = [{"id": "legacy", "assertion": "legacy prose"}]
    task_path.write_text(json.dumps(task), encoding="utf-8")
    registry, store, _dispatcher = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    dispatcher = Dispatcher(registry, store)
    idempotency_key = "legacy-untyped-preselection"

    with pytest.raises(NoEligibleTask, match="invalid acceptance contract"):
        dispatcher.claim_intent(
            "intent-worker",
            ("repository",),
            task_id=task["id"],
            approved=True,
            approval_source="test",
            idempotency_key=idempotency_key,
        )

    assert store.list_runs() == []
    assert store.claim_intent_issuance_by_idempotency_key(idempotency_key) is None


def test_terminal_legacy_untyped_task_remains_readable_without_claim_reason(
    registry_factory, tmp_path, monkeypatch
) -> None:
    root = registry_factory(1)
    task_path = root / "registry/tasks/BUR-TEST-001-T001.json"
    task = json.loads(task_path.read_text(encoding="utf-8"))
    task["state"] = "cancelled"
    task["acceptance"] = [{"id": "legacy", "assertion": "legacy prose"}]
    task_path.write_text(json.dumps(task), encoding="utf-8")
    queue_path = root / "registry/queue.json"
    queue = json.loads(queue_path.read_text(encoding="utf-8"))
    queue["lanes"]["now"] = []
    queue_path.write_text(json.dumps(queue), encoding="utf-8")
    registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)

    item = dispatcher.frontier({"repository"})[0]

    assert registry.tasks[task["id"]].state == "cancelled"
    assert item["eligible"] is False
    assert "invalid acceptance contract" not in " ".join(item["claim_reasons"])


@pytest.mark.parametrize(
    ("verifier", "verifier_config"),
    [
        ("manual_observation", {"observation_scope": "manual:test"}),
        (
            "required_ci_green",
            {
                "repository": "heimgewebe/test",
                "pull_request": 7,
                "head_sha": "a" * 40,
                "base_ref": "main",
                "required_checks": ["validate"],
            },
        ),
    ],
)
def test_public_complete_run_cannot_bypass_typed_acceptance(
    registry_factory,
    tmp_path,
    monkeypatch,
    verifier: str,
    verifier_config: dict[str, object],
) -> None:
    root = registry_factory(1)
    task_path = root / "registry/tasks/BUR-TEST-001-T001.json"
    task = json.loads(task_path.read_text(encoding="utf-8"))
    task["acceptance"] = [
        {
            "id": "proof",
            "assertion": "typed evidence must be verified",
            "evidence_type": "object",
            "verifier": verifier,
            "verifier_config": verifier_config,
        }
    ]
    task_path.write_text(json.dumps(task), encoding="utf-8")
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    run = dispatcher.claim_next("worker", ("repository",))["run"]

    assert bureau_cli.complete_run is bureau_v2.complete_run
    with pytest.raises(bureau_v2.RunStateConflict) as caught:
        bureau_cli.complete_run(
            registry,
            store,
            run["run_id"],
            {
                "proof": {"arbitrary": "object"},
                "_typed_acceptance": {
                    "state": "passed",
                    "automatic_terminalization": True,
                },
            },
        )

    assert caught.value.code == "typed-acceptance-required"
    assert caught.value.details == {
        "observed_state": "assigned",
        "required_command": "bureau reconcile",
        "required_authority": (
            "closure_observer PASSED authenticated typed evaluation"
        ),
    }
    assert "canonical `bureau reconcile` closure path" in str(caught.value)
    assert store.run(run["run_id"])["state"] == "assigned"
    assert store.receipt(run["run_id"]) is None


def test_state_root_controls_database_and_sidecars(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    state_root = tmp_path / "isolated-state"
    registry = Registry.load(root)
    store = StateStore(state_root / "custom.sqlite3")
    dispatcher = Dispatcher(registry, store)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    assert store.path == state_root / "custom.sqlite3"
    assert store.envelope_path(run["run_id"]).parent == state_root / "envelopes"
    assert store.envelope_path(run["run_id"]).is_file()


def test_database_migrates_old_columns(tmp_path):
    database = tmp_path / "legacy.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE workers(
            worker_id TEXT PRIMARY KEY,kind TEXT,capabilities_json TEXT,heartbeat_at TEXT
        );
        CREATE TABLE runs(
            run_id TEXT PRIMARY KEY,task_id TEXT,worker_id TEXT,attempt INTEGER,state TEXT,
            task_sha256 TEXT,envelope_json TEXT,envelope_sha256 TEXT,external_system TEXT,
            external_id TEXT,workspace_path TEXT,workspace_branch TEXT,error TEXT,
            created_at TEXT,updated_at TEXT,heartbeat_at TEXT
        );
        CREATE TABLE task_status(
            task_id TEXT PRIMARY KEY,state TEXT,receipt_sha256 TEXT,updated_at TEXT
        );
        CREATE TABLE events(
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,run_id TEXT,event_type TEXT,
            event_schema_version INTEGER NOT NULL DEFAULT 0,payload_json TEXT,created_at TEXT
        );
        INSERT INTO events(
            event_id,run_id,event_type,event_schema_version,payload_json,created_at
        ) VALUES(
            0,
            NULL,
            'state-projection-v1',
            1,
            '{"mode":"baseline","projection":{"acceptances":{},"claims":{},"initiatives":{},"runs":{},"schema_version":1,"tasks":{}},"root_sha256":"f0c4d491a9e31211b25251bffcadf6037c7d537df6aa7f6120674b2f5bb9adaa","schema_version":1,"trigger":"schema-v4-migration"}',
            '2026-08-01T00:00:00Z'
        );
        INSERT INTO events(run_id,event_type,payload_json,created_at)
        VALUES(NULL,'run-heartbeat','{}','2026-08-01T00:00:01Z');
        INSERT INTO events(run_id,event_type,payload_json,created_at)
        VALUES(
            'BUR-RUN-MIGRATION',
            'run-heartbeat',
            '{"kind":"bureau.bound_activity_heartbeat","activity":{"activity_id":"migrated-activity"}}',
            '2026-08-01T00:00:02Z'
        );
        PRAGMA user_version=5;
        """
    )
    event_history_before = connection.execute(
        "SELECT event_id,run_id,event_type,event_schema_version,payload_json,created_at "
        "FROM events ORDER BY event_id"
    ).fetchall()
    connection.commit()
    connection.close()
    store = StateStore(database)
    with store.connect() as migrated:
        run_columns = {row["name"] for row in migrated.execute("PRAGMA table_info(runs)")}
        status_columns = {row["name"] for row in migrated.execute("PRAGMA table_info(task_status)")}
        event_columns = {row["name"] for row in migrated.execute("PRAGMA table_info(events)")}
        legacy_event_version = migrated.execute(
            "SELECT event_schema_version FROM events WHERE event_type='run-heartbeat'"
        ).fetchone()[0]
        baseline_count = migrated.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='state-projection-v1' "
            "AND event_schema_version=1"
        ).fetchone()[0]
        migrated_activity_id = migrated.execute(
            "SELECT activity_id FROM events WHERE run_id='BUR-RUN-MIGRATION'"
        ).fetchone()[0]
        event_history_after = migrated.execute(
            "SELECT event_id,run_id,event_type,event_schema_version,payload_json,created_at "
            "FROM events ORDER BY event_id"
        ).fetchall()
        indexes = {
            row["name"] for row in migrated.execute("PRAGMA index_list(events)")
        }
        version = migrated.execute("PRAGMA user_version").fetchone()[0]
    assert {"plan_sha256", "dispatch_request_id", "external_state"} <= run_columns
    assert {"task_sha256", "plan_sha256"} <= status_columns
    assert {"event_schema_version", "activity_id"} <= event_columns
    assert legacy_event_version == 0
    assert baseline_count == 1
    assert migrated_activity_id is None
    assert [tuple(row) for row in event_history_after] == event_history_before
    assert {"unique_bound_activity_id", "events_by_run_activity"} <= indexes
    assert version == 6
    assert store.replay_projection()["matches_current"] is True


def test_task_revision_makes_operational_receipt_stale(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    _, store, _, _ = claim_and_complete(root, tmp_path, monkeypatch)
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["title"] = "Changed after verification"
    task["state"] = "ready"
    task_path.write_text(json.dumps(task))
    changed = Registry.load(root)
    with store.connect() as connection:
        overlays = store.overlays(connection, changed)
    assert overlays[task["id"]] == "stale"


def test_plan_revision_makes_operational_receipt_stale(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text())
    initiative["current_plan"] = {
        "repository": "test",
        "path": "plan.md",
        "commit": "1" * 40,
        "document_sha256": "2" * 64,
    }
    initiative_path.write_text(json.dumps(initiative))
    _, store, _, _ = claim_and_complete(root, tmp_path, monkeypatch)
    initiative["current_plan"]["commit"] = "3" * 40
    initiative_path.write_text(json.dumps(initiative))
    changed = Registry.load(root)
    with store.connect() as connection:
        overlays = store.overlays(connection, changed)
    task_id = next(iter(changed.tasks))
    assert overlays[task_id] == "stale"


def test_completion_is_idempotent(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    registry, store, run, first = claim_and_complete(root, tmp_path, monkeypatch)
    second = bureau_v2.complete_run(registry, store, run["run_id"], {})
    assert second["idempotent"] is True
    assert second["receipt"]["receipt_sha256"] == first["receipt"]["receipt_sha256"]


def test_claim_and_completion_projection_replays_current_state(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    run = dispatcher.claim_next("worker", ("repository",))["run"]

    claimed = store.replay_projection()
    assert claimed["matches_current"] is True
    assert claimed["projection"]["runs"][run["run_id"]]["state"] == "assigned"
    assert claimed["projection"]["claims"][run["run_id"]]
    assert run["task_id"] not in claimed["projection"]["tasks"]

    result = complete_run(
        registry,
        store,
        run["run_id"],
        {"proof": {"result": "passed"}},
    )
    completed = store.replay_projection()
    assert completed["matches_current"] is True
    assert completed["projection"]["runs"][run["run_id"]]["state"] == "succeeded"
    assert completed["projection"]["claims"][run["run_id"]] == []
    assert completed["projection"]["tasks"][run["task_id"]]["state"] == "verified"
    assert (
        completed["projection"]["acceptances"][run["run_id"]]["receipt_sha256"]
        == result["receipt"]["receipt_sha256"]
    )


def test_completion_rejects_task_drift_after_claim(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["title"] = "Drift"
    task_path.write_text(json.dumps(task))
    changed = Registry.load(root)
    with pytest.raises(StateError, match="baseline is stale"):
        complete_run(changed, store, run["run_id"], {"proof": {"result": "passed"}})


def test_completion_uses_state_store_task_spec_authority_over_stale_git_projection(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    current = store.task_spec(task_id)
    assert current is not None
    revised = json.loads(json.dumps(current["spec"]))
    revised["title"] = "StateStore authoritative task contract"
    updated = store.put_task_spec(
        revised,
        idempotency_key="close-state-store-authority-before-claim",
        expected_revision=current["revision"],
        source="test",
    )

    dispatcher = Dispatcher(registry, store)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    assert run["task_sha256"] == task_revision_sha256(revised)
    assert updated["spec_sha256"] != bureau_v2.task_specs.task_spec_digest(
        registry.tasks[task_id].raw
    )

    result = complete_run(
        registry,
        store,
        run["run_id"],
        {"proof": {"result": "passed"}},
    )

    assert result["idempotent"] is False
    assert result["current"] is True
    assert store.run(run["run_id"])["state"] == "succeeded"


def test_completion_rejects_state_store_task_spec_drift_after_claim(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    dispatcher = Dispatcher(registry, store)
    run = dispatcher.claim_next("worker", ("repository",))["run"]

    current = store.task_spec(task_id)
    assert current is not None
    drifted = json.loads(json.dumps(current["spec"]))
    drifted["state"] = "planned"
    assert task_revision_sha256(drifted) == run["task_sha256"]
    store.put_task_spec(
        drifted,
        idempotency_key="close-state-store-drift-after-claim",
        expected_revision=current["revision"],
        source="test",
    )

    with pytest.raises(StateError, match="baseline is stale"):
        complete_run(
            registry,
            store,
            run["run_id"],
            {"proof": {"result": "passed"}},
        )

    assert store.run(run["run_id"])["state"] == "assigned"


def test_completion_still_rejects_plan_drift_with_state_store_task_authority(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    dispatcher = Dispatcher(registry, store)
    run = dispatcher.claim_next("worker", ("repository",))["run"]

    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text())
    initiative["current_plan"] = {
        "repository": "test",
        "path": "plan.md",
        "commit": "3" * 40,
        "document_sha256": "4" * 64,
    }
    initiative_path.write_text(json.dumps(initiative))
    changed = Registry.load(root)

    with pytest.raises(StateError, match="baseline is stale"):
        complete_run(
            changed,
            store,
            run["run_id"],
            {"proof": {"result": "passed"}},
        )

    assert store.run(run["run_id"])["state"] == "assigned"


def test_completion_keeps_legacy_git_bootstrap_without_task_specs(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    task_id = next(iter(registry.tasks))
    assert store.task_spec(task_id) is None
    run = dispatcher.claim_next("worker", ("repository",))["run"]

    result = complete_run(
        registry,
        store,
        run["run_id"],
        {"proof": {"result": "passed"}},
    )

    assert result["current"] is True
    assert store.run(run["run_id"])["state"] == "succeeded"


def stale_bound_run(root: Path, tmp_path: Path, monkeypatch, adapter: FakeAdapter):
    _registry, store, dispatcher = setup(
        root,
        tmp_path,
        monkeypatch,
        AdapterRegistry([adapter]),
    )
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    store.bind(run["run_id"], adapter.system, "external-1")
    with store.immediate() as connection:
        connection.execute(
            "UPDATE runs SET heartbeat_at='2000-01-01T00:00:00Z' WHERE run_id=?",
            (run["run_id"],),
        )
    return store, dispatcher, run


def test_reconcile_moves_successful_external_run_to_verifying(
    registry_factory, tmp_path, monkeypatch
):
    store, dispatcher, run = stale_bound_run(
        registry_factory(1), tmp_path, monkeypatch, FakeAdapter("succeeded")
    )
    result = dispatcher.reconcile(1)
    assert result["verifying"] == [run["run_id"]]
    assert store.run(run["run_id"])["state"] == "verifying"


def test_reconcile_releases_failed_external_run(registry_factory, tmp_path, monkeypatch):
    store, dispatcher, run = stale_bound_run(
        registry_factory(1), tmp_path, monkeypatch, FakeAdapter("failed")
    )
    result = dispatcher.reconcile(1)
    assert result["terminal"] == [run["run_id"]]
    refreshed = store.run(run["run_id"])
    assert refreshed["state"] == "failed"
    assert refreshed["reservations"] == []


def test_reconcile_reports_missing_adapter(registry_factory, tmp_path, monkeypatch):
    _registry, store, dispatcher = setup(registry_factory(1), tmp_path, monkeypatch)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    store.bind(run["run_id"], "missing", "external-1")
    with store.immediate() as connection:
        connection.execute("UPDATE runs SET heartbeat_at='2000-01-01T00:00:00Z'")
    result = dispatcher.reconcile(1)
    assert result["unobserved"][0]["run_id"] == run["run_id"]
    assert store.run(run["run_id"])["state"] == "running"


def test_reconcile_uses_fresh_heartbeat_before_orphaning(registry_factory, tmp_path, monkeypatch):
    _registry, store, dispatcher = setup(registry_factory(1), tmp_path, monkeypatch)
    rid = dispatcher.claim_next("first", ("repository",))["run"]["run_id"]
    immediate = store.immediate
    with immediate() as db:
        db.execute("UPDATE runs SET heartbeat_at='2000-01-01T00:00:00Z' WHERE run_id=?", (rid,))

    def advance():
        with immediate() as db:
            db.execute("UPDATE runs SET heartbeat_at=? WHERE run_id=?", (legacy.utc_now(), rid))
        return immediate()

    monkeypatch.setattr(store, "immediate", advance)
    result = dispatcher.reconcile(60)
    assert result["orphaned"] == result["unobserved"] == []
    assert store.run(rid)["reservations"]


def test_claim_next_reconciles_orphan_automatically(registry_factory, tmp_path, monkeypatch):
    _registry, store, dispatcher = setup(registry_factory(1), tmp_path, monkeypatch)
    first = dispatcher.claim_next("first", ("repository",))["run"]
    with store.immediate() as connection:
        connection.execute("UPDATE runs SET heartbeat_at='2000-01-01T00:00:00Z'")
    second = dispatcher.claim_next("second", ("repository",))["run"]
    assert second["task_id"] == first["task_id"]
    assert store.run(first["run_id"])["state"] == "orphaned"


def test_checkout_uses_repository_head_when_plan_targets_another_repo(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    subprocess.run(["git", "-C", str(root), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(root), "commit", "-m", "base"], check=True, capture_output=True
    )
    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text())
    initiative["current_plan"] = {
        "repository": "another-repo",
        "path": "plan.md",
        "commit": "f" * 40,
        "document_sha256": "e" * 64,
    }
    initiative_path.write_text(json.dumps(initiative))
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    result = dispatcher.checkout_next(
        "worker",
        ("repository",),
        base_dir=tmp_path / "worktrees",
    )
    status = workspace_status(store, result["run"]["run_id"])
    head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    assert status["baseline_commit"] == head


def test_dirty_workspace_is_preserved(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    subprocess.run(["git", "-C", str(root), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(root), "commit", "-m", "base"], check=True, capture_output=True
    )
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    checkout = dispatcher.checkout_next("worker", ("repository",), base_dir=tmp_path / "worktrees")
    run_id = checkout["run"]["run_id"]
    workspace = Path(checkout["run"]["workspace_path"])
    (workspace / "dirty.txt").write_text("dirty")
    fail_run(store, run_id, "test")
    cleaned = cleanup_workspace(store, run_id)
    assert cleaned["state"] == "preserved"
    assert workspace.is_dir()




@pytest.mark.parametrize("force", [False, True])
def test_missing_workspace_cleanup_reconciles_once(
    registry_factory, tmp_path, monkeypatch, force
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    checkout = dispatcher.checkout_next(
        "worker", ("repository",), base_dir=tmp_path / "worktrees"
    )
    run_id = checkout["run"]["run_id"]
    workspace = Path(checkout["run"]["workspace_path"])
    fail_run(store, run_id, "test")
    subprocess.run(
        ["git", "-C", str(root), "worktree", "remove", "--force", str(workspace)],
        check=True,
        capture_output=True,
    )

    first = cleanup_workspace(store, run_id, force=force)
    assert first["state"] == "removed"
    assert first["exists"] is False
    assert first["cleanup"] == "already-missing"
    first_updated_at = first["updated_at"]

    second = cleanup_workspace(store, run_id, force=force)
    assert second["state"] == "removed"
    assert second["exists"] is False
    assert second["cleanup"] == "already-missing"
    assert second["updated_at"] == first_updated_at

    with store.connect() as connection:
        event_count = connection.execute(
            "SELECT COUNT(*) FROM events WHERE run_id=? AND event_type='workspace-removed'",
            (run_id,),
        ).fetchone()[0]
    assert event_count == 1


def test_missing_only_cleanup_has_no_git_effect_and_is_idempotent(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    checkout = dispatcher.checkout_next(
        "worker", ("repository",), base_dir=tmp_path / "worktrees"
    )
    run_id = checkout["run"]["run_id"]
    workspace = Path(checkout["run"]["workspace_path"])
    fail_run(store, run_id, "test")
    subprocess.run(
        ["git", "-C", str(root), "worktree", "remove", str(workspace)],
        check=True, capture_output=True,
    )

    def reject_git(*args, **kwargs):
        pytest.fail("missing-only cleanup must not invoke Git")

    monkeypatch.setattr(bureau_v2, "_git", reject_git)
    first = cleanup_workspace(store, run_id, missing_only=True)
    second = cleanup_workspace(store, run_id, missing_only=True)
    assert first == second
    assert first["cleanup"] == "already-missing"
    assert first["state"] == "removed"
    assert first["run_state"] == "failed"
    assert first["exists"] is False
    with store.connect() as connection:
        events = connection.execute(
            "SELECT COUNT(*) FROM events WHERE run_id=? AND event_type='workspace-removed'",
            (run_id,),
        ).fetchone()[0]
    assert events == 1


@pytest.mark.parametrize("replacement", ["directory", "file", "dangling-symlink"])
def test_missing_only_cleanup_refuses_present_paths(
    registry_factory, tmp_path, monkeypatch, replacement
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    checkout = dispatcher.checkout_next(
        "worker", ("repository",), base_dir=tmp_path / "worktrees"
    )
    run_id = checkout["run"]["run_id"]
    workspace = Path(checkout["run"]["workspace_path"])
    fail_run(store, run_id, "test")
    if replacement != "directory":
        subprocess.run(
            ["git", "-C", str(root), "worktree", "remove", str(workspace)],
            check=True, capture_output=True,
        )
        if replacement == "file":
            workspace.write_text("must survive")
        else:
            workspace.symlink_to(tmp_path / "absent-target")

    def reject_git(*args, **kwargs):
        pytest.fail("missing-only cleanup must not invoke Git")

    monkeypatch.setattr(bureau_v2, "_git", reject_git)
    with pytest.raises(StateError, match="workspace path is present"):
        cleanup_workspace(store, run_id, missing_only=True)
    # The normal missing branch must also reject files or dangling symlinks.
    if replacement != "directory":
        with pytest.raises(StateError, match="workspace path is present"):
            cleanup_workspace(store, run_id)
    assert workspace.lstat()
    with store.connect() as connection:
        row = connection.execute(
            "SELECT state FROM workspaces WHERE run_id=?", (run_id,)
        ).fetchone()
        assert row["state"] == "active"
        assert connection.execute(
            "SELECT COUNT(*) FROM events WHERE run_id=? AND event_type='workspace-removed'",
            (run_id,),
        ).fetchone()[0] == 0


def test_missing_only_cleanup_requires_terminal_run(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    checkout = dispatcher.checkout_next(
        "worker", ("repository",), base_dir=tmp_path / "worktrees"
    )
    run_id = checkout["run"]["run_id"]
    workspace = Path(checkout["run"]["workspace_path"])
    subprocess.run(
        ["git", "-C", str(root), "worktree", "remove", str(workspace)],
        check=True, capture_output=True,
    )
    with pytest.raises(StateError, match="workspace cleanup requires a terminal run"):
        cleanup_workspace(store, run_id, missing_only=True)


def test_workspace_cleanup_missing_only_cli_contract():
    args = bureau_cli.parser().parse_args(["workspace-cleanup", "run-1", "--missing-only"])
    assert args.missing_only is True
    assert args.force is False
    with pytest.raises(SystemExit):
        bureau_cli.parser().parse_args(
            ["workspace-cleanup", "run-1", "--missing-only", "--force"]
        )


def test_doctor_reports_present_terminal_workspace_and_absent_workspace(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    checkout = dispatcher.checkout_next(
        "worker", ("repository",), base_dir=tmp_path / "worktrees"
    )
    run_id = checkout["run"]["run_id"]
    workspace = Path(checkout["run"]["workspace_path"])
    assert dispatcher.doctor()["workspace_findings"] == []
    fail_run(store, run_id, "test")
    assert dispatcher.doctor()["workspace_findings"] == [
        {"run_id": run_id, "state": "active", "run_state": "failed",
         "finding": "terminal run workspace active"}
    ]
    subprocess.run(
        ["git", "-C", str(root), "worktree", "remove", str(workspace)],
        check=True, capture_output=True,
    )
    assert dispatcher.doctor()["workspace_findings"] == [
        {"run_id": run_id, "state": "active", "run_state": "failed",
         "finding": "workspace path missing"}
    ]
    cleanup_workspace(store, run_id, missing_only=True)
    assert dispatcher.doctor()["workspace_findings"] == []


def test_normal_workspace_cleanup_returns_removed_projection_and_repeat_is_noop(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    checkout = dispatcher.checkout_next(
        "worker", ("repository",), base_dir=tmp_path / "worktrees"
    )
    run_id = checkout["run"]["run_id"]
    workspace = Path(checkout["run"]["workspace_path"])
    fail_run(store, run_id, "test")

    first = cleanup_workspace(store, run_id)
    assert first["state"] == "removed"
    assert first["exists"] is False
    assert first["cleanup"] == "removed"
    assert not workspace.exists()
    first_updated_at = first["updated_at"]

    second = cleanup_workspace(store, run_id)
    assert second["state"] == "removed"
    assert second["exists"] is False
    assert second["cleanup"] == "already-missing"
    assert second["updated_at"] == first_updated_at

    with store.connect() as connection:
        event_count = connection.execute(
            "SELECT COUNT(*) FROM events WHERE run_id=? AND event_type='workspace-removed'",
            (run_id,),
        ).fetchone()[0]
    assert event_count == 1


def make_squash_cleanup_fixture(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    init_clean_origin_main(root)
    git_output(root, "remote", "add", "origin", "https://github.com/heimgewebe/bureau-test.git")
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    checkout = dispatcher.checkout_next(
        "worker", ("repository",), base_dir=tmp_path / "worktrees"
    )
    run_id = checkout["run"]["run_id"]
    workspace = Path(checkout["run"]["workspace_path"])

    (workspace / "squash-effect.txt").write_text("same effect\n")
    git_output(workspace, "add", "squash-effect.txt")
    git_output(workspace, "commit", "-m", "feature head")
    head_sha = git_output(workspace, "rev-parse", "HEAD")

    (root / "squash-effect.txt").write_text("same effect\n")
    git_output(root, "add", "squash-effect.txt")
    git_output(root, "commit", "-m", "squash merge")
    merge_commit_sha = git_output(root, "rev-parse", "HEAD")
    git_output(root, "update-ref", "refs/remotes/origin/main", merge_commit_sha)
    fail_run(store, run_id, "test")

    status = workspace_status(store, run_id)
    assert status["dirty"] is False
    assert status["merged"] is False
    assert status["head"] == head_sha
    return root, store, run_id, workspace, head_sha, merge_commit_sha


def test_squash_workspace_cleanup_accepts_exact_typed_merge_proof(
    registry_factory, tmp_path, monkeypatch
):
    root, store, run_id, workspace, head_sha, merge_commit_sha = make_squash_cleanup_fixture(
        registry_factory, tmp_path, monkeypatch
    )
    proof = {
        "schema_version": 1,
        "status": "verified",
        "repository": "heimgewebe/bureau-test",
        "pull_request": 17,
        "head_sha": head_sha,
        "merge_commit_sha": merge_commit_sha,
        "merged_at": "2026-08-28T10:00:00Z",
        "base_ref": "main",
        "main_sha": merge_commit_sha,
        "comparison_status": "identical",
        "proof_sha256": "f" * 64,
    }

    def observe(repo, observed_head):
        assert repo == root
        assert observed_head == head_sha
        return proof

    monkeypatch.setattr(bureau_v2, "_workspace_squash_merge_proof", observe)
    cleaned = cleanup_workspace(store, run_id)
    assert cleaned["state"] == "removed"
    assert cleaned["cleanup"] == "removed"
    assert cleaned["merge_proof"] == proof
    assert not workspace.exists()

    repeated = cleanup_workspace(store, run_id)
    assert repeated["state"] == "removed"
    assert repeated["cleanup"] == "already-missing"


def test_squash_workspace_cleanup_preserves_without_merge_proof(
    registry_factory, tmp_path, monkeypatch
):
    _root, store, run_id, workspace, _head_sha, _merge_commit_sha = make_squash_cleanup_fixture(
        registry_factory, tmp_path, monkeypatch
    )
    monkeypatch.setattr(bureau_v2, "_workspace_squash_merge_proof", lambda _repo, _head: None)
    cleaned = cleanup_workspace(store, run_id)
    assert cleaned["state"] == "preserved"
    assert cleaned["detail"] == "branch not merged"
    assert workspace.is_dir()


def test_squash_workspace_cleanup_preserves_on_contradictory_merge_evidence(
    registry_factory, tmp_path, monkeypatch
):
    _root, store, run_id, workspace, _head_sha, _merge_commit_sha = make_squash_cleanup_fixture(
        registry_factory, tmp_path, monkeypatch
    )

    def reject(_repo, _head):
        raise bureau_v2.OpenPullRequestObservationError("merge/main readback contradicted")

    monkeypatch.setattr(bureau_v2, "_workspace_squash_merge_proof", reject)
    cleaned = cleanup_workspace(store, run_id)
    assert cleaned["state"] == "preserved"
    assert cleaned["detail"] == "branch not merged"
    assert cleaned["merge_proof"]["status"] == "unavailable"
    assert "contradicted" in cleaned["merge_proof"]["diagnostic"]
    assert workspace.is_dir()


def test_squash_workspace_cleanup_preserves_if_head_changes_during_merge_proof(
    registry_factory, tmp_path, monkeypatch
):
    _root, store, run_id, workspace, head_sha, merge_commit_sha = make_squash_cleanup_fixture(
        registry_factory, tmp_path, monkeypatch
    )
    proof = {
        "schema_version": 1,
        "status": "verified",
        "repository": "heimgewebe/bureau-test",
        "pull_request": 17,
        "head_sha": head_sha,
        "merge_commit_sha": merge_commit_sha,
        "merged_at": "2026-08-28T10:00:00Z",
        "base_ref": "main",
        "main_sha": merge_commit_sha,
        "comparison_status": "identical",
        "proof_sha256": "f" * 64,
    }

    def observe(_repo, observed_head):
        assert observed_head == head_sha
        (workspace / "late-clean-change.txt").write_text("new revision\n")
        git_output(workspace, "add", "late-clean-change.txt")
        git_output(workspace, "commit", "-m", "late clean change")
        return proof

    monkeypatch.setattr(bureau_v2, "_workspace_squash_merge_proof", observe)
    cleaned = cleanup_workspace(store, run_id)
    assert cleaned["state"] == "preserved"
    assert cleaned["detail"] == "workspace changed during merge proof"
    assert cleaned["head"] != head_sha
    assert workspace.is_dir()


def test_squash_workspace_cleanup_preserves_if_workspace_turns_dirty_during_merge_proof(
    registry_factory, tmp_path, monkeypatch
):
    _root, store, run_id, workspace, _head_sha, _merge_commit_sha = make_squash_cleanup_fixture(
        registry_factory, tmp_path, monkeypatch
    )

    def observe(_repo, _observed_head):
        (workspace / "late-dirty-change.txt").write_text("uncommitted\n")
        return {
            "schema_version": 1,
            "status": "verified",
            "repository": "heimgewebe/bureau-test",
            "pull_request": 17,
            "head_sha": _observed_head,
            "merge_commit_sha": "b" * 40,
            "merged_at": "2026-08-28T10:00:00Z",
            "base_ref": "main",
            "main_sha": "b" * 40,
            "comparison_status": "identical",
            "proof_sha256": "f" * 64,
        }

    monkeypatch.setattr(bureau_v2, "_workspace_squash_merge_proof", observe)
    cleaned = cleanup_workspace(store, run_id)
    assert cleaned["state"] == "preserved"
    assert cleaned["detail"] == "workspace changed during merge proof"
    assert cleaned["dirty"] is True
    assert workspace.is_dir()


def test_workspace_squash_merge_proof_binds_exact_pr_head_and_current_main(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    git_output(root, "init", "-b", "main")
    git_output(root, "remote", "add", "origin", "https://github.com/heimgewebe/example.git")
    head_sha = "a" * 40
    merge_commit_sha = "b" * 40
    main_sha = "c" * 40
    calls = []

    monkeypatch.setattr(
        bureau_v2.github_repository,
        "resolve_canonical_repository_identity",
        lambda slug: bureau_v2.github_repository.CanonicalRepositoryIdentity(slug, slug),
    )

    def api(endpoint, *, diagnostic):
        calls.append((endpoint, diagnostic))
        if endpoint.startswith(f"repos/heimgewebe/example/commits/{head_sha}/pulls"):
            return [
                {
                    "number": 17,
                    "state": "closed",
                    "merged_at": "2026-08-28T10:00:00Z",
                    "merge_commit_sha": merge_commit_sha,
                    "head": {"sha": head_sha},
                    "base": {
                        "ref": "main",
                        "repo": {"full_name": "heimgewebe/example"},
                    },
                }
            ]
        if endpoint == "repos/heimgewebe/example/pulls/17":
            return {
                "number": 17,
                "state": "closed",
                "merged": True,
                "merged_at": "2026-08-28T10:00:00Z",
                "merge_commit_sha": merge_commit_sha,
                "head": {"sha": head_sha},
                "base": {
                    "ref": "main",
                    "repo": {"full_name": "heimgewebe/example"},
                },
            }
        if endpoint == "repos/heimgewebe/example/branches/main":
            return {"name": "main", "commit": {"sha": main_sha}}
        if endpoint == f"repos/heimgewebe/example/compare/{merge_commit_sha}...{main_sha}":
            return {
                "status": "ahead",
                "behind_by": 0,
                "base_commit": {"sha": merge_commit_sha},
                "merge_base_commit": {"sha": merge_commit_sha},
            }
        raise AssertionError(endpoint)

    monkeypatch.setattr(bureau_v2, "_workspace_github_api_json", api)
    proof = bureau_v2._workspace_squash_merge_proof(root, head_sha)
    assert proof["repository"] == "heimgewebe/example"
    assert proof["pull_request"] == 17
    assert proof["head_sha"] == head_sha
    assert proof["merge_commit_sha"] == merge_commit_sha
    assert proof["main_sha"] == main_sha
    assert len(proof["proof_sha256"]) == 64
    assert len(calls) == 5


def test_workspace_squash_merge_proof_rejects_stale_pr_head(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    git_output(root, "init", "-b", "main")
    git_output(root, "remote", "add", "origin", "https://github.com/heimgewebe/example.git")
    head_sha = "a" * 40

    monkeypatch.setattr(
        bureau_v2.github_repository,
        "resolve_canonical_repository_identity",
        lambda slug: bureau_v2.github_repository.CanonicalRepositoryIdentity(slug, slug),
    )

    def api(endpoint, *, diagnostic):
        assert endpoint.startswith(f"repos/heimgewebe/example/commits/{head_sha}/pulls")
        return [
            {
                "number": 17,
                "state": "closed",
                "merged_at": "2026-08-28T10:00:00Z",
                "merge_commit_sha": "b" * 40,
                "head": {"sha": "d" * 40},
                "base": {
                    "ref": "main",
                    "repo": {"full_name": "heimgewebe/example"},
                },
            }
        ]

    monkeypatch.setattr(bureau_v2, "_workspace_github_api_json", api)
    assert bureau_v2._workspace_squash_merge_proof(root, head_sha) is None


def test_workspace_squash_merge_proof_uses_canonical_repository_identity(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    git_output(root, "init", "-b", "main")
    git_output(root, "remote", "add", "origin", "https://github.com/HEIMGEWEBE/old-name.git")
    head_sha = "a" * 40
    merge_commit_sha = "b" * 40
    main_sha = "c" * 40
    calls = []

    def canonicalize(slug):
        assert slug == "HEIMGEWEBE/old-name"
        return bureau_v2.github_repository.CanonicalRepositoryIdentity(
            supplied_slug=slug,
            canonical_slug="heimgewebe/new-name",
        )

    monkeypatch.setattr(
        bureau_v2.github_repository,
        "resolve_canonical_repository_identity",
        canonicalize,
    )

    def api(endpoint, *, diagnostic):
        calls.append(endpoint)
        if endpoint.startswith(f"repos/heimgewebe/new-name/commits/{head_sha}/pulls"):
            return [{
                "number": 17,
                "state": "closed",
                "merged_at": "2026-08-28T10:00:00Z",
                "merge_commit_sha": merge_commit_sha,
                "head": {"sha": head_sha},
                "base": {"ref": "main", "repo": {"full_name": "HeimGewebe/New-Name"}},
            }]
        if endpoint == "repos/heimgewebe/new-name/pulls/17":
            return {
                "number": 17,
                "state": "closed",
                "merged": True,
                "merged_at": "2026-08-28T10:00:00Z",
                "merge_commit_sha": merge_commit_sha,
                "head": {"sha": head_sha},
                "base": {"ref": "main", "repo": {"full_name": "HEIMGEWEBE/NEW-NAME"}},
            }
        if endpoint == "repos/heimgewebe/new-name/branches/main":
            return {"name": "main", "commit": {"sha": main_sha}}
        if endpoint == f"repos/heimgewebe/new-name/compare/{merge_commit_sha}...{main_sha}":
            return {
                "status": "ahead",
                "behind_by": 0,
                "base_commit": {"sha": merge_commit_sha},
                "merge_base_commit": {"sha": merge_commit_sha},
            }
        raise AssertionError(endpoint)

    monkeypatch.setattr(bureau_v2, "_workspace_github_api_json", api)
    proof = bureau_v2._workspace_squash_merge_proof(root, head_sha)
    assert proof["repository"] == "heimgewebe/new-name"
    assert proof["head_sha"] == head_sha
    assert len(calls) == 5


def test_workspace_cleanup_still_requires_terminal_run(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    checkout = dispatcher.checkout_next(
        "worker", ("repository",), base_dir=tmp_path / "worktrees"
    )
    run_id = checkout["run"]["run_id"]
    workspace = Path(checkout["run"]["workspace_path"])

    with pytest.raises(StateError, match="workspace cleanup requires a terminal run"):
        cleanup_workspace(store, run_id)
    assert workspace.is_dir()


def test_queue_json_is_compatibility_only_for_unqueued_ready_task(registry_factory, tmp_path):
    root = registry_factory(2, mode="write", max_active=2)
    queue_path = root / "registry/queue.json"
    queue = json.loads(queue_path.read_text())
    queue["lanes"]["now"] = []
    queue_path.write_text(json.dumps(queue))

    second_path = root / "registry/tasks/BUR-TEST-001-T002.json"
    second = json.loads(second_path.read_text())
    second["state"] = "ready"
    second["priority"] = {"lane": "now", "rank": 0}
    second_path.write_text(json.dumps(second))

    first_path = root / "registry/tasks/BUR-TEST-001-T001.json"
    first = json.loads(first_path.read_text())
    first["state"] = "planned"
    first_path.write_text(json.dumps(first))

    subprocess.run(["git", "-C", str(root), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(root), "commit", "-m", "base"],
        check=True,
        capture_output=True,
    )

    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(registry, store)

    frontier = {item["task_id"]: item for item in dispatcher.frontier({"repository"})}
    assert frontier["BUR-TEST-001-T002"]["eligible"] is True
    assert frontier["BUR-TEST-001-T002"]["queue_lane"] is None
    assert (
        "task is not queued in registry/queue.json"
        not in frontier["BUR-TEST-001-T002"]["reasons"]
    )

    intent = dispatcher.claim_intent(
        "intent-worker",
        ("repository",),
        task_id="BUR-TEST-001-T002",
        approved=True,
        approval_source="test",
    )
    assert intent["status"] == "claim-intent"
    assert intent["intent"]["task_id"] == "BUR-TEST-001-T002"

    claimed = dispatcher.claim_next("worker", ("repository",))
    assert claimed["run"]["task_id"] == "BUR-TEST-001-T002"


def test_stale_git_queue_order_does_not_preempt_task_priority(registry_factory, tmp_path):
    root = registry_factory(2, mode="write", max_active=2)
    queue_path = root / "registry/queue.json"
    queue = json.loads(queue_path.read_text())
    queue["lanes"]["now"] = ["BUR-TEST-001-T001"]
    queue_path.write_text(json.dumps(queue))

    first_path = root / "registry/tasks/BUR-TEST-001-T001.json"
    first = json.loads(first_path.read_text())
    first["state"] = "ready"
    first["priority"] = {"lane": "now", "rank": 50}
    first_path.write_text(json.dumps(first))

    second_path = root / "registry/tasks/BUR-TEST-001-T002.json"
    second = json.loads(second_path.read_text())
    second["state"] = "ready"
    second["priority"] = {"lane": "now", "rank": 1}
    second_path.write_text(json.dumps(second))

    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(registry, store)

    # The legacy Registry view may still render the checked-in queue first;
    # dispatch must instead follow the task priority used by the dynamic frontier.
    assert registry.ordered_tasks()[0].id == "BUR-TEST-001-T001"
    claimed = dispatcher.claim_next("worker", ("repository",))
    assert claimed["run"]["task_id"] == "BUR-TEST-001-T002"


def test_queued_tasks_sort_before_unqueued_priority_tasks(registry_factory):
    root = registry_factory(2, mode="write", max_active=2)
    queue_path = root / "registry/queue.json"
    queue = json.loads(queue_path.read_text())
    queue["lanes"]["now"] = ["BUR-TEST-001-T001"]
    queue_path.write_text(json.dumps(queue))

    second_path = root / "registry/tasks/BUR-TEST-001-T002.json"
    second = json.loads(second_path.read_text())
    second["priority"] = {"lane": "now", "rank": 0}
    second_path.write_text(json.dumps(second))

    registry = Registry.load(root)
    ordered_ids = [task.id for task in registry.ordered_tasks()]
    assert ordered_ids.index("BUR-TEST-001-T001") < ordered_ids.index("BUR-TEST-001-T002")


def test_lifecycle_diagnoses_completion_ready(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    preliminary = Registry.load(root)
    task = json.loads(task_path.read_text())
    task["state"] = "verified"
    task["metadata"] = {
        "verification": {
            "task_sha256": task_revision_sha256(task),
            "plan_sha256": plan_sha256(preliminary, task["initiative"]),
        }
    }
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["recommended_state"] == "completion-ready"


def test_lifecycle_reconcile_plans_and_applies_only_safe_active_waiting_transition(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["state"] = "blocked"
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))
    initiative_path = root / "registry/initiatives/main.json"
    initiative_before = initiative_path.read_bytes()
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)

    preview = bureau_v2.reconcile_initiative_lifecycle(registry, store)
    assert preview["candidate_count"] == 1
    assert preview["changed_count"] == 0
    assert preview["candidates"][0]["from_state"] == "active"
    assert preview["candidates"][0]["to_state"] == "waiting"

    applied = bureau_v2.reconcile_initiative_lifecycle(registry, store, apply=True)
    assert "scope" not in applied
    assert "task_selector" not in applied
    assert applied["changed_count"] == 1
    assert applied["registry_mutated"] is False
    assert initiative_path.read_bytes() == initiative_before
    with store.connect() as connection:
        row = connection.execute(
            "SELECT state FROM initiative_status WHERE initiative_id=?",
            ("BUR-TEST-001",),
        ).fetchone()
    assert row is not None
    assert row["state"] == "waiting"
    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["declared_state"] == "waiting"
    assert lifecycle["registry_state"] == "active"
    assert lifecycle["consistent"] is True

    dispatcher = Dispatcher(registry, store)
    dispatcher_lifecycle = dispatcher.explain_next({"repository"})["lifecycle"][0]
    assert dispatcher_lifecycle["declared_state"] == "waiting"
    assert dispatcher_lifecycle["registry_state"] == "active"


def test_lifecycle_reconcile_refuses_stale_initiative_task_inputs(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["state"] = "blocked"
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    overlays = iter([{task["id"]: "blocked"}, {task["id"]: "ready"}])
    monkeypatch.setattr(store, "overlays", lambda connection, selected: next(overlays))

    with pytest.raises(StateError, match="lifecycle inputs changed during reconcile"):
        bureau_v2.reconcile_initiative_lifecycle(registry, store, apply=True)

    with store.connect() as connection:
        row = connection.execute(
            "SELECT state FROM initiative_status WHERE initiative_id=?",
            ("BUR-TEST-001",),
        ).fetchone()
    assert row is None


def test_lifecycle_reconcile_promotes_planned_task_after_verified_dependency(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_files_before = {
        path.name: path.read_bytes()
        for path in (root / "registry/tasks").glob("*.json")
    }
    dependency_id, task_id = sorted(registry.tasks)

    dependency = store.task_spec(dependency_id)
    assert dependency is not None
    dependency_spec = dict(dependency["spec"])
    dependency_spec["state"] = "verified"
    store.put_task_spec(
        dependency_spec,
        idempotency_key="lifecycle-dependency-verified",
        expected_revision=dependency["revision"],
        source="test",
    )

    current = store.task_spec(task_id)
    assert current is not None
    task_spec = dict(current["spec"])
    task_spec["state"] = "planned"
    task_spec["depends_on"] = [dependency_id]
    planned = store.put_task_spec(
        task_spec,
        idempotency_key="lifecycle-dependent-planned",
        expected_revision=current["revision"],
        source="test",
    )

    without_evidence = bureau_v2.reconcile_initiative_lifecycle(registry, store)
    assert without_evidence["task_candidate_count"] == 0

    operational, _, _ = bureau_v2.authoritative_task_registry(registry, store)
    current_dependency = store.task_spec(dependency_id)
    assert current_dependency is not None
    dependency_spec = json.loads(json.dumps(current_dependency["spec"]))
    dependency_task = operational.tasks[dependency_id]
    dependency_spec.setdefault("metadata", {})["verification"] = {
        "task_sha256": dependency_task.sha256,
        "plan_sha256": plan_sha256(operational, dependency_task.initiative),
    }
    store.put_task_spec(
        dependency_spec,
        idempotency_key="lifecycle-dependency-verification-evidence",
        expected_revision=current_dependency["revision"],
        source="test",
    )

    preview = bureau_v2.reconcile_initiative_lifecycle(registry, store)
    assert preview["task_candidate_count"] == 1
    candidate = preview["task_candidates"][0]
    assert candidate["task_id"] == task_id
    assert candidate["from_state"] == "planned"
    assert candidate["to_state"] == "ready"
    assert candidate["revision"] == planned["revision"]
    assert candidate["dependency_states"] == {dependency_id: "verified"}

    applied = bureau_v2.reconcile_initiative_lifecycle(registry, store, apply=True)
    assert "scope" not in applied
    assert "task_selector" not in applied
    assert applied["changed_task_count"] == 1
    assert applied["total_changed_count"] == 1
    after = store.task_spec(task_id)
    assert after is not None
    assert after["revision"] == planned["revision"] + 1
    assert after["spec"]["state"] == "ready"
    assert {
        path.name: path.read_bytes()
        for path in (root / "registry/tasks").glob("*.json")
    } == task_files_before


def test_lifecycle_reconcile_supersedes_stale_ready_taskspec_from_explicit_registry(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write", max_active=2)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id, successor_task_id = sorted(registry.tasks)
    before = store.task_spec(task_id)
    assert before is not None

    mark_registry_task_superseded(root, task_id, successor_task_id)
    registry_bytes = (root / f"registry/tasks/{task_id}.json").read_bytes()
    source_registry = Registry.load(root)

    preview = bureau_v2.reconcile_initiative_lifecycle(
        source_registry, store, task_id=task_id
    )
    assert preview["task_candidate_count"] == 1
    candidate = preview["task_candidates"][0]
    assert candidate == {
        "task_id": task_id,
        "from_state": "ready",
        "to_state": "superseded",
        "revision": before["revision"],
        "spec_sha256": before["spec_sha256"],
        "successor_task_id": successor_task_id,
        "registry_task_sha256": source_registry.tasks[task_id].sha256,
        "successor_task_sha256": source_registry.tasks[successor_task_id].sha256,
        "active_run_ids": [],
        "gate": "explicit-registry-supersession-no-active-run-cas",
    }

    applied = bureau_v2.reconcile_initiative_lifecycle(
        source_registry, store, apply=True, task_id=task_id
    )
    assert applied["changed_task_count"] == 1
    assert applied["changed_tasks"][0]["task_id"] == task_id
    after = store.task_spec(task_id)
    assert after is not None
    assert after["revision"] == before["revision"] + 1
    assert after["spec"]["state"] == "superseded"
    assert after["spec"]["metadata"]["superseded_by"] == successor_task_id
    assert (root / f"registry/tasks/{task_id}.json").read_bytes() == registry_bytes

    dispatcher = Dispatcher(Registry.load(root), store)
    frontier = {item["task_id"]: item for item in dispatcher.frontier({"repository"})}
    assert frontier[task_id]["effective_state"] == "superseded"
    assert frontier[task_id]["eligible"] is False
    assert "state is superseded" in frontier[task_id]["reasons"]
    claimed = dispatcher.claim_next("worker", ("repository",))["run"]
    assert claimed["task_id"] == successor_task_id


@pytest.mark.parametrize(
    ("superseded_by", "message"),
    [
        (None, "metadata.superseded_by must name exactly one successor"),
        (["BUR-TEST-001-T002"], "metadata.superseded_by must name exactly one successor"),
        ("BUR-TEST-001-T999", "successor BUR-TEST-001-T999 is missing"),
    ],
)
def test_lifecycle_reconcile_supersession_requires_one_existing_successor(
    registry_factory, tmp_path, monkeypatch, superseded_by, message
):
    root = registry_factory(2)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = sorted(registry.tasks)[0]
    before = store.task_spec(task_id)
    assert before is not None
    mark_registry_task_superseded(root, task_id, superseded_by)

    with pytest.raises(StateError, match=message):
        bureau_v2.reconcile_initiative_lifecycle(
            Registry.load(root), store, task_id=task_id
        )
    assert store.task_spec(task_id) == before


def test_lifecycle_reconcile_supersession_rejects_active_run(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write", max_active=2)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id, successor_task_id = sorted(registry.tasks)
    before = store.task_spec(task_id)
    assert before is not None
    run = dispatcher.claim_next("active-worker", ("repository",))["run"]
    assert run["task_id"] == task_id
    mark_registry_task_superseded(root, task_id, successor_task_id)

    with pytest.raises(StateError, match="active run exists"):
        bureau_v2.reconcile_initiative_lifecycle(
            Registry.load(root), store, task_id=task_id
        )
    assert store.task_spec(task_id) == before


def test_lifecycle_reconcile_supersession_rechecks_active_run_inside_apply(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id, successor_task_id = sorted(registry.tasks)
    before = store.task_spec(task_id)
    assert before is not None
    mark_registry_task_superseded(root, task_id, successor_task_id)

    observations = iter(
        [
            [],
            [{"task_id": task_id, "run_id": "BUR-RUN-RACE"}],
        ]
    )
    monkeypatch.setattr(store, "active_runs", lambda connection: next(observations))

    with pytest.raises(
        StateError,
        match="task lifecycle gates changed during lifecycle reconcile: active run exists",
    ):
        bureau_v2.reconcile_initiative_lifecycle(
            Registry.load(root), store, apply=True, task_id=task_id
        )
    assert store.task_spec(task_id) == before


def test_lifecycle_reconcile_supersession_rechecks_successor_digest_inside_apply(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id, successor_task_id = sorted(registry.tasks)
    before = store.task_spec(task_id)
    assert before is not None
    mark_registry_task_superseded(root, task_id, successor_task_id)
    selected_registry = Registry.load(root)

    original_load = bureau_v2.Registry.load
    loads = 0

    def drifting_load(path):
        nonlocal loads
        loads += 1
        if loads == 2:
            successor_path = root / f"registry/tasks/{successor_task_id}.json"
            successor = json.loads(successor_path.read_text())
            successor["title"] += " drift"
            successor_path.write_text(json.dumps(successor))
        return original_load(path)

    monkeypatch.setattr(bureau_v2.Registry, "load", staticmethod(drifting_load))

    with pytest.raises(
        StateError, match="task lifecycle gates changed during lifecycle reconcile"
    ):
        bureau_v2.reconcile_initiative_lifecycle(
            selected_registry, store, apply=True, task_id=task_id
        )
    assert store.task_spec(task_id) == before


def test_lifecycle_reconcile_supersession_leaves_already_terminal_taskspec_unchanged(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id, successor_task_id = sorted(registry.tasks)
    current = store.task_spec(task_id)
    assert current is not None
    terminal_spec = json.loads(json.dumps(current["spec"]))
    terminal_spec["state"] = "superseded"
    store.put_task_spec(
        terminal_spec,
        idempotency_key="already-superseded",
        expected_revision=current["revision"],
        source="test",
    )
    terminal = store.task_spec(task_id)
    assert terminal is not None
    mark_registry_task_superseded(root, task_id, successor_task_id)

    with pytest.raises(StateError, match="StateStore state is superseded, expected ready"):
        bureau_v2.reconcile_initiative_lifecycle(
            Registry.load(root), store, task_id=task_id
        )
    assert store.task_spec(task_id) == terminal


def test_lifecycle_reconcile_promotes_parent_after_terminal_child_gate(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    parent_id, child_id = sorted(registry.tasks)

    parent = store.task_spec(parent_id)
    assert parent is not None
    parent_spec = dict(parent["spec"])
    parent_spec["state"] = "planned"
    store.put_task_spec(
        parent_spec,
        idempotency_key="lifecycle-parent-planned",
        expected_revision=parent["revision"],
        source="test",
    )

    child = store.task_spec(child_id)
    assert child is not None
    child_spec = dict(child["spec"])
    child_spec["state"] = "verified"
    child_metadata = dict(child_spec.get("metadata", {}))
    child_metadata["parent_task"] = parent_id
    child_spec["metadata"] = child_metadata
    store.put_task_spec(
        child_spec,
        idempotency_key="lifecycle-child-verified",
        expected_revision=child["revision"],
        source="test",
    )

    without_evidence = bureau_v2.reconcile_initiative_lifecycle(registry, store)
    assert without_evidence["task_candidate_count"] == 0

    operational, _, _ = bureau_v2.authoritative_task_registry(registry, store)
    current_child = store.task_spec(child_id)
    assert current_child is not None
    child_spec = json.loads(json.dumps(current_child["spec"]))
    child_task = operational.tasks[child_id]
    child_spec.setdefault("metadata", {})["verification"] = {
        "task_sha256": child_task.sha256,
        "plan_sha256": plan_sha256(operational, child_task.initiative),
    }
    store.put_task_spec(
        child_spec,
        idempotency_key="lifecycle-child-verification-evidence",
        expected_revision=current_child["revision"],
        source="test",
    )

    preview = bureau_v2.reconcile_initiative_lifecycle(registry, store)
    assert preview["task_candidate_count"] == 1
    candidate = preview["task_candidates"][0]
    assert candidate["task_id"] == parent_id
    assert candidate["dependency_states"] == {}
    assert candidate["child_task_states"] == {child_id: "verified"}


def test_lifecycle_reconcile_cli_accepts_task_selector():
    for command in ("lifecycle-reconcile", "lifecycle-reconcile-apply"):
        args = bureau_cli.parser().parse_args(
            [command, "--task-id", "BUR-TEST-001-T001"]
        )
        assert args.task_id == "BUR-TEST-001-T001"


def test_lifecycle_reconcile_cli_accepts_legacy_verified_disposition_selector():
    preview = bureau_cli.parser().parse_args(
        [
            "lifecycle-reconcile",
            "--legacy-verified-task-id",
            "BUR-TEST-001-T001",
            "--expected-task-sha256",
            "a" * 64,
            "--reason",
            "legacy evidence cannot be authenticated under the current contract",
            "--evidence-ref",
            "receipt:legacy",
        ]
    )
    assert preview.legacy_verified_task_id == "BUR-TEST-001-T001"
    assert preview.task_id is None
    applied = bureau_cli.parser().parse_args(
        [
            "lifecycle-reconcile-apply",
            "--legacy-verified-task-id",
            "BUR-TEST-001-T001",
            "--expected-task-sha256",
            "a" * 64,
            "--reason",
            "legacy evidence cannot be authenticated under the current contract",
            "--evidence-ref",
            "receipt:legacy",
            "--expected-preview-sha256",
            "b" * 64,
        ]
    )
    assert applied.expected_preview_sha256 == "b" * 64


def test_legacy_verified_disposition_is_append_only_idempotent_and_diagnostic_only(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    current = store.task_spec(task_id)
    assert current is not None
    task_spec = json.loads(json.dumps(current["spec"]))
    task_spec["state"] = "verified"
    store.put_task_spec(
        task_spec,
        idempotency_key="legacy-disposition-verified",
        expected_revision=current["revision"],
        source="test",
    )
    operational, _, _ = bureau_v2.authoritative_task_registry(registry, store)
    task = operational.tasks[task_id]

    preview = bureau_v2.legacy_verified_disposition(
        registry,
        store,
        task_id=task.id,
        expected_task_sha256=task.sha256,
        reason="legacy evidence cannot be authenticated under the current contract",
        evidence_ref="receipt:legacy-task",
    )
    assert preview["status"] == "ready-to-apply"
    applied = bureau_v2.legacy_verified_disposition(
        registry,
        store,
        task_id=task.id,
        expected_task_sha256=task.sha256,
        reason="legacy evidence cannot be authenticated under the current contract",
        evidence_ref="receipt:legacy-task",
        apply=True,
        expected_preview_sha256=preview["preview_sha256"],
    )
    assert applied["status"] == "applied"
    assert applied["effect_started"] is True

    replay_preview = bureau_v2.legacy_verified_disposition(
        registry,
        store,
        task_id=task.id,
        expected_task_sha256=task.sha256,
        reason="legacy evidence cannot be authenticated under the current contract",
        evidence_ref="receipt:legacy-task",
    )
    assert replay_preview["idempotent"] is True
    replay = bureau_v2.legacy_verified_disposition(
        registry,
        store,
        task_id=task.id,
        expected_task_sha256=task.sha256,
        reason="legacy evidence cannot be authenticated under the current contract",
        evidence_ref="receipt:legacy-task",
        apply=True,
        expected_preview_sha256=replay_preview["preview_sha256"],
    )
    assert replay["status"] == "already-dispositioned"
    assert replay["effect_started"] is False

    with pytest.raises(StateError, match="conflicts with existing current binding"):
        bureau_v2.legacy_verified_disposition(
            registry,
            store,
            task_id=task.id,
            expected_task_sha256=task.sha256,
            reason="different reason",
            evidence_ref="receipt:legacy-task",
        )

    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["legacy_dispositioned_verified_task_ids"] == [task.id]
    assert lifecycle["unverified_verified_task_ids"] == []
    assert lifecycle["recommended_state"] == "active"
    assert lifecycle["consistent"] is True
    with pytest.raises(StateError, match="has no current verification"):
        verification_stamp(operational, store, task.id)
    with store.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM events WHERE event_type=?",
            (bureau_v2.state_events.LEGACY_VERIFIED_DISPOSITION_EVENT_TYPE,),
        ).fetchone()[0] == 1


def test_legacy_verified_disposition_tracks_embedded_evidence_drift(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    current = store.task_spec(task_id)
    assert current is not None
    spec = json.loads(json.dumps(current["spec"]))
    spec["state"] = "verified"
    old_evidence = {"legacy_receipt": "old"}
    spec.setdefault("metadata", {})["verification"] = old_evidence
    store.put_task_spec(
        spec,
        idempotency_key="legacy-disposition-evidence-old",
        expected_revision=current["revision"],
        source="test",
    )
    operational, _, _ = bureau_v2.authoritative_task_registry(registry, store)
    task = operational.tasks[task_id]
    old_ref = "taskspec-verification-sha256:" + legacy.sha256_json(old_evidence)
    preview = bureau_v2.legacy_verified_disposition(
        registry, store, task_id=task.id, expected_task_sha256=task.sha256,
        reason="historical embedded verification only", evidence_ref=old_ref,
    )
    bureau_v2.legacy_verified_disposition(
        registry, store, task_id=task.id, expected_task_sha256=task.sha256,
        reason="historical embedded verification only", evidence_ref=old_ref,
        apply=True, expected_preview_sha256=preview["preview_sha256"],
    )
    current = store.task_spec(task.id)
    assert current is not None
    revised = json.loads(json.dumps(current["spec"]))
    new_evidence = {"legacy_receipt": "new"}
    revised["metadata"]["verification"] = new_evidence
    store.put_task_spec(
        revised,
        idempotency_key="legacy-disposition-evidence-new",
        expected_revision=current["revision"],
        source="test",
    )
    operational, _, _ = bureau_v2.authoritative_task_registry(registry, store)
    drifted = operational.tasks[task.id]
    assert drifted.sha256 == task.sha256
    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["legacy_dispositioned_verified_task_ids"] == []
    assert lifecycle["unverified_verified_task_ids"] == [task.id]
    assert lifecycle["legacy_disposition_historical_statuses"] == {
        task.id: ["stale_evidence_ref"]
    }
    with pytest.raises(StateError, match="evidence_ref does not match"):
        bureau_v2.legacy_verified_disposition(
            registry, store, task_id=task.id, expected_task_sha256=task.sha256,
            reason="historical embedded verification only", evidence_ref=old_ref,
        )
    new_ref = "taskspec-verification-sha256:" + legacy.sha256_json(new_evidence)
    replacement = bureau_v2.legacy_verified_disposition(
        registry, store, task_id=task.id, expected_task_sha256=task.sha256,
        reason="historical embedded verification only", evidence_ref=new_ref,
    )
    bureau_v2.legacy_verified_disposition(
        registry, store, task_id=task.id, expected_task_sha256=task.sha256,
        reason="historical embedded verification only", evidence_ref=new_ref,
        apply=True, expected_preview_sha256=replacement["preview_sha256"],
    )
    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["legacy_dispositioned_verified_task_ids"] == [task.id]
    assert lifecycle["legacy_disposition_conflict_task_ids"] == []
    current = store.task_spec(task.id)
    assert current is not None
    without_evidence = json.loads(json.dumps(current["spec"]))
    without_evidence["metadata"].pop("verification")
    store.put_task_spec(
        without_evidence,
        idempotency_key="legacy-disposition-evidence-removed",
        expected_revision=current["revision"],
        source="test",
    )
    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["legacy_dispositioned_verified_task_ids"] == []
    assert lifecycle["unverified_verified_task_ids"] == [task.id]
    assert lifecycle["legacy_disposition_historical_statuses"] == {
        task.id: ["stale_evidence_ref"]
    }
    with pytest.raises(StateError, match="evidence_ref does not match"):
        bureau_v2.legacy_verified_disposition(
            registry, store, task_id=task.id, expected_task_sha256=task.sha256,
            reason="historical embedded verification only", evidence_ref=new_ref,
        )


def test_legacy_verified_disposition_keeps_external_evidence_ref_compatible(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    current = store.task_spec(task_id)
    assert current is not None
    spec = json.loads(json.dumps(current["spec"]))
    spec["state"] = "verified"
    spec.setdefault("metadata", {})["verification"] = {"legacy_receipt": "embedded"}
    store.put_task_spec(
        spec,
        idempotency_key="legacy-disposition-external-evidence",
        expected_revision=current["revision"],
        source="test",
    )
    operational, _, _ = bureau_v2.authoritative_task_registry(registry, store)
    task = operational.tasks[task_id]
    preview = bureau_v2.legacy_verified_disposition(
        registry,
        store,
        task_id=task.id,
        expected_task_sha256=task.sha256,
        reason="historical external receipt only",
        evidence_ref="receipt:legacy-external",
    )
    assert preview["status"] == "ready-to-apply"


def test_legacy_verified_disposition_goes_stale_and_real_stamp_wins(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    initial = store.task_spec(task_id)
    assert initial is not None
    initial_spec = json.loads(json.dumps(initial["spec"]))
    initial_spec["state"] = "verified"
    store.put_task_spec(
        initial_spec,
        idempotency_key="legacy-disposition-stale-verified",
        expected_revision=initial["revision"],
        source="test",
    )
    operational, _, _ = bureau_v2.authoritative_task_registry(registry, store)
    task = operational.tasks[task_id]
    preview = bureau_v2.legacy_verified_disposition(
        registry,
        store,
        task_id=task.id,
        expected_task_sha256=task.sha256,
        reason="legacy evidence only",
        evidence_ref="receipt:old",
    )
    bureau_v2.legacy_verified_disposition(
        registry,
        store,
        task_id=task.id,
        expected_task_sha256=task.sha256,
        reason="legacy evidence only",
        evidence_ref="receipt:old",
        apply=True,
        expected_preview_sha256=preview["preview_sha256"],
    )

    current = store.task_spec(task.id)
    assert current is not None
    revised = json.loads(json.dumps(current["spec"]))
    revised["title"] += " revised"
    store.put_task_spec(
        revised,
        idempotency_key="legacy-disposition-hash-drift",
        expected_revision=current["revision"],
        source="test",
    )
    drifted_operational, _, _ = bureau_v2.authoritative_task_registry(registry, store)
    drifted_task = drifted_operational.tasks[task.id]
    assert drifted_task.sha256 != task.sha256
    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["legacy_dispositioned_verified_task_ids"] == []
    assert lifecycle["unverified_verified_task_ids"] == [task.id]
    assert lifecycle["legacy_disposition_historical_statuses"] == {
        task.id: ["stale_task_sha256"]
    }

    current = store.task_spec(task.id)
    assert current is not None
    stamped = json.loads(json.dumps(current["spec"]))
    stamped.setdefault("metadata", {})["verification"] = {
        "task_sha256": drifted_task.sha256,
        "plan_sha256": plan_sha256(drifted_operational, drifted_task.initiative),
        "receipt_sha256": "c" * 64,
    }
    store.put_task_spec(
        stamped,
        idempotency_key="legacy-disposition-real-stamp",
        expected_revision=current["revision"],
        source="test",
    )
    stamped_operational, _, _ = bureau_v2.authoritative_task_registry(registry, store)
    stamp = verification_stamp(stamped_operational, store, task.id)
    assert stamp["receipt_sha256"] == "c" * 64
    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["legacy_dispositioned_verified_task_ids"] == []
    assert lifecycle["unverified_verified_task_ids"] == []
    assert lifecycle["recommended_state"] == "completion-ready"
    assert lifecycle["legacy_disposition_historical_statuses"] == {
        task.id: ["stale_task_sha256"]
    }
    with store.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM events WHERE event_type=?",
            (bureau_v2.state_events.LEGACY_VERIFIED_DISPOSITION_EVENT_TYPE,),
        ).fetchone()[0] == 1


def test_legacy_verified_disposition_does_not_satisfy_dependency_readiness(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    dependency_id, child_id = sorted(registry.tasks)

    dependency = store.task_spec(dependency_id)
    child = store.task_spec(child_id)
    assert dependency is not None and child is not None
    dependency_spec = json.loads(json.dumps(dependency["spec"]))
    dependency_spec["state"] = "verified"
    store.put_task_spec(
        dependency_spec,
        idempotency_key="legacy-dependency-verified",
        expected_revision=dependency["revision"],
        source="test",
    )
    child_spec = json.loads(json.dumps(child["spec"]))
    child_spec["state"] = "planned"
    child_spec["depends_on"] = [dependency_id]
    store.put_task_spec(
        child_spec,
        idempotency_key="legacy-child-planned",
        expected_revision=child["revision"],
        source="test",
    )
    operational, _, _ = bureau_v2.authoritative_task_registry(registry, store)
    dependency_task = operational.tasks[dependency_id]
    preview = bureau_v2.legacy_verified_disposition(
        registry,
        store,
        task_id=dependency_id,
        expected_task_sha256=dependency_task.sha256,
        reason="legacy dependency evidence only",
        evidence_ref="receipt:legacy-dependency",
    )
    bureau_v2.legacy_verified_disposition(
        registry,
        store,
        task_id=dependency_id,
        expected_task_sha256=dependency_task.sha256,
        reason="legacy dependency evidence only",
        evidence_ref="receipt:legacy-dependency",
        apply=True,
        expected_preview_sha256=preview["preview_sha256"],
    )

    with pytest.raises(
        StateError, match="has no deterministic lifecycle reconcile candidate"
    ):
        bureau_v2.reconcile_initiative_lifecycle(
            registry, store, task_id=child_id
        )
    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert dependency_id in lifecycle["legacy_dispositioned_verified_task_ids"]


def test_lifecycle_reconcile_cli_accepts_initiative_selector_and_rejects_combination():
    for command in ("lifecycle-reconcile", "lifecycle-reconcile-apply"):
        args = bureau_cli.parser().parse_args(
            [command, "--initiative-id", "BUR-TEST-001"]
        )
        assert args.initiative_id == "BUR-TEST-001"
        assert args.task_id is None
        with pytest.raises(SystemExit):
            bureau_cli.parser().parse_args(
                [
                    command,
                    "--task-id",
                    "BUR-TEST-001-T001",
                    "--initiative-id",
                    "BUR-TEST-001",
                ]
            )


def test_lifecycle_reconcile_initiative_selector_limits_preview_and_apply(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(3)
    task_paths = {
        json.loads(path.read_text())["id"]: path
        for path in (root / "registry/tasks").glob("*.json")
    }
    blocked_id, dependency_id, planned_id = sorted(task_paths)
    blocked = json.loads(task_paths[blocked_id].read_text())
    blocked["state"] = "blocked"
    task_paths[blocked_id].write_text(json.dumps(blocked))
    remove_from_queue(root, blocked_id)

    secondary_initiative = json.loads(
        (root / "registry/initiatives/main.json").read_text()
    )
    secondary_initiative["id"] = "BUR-TEST-002"
    secondary_initiative["title"] = "Unrelated lifecycle task candidates"
    (root / "registry/initiatives/secondary.json").write_text(
        json.dumps(secondary_initiative)
    )
    for unrelated_id in (dependency_id, planned_id):
        unrelated = json.loads(task_paths[unrelated_id].read_text())
        unrelated["initiative"] = "BUR-TEST-002"
        task_paths[unrelated_id].write_text(json.dumps(unrelated))

    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)

    dependency = store.task_spec(dependency_id)
    assert dependency is not None
    dependency_spec = json.loads(json.dumps(dependency["spec"]))
    dependency_spec["state"] = "verified"
    store.put_task_spec(
        dependency_spec,
        idempotency_key="initiative-scope-dependency-verified",
        expected_revision=dependency["revision"],
        source="test",
    )

    planned = store.task_spec(planned_id)
    assert planned is not None
    planned_spec = json.loads(json.dumps(planned["spec"]))
    planned_spec["state"] = "planned"
    planned_spec["depends_on"] = [dependency_id]
    store.put_task_spec(
        planned_spec,
        idempotency_key="initiative-scope-dependent-planned",
        expected_revision=planned["revision"],
        source="test",
    )

    operational, _, _ = bureau_v2.authoritative_task_registry(registry, store)
    current_dependency = store.task_spec(dependency_id)
    assert current_dependency is not None
    dependency_spec = json.loads(json.dumps(current_dependency["spec"]))
    dependency_task = operational.tasks[dependency_id]
    dependency_spec.setdefault("metadata", {})["verification"] = {
        "task_sha256": dependency_task.sha256,
        "plan_sha256": plan_sha256(operational, dependency_task.initiative),
    }
    store.put_task_spec(
        dependency_spec,
        idempotency_key="initiative-scope-dependency-evidence",
        expected_revision=current_dependency["revision"],
        source="test",
    )

    broad = bureau_v2.reconcile_initiative_lifecycle(registry, store)
    assert broad["task_candidate_count"] == 1
    assert broad["task_candidates"][0]["task_id"] == planned_id
    assert broad["candidate_count"] == 1

    scoped = bureau_v2.reconcile_initiative_lifecycle(
        registry, store, initiative_id="BUR-TEST-001"
    )
    assert scoped["scope"] == "initiative"
    assert scoped["initiative_selector"] == "BUR-TEST-001"
    assert scoped["task_candidate_count"] == 0
    assert scoped["task_candidates"] == []
    assert scoped["candidate_count"] == 1
    assert scoped["candidates"][0]["initiative_id"] == "BUR-TEST-001"
    assert scoped["candidates"][0]["from_state"] == "active"
    assert scoped["candidates"][0]["to_state"] == "waiting"

    task_specs_before = {
        task_id: store.task_spec(task_id) for task_id in sorted(registry.tasks)
    }
    applied = bureau_v2.reconcile_initiative_lifecycle(
        registry, store, apply=True, initiative_id="BUR-TEST-001"
    )
    assert applied["scope"] == "initiative"
    assert applied["initiative_selector"] == "BUR-TEST-001"
    assert applied["changed_task_count"] == 0
    assert applied["changed_tasks"] == []
    assert applied["changed_count"] == 1
    assert applied["changed"][0]["initiative_id"] == "BUR-TEST-001"
    assert applied["total_changed_count"] == 1
    assert {
        task_id: store.task_spec(task_id) for task_id in sorted(registry.tasks)
    } == task_specs_before
    with store.connect() as connection:
        row = connection.execute(
            "SELECT state FROM initiative_status WHERE initiative_id=?",
            ("BUR-TEST-001",),
        ).fetchone()
    assert row is not None
    assert row["state"] == "waiting"


def test_lifecycle_reconcile_initiative_selector_filters_excluded_recommendations(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)

    diagnostics = [
        {
            "initiative_id": "BUR-TEST-001",
            "declared_state": "waiting",
            "recommended_state": "active",
            "task_states": {},
            "unverified_verified_task_ids": [],
            "consistent": False,
        },
        {
            "initiative_id": "BUR-OTHER",
            "declared_state": "completed",
            "recommended_state": "reopen-required",
            "task_states": {},
            "unverified_verified_task_ids": [],
            "consistent": False,
        },
    ]
    monkeypatch.setattr(
        bureau_v2,
        "_lifecycle_diagnostics_from_overlays",
        lambda *args, **kwargs: diagnostics,
    )

    broad = bureau_v2.reconcile_initiative_lifecycle(registry, store)
    scoped = bureau_v2.reconcile_initiative_lifecycle(
        registry, store, initiative_id="BUR-TEST-001"
    )

    assert broad["excluded_recommendations"] == ["reopen-required"]
    assert scoped["candidate_count"] == 1
    assert scoped["candidates"][0]["initiative_id"] == "BUR-TEST-001"
    assert scoped["excluded_recommendations"] == []


def test_lifecycle_reconcile_initiative_selector_rejects_unknown_and_combined_scope(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    before = store.task_spec(task_id)

    with pytest.raises(StateError, match="unknown initiative BUR-TEST-999"):
        bureau_v2.reconcile_initiative_lifecycle(
            registry, store, initiative_id="BUR-TEST-999"
        )
    with pytest.raises(StateError, match="task_id and initiative_id are mutually exclusive"):
        bureau_v2.reconcile_initiative_lifecycle(
            registry,
            store,
            task_id=task_id,
            initiative_id="BUR-TEST-001",
        )

    assert store.task_spec(task_id) == before


def test_lifecycle_reconcile_initiative_selector_rechecks_candidate_inside_apply(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["state"] = "blocked"
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    overlays = iter([{task["id"]: "blocked"}, {task["id"]: "ready"}])
    monkeypatch.setattr(store, "overlays", lambda connection, selected: next(overlays))

    with pytest.raises(StateError, match="initiative lifecycle inputs changed during reconcile"):
        bureau_v2.reconcile_initiative_lifecycle(
            registry, store, apply=True, initiative_id="BUR-TEST-001"
        )

    with store.connect() as connection:
        row = connection.execute(
            "SELECT state FROM initiative_status WHERE initiative_id=?",
            ("BUR-TEST-001",),
        ).fetchone()
    assert row is None


def test_lifecycle_reconcile_task_selector_limits_preview_and_apply(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(3)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    queue_path = root / "registry/queue.json"
    queue_before = queue_path.read_bytes()
    task_files_before = {
        path.name: path.read_bytes()
        for path in (root / "registry/tasks").glob("*.json")
    }
    dependency_id, selected_id, other_id = sorted(registry.tasks)

    dependency = store.task_spec(dependency_id)
    assert dependency is not None
    dependency_spec = json.loads(json.dumps(dependency["spec"]))
    dependency_spec["state"] = "verified"
    store.put_task_spec(
        dependency_spec,
        idempotency_key="scoped-lifecycle-dependency-verified",
        expected_revision=dependency["revision"],
        source="test",
    )

    for candidate_id in (selected_id, other_id):
        current = store.task_spec(candidate_id)
        assert current is not None
        spec = json.loads(json.dumps(current["spec"]))
        spec["state"] = "planned"
        spec["depends_on"] = [dependency_id]
        store.put_task_spec(
            spec,
            idempotency_key=f"scoped-lifecycle-{candidate_id}-planned",
            expected_revision=current["revision"],
            source="test",
        )

    operational, _, _ = bureau_v2.authoritative_task_registry(registry, store)
    current_dependency = store.task_spec(dependency_id)
    assert current_dependency is not None
    dependency_spec = json.loads(json.dumps(current_dependency["spec"]))
    dependency_task = operational.tasks[dependency_id]
    dependency_spec.setdefault("metadata", {})["verification"] = {
        "task_sha256": dependency_task.sha256,
        "plan_sha256": plan_sha256(operational, dependency_task.initiative),
    }
    store.put_task_spec(
        dependency_spec,
        idempotency_key="scoped-lifecycle-dependency-evidence",
        expected_revision=current_dependency["revision"],
        source="test",
    )

    broad = bureau_v2.reconcile_initiative_lifecycle(registry, store)
    assert "scope" not in broad
    assert "task_selector" not in broad
    assert broad["task_candidate_count"] == 2
    assert {candidate["task_id"] for candidate in broad["task_candidates"]} == {
        selected_id,
        other_id,
    }

    scoped = bureau_v2.reconcile_initiative_lifecycle(
        registry, store, task_id=selected_id
    )
    assert scoped["scope"] == "task"
    assert scoped["task_selector"] == selected_id
    assert scoped["task_candidate_count"] == 1
    assert scoped["task_candidates"][0]["task_id"] == selected_id
    assert scoped["candidate_count"] == 0

    other_before = store.task_spec(other_id)
    assert other_before is not None
    applied = bureau_v2.reconcile_initiative_lifecycle(
        registry, store, apply=True, task_id=selected_id
    )
    assert applied["changed_task_count"] == 1
    assert applied["changed_tasks"][0]["task_id"] == selected_id
    assert applied["changed_count"] == 0
    assert applied["total_changed_count"] == 1
    selected_after = store.task_spec(selected_id)
    other_after = store.task_spec(other_id)
    assert selected_after is not None
    assert other_after is not None
    assert selected_after["spec"]["state"] == "ready"
    assert other_after["spec"]["state"] == "planned"
    assert other_after["revision"] == other_before["revision"]
    assert queue_path.read_bytes() == queue_before
    assert {
        path.name: path.read_bytes()
        for path in (root / "registry/tasks").glob("*.json")
    } == task_files_before
    assert store.list_runs() == []
    with store.connect() as connection:
        row = connection.execute(
            "SELECT state FROM initiative_status WHERE initiative_id=?",
            ("BUR-TEST-001",),
        ).fetchone()
    assert row is None


def test_lifecycle_reconcile_task_selector_rejects_unknown_and_non_candidate(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    before = store.task_spec(task_id)
    assert before is not None

    with pytest.raises(StateError, match="unknown task BUR-TEST-001-T999"):
        bureau_v2.reconcile_initiative_lifecycle(
            registry, store, task_id="BUR-TEST-001-T999"
        )
    with pytest.raises(
        StateError, match=f"task {task_id} has no deterministic lifecycle reconcile candidate"
    ):
        bureau_v2.reconcile_initiative_lifecycle(registry, store, task_id=task_id)

    assert store.task_spec(task_id) == before
    assert store.list_runs() == []
    with store.connect() as connection:
        row = connection.execute(
            "SELECT state FROM initiative_status WHERE initiative_id=?",
            ("BUR-TEST-001",),
        ).fetchone()
    assert row is None


def test_lifecycle_reconcile_task_selector_rejects_candidate_drift(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    current = store.task_spec(task_id)
    assert current is not None
    candidate = {
        "task_id": task_id,
        "from_state": current["spec"]["state"],
        "to_state": "planned",
        "revision": current["revision"],
        "spec_sha256": current["spec_sha256"],
    }
    drifted = {**candidate, "revision": candidate["revision"] + 1}
    generated = iter([[candidate], [drifted]])
    monkeypatch.setattr(
        bureau_v2,
        "_structural_task_reconcile_candidates",
        lambda *args, **kwargs: next(generated),
    )

    with pytest.raises(
        StateError, match="task lifecycle gates changed during lifecycle reconcile"
    ):
        bureau_v2.reconcile_initiative_lifecycle(
            registry, store, apply=True, task_id=task_id
        )

    after = store.task_spec(task_id)
    assert after == current


def test_lifecycle_reconcile_leaves_ungated_planned_task_open(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    current = store.task_spec(task_id)
    assert current is not None
    task_spec = dict(current["spec"])
    task_spec["state"] = "planned"
    task_spec["depends_on"] = []
    store.put_task_spec(
        task_spec,
        idempotency_key="lifecycle-ungated-planned",
        expected_revision=current["revision"],
        source="test",
    )

    preview = bureau_v2.reconcile_initiative_lifecycle(registry, store)
    assert preview["task_candidate_count"] == 0
    assert preview["changed_task_count"] == 0



def test_lifecycle_reconcile_legacy_git_preview_fails_closed_on_apply(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    preliminary = Registry.load(root)
    task = json.loads(task_path.read_text())
    task["state"] = "verified"
    task["metadata"] = {
        "verification": {
            "task_sha256": task_revision_sha256(task),
            "plan_sha256": plan_sha256(preliminary, task["initiative"]),
        }
    }
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))
    initiative_path = root / "registry/initiatives/main.json"
    initiative_before = initiative_path.read_bytes()
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    _, task_authority, _ = bureau_v2.authoritative_task_registry(registry, store)
    assert task_authority["kind"] == "legacy-git-bootstrap"

    preview = bureau_v2.reconcile_initiative_lifecycle(registry, store)
    assert preview["candidate_count"] == 1
    assert preview["candidates"][0]["from_state"] == "active"
    assert preview["candidates"][0]["to_state"] == "completion-ready"
    assert "completion-ready" not in preview["excluded_recommendations"]

    with pytest.raises(
        StateError, match="lifecycle reconciliation requires StateStore TaskSpec authority"
    ):
        bureau_v2.reconcile_initiative_lifecycle(registry, store, apply=True)
    assert initiative_path.read_bytes() == initiative_before
    with store.connect() as connection:
        row = connection.execute(
            "SELECT state FROM initiative_status WHERE initiative_id=?",
            ("BUR-TEST-001",),
        ).fetchone()
    assert row is None


def test_lifecycle_reconcile_rejects_legacy_git_verified_to_planned_drift(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    preliminary = Registry.load(root)
    task = json.loads(task_path.read_text())
    task["state"] = "verified"
    task["metadata"] = {
        "verification": {
            "task_sha256": task_revision_sha256(task),
            "plan_sha256": plan_sha256(preliminary, task["initiative"]),
        }
    }
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))
    registry, store, _ = setup(root, tmp_path, monkeypatch)

    preview = bureau_v2.reconcile_initiative_lifecycle(registry, store)
    assert preview["candidates"][0]["to_state"] == "completion-ready"

    original_immediate = store.immediate
    injected = False

    @contextmanager
    def reopen_task_before_reconcile_transaction():
        nonlocal injected
        if not injected:
            injected = True
            reopened = json.loads(task_path.read_text())
            reopened["state"] = "planned"
            reopened.get("metadata", {}).pop("verification", None)
            task_path.write_text(json.dumps(reopened))
        with original_immediate() as connection:
            yield connection

    monkeypatch.setattr(store, "immediate", reopen_task_before_reconcile_transaction)
    with pytest.raises(
        StateError, match="lifecycle reconciliation requires StateStore TaskSpec authority"
    ):
        bureau_v2.reconcile_initiative_lifecycle(registry, store, apply=True)

    with store.connect() as connection:
        row = connection.execute(
            "SELECT state FROM initiative_status WHERE initiative_id=?",
            ("BUR-TEST-001",),
        ).fetchone()
    assert row is None




def test_lifecycle_reconcile_requires_current_evidence_before_completion_ready(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    current = store.task_spec(task_id)
    assert current is not None
    task_spec = json.loads(json.dumps(current["spec"]))
    task_spec["state"] = "verified"
    metadata = dict(task_spec.get("metadata", {}))
    metadata.pop("verification", None)
    task_spec["metadata"] = metadata
    store.put_task_spec(
        task_spec,
        idempotency_key="lifecycle-unbound-verified-no-completion",
        expected_revision=current["revision"],
        source="test",
    )

    preview = bureau_v2.reconcile_initiative_lifecycle(registry, store)
    assert preview["candidate_count"] == 0
    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["recommended_state"] == "active"
    assert lifecycle["unverified_verified_task_ids"] == [task_id]


def test_close_ready_rejects_unverified_state_store_task(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    current = store.task_spec(task_id)
    assert current is not None
    task_spec = json.loads(json.dumps(current["spec"]))
    task_spec["state"] = "verified"
    store.put_task_spec(
        task_spec,
        idempotency_key="close-unverified-task",
        expected_revision=current["revision"],
        source="test",
    )
    store.set_initiative_state("BUR-TEST-001", "completion-ready")
    initiative_path = root / "registry/initiatives/main.json"
    initiative_before = initiative_path.read_bytes()

    assert close_ready_initiatives(registry, store) == []
    assert initiative_path.read_bytes() == initiative_before
    with store.connect() as connection:
        row = connection.execute(
            "SELECT state FROM initiative_status WHERE initiative_id=?",
            ("BUR-TEST-001",),
        ).fetchone()
    assert row is not None
    assert row["state"] == "completion-ready"





def test_close_ready_revalidates_tasks_inside_completion_transaction(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))

    current = store.task_spec(task_id)
    assert current is not None
    task_spec = json.loads(json.dumps(current["spec"]))
    task_spec["state"] = "verified"
    store.put_task_spec(
        task_spec,
        idempotency_key="close-race-verified-state",
        expected_revision=current["revision"],
        source="test",
    )

    operational, _, _ = bureau_v2.authoritative_task_registry(registry, store)
    current = store.task_spec(task_id)
    assert current is not None
    task_spec = json.loads(json.dumps(current["spec"]))
    task = operational.tasks[task_id]
    task_spec.setdefault("metadata", {})["verification"] = {
        "task_sha256": task.sha256,
        "plan_sha256": plan_sha256(operational, task.initiative),
    }
    store.put_task_spec(
        task_spec,
        idempotency_key="close-race-verification-evidence",
        expected_revision=current["revision"],
        source="test",
    )

    reconciled = bureau_v2.reconcile_initiative_lifecycle(registry, store, apply=True)
    assert reconciled["changed"][0]["to_state"] == "completion-ready"
    initiative_path = root / "registry/initiatives/main.json"
    initiative_before = initiative_path.read_bytes()

    original_immediate = store.immediate
    injected = False

    @contextmanager
    def mutate_task_before_close_transaction():
        nonlocal injected
        if not injected:
            injected = True
            with original_immediate() as race_connection:
                current_spec = bureau_v2.task_specs.get_current(race_connection, task_id)
                assert current_spec is not None
                mutated = json.loads(json.dumps(current_spec["spec"]))
                mutated["state"] = "planned"
                metadata = dict(mutated.get("metadata", {}))
                metadata.pop("verification", None)
                mutated["metadata"] = metadata
                bureau_v2.task_specs.put(
                    race_connection,
                    mutated,
                    idempotency_key="close-race-task-reopened",
                    expected_revision=int(current_spec["revision"]),
                    source="test",
                )
        with original_immediate() as connection:
            yield connection

    monkeypatch.setattr(store, "immediate", mutate_task_before_close_transaction)
    with pytest.raises(StateError, match="TaskSpec projection changed during explicit closure"):
        close_ready_initiatives(registry, store)

    assert initiative_path.read_bytes() == initiative_before
    with store.connect() as connection:
        row = connection.execute(
            "SELECT state FROM initiative_status WHERE initiative_id=?",
            ("BUR-TEST-001",),
        ).fetchone()
    assert row is not None
    assert row["state"] == "completion-ready"


def test_close_ready_rejects_legacy_git_verified_to_planned_drift(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    preliminary = Registry.load(root)
    task = json.loads(task_path.read_text())
    task["state"] = "verified"
    task["metadata"] = {
        "verification": {
            "task_sha256": task_revision_sha256(task),
            "plan_sha256": plan_sha256(preliminary, task["initiative"]),
        }
    }
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))
    registry, store, _ = setup(root, tmp_path, monkeypatch)

    store.set_initiative_state("BUR-TEST-001", "completion-ready")
    initiative_path = root / "registry/initiatives/main.json"
    initiative_before = initiative_path.read_bytes()

    original_immediate = store.immediate
    injected = False

    @contextmanager
    def reopen_git_task_before_close_transaction():
        nonlocal injected
        if not injected:
            injected = True
            reopened = json.loads(task_path.read_text())
            reopened["state"] = "planned"
            reopened.get("metadata", {}).pop("verification", None)
            task_path.write_text(json.dumps(reopened))
        with original_immediate() as connection:
            yield connection

    monkeypatch.setattr(store, "immediate", reopen_git_task_before_close_transaction)
    with pytest.raises(StateError, match="closure requires StateStore TaskSpec authority"):
        close_ready_initiatives(registry, store)

    assert initiative_path.read_bytes() == initiative_before
    with store.connect() as connection:
        row = connection.execute(
            "SELECT state FROM initiative_status WHERE initiative_id=?",
            ("BUR-TEST-001",),
        ).fetchone()
    assert row is not None
    assert row["state"] == "completion-ready"


def test_completed_lifecycle_accepts_mixed_terminal_task_states(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(3)
    preliminary = Registry.load(root)
    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text())
    initiative["state"] = "completed"
    initiative["commitment"] = "completed"
    initiative_path.write_text(json.dumps(initiative))

    terminal_states = ("verified", "cancelled", "superseded")
    for task_path, state in zip(
        sorted((root / "registry/tasks").glob("*.json")), terminal_states, strict=True
    ):
        task = json.loads(task_path.read_text())
        task["state"] = state
        if state == "verified":
            task["metadata"] = {
                "verification": {
                    "task_sha256": task_revision_sha256(task),
                    "plan_sha256": plan_sha256(preliminary, task["initiative"]),
                }
            }
        remove_from_queue(root, task["id"])
        task_path.write_text(json.dumps(task))

    registry, store, _ = setup(root, tmp_path, monkeypatch)
    lifecycle = lifecycle_diagnostics(registry, store)[0]

    assert lifecycle["recommended_state"] == "completed"
    assert lifecycle["consistent"] is True


def test_read_only_lifecycle_accepts_mixed_terminal_task_states(registry_factory):
    root = registry_factory(3)
    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text())
    initiative["state"] = "completed"
    initiative["commitment"] = "completed"
    initiative_path.write_text(json.dumps(initiative))
    registry = Registry.load(root)
    task_ids = sorted(registry.tasks)
    overlays = dict(
        zip(task_ids, ("verified", "cancelled", "superseded"), strict=True)
    )

    lifecycle = bureau_v2._read_only_lifecycle(registry, overlays)[0]

    assert lifecycle["recommended_state"] == "completed"
    assert lifecycle["consistent"] is True


def test_completed_lifecycle_still_reopens_for_open_task(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2)
    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text())
    initiative["state"] = "completed"
    initiative["commitment"] = "completed"
    initiative_path.write_text(json.dumps(initiative))
    task_paths = sorted((root / "registry/tasks").glob("*.json"))
    first = json.loads(task_paths[0].read_text())
    first["state"] = "superseded"
    remove_from_queue(root, first["id"])
    task_paths[0].write_text(json.dumps(first))
    second = json.loads(task_paths[1].read_text())
    second["state"] = "planned"
    remove_from_queue(root, second["id"])
    task_paths[1].write_text(json.dumps(second))

    registry, store, _ = setup(root, tmp_path, monkeypatch)
    lifecycle = lifecycle_diagnostics(registry, store)[0]

    assert lifecycle["recommended_state"] == "reopen-required"
    assert lifecycle["consistent"] is False


def test_doctor_reports_git_queue_task_missing_from_state_store(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    existing_task_id, missing_task_id = sorted(registry.tasks)
    store.put_task_spec(
        registry.tasks[existing_task_id].raw,
        idempotency_key="doctor-partial-state-store-task-import",
        expected_revision=None,
        source="test",
    )
    assert store.task_spec(missing_task_id) is None

    for repair in (False, True):
        doctor = Dispatcher(registry, store).doctor(repair=repair)
        assert doctor["healthy"] is False
        assert doctor["queue_findings"] == [
            {
                "task_id": missing_task_id,
                "lane": "now",
                "effective_state": "missing",
                "issue": "queue-task-missing-from-state-store",
            }
        ]
        assert store.task_spec(missing_task_id) is None
    assert store.integrity()["integrity"] == "ok"


def test_status_capsule_reports_git_queue_task_missing_from_state_store(
    registry_factory, tmp_path, monkeypatch
):
    from bureau.status_capsule import build_capsule

    root = registry_factory(2)
    init_clean_origin_main(root)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    existing_task_id, missing_task_id = sorted(registry.tasks)
    store.put_task_spec(
        registry.tasks[existing_task_id].raw,
        idempotency_key="capsule-partial-state-store-task-import",
        expected_revision=None,
        source="test",
    )

    capsule = build_capsule(root, state_db=store.path, state_root=store.state_root)
    assert capsule["read_only"] is True
    assert capsule["doctor"]["healthy"] is False
    assert capsule["doctor"]["queue_findings"]["items"] == [
        {
            "task_id": missing_task_id,
            "lane": "now",
            "effective_state": "missing",
            "issue": "queue-task-missing-from-state-store",
        }
    ]
    assert store.task_spec(missing_task_id) is None


def test_doctor_reports_stale_task(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    _, store, _, _ = claim_and_complete(root, tmp_path, monkeypatch)
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["title"] = "Changed"
    task["state"] = "ready"
    task_path.write_text(json.dumps(task))
    registry = Registry.load(root)
    doctor = Dispatcher(registry, store).doctor()
    assert doctor["healthy"] is False
    assert doctor["stale_tasks"] == [task["id"]]


def test_verified_task_requires_revision_stamp(registry_factory):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["state"] = "verified"
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))
    with pytest.raises(ValidationError, match="task verification"):
        Registry.load(root)


def test_revision_hash_ignores_lifecycle_state():
    base = {
        "schema_version": 1,
        "id": "BUR-TEST-001-T001",
        "initiative": "BUR-TEST-001",
        "title": "Task",
        "state": "ready",
        "execution": {"mode": "interactive-agent", "policy": "autonomous"},
        "claims": [],
        "acceptance": [{"id": "proof", "assertion": "done"}],
    }
    verified = json.loads(json.dumps(base))
    verified["state"] = "verified"
    verified["metadata"] = {"verification": {"task_sha256": "x", "plan_sha256": "y"}}
    assert task_revision_sha256(base) == task_revision_sha256(verified)


def test_verification_stamp_uses_current_operational_receipt(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, run, receipt = claim_and_complete(root, tmp_path, monkeypatch)
    stamp = verification_stamp(registry, store, run["task_id"])
    assert stamp["task_sha256"] == run["task_sha256"]
    assert stamp["receipt_sha256"] == receipt["receipt"]["receipt_sha256"]


def test_heartbeat_refreshes_owned_active_run(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    _, store, dispatcher = setup(root, tmp_path, monkeypatch)
    run = dispatcher.claim_next("worker-a", ("repository",))["run"]
    with store.immediate() as connection:
        connection.execute(
            "UPDATE runs SET heartbeat_at='2000-01-01T00:00:00Z' WHERE run_id=?",
            (run["run_id"],),
        )
        connection.execute(
            "UPDATE workers SET heartbeat_at='2000-01-01T00:00:00Z' WHERE worker_id='worker-a'"
        )
    refreshed = store.heartbeat(run["run_id"], "worker-a")
    assert refreshed["heartbeat_at"] != "2000-01-01T00:00:00Z"
    with pytest.raises(StateError, match="does not own"):
        store.heartbeat(run["run_id"], "worker-b")


def test_cli_heartbeat_allows_only_queue_projection_release_drift(
    registry_factory, tmp_path, monkeypatch, capsys
) -> None:
    from bureau import runtime_identity as runtime_identity_module

    root = registry_factory(1)
    (root / "pyproject.toml").write_text(
        "[project]\nname = 'bureau-fixture'\nversion = '0'\n", encoding="utf-8"
    )
    (root / "src/bureau").mkdir(parents=True)
    deployed_commit = init_clean_origin_main(root)
    git_output(root, "remote", "add", "origin", "git@github.com:heimgewebe/bureau.git")
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    run = dispatcher.claim_next("worker-a", ("repository",))["run"]
    with store.immediate() as connection:
        connection.execute(
            "UPDATE runs SET heartbeat_at='2000-01-01T00:00:00Z' WHERE run_id=?",
            (run["run_id"],),
        )

    module = tmp_path / "release/src/bureau/runtime_identity.py"
    module.parent.mkdir(parents=True)
    module.write_text("# immutable release\n", encoding="utf-8")
    monkeypatch.setattr(
        runtime_identity_module,
        "_manifest_identity",
        lambda _module: {
            "available": True,
            "valid": True,
            "source_commit": deployed_commit,
            "canonical_registry": {},
        },
    )

    queue_path = root / "registry/queue.json"
    queue = json.loads(queue_path.read_text(encoding="utf-8"))
    queue_path.write_text(
        json.dumps(queue, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    git_output(root, "add", "registry/queue.json")
    git_output(root, "commit", "-m", "advance legacy queue projection")
    queue_head = git_output(root, "rev-parse", "HEAD")
    git_output(root, "update-ref", "refs/remotes/origin/main", queue_head)
    queue_identity = runtime_identity_module.bureau_runtime_identity(
        root, state_path=store.path, module_path=module
    )
    assert queue_identity["compatibility"]["mutation_allowed"] is True
    assert queue_identity["claim_root"]["status"] == "local-preflight-clear"
    monkeypatch.setattr(
        bureau_cli,
        "bureau_runtime_identity",
        lambda *args, **kwargs: json.loads(json.dumps(queue_identity)),
    )

    result = bureau_cli.main(
        [
            "--root",
            str(root),
            "--state-root",
            str(store.state_root),
            "--json",
            "heartbeat",
            "--worker",
            "worker-a",
            run["run_id"],
        ]
    )
    capsys.readouterr()
    assert result == 0
    assert store.run(run["run_id"])["heartbeat_at"] != "2000-01-01T00:00:00Z"

    with store.immediate() as connection:
        connection.execute(
            "UPDATE runs SET heartbeat_at='2000-01-01T00:00:00Z' WHERE run_id=?",
            (run["run_id"],),
        )
    task_path = root / "registry/tasks/BUR-TEST-001-T001.json"
    task = json.loads(task_path.read_text(encoding="utf-8"))
    task["title"] = "authoritative drift"
    task_path.write_text(json.dumps(task), encoding="utf-8")
    git_output(root, "add", "registry/tasks/BUR-TEST-001-T001.json")
    git_output(root, "commit", "-m", "advance authoritative task spec")
    task_head = git_output(root, "rev-parse", "HEAD")
    git_output(root, "update-ref", "refs/remotes/origin/main", task_head)
    blocked_identity = runtime_identity_module.bureau_runtime_identity(
        root, state_path=store.path, module_path=module
    )
    assert blocked_identity["compatibility"]["mutation_allowed"] is False
    monkeypatch.setattr(
        bureau_cli,
        "bureau_runtime_identity",
        lambda *args, **kwargs: json.loads(json.dumps(blocked_identity)),
    )

    blocked = bureau_cli.main(
        [
            "--root",
            str(root),
            "--state-root",
            str(store.state_root),
            "--json",
            "heartbeat",
            "--worker",
            "worker-a",
            run["run_id"],
        ]
    )
    blocked_output = json.loads(capsys.readouterr().out)
    blocked_result = blocked_output.get("result", blocked_output)
    assert blocked == 2
    assert blocked_result["status"] == "stale-runtime-blocked"
    assert blocked_result["reason_codes"] == ["release-registry-identity-mismatch"]
    assert store.run(run["run_id"])["heartbeat_at"] == "2000-01-01T00:00:00Z"


def test_heartbeat_reduces_successful_full_run_reads_by_half(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    state = tmp_path / "state"
    monkeypatch.setenv("BUREAU_STATE_DIR", str(state))
    registry = Registry.load(root)
    store = TracingStateStore(state / "bureau.sqlite3")
    dispatcher = Dispatcher(registry, store)
    run = dispatcher.claim_next("worker-a", ("repository",))["run"]

    def legacy_heartbeat() -> dict:
        now = bureau_v2.legacy.utc_now()
        with store.immediate() as connection:
            row = connection.execute(
                "SELECT * FROM runs WHERE run_id=?", (run["run_id"],)
            ).fetchone()
            assert row is not None
            connection.execute(
                "UPDATE runs SET heartbeat_at=?,updated_at=? WHERE run_id=?",
                (now, now, run["run_id"]),
            )
            connection.execute(
                "UPDATE workers SET heartbeat_at=? WHERE worker_id=?",
                (now, row["worker_id"]),
            )
            store.event(connection, "run-heartbeat", {}, run["run_id"])
        return store.run(run["run_id"])

    store.statements.clear()
    legacy_heartbeat()
    legacy_full_reads = sum(
        statement.lstrip().upper().startswith("SELECT * FROM RUNS")
        for statement in store.statements
    )

    store.statements.clear()
    refreshed = store.heartbeat(run["run_id"], "worker-a")
    cas_full_reads = sum(
        statement.lstrip().upper().startswith("SELECT * FROM RUNS")
        for statement in store.statements
    )

    assert refreshed["worker_id"] == "worker-a"
    assert legacy_full_reads == 2
    assert cas_full_reads == 1
    assert not any(
        "SELECT STATE,WORKER_ID FROM RUNS" in statement.upper()
        for statement in store.statements
    )


def test_heartbeat_without_expected_worker_preserves_existing_owner_semantics(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    _, store, dispatcher = setup(root, tmp_path, monkeypatch)
    run = dispatcher.claim_next("worker-a", ("repository",))["run"]
    with store.immediate() as connection:
        connection.execute(
            "UPDATE workers SET heartbeat_at='2000-01-01T00:00:00Z' "
            "WHERE worker_id='worker-a'"
        )

    refreshed = store.heartbeat(run["run_id"])

    with store.connect() as connection:
        worker = connection.execute(
            "SELECT heartbeat_at FROM workers WHERE worker_id='worker-a'"
        ).fetchone()
    assert refreshed["worker_id"] == "worker-a"
    assert worker["heartbeat_at"] != "2000-01-01T00:00:00Z"


def test_heartbeat_rejections_have_zero_effects(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    _, store, dispatcher = setup(root, tmp_path, monkeypatch)
    run = dispatcher.claim_next("worker-a", ("repository",))["run"]

    def effects() -> tuple[str, str, int]:
        with store.connect() as connection:
            run_row = connection.execute(
                "SELECT heartbeat_at FROM runs WHERE run_id=?", (run["run_id"],)
            ).fetchone()
            worker_row = connection.execute(
                "SELECT heartbeat_at FROM workers WHERE worker_id='worker-a'"
            ).fetchone()
            event_count = connection.execute(
                "SELECT COUNT(*) FROM events "
                "WHERE run_id=? AND event_type='run-heartbeat'",
                (run["run_id"],),
            ).fetchone()[0]
        return run_row["heartbeat_at"], worker_row["heartbeat_at"], event_count

    before_wrong_owner = effects()
    with pytest.raises(StateError, match="does not own"):
        store.heartbeat(run["run_id"], "worker-b")
    assert effects() == before_wrong_owner

    with store.immediate() as connection:
        connection.execute(
            "UPDATE runs SET state='completed' WHERE run_id=?", (run["run_id"],)
        )
    before_terminal = effects()
    with pytest.raises(StateError, match="not active"):
        store.heartbeat(run["run_id"], "worker-a")
    assert effects() == before_terminal

    before_unknown = effects()
    with pytest.raises(StateError, match="not active"):
        store.heartbeat("BUR-RUN-UNKNOWN", "worker-a")
    assert effects() == before_unknown


def test_competing_heartbeat_owners_produce_one_winner(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    _, store, dispatcher = setup(root, tmp_path, monkeypatch)
    run = dispatcher.claim_next("worker-a", ("repository",))["run"]
    barrier = threading.Barrier(2)

    def heartbeat(worker_id: str) -> str:
        barrier.wait()
        try:
            store.heartbeat(run["run_id"], worker_id)
        except StateError as exc:
            return str(exc)
        return "success"

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = sorted(
            future.result()
            for future in (
                executor.submit(heartbeat, "worker-a"),
                executor.submit(heartbeat, "worker-b"),
            )
        )

    with store.connect() as connection:
        event_count = connection.execute(
            "SELECT COUNT(*) FROM events "
            "WHERE run_id=? AND event_type='run-heartbeat'",
            (run["run_id"],),
        ).fetchone()[0]
    assert outcomes == ["success", "worker does not own this run"]
    assert event_count == 1


class RecoveringAdapter(FakeAdapter):
    def __init__(self, state: str = "running", recover_id: str | None = "external-recovered"):
        super().__init__(state)
        self.recover_id = recover_id

    def dispatch(self, request: dict) -> str:
        self.dispatched.append(request)
        raise RuntimeError("lost response after external start")

    def recover(self, request_id: str) -> str | None:
        return self.recover_id


def test_state_root_rejects_database_outside_root(tmp_path):
    with pytest.raises(StateError, match="inside state_root"):
        StateStore(tmp_path / "other/state.sqlite3", state_root=tmp_path / "state")


def test_future_database_schema_is_rejected(tmp_path):
    database = tmp_path / "state" / "bureau.sqlite3"
    database.parent.mkdir()
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA user_version=99")
    connection.close()
    with pytest.raises(RuntimeError, match="unsupported Bureau state schema"):
        StateStore(database)



def test_grabowski_task_without_resource_keys_fails_registry_validation(registry_factory):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["execution"].update(mode="grabowski-task", argv=["/usr/bin/true"])
    task_path.write_text(json.dumps(task))

    with pytest.raises(ValidationError) as excinfo:
        Registry.load(root)

    assert "requires at least one Grabowski resource key" in str(excinfo.value)


def test_grabowski_task_handoff_uses_execution_resource_keys(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["execution"].update(
        mode="grabowski-task",
        argv=["/usr/bin/true"],
        grabowski_resources=["repo:/tmp/test-repo"],
    )
    task["claims"][0]["isolation"] = "none"
    task_path.write_text(json.dumps(task))
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)

    result = dispatcher.checkout_next("worker", ("repository",), dispatch=False)

    assert result["handoff"]["resource_keys"] == ["repo:/tmp/test-repo"]


def test_checkout_next_records_repository_mutation_approval(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)

    result = dispatcher.checkout_next(
        "worker", ("repository",), base_dir=tmp_path / "worktrees"
    )

    approval = result["approval"]["repository_mutation"]
    assert approval["action_class"] == "repository_mutation"
    assert approval["allowed"] is True
    assert approval["evidence"]["source"] == "checkout-next workspace"
    assert approval["evidence"]["reference"] == result["run"]["run_id"]


def test_dispatch_response_loss_recovers_binding(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["execution"].update(
        mode="grabowski-task",
        argv=["/usr/bin/true"],
        grabowski_resources=["repo:/tmp/test-repo"],
    )
    task["claims"][0]["isolation"] = "none"
    task_path.write_text(json.dumps(task))
    adapter = RecoveringAdapter()
    _registry, _store, dispatcher = setup(
        root,
        tmp_path,
        monkeypatch,
        AdapterRegistry([adapter]),
    )
    result = dispatcher.checkout_next(
        "worker",
        ("repository",),
        base_dir=tmp_path / "worktrees",
        dispatch=True,
    )
    assert result["dispatch"]["external_id"] == "external-recovered"
    assert result["run"]["external_state"] == "running"


def test_uncertain_dispatch_is_recovered_by_reconcile(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["execution"].update(
        mode="grabowski-task",
        argv=["/usr/bin/true"],
        grabowski_resources=["repo:/tmp/test-repo"],
    )
    task["claims"][0]["isolation"] = "none"
    task_path.write_text(json.dumps(task))
    adapter = RecoveringAdapter(recover_id=None)
    _registry, store, dispatcher = setup(
        root,
        tmp_path,
        monkeypatch,
        AdapterRegistry([adapter]),
    )
    with pytest.raises(StateError, match="dispatch is uncertain"):
        dispatcher.checkout_next(
            "worker",
            ("repository",),
            base_dir=tmp_path / "worktrees",
            dispatch=True,
        )
    run = store.list_runs()[0]
    assert run["external_state"] == "dispatch-uncertain"
    _, _, successor = setup(root, tmp_path, monkeypatch, AdapterRegistry([adapter]))
    with pytest.raises(StateError, match="reconcile only"):
        successor.checkout_next("worker", ("repository",), dispatch=True)
    assert len(adapter.dispatched) == 1
    adapter.recover_id = "external-later"
    result = dispatcher.reconcile()
    assert result["recovered"] == [run["run_id"]]
    assert store.run(run["run_id"])["external_id"] == "external-later"


def _dispatch_registry(registry_factory):
    root = registry_factory(1)
    path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(path.read_text())
    task["execution"].update(
        mode="grabowski-task", argv=["/usr/bin/true"], grabowski_resources=["repo:/tmp/test-repo"]
    )
    task["claims"][0]["isolation"] = "none"
    path.write_text(json.dumps(task))
    return root


@pytest.mark.parametrize(
    ("start", "readback"),
    [
        (RuntimeError("lost"), RuntimeError("offline")),
        (TimeoutError(), subprocess.TimeoutExpired(["private-argument"], 1)),
        (None, ""),
        ({"bad": True}, 42),
        (" ", " invalid "),
    ],
)
def test_double_loss_holds_original_request(
    registry_factory, tmp_path, monkeypatch, start, readback
):
    registry = _dispatch_registry(registry_factory)
    requests = []

    def reply(value):
        if isinstance(value, Exception):
            raise value
        return value

    class Adapter(FakeAdapter):
        def dispatch(self, request):
            self.dispatched.append(request)
            return reply(start)

        def recover(self, request_id):
            requests.append(request_id)
            return reply(readback)

    adapter = Adapter()
    adapters = AdapterRegistry([adapter])
    _, store, dispatcher = setup(registry, tmp_path, monkeypatch, adapters)
    with pytest.raises(StateError, match=r"dispatch is uncertain.*reconcile only"):
        dispatcher.checkout_next("worker", ("repository",), dispatch=True)
    run, = store.list_runs()
    rid = run["run_id"]
    assert store.run(rid)["reservations"]
    assert run["external_state"] == "dispatch-uncertain"
    assert not run["external_id"]
    assert "private-argument" not in str(run)
    _, _, successor = setup(registry, tmp_path, monkeypatch, adapters)
    assert successor.reconcile()["unobserved"]
    with pytest.raises(StateError, match="reconcile only"):
        successor.checkout_next("worker", ("repository",), dispatch=True)
    assert store.run(rid)["reservations"]
    readback = "external-later"
    assert successor.reconcile()["recovered"] == [rid]
    assert not successor.reconcile()["recovered"]
    assert store.run(rid)["external_id"] == readback
    assert len(adapter.dispatched) == len(store.list_runs()) == 1
    assert set(requests) == {run["dispatch_request_id"]} == {adapter.dispatched[0]["request_id"]}


@pytest.mark.parametrize("concurrent", [False, True])
def test_readback_race_or_programming_error(registry_factory, tmp_path, monkeypatch, concurrent):
    root = _dispatch_registry(registry_factory)
    adapter = RecoveringAdapter()
    _, store, dispatcher = setup(root, tmp_path, monkeypatch, AdapterRegistry([adapter]))

    def recover(request_id):
        if not concurrent:
            raise TypeError("adapter bug")
        store.bind(
            adapter.dispatched[0]["run_id"], adapter.system, "confirmed", request_id=request_id
        )
        raise TimeoutError()

    monkeypatch.setattr(adapter, "recover", recover)
    if concurrent:
        result = dispatcher.checkout_next("worker", ("repository",), dispatch=True)
        assert result["run"]["external_id"] == "confirmed"
        assert result["run"]["external_state"] == "running"
    else:
        with pytest.raises(TypeError, match="adapter bug"):
            dispatcher.checkout_next("worker", ("repository",), dispatch=True)
        assert store.list_runs()[0]["external_state"] == "dispatching"
    assert len(adapter.dispatched) == 1


@pytest.mark.parametrize("record", [None, [], {"task": False}])
def test_grabowski_rejects_malformed_transport_record(record):
    from bureau.grabowski_adapter import GrabowskiTaskAdapter

    with pytest.raises(RuntimeError, match="invalid Grabowski task record"):
        GrabowskiTaskAdapter._record(record)


@pytest.mark.parametrize("drift", [
    "none", "before", "at_start", "reservation", "direct_reservation",
    "registered_nix", "registered_local",
])
def test_checkout_nix_resume_only_original_prepared_run(
    registry_factory, tmp_path, monkeypatch, drift,
):
    import sys
    from unittest.mock import Mock

    from bureau import grabowski_adapter as native

    root = registry_factory(1)
    path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(path.read_text())
    task["execution"].update(
        mode="grabowski-task", argv=["/usr/bin/true"], resume_policy="never",
        grabowski_resources=["repo:/tmp/test-repo"], preferred_host="heim-pc",
    )
    task["claims"][0]["isolation"] = "none"
    path.write_text(json.dumps(task))
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"source_commit": "b" * 40}))
    monkeypatch.setenv("BUREAU_RUNTIME_MANIFEST", str(manifest))
    revision = tmp_path / "revision"
    revision.write_text("a" * 64)
    sent = tmp_path / "sent"
    # Run the actual isolated bridge in distinct Python processes. Replace
    # only Grabowski's task backend. No real command is ever executed.
    fixture = f"""
import sys, types
from pathlib import Path
from contextlib import nullcontext
revision = Path({str(revision)!r})
sent = Path({str(sent)!r})
def start(**kwargs):
    with sent.open("x") as fh:
        fh.write(kwargs["operation_identity"]["purpose"])
    revision.write_text("c" * 64)
    raise RuntimeError("lost reply after registration")
sys.modules["grabowski_tasks"] = types.SimpleNamespace(
    TASK_DB=revision, TASK_RECONCILE_CANDIDATE_STATES=("launching",),
    _task_readonly_snapshot=nullcontext, _task_mutation_lock=nullcontext,
    _task_reconcile_revision_contract=lambda db: dict(
        contract_version="1", revision=revision.read_text()),
    grabowski_task_find_by_request_id=lambda rid: (
        dict(task_id="bound") if sent.exists() else None),
    grabowski_task_start=start,
)
"""
    monkeypatch.setattr(native, "_TASK_WORKER", fixture + native._TASK_WORKER)
    adapter = native.GrabowskiTaskAdapter.__new__(native.GrabowskiTaskAdapter)
    adapter.tasks = native._NixTasksBridge(Path(sys.executable))
    adapters = AdapterRegistry([adapter])
    _, store, dispatcher = setup(root, tmp_path, monkeypatch, adapters)
    if drift in {"reservation", "direct_reservation"}:
        call = adapter.tasks._call

        def change(method, *args, **kwargs):
            result = call(method, *args, **kwargs)
            if method == "registration_snapshot":
                with store.immediate() as db:
                    assert db.execute("UPDATE reservations SET amount=amount+1").rowcount > 0
            return result

        monkeypatch.setattr(adapter.tasks, "_call", change)
        if drift == "direct_reservation":
            from bureau.approval import explicit_operator_approval

            row = dispatcher.claim_next("worker", ("repository",))["run"]
            rid = row["run_id"]
            # The direct caller checks its own policy. Bureau must compare
            # reservations even when no checkout-specific callback is present.
            approval = explicit_operator_approval(
                source="direct", approved=True, reviewer="worker", reference=rid,
                task_id=row["task_id"], scope="agent_dispatch",
            )
            with pytest.raises(StateError, match="assignment changed"):
                dispatcher.dispatch_run(
                    rid, worker_id="worker", expected_envelope_sha256=row["envelope_sha256"],
                    approval=approval, recover_unstarted=True, validate_prepared=lambda: None,
                    verify_receipt=lambda external, actual: None,
                )
        else:
            with pytest.raises(StateError, match="assignment changed"):
                dispatcher.checkout_next("worker", ("repository",), dispatch=True)
        run, = store.list_runs()
        assert run["external_system"] is None and not sent.exists()
        return
    monkeypatch.setattr(dispatcher, "_send_prepared", Mock(side_effect=SystemExit))
    with pytest.raises(SystemExit):
        dispatcher.checkout_next("worker", ("repository",), dispatch=True)
    run, = store.list_runs()
    rid = run["run_id"]
    assert run["external_state"] == "dispatching" and not sent.exists()
    _, reopened, successor = setup(root, tmp_path, monkeypatch, adapters)
    monkeypatch.setattr(successor, "claim_next", Mock(side_effect=AssertionError))
    with pytest.raises(StateError, match="no matching prepared"):
        successor.checkout_next("worker", (), dispatch=True, resume_dispatch=(rid, "0" * 64))
    resume = (rid, run["envelope_sha256"])
    if drift in {"registered_nix", "registered_local"}:
        # The first read sees no registration. Another task becomes visible
        # only when acquiring the native snapshot. Neither backend may send.
        if drift == "registered_nix":
            call = adapter.tasks._call

            def raced(method, *args, **kwargs):
                assert method != "start_if_unregistered"
                if method == "registration_snapshot":
                    sent.write_text("already registered")
                return call(method, *args, **kwargs)

            monkeypatch.setattr(adapter.tasks, "_call", raced)
        else:
            from contextlib import nullcontext
            from types import SimpleNamespace

            adapter.tasks = SimpleNamespace(
                TASK_DB=revision, TASK_RECONCILE_CANDIDATE_STATES=("launching",),
                _task_readonly_snapshot=nullcontext, _task_mutation_lock=nullcontext,
                _task_reconcile_revision_contract=lambda db: dict(
                    contract_version="1", revision=revision.read_text()),
                grabowski_task_find_by_request_id=Mock(side_effect=[
                    None, {"task_id": "bound"}, {"task_id": "bound"},
                ]),
                grabowski_task_start=Mock(side_effect=AssertionError),
            )
        monkeypatch.setattr(successor, "_send_prepared", Mock(side_effect=AssertionError))
        result = successor.checkout_next("worker", (), dispatch=True, resume_dispatch=resume)
        assert result["dispatch"]["status"] == "recovered"
        assert reopened.run(rid)["external_id"] == "bound"
        assert len(reopened.list_runs()) == 1
        return
    if drift == "at_start":
        call = adapter.tasks._call

        def race(method, *args, **kwargs):
            if method == "start_if_unregistered":
                revision.write_text("e" * 64)
            return call(method, *args, **kwargs)

        monkeypatch.setattr(adapter.tasks, "_call", race)
        with pytest.raises(StateError, match="uncertain"):
            successor.checkout_next("worker", (), dispatch=True, resume_dispatch=resume)
        assert not sent.exists()
        with pytest.raises(StateError, match="binding missing"):
            successor.checkout_next("worker", (), dispatch=True, resume_dispatch=resume)
        assert not sent.exists()
        return
    if drift == "before":
        revision.write_text("d" * 64)
        with pytest.raises(StateError, match="unchanged registration"):
            successor.checkout_next("worker", (), dispatch=True, resume_dispatch=resume)
        assert not sent.exists()
        return
    store.heartbeat(rid, "worker")
    first = successor.checkout_next("worker", (), dispatch=True, resume_dispatch=resume)
    assert first["dispatch"]["external_id"] == "bound"
    assert sent.read_text() == "bureau-dispatch:" + run["dispatch_request_id"]
    second = successor.checkout_next("worker", (), dispatch=True, resume_dispatch=resume)
    assert second["dispatch"]["status"] == "existing"
    assert len(reopened.list_runs()) == 1


@pytest.mark.parametrize("by_claim", [True, False])
def test_isolated_dispatch_requires_registered_workspace(
    registry_factory, tmp_path, monkeypatch, by_claim,
):
    from bureau.approval import explicit_operator_approval

    root = registry_factory(1)
    path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(path.read_text())
    task["execution"].update(
        mode="grabowski-task", argv=["/usr/bin/true"], cwd=str(root),
        working_repository=str(root), grabowski_resources=["repo:/tmp/test-repo"],
    )
    task["claims"][0]["isolation"] = "worktree" if by_claim else "none"
    if not by_claim:
        task["claims"] = []
        task["execution"]["workspace_isolation"] = "worktree"
        task["execution"]["grabowski_resources"] = [f"path:{root / 'component'}"]
    path.write_text(json.dumps(task))
    for args in (["init", "-b", "main"], ["add", "."],
                 ["-c", "user.name=Test", "-c", "user.email=test@example.com",
                  "commit", "-m", "base"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    adapter = FakeAdapter()
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch, AdapterRegistry([adapter]))
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    rid = run["run_id"]
    args = dict(worker_id="worker", expected_envelope_sha256=run["envelope_sha256"],
                approval=explicit_operator_approval(
                    source="test", approved=True, reviewer="worker", reference=rid,
                    task_id=run["task_id"], scope="agent_dispatch",
                ))
    with pytest.raises(StateError, match="isolated workspace"):
        dispatcher.dispatch_run(rid, **args)
    assert store.run(rid)["external_state"] is None
    assert not adapter.dispatched
    prepared = bureau_v2.create_workspace(registry, store, rid, tmp_path / "worktrees")
    workspace = Path(prepared["workspace_path"])
    assert workspace != root
    git_output(workspace, "switch", "--detach")
    with pytest.raises(StateError, match="isolated workspace binding changed"):
        dispatcher.dispatch_run(rid, **args)
    assert not adapter.dispatched
    git_output(workspace, "switch", prepared["workspace_branch"])
    result = dispatcher.dispatch_run(rid, **args)
    assert result["dispatch"]["status"] == "started"
    assert len(adapter.dispatched) == 1
    assert adapter.dispatched[0]["cwd"] == str(workspace)
    # Loss of the checkout after a send must not hide an existing binding.
    workspace.rename(tmp_path / "moved")
    assert dispatcher.dispatch_run(rid, **args)["dispatch"]["status"] == "existing"
    assert len(adapter.dispatched) == 1


def test_resume_requires_exact_unmodified_task_store(registry_factory, tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    from bureau.approval import explicit_operator_approval
    from bureau.grabowski_adapter import GrabowskiTaskAdapter

    root = registry_factory(1)
    path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(path.read_text())
    task["execution"].update(
        mode="grabowski-task", argv=["/usr/bin/true"], resume_policy="never",
        grabowski_resources=["repo:/tmp/test-repo"], preferred_host="heim-pc",
    )
    task["claims"][0]["isolation"] = "none"
    path.write_text(json.dumps(task))
    # No actual task execution. Reopen Bureau after the commit and before the send.
    adapter = GrabowskiTaskAdapter.__new__(GrabowskiTaskAdapter)
    version = {"contract_version": "1", "revision": "a" * 64}
    adapter.tasks = SimpleNamespace(
        TASK_DB=path, TASK_RECONCILE_CANDIDATE_STATES=("launching",),
        grabowski_task_find_by_request_id=Mock(return_value=None),
        _task_mutation_lock=nullcontext, _task_readonly_snapshot=nullcontext,
        _task_reconcile_revision_contract=lambda db: version,
    )
    monkeypatch.setattr(adapter, "recover", Mock(return_value=None))
    send = Mock(return_value="external-1")
    monkeypatch.setattr(adapter, "dispatch", send)
    adapters = AdapterRegistry([adapter])
    _, store, dispatcher = setup(root, tmp_path, monkeypatch, adapters)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    rid = run["run_id"]
    guard, verify = Mock(), Mock()
    args = dict(
        worker_id="worker", expected_envelope_sha256=run["envelope_sha256"],
        approval=explicit_operator_approval(
            source="test", approved=True, reviewer="worker", reference=rid,
            task_id=run["task_id"], scope="agent_dispatch",
        ),
        validate_prepared=guard, verify_receipt=verify, recover_unstarted=True,
    )
    monkeypatch.setattr(dispatcher, "_send_prepared", Mock(side_effect=SystemExit))
    with pytest.raises(SystemExit):
        dispatcher.dispatch_run(rid, **args)
    assert store.run(rid)["external_state"] == "dispatching"
    _, reopened, successor = setup(root, tmp_path, monkeypatch, adapters)
    # A missing lookup cannot open the recovery path by itself.
    with pytest.raises(StateError, match="dispatch binding missing"):
        successor.dispatch_run(rid, **dict(args, recover_unstarted=False))
    version["revision"] = "b" * 64
    with pytest.raises(StateError, match="unchanged registration"):
        successor.dispatch_run(rid, **args)
    version["revision"] = "a" * 64
    guard.side_effect = StateError("workspace changed")
    with pytest.raises(StateError, match="workspace changed"):
        successor.dispatch_run(rid, **args)
    guard.side_effect = None
    send.assert_not_called()
    # A heartbeat between the caller snapshot and lock acquisition must not
    # invalidate a still-identical registration. A worker change must.
    with pytest.raises(StateError, match="assignment changed"):
        successor.dispatch_run(rid, **dict(args, worker_id="other"))

    @contextmanager
    def registration_after_heartbeat():
        before = reopened.run(rid)["heartbeat_at"]
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(store.heartbeat, rid, "worker").result(timeout=5)
        assert reopened.run(rid)["heartbeat_at"] != before
        yield

    adapter.tasks._task_mutation_lock = registration_after_heartbeat
    assert successor.dispatch_run(rid, **args)["dispatch"]["status"] == "started"
    assert reopened.run(rid)["external_id"] == "external-1"
    assert successor.dispatch_run(rid, **args)["dispatch"]["status"] == "existing"
    send.assert_called_once()
    assert verify.call_count == 2


def test_malformed_grabowski_receipt_is_not_an_absent_registration():
    from unittest.mock import Mock

    from bureau.grabowski_adapter import GrabowskiTaskAdapter

    adapter = GrabowskiTaskAdapter.__new__(GrabowskiTaskAdapter)
    adapter.tasks = Mock()
    for payload in ({}, {"task_id": 42}, {"task": {"task_id": " "}}):
        adapter.tasks.grabowski_task_find_by_request_id.return_value = payload
        with pytest.raises(RuntimeError, match="invalid Grabowski request binding"):
            adapter.recover("request")


def test_dispatch_precommit_rollback_and_resume(registry_factory, tmp_path, monkeypatch):
    from unittest.mock import patch

    from bureau.approval import explicit_operator_approval

    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["execution"].update(
        mode="grabowski-task", argv=["/usr/bin/true"], grabowski_resources=["repo:/tmp/test-repo"],
    )
    task["claims"][0]["isolation"] = "none"
    task_path.write_text(json.dumps(task))
    adapter = FakeAdapter()
    _, store, dispatcher = setup(root, tmp_path, monkeypatch, AdapterRegistry([adapter]))
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    rid = run["run_id"]
    args = dict(worker_id="worker", expected_envelope_sha256=run["envelope_sha256"],
                approval=explicit_operator_approval(
                    source="test", approved=True, reviewer="worker", reference=rid,
                    task_id=run["task_id"], scope="agent_dispatch",
                ))
    before = store.run(rid)

    def reject():
        raise StateError("local pre-send guard")

    with pytest.raises(StateError, match="local pre-send guard"):
        dispatcher.dispatch_run(rid, **args, validate_prepared=reject)
    assert store.run(rid) == before
    # Fail the post-event read inside the actual preparation transaction.
    read = store._run_on

    def fail_prepared_read(connection, run_id):
        row = read(connection, run_id)
        if row["external_state"] == "dispatching":
            raise StateError("prepared read failed")
        return row

    with (
        patch.object(store, "_run_on", side_effect=fail_prepared_read),
        pytest.raises(StateError, match="prepared read failed"),
    ):
        dispatcher.dispatch_run(rid, **args)
    assert not adapter.dispatched
    _, reopened, successor = setup(root, tmp_path, monkeypatch, AdapterRegistry([adapter]))
    assert reopened.run(rid) == before
    with pytest.raises(StateError, match="assignment changed"):
        successor.dispatch_run(rid, **{**args, "expected_envelope_sha256": "0" * 64})
    assert not adapter.dispatched

    def missing_receipt(external_id, handoff):
        assert external_id == "external-1" and handoff["run_id"] == rid
        raise StateError("receipt unavailable")

    with pytest.raises(StateError, match="receipt unavailable"):
        successor.dispatch_run(rid, **args, verify_receipt=missing_receipt)
    assert reopened.run(rid)["external_state"] == "dispatching"
    assert reopened.run(rid)["external_id"] is None
    with (
        patch.object(adapter, "recover", return_value=None),
        pytest.raises(StateError, match="dispatch binding missing; reconcile only"),
    ):
        successor.dispatch_run(rid, **args)
    assert len(adapter.dispatched) == 1
    assert successor.dispatch_run(rid, **args)["dispatch"]["status"] == "recovered"
    assert successor.dispatch_run(rid, **args)["dispatch"]["status"] == "existing"
    assert reopened.run(rid)["external_id"] == "external-1"
    assert len(adapter.dispatched) == 1


def test_dispatch_intent_is_single_use_across_store_reopen(registry_factory, tmp_path, monkeypatch):
    from bureau.v2 import grabowski_handoff

    root = registry_factory(1)
    adapter = FakeAdapter("succeeded")
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch, AdapterRegistry([adapter]))
    run_id = dispatcher.claim_next("worker", ("repository",))["run"]["run_id"]
    handoff = grabowski_handoff(registry, store, run_id)
    _, other, successor = setup(root, tmp_path, monkeypatch, AdapterRegistry([adapter]))
    fields = ("request_id", "task_sha256", "plan_sha256", "envelope_sha256", "run_id", "task_id")
    for field in fields:
        with pytest.raises(StateError, match="handoff changed"):
            store.prepare_dispatch(run_id, adapter.system, handoff={**handoff, field: "foreign"})
    store.prepare_dispatch(run_id, adapter.system, handoff=handoff)
    # Loss before send and loss after send look identical until the executor is observed.
    assert successor.reconcile()["unobserved"]
    with pytest.raises(StateError, match="reconcile only"):
        other.prepare_dispatch(run_id, adapter.system, handoff=handoff)
    external_id = adapter.dispatch(handoff)
    assert successor.reconcile()["recovered"] == [run_id]
    with pytest.raises(StateError, match="reconcile only"):
        store.prepare_dispatch(run_id, adapter.system, handoff=handoff)
    # Late success or timeout must never roll a recovered run back to running or uncertain.
    assert store.bind(run_id, adapter.system, external_id)["state"] == "verifying"
    assert store.mark_dispatch_uncertain(run_id, "late")["external_state"] == "succeeded"
    assert len(adapter.dispatched) == 1


@pytest.mark.parametrize("phase", ["dispatching", "dispatch-uncertain", "interrupted", "missing"])
def test_pending_dispatch_keeps_original_attempt(registry_factory, tmp_path, monkeypatch, phase):
    root = registry_factory(1)
    adapter = FakeAdapter(phase)
    _, store, dispatcher = setup(root, tmp_path, monkeypatch, AdapterRegistry([adapter]))
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    rid = run["run_id"]
    store.prepare_dispatch(rid, adapter.system)
    if phase == "dispatch-uncertain":
        store.mark_dispatch_uncertain(rid, "response lost")
    with pytest.raises(StateError, match="original request"):
        store.bind(rid, adapter.system, "unrelated")
    if phase in {"interrupted", "missing"}:
        store.bind(rid, adapter.system, "original", request_id=run["dispatch_request_id"])
    assert dispatcher.reconcile()["unobserved"]
    for state in ("cancelled", "failed", "orphaned"):
        with pytest.raises(StateError, match="reconcile only"):
            fail_run(store, rid, "unobserved", state)
    with pytest.raises(NoEligibleTask):
        dispatcher.claim_next("contender", ("repository",))
    assert store.run(rid)["reservations"]
    assert len(store.list_runs()) == 1


def test_late_brief_failure_cannot_discard_recovered_run(registry_factory, tmp_path, monkeypatch):
    from bureau import v2

    root = registry_factory(1)
    adapter = FakeAdapter("succeeded")
    _, store, dispatcher = setup(root, tmp_path, monkeypatch, AdapterRegistry([adapter]))

    def late_failure(*args):
        run, = store.list_runs()
        rid = run["run_id"]
        store.prepare_dispatch(rid, adapter.system)
        store.bind(rid, adapter.system, "original", request_id=run["dispatch_request_id"])
        assert dispatcher.reconcile()["verifying"] == [rid]
        raise StateError("late brief error")

    monkeypatch.setattr(v2, "_requires_agent_brief", lambda *args, **kwargs: True)
    monkeypatch.setattr(v2, "validate_agent_brief", late_failure)
    with pytest.raises(StateError, match="superseded preflight"):
        dispatcher.checkout_next("worker", ("repository",), dispatch=True)
    run, = store.list_runs()
    assert run["state"] == "verifying"
    assert run["external_state"] == "succeeded"
    assert store.run(run["run_id"])["reservations"]


def test_dispatch_first_sender_race(registry_factory, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    root = registry_factory(1)
    _, store, dispatcher = setup(root, tmp_path, monkeypatch)
    _, successor, _ = setup(root, tmp_path, monkeypatch)
    rid = dispatcher.claim_next("worker", ("repository",))["run"]["run_id"]
    barrier = Barrier(2, timeout=10)

    def prepare(client):
        barrier.wait()
        try:
            client.prepare_dispatch(rid, "grabowski-task")
        except StateError as exc:
            assert "reconcile only" in str(exc)
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sum(workers.map(prepare, [store, successor])) == 1


def test_checkout_existing_binding_does_not_redispatch(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["execution"].update(
        mode="grabowski-task",
        argv=["/usr/bin/true"],
        grabowski_resources=["repo:/tmp/test-repo"],
    )
    task["claims"][0]["isolation"] = "none"
    task_path.write_text(json.dumps(task))
    adapter = FakeAdapter()
    _registry, _store, dispatcher = setup(
        root,
        tmp_path,
        monkeypatch,
        AdapterRegistry([adapter]),
    )
    first = dispatcher.checkout_next(
        "worker",
        ("repository",),
        base_dir=tmp_path / "worktrees",
        dispatch=True,
    )
    second = dispatcher.checkout_next(
        "worker",
        ("repository",),
        base_dir=tmp_path / "worktrees",
        dispatch=True,
    )
    assert first["run"]["run_id"] == second["run"]["run_id"]
    assert second["dispatch"]["status"] == "existing"
    assert len(adapter.dispatched) == 1


def test_reconcile_observes_bound_run_without_waiting_for_stale_timeout(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    adapter = FakeAdapter("succeeded")
    _registry, store, dispatcher = setup(
        root,
        tmp_path,
        monkeypatch,
        AdapterRegistry([adapter]),
    )
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    store.prepare_dispatch(run["run_id"], adapter.system)
    store.bind(
        run["run_id"], adapter.system, "external-1", request_id=run["dispatch_request_id"]
    )
    result = dispatcher.reconcile(stale_after=999999)
    assert result["verifying"] == [run["run_id"]]


def test_idempotent_receipt_reports_when_registry_revision_is_stale(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    _registry, store, run, _ = claim_and_complete(root, tmp_path, monkeypatch)
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["title"] = "Changed after verification"
    task_path.write_text(json.dumps(task))
    changed = Registry.load(root)
    repeated = bureau_v2.complete_run(
        changed, store, run["run_id"], {"proof": {"result": "passed"}}
    )
    assert repeated["idempotent"] is True
    assert repeated["current"] is False


def test_close_ready_updates_initiative_atomically(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    initial = Registry.load(root)
    task = json.loads(task_path.read_text())
    task["state"] = "verified"
    task["metadata"] = {
        "verification": {
            "task_sha256": task_revision_sha256(task),
            "plan_sha256": plan_sha256(initial, task["initiative"]),
        }
    }
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    reconciled = bureau_v2.reconcile_initiative_lifecycle(registry, store, apply=True)
    assert reconciled["changed"][0]["to_state"] == "completion-ready"

    changed = close_ready_initiatives(registry, store)
    assert changed[0]["initiative_id"] == "BUR-TEST-001"
    initiative = json.loads((root / "registry/initiatives/main.json").read_text())
    assert initiative["state"] == "completed"
    assert initiative["commitment"] == "completed"
    assert initiative["metadata"]["lifecycle"]["completed_at"].endswith("Z")
    with store.connect() as connection:
        status = connection.execute(
            "SELECT state FROM initiative_status WHERE initiative_id=?",
            ("BUR-TEST-001",),
        ).fetchone()
    assert status is not None
    assert status["state"] == "completed"

    current = Registry.load(root)
    lifecycle = lifecycle_diagnostics(current, store)[0]
    assert lifecycle["declared_state"] == "completed"
    assert lifecycle["registry_state"] == "completed"
    assert lifecycle["consistent"] is True



def test_close_ready_preserves_completed_at_across_state_store_retry(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    initial = Registry.load(root)
    task = json.loads(task_path.read_text())
    task["state"] = "verified"
    task["metadata"] = {
        "verification": {
            "task_sha256": task_revision_sha256(task),
            "plan_sha256": plan_sha256(initial, task["initiative"]),
        }
    }
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    reconciled = bureau_v2.reconcile_initiative_lifecycle(registry, store, apply=True)
    assert reconciled["changed"][0]["to_state"] == "completion-ready"

    original_set_initiative_state = store.set_initiative_state
    injected = False

    def fail_first_state_store_completion(
        initiative_id: str,
        state: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> dict[str, object]:
        nonlocal injected
        if not injected and state == "completed":
            injected = True
            raise RuntimeError("injected state-store completion failure")
        return original_set_initiative_state(
            initiative_id, state, connection=connection
        )

    monkeypatch.setattr(store, "set_initiative_state", fail_first_state_store_completion)
    with pytest.raises(RuntimeError, match="injected state-store completion failure"):
        close_ready_initiatives(registry, store)

    initiative_path = root / "registry/initiatives/main.json"
    after_first = json.loads(initiative_path.read_text())
    first_completed_at = after_first["metadata"]["lifecycle"]["completed_at"]
    assert first_completed_at.endswith("Z")

    monkeypatch.setattr(store, "set_initiative_state", original_set_initiative_state)
    retried = close_ready_initiatives(Registry.load(root), store)
    assert retried[0]["initiative_id"] == "BUR-TEST-001"
    after_retry = json.loads(initiative_path.read_text())
    assert after_retry["metadata"]["lifecycle"]["completed_at"] == first_completed_at
    with store.connect() as connection:
        status = connection.execute(
            "SELECT state FROM initiative_status WHERE initiative_id=?",
            ("BUR-TEST-001",),
        ).fetchone()
    assert status is not None
    assert status["state"] == "completed"


def test_doctor_repairs_receipt_sidecar(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    _registry, store, run, _ = claim_and_complete(root, tmp_path, monkeypatch)
    store.receipt_path(run["run_id"]).unlink()
    dispatcher = Dispatcher(_registry, store)
    before = dispatcher.doctor()
    assert before["healthy"] is False
    assert before["missing_receipts"] == [run["run_id"]]
    repaired = dispatcher.doctor(repair=True)
    assert repaired["missing_receipts"] == []
    assert store.receipt_path(run["run_id"]).is_file()


def test_doctor_reports_lifecycle_mismatch(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    initial = Registry.load(root)
    task = json.loads(task_path.read_text())
    task["state"] = "verified"
    task["metadata"] = {
        "verification": {
            "task_sha256": task_revision_sha256(task),
            "plan_sha256": plan_sha256(initial, task["initiative"]),
        }
    }
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)
    doctor = dispatcher.doctor()
    assert doctor["healthy"] is False
    assert doctor["lifecycle"][0]["recommended_state"] == "completion-ready"


def test_read_command_survives_unavailable_grabowski_adapter(
    registry_factory, tmp_path, monkeypatch, capsys
):
    root = registry_factory(1)

    class BrokenAdapter:
        def __init__(self, source_root):
            raise ModuleNotFoundError("No module named 'mcp'")

    monkeypatch.setattr("bureau.grabowski_adapter.GrabowskiTaskAdapter", BrokenAdapter)
    result = bureau_cli.main(
        [
            "--root",
            str(root),
            "--state-db",
            str(tmp_path / "state/bureau.sqlite3"),
            "--grabowski-source",
            str(tmp_path / "grabowski-src"),
            "--json",
            "status",
        ]
    )
    output = json.loads(capsys.readouterr().out)
    assert result == 0
    assert output["adapters"]["grabowski-task"] == {
        "available": False,
        "detail": "No module named 'mcp'",
        "error_type": "ModuleNotFoundError",
    }



def test_adapter_registry_resolves_external_system_alias():
    class AliasAdapter(FakeAdapter):
        aliases = ("grabowski-job",)

    adapter = AliasAdapter()
    registry = AdapterRegistry([adapter])

    assert registry.get("grabowski-task") is adapter
    assert registry.get("grabowski-job") is adapter
    assert registry.status()["grabowski-job"] == {"available": True}


def test_adapter_registry_marks_aliases_unavailable_with_canonical_system():
    class AliasAdapter(FakeAdapter):
        aliases = ("grabowski-job",)

    adapter = AliasAdapter()
    registry = AdapterRegistry([adapter])
    registry.mark_unavailable("grabowski-task", RuntimeError("runtime offline"))

    assert registry.get("grabowski-task") is None
    assert registry.get("grabowski-job") is None
    assert registry.status()["grabowski-task"] == {
        "available": False,
        "detail": "runtime offline",
        "error_type": "RuntimeError",
    }
    assert registry.status()["grabowski-job"] == {
        "available": False,
        "detail": "runtime offline",
        "error_type": "RuntimeError",
    }


def test_adapter_registry_marks_canonical_unavailable_with_alias_system():
    class AliasAdapter(FakeAdapter):
        aliases = ("grabowski-job",)

    adapter = AliasAdapter()
    registry = AdapterRegistry([adapter])
    registry.mark_unavailable("grabowski-job", RuntimeError("runtime offline"))

    assert registry.get("grabowski-task") is None
    assert registry.get("grabowski-job") is None




def test_adapter_registry_rejects_alias_conflicts():
    class FirstAdapter(FakeAdapter):
        system = "first-system"
        aliases = ("shared-alias",)

    class SecondAdapter(FakeAdapter):
        system = "second-system"
        aliases = ("shared-alias",)

    registry = AdapterRegistry([FirstAdapter()])

    with pytest.raises(ValueError, match="shared-alias"):
        registry.add(SecondAdapter())


def test_adapter_registry_remembers_alias_group_after_unavailable():
    class AliasAdapter(FakeAdapter):
        aliases = ("grabowski-job",)

    registry = AdapterRegistry([AliasAdapter()])
    registry.mark_unavailable("grabowski-task", RuntimeError("runtime offline"))
    registry.mark_unavailable("grabowski-job", RuntimeError("still offline"))

    assert registry.get("grabowski-task") is None
    assert registry.get("grabowski-job") is None
    assert registry.status()["grabowski-task"]["detail"] == "still offline"
    assert registry.status()["grabowski-job"]["detail"] == "still offline"

def test_unavailable_adapter_reason_remains_explicit():
    adapters = AdapterRegistry()
    adapters.mark_unavailable("grabowski-task", ModuleNotFoundError("missing runtime dependency"))
    assert adapters.get("grabowski-task") is None
    assert adapters.unavailable_reason("grabowski-task") == (
        "ModuleNotFoundError: missing runtime dependency"
    )


def test_default_grabowski_source_prefers_hash_bound_release(tmp_path, monkeypatch):
    release = tmp_path / "release"
    site_packages = release / ".venv/lib/python3.10/site-packages"
    site_packages.mkdir(parents=True)
    tasks_module = site_packages / "grabowski_tasks.py"
    tasks_module.write_text("# deployed module\n")
    manifest = tmp_path / "deployment-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "immutable_release_path": str(release),
                "module_paths": {"grabowski_tasks": str(tasks_module)},
            }
        )
    )
    monkeypatch.setenv("BUREAU_GRABOWSKI_MANIFEST", str(manifest))
    assert bureau_cli.default_grabowski_source() == site_packages.resolve()


def test_default_grabowski_source_rejects_module_outside_release(tmp_path, monkeypatch):
    release = tmp_path / "release"
    release.mkdir()
    tasks_module = tmp_path / "outside/grabowski_tasks.py"
    tasks_module.parent.mkdir()
    tasks_module.write_text("# unbound module\n")
    manifest = tmp_path / "deployment-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "immutable_release_path": str(release),
                "module_paths": {"grabowski_tasks": str(tasks_module)},
            }
        )
    )
    monkeypatch.setenv("BUREAU_GRABOWSKI_MANIFEST", str(manifest))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "empty-home"))
    assert bureau_cli.default_grabowski_source() is None


def valid_agent_brief(path: Path) -> Path:
    brief = {
        "goal": "Implement the bounded change exactly as scoped.",
        "context_summary": "Grabowski has already identified the target and invariants.",
        "target_files_or_search_scope": ["src/example.py"],
        "acceptance_criteria": ["tests pass"],
        "non_goals": ["do not broaden scope"],
        "allowed_changes": ["minimal code and tests"],
        "forbidden_changes": ["no deployment", "no unrelated rewrites"],
        "validation_commands": ["pytest"],
        "expected_handoff_format": "summary, changed files, validation results, unresolved risks",
    }
    path.write_text(json.dumps(brief), encoding="utf-8")
    return path


def test_external_agent_checkout_requires_valid_grabowski_brief(
    registry_factory, tmp_path, monkeypatch
):
    monkeypatch.setenv("BUREAU_WORKER_ROUTING_CONFIG", str(tmp_path / "routing.json"))
    (tmp_path / "routing.json").write_text(
        json.dumps({"policy": {"agent_brief_required": True}}), encoding="utf-8"
    )
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["execution"]["worker_profile"] = "codex-efficient"
    task["claims"][0]["isolation"] = "none"
    task_path.write_text(json.dumps(task))
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)
    with pytest.raises(StateError, match="requires a Grabowski agent brief"):
        dispatcher.checkout_next("codex-worker", ("repository",), base_dir=tmp_path / "worktrees")


def test_external_agent_checkout_accepts_valid_grabowski_brief(
    registry_factory, tmp_path, monkeypatch
):
    monkeypatch.setenv("BUREAU_WORKER_ROUTING_CONFIG", str(tmp_path / "routing.json"))
    (tmp_path / "routing.json").write_text(
        json.dumps({"policy": {"agent_brief_required": True}}), encoding="utf-8"
    )
    root = registry_factory(1)
    brief_path = valid_agent_brief(tmp_path / "brief.json")
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["execution"]["worker_profile"] = "codex-efficient"
    task["execution"]["agent_brief_path"] = str(brief_path)
    task["claims"][0]["isolation"] = "none"
    task_path.write_text(json.dumps(task))
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)
    result = dispatcher.checkout_next(
        "codex-worker", ("repository",), base_dir=tmp_path / "worktrees"
    )
    assert result["agent_brief"]["status"] == "valid"
    assert result["handoff"]["agent_brief_path"] == str(brief_path)
    assert result["handoff"]["worker_profile"] == "codex-efficient"




def test_runtime_drift_check_reports_clean_checkout_without_mutation(
    registry_factory, tmp_path
):
    root = registry_factory(1)
    head = init_clean_origin_main(root)
    state = StateStore(tmp_path / "bureau.sqlite3")

    report = runtime_drift_check(root, state_db=state.path)

    assert report["command"] == "runtime-drift-check"
    assert report["read_only"] is True
    assert report["status"] == "ok"
    assert report["checkout"]["branch"] == "main"
    assert report["checkout"]["head"] == head
    assert report["checkout"]["origin_main"] == head
    assert report["checkout"]["head_equals_origin_main"] is True
    assert report["checkout"]["dirty"] is False
    assert report["runtime"]["state_integrity"] == "ok"
    assert report["receipts"]["stale_tasks"] == []
    assert report["receipts"]["active_run_drift"] == []
    assert {item["code"] for item in report["findings"]} == {
        "checkout-clean",
        "receipt-drift-clear",
    }


def _canonical_runtime_identity(root: Path, commit: str = "a" * 40) -> dict[str, object]:
    return {
        "registry_selection": "canonical-runtime-default",
        "module": {"source_kind": "immutable-release"},
        "compatibility": {
            "status": "canonical-read-only",
            "mutation_allowed": False,
        },
        "manifest": {
            "valid": True,
            "source_commit": commit,
            "canonical_registry": {
                "valid": True,
                "root": str(root),
                "source_commit": commit,
            },
        },
        "registry": {
            "role": "canonical-runtime-snapshot",
            "root": str(root),
            "dirty": False,
            "head": commit,
            "origin_main": commit,
            "head_equals_origin_main": True,
        },
    }


def test_runtime_drift_check_accepts_identity_bound_canonical_snapshot_without_git(
    registry_factory, tmp_path
):
    root = registry_factory(1)
    state = StateStore(tmp_path / "bureau.sqlite3")

    report = runtime_drift_check(
        root,
        state_db=state.path,
        runtime_identity=_canonical_runtime_identity(root),
    )
    codes = {item["code"] for item in report["findings"]}

    assert report["status"] == "ok"
    assert report["checkout"]["available"] is False
    assert report["checkout"]["git_required"] is False
    assert report["checkout"]["role"] == "canonical-runtime-snapshot"
    assert "canonical-snapshot-no-git" in codes
    assert "checkout-not-git" not in codes


def test_dispatcher_claim_uses_identity_bound_canonical_snapshot_without_git(
    registry_factory, tmp_path
):
    root = registry_factory(1)
    registry = Registry.load(root)
    store = StateStore(tmp_path / "canonical-claim.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        enforce_runtime_gate=True,
        runtime_identity=_canonical_runtime_identity(root),
    )

    result = dispatcher.claim_next(
        "canonical-runtime-worker",
        ("repository",),
        reconcile_first=False,
    )
    runtime_truth = result["runtime_truth"]
    codes = {item["code"] for item in runtime_truth["findings"]}

    assert result["status"] == "claimed"
    assert runtime_truth["status"] == "not-applicable"
    assert runtime_truth["runtime_status"] == "ok"
    assert runtime_truth["execution_blocked"] is False
    assert runtime_truth["drift_classification"] == "not-git"
    assert "canonical-snapshot-no-git" in codes
    assert "checkout-not-git" not in codes


def test_cli_passes_runtime_identity_to_dispatcher(
    registry_factory, tmp_path, monkeypatch, capsys
):
    root = registry_factory(1)
    captured: dict[str, object] = {}

    class CapturingDispatcher:
        def __init__(
            self,
            registry,
            store,
            adapters,
            *,
            enforce_runtime_gate,
            runtime_identity,
        ):
            captured["registry_root"] = registry.root
            captured["enforce_runtime_gate"] = enforce_runtime_gate
            captured["runtime_identity"] = runtime_identity

    monkeypatch.setattr(bureau_cli, "Dispatcher", CapturingDispatcher)

    result = bureau_cli.main(
        [
            "--root",
            str(root),
            "--state-db",
            str(tmp_path / "cli-runtime-identity.sqlite3"),
            "--json",
            "status",
        ]
    )
    capsys.readouterr()

    assert result == 0
    assert captured["registry_root"] == root.resolve()
    assert captured["enforce_runtime_gate"] is True
    assert captured["runtime_identity"] == bureau_cli._CLI_RUNTIME_IDENTITY


def test_runtime_drift_check_rejects_non_git_root_when_canonical_identity_is_malformed(
    registry_factory, tmp_path
):
    root = registry_factory(1)
    state = StateStore(tmp_path / "bureau.sqlite3")
    identity = _canonical_runtime_identity(root)
    identity["manifest"]["canonical_registry"]["source_commit"] = "b" * 40

    report = runtime_drift_check(root, state_db=state.path, runtime_identity=identity)
    codes = {item["code"] for item in report["findings"]}

    assert report["status"] == "blocked"
    assert "checkout-not-git" in codes
    assert "canonical-snapshot-no-git" not in codes


def test_runtime_drift_check_uses_authoritative_task_spec_over_git_projection(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    current = store.task_spec(task_id)
    assert current is not None
    authoritative = json.loads(json.dumps(current["spec"]))
    authoritative["title"] = "Newer StateStore task contract"
    store.put_task_spec(
        authoritative,
        idempotency_key="runtime-drift-authoritative-task-spec",
        expected_revision=current["revision"],
        source="test",
    )

    dispatcher = Dispatcher(registry, store)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    complete_run(registry, store, run["run_id"], {"proof": {"result": "passed"}})
    store.set_initiative_state(next(iter(registry.initiatives)), "completion-ready")

    report = runtime_drift_check(root, state_db=store.path)
    codes = {item["code"] for item in report["findings"]}

    assert report["status"] == "ok"
    assert report["receipts"]["stale_tasks"] == []
    assert "receipt-drift" not in codes
    assert "receipt-drift-clear" in codes


@pytest.mark.parametrize("revised_state", ["ready", "planned"])
def test_runtime_drift_check_classifies_authoritative_task_spec_revision(
    registry_factory, tmp_path, monkeypatch, revised_state
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    dispatcher = Dispatcher(registry, store)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    complete_run(registry, store, run["run_id"], {"proof": {"result": "passed"}})

    with store.connect() as connection:
        before = dict(connection.execute(
            "SELECT * FROM task_status WHERE task_id=?", (task_id,),
        ).fetchone())

    current = store.task_spec(task_id)
    assert current is not None
    drifted = json.loads(json.dumps(current["spec"]))
    drifted["title"] = "Revised authoritative StateStore task contract"
    drifted["state"] = revised_state
    store.put_task_spec(
        drifted,
        idempotency_key="runtime-drift-authoritative-task-spec-drift",
        expected_revision=current["revision"],
        source="test",
    )

    report = runtime_drift_check(root, state_db=store.path)
    codes = {item["code"] for item in report["findings"]}
    stale = report["receipts"]["stale_tasks"]
    reopened = report["receipts"]["reopened_receipt_tasks"]

    if revised_state == "ready":
        # A current authoritative ready revision is unverified open work.
        # Its valid older receipt is historical, not a global integrity fault.
        assert report["status"] == "ok"
        assert stale == []
        assert "receipt-drift" not in codes
        assert "historical-verification-reopened" in codes
        assert len(reopened) == 1
        evidence = reopened[0]
        historical = evidence["historical_verification"]
        assert historical["receipt_sha256"] == before["receipt_sha256"]
        assert historical["task_spec_revision"] == current["revision"]
        assert historical["current_task_spec_revision"] == current["revision"] + 1
    else:
        # A non-ready revision must not receive the ready-reopen exemption.
        assert report["status"] == "blocked"
        assert "receipt-drift" in codes
        assert reopened == []
        assert len(stale) == 1
        evidence = stale[0]

    assert evidence["task_id"] == task_id
    assert evidence["stored_task_sha256"] == before["task_sha256"]
    assert evidence["current_task_sha256"] == task_revision_sha256(drifted)
    assert evidence["receipt_sha256"] == before["receipt_sha256"]
    assert evidence["stored_plan_sha256"] == evidence["current_plan_sha256"]
    with store.connect() as connection:
        after = dict(connection.execute(
            "SELECT * FROM task_status WHERE task_id=?", (task_id,),
        ).fetchone())
    assert after == before


def _runtime_closeout_fixture(
    task_id: str,
    *,
    manifest_sha256: str = "f" * 64,
    authority_revision: int = 1,
    authority_spec_sha256: str = "a" * 64,
    acceptance_evidence: dict[str, object] | None = None,
) -> dict[str, object]:
    closeout = {
        "schema_version": 1,
        "kind": "bureau_runtime_refresh_no_run_closeout",
        "status": "verified",
        "task_id": task_id,
        "authority_revision": authority_revision,
        "authority_spec_sha256": authority_spec_sha256,
        "target_sha256": "b" * 64,
        "intent_sha256": "c" * 64,
        "runtime_result_sha256": "d" * 64,
        "source_commit": "e" * 40,
        "manifest_sha256": manifest_sha256,
        "readback_sha256": "1" * 64,
        "lease_binding_sha256": "2" * 64,
        "lease_release_sha256": "3" * 64,
        "closed_at": "2026-08-13T07:00:00Z",
        "does_not_establish": ["future runtime health"],
    }
    if acceptance_evidence is not None:
        closeout["acceptance_evidence"] = acceptance_evidence
    return closeout


def _seal_runtime_registry_snapshot(root: Path, source_commit: str) -> Path:
    prefix = root.parent / f"runtime-{root.name}"
    snapshot_root = prefix / "registry-snapshots" / f"{source_commit[:12]}-fixture"
    shutil.copytree(root, snapshot_root)
    paths = sorted(
        path.relative_to(snapshot_root)
        for path in (snapshot_root / "registry").rglob("*")
        if path.is_file() and not path.is_symlink()
    )
    tree_sha256 = registry_snapshot.snapshot_tree_sha256(snapshot_root, paths)
    assert tree_sha256 is not None
    inventory_path = snapshot_root / ".bureau-runtime-snapshot.json"
    inventory = {
        "schema_version": 1,
        "kind": "bureau_registry_snapshot",
        "source_commit": source_commit,
        "tree_sha256": tree_sha256,
        "paths": [path.as_posix() for path in paths],
    }
    inventory_path.write_text(
        json.dumps(inventory, sort_keys=True) + "\n", encoding="utf-8"
    )
    manifest = {
        "schema_version": 1,
        "kind": "bureau_runtime_deployment",
        "source_commit": source_commit,
        "canonical_registry_root": str(snapshot_root),
        "canonical_registry_inventory_path": str(inventory_path),
        "canonical_registry_inventory_sha256": hashlib.sha256(
            inventory_path.read_bytes()
        ).hexdigest(),
        "canonical_registry_tree_sha256": tree_sha256,
    }
    (prefix / "deployment-manifest.json").write_text(
        json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8"
    )
    return snapshot_root


def _runtime_registry_manifest_sha256(root: Path) -> str:
    return hashlib.sha256(
        (root.parent.parent / "deployment-manifest.json").read_bytes()
    ).hexdigest()


def _runtime_authority_receipts_fixture(
    task_id: str,
    *,
    authority_revision: int = 1,
    authority_spec_sha256: str = "a" * 64,
) -> dict[str, object]:
    return {
        "target_binding_receipt": {
            "schema_version": 1,
            "kind": "bureau_runtime_refresh_authority_target_binding",
            "task_id": task_id,
            "authority_revision": authority_revision,
            "authority_spec_sha256": authority_spec_sha256,
            "target_sha256": "b" * 64,
            "intent_sha256": "c" * 64,
            "bound_at": "2026-08-13T06:50:00Z",
        },
        "consumption": {
            "schema_version": 1,
            "kind": "bureau_runtime_refresh_authority_consumption",
            "status": "consumed",
            "task_id": task_id,
            "authority_revision": authority_revision,
            "authority_spec_sha256": authority_spec_sha256,
            "target_sha256": "b" * 64,
            "intent_sha256": "c" * 64,
            "result_sha256": "d" * 64,
            "consumed_at": "2026-08-13T06:55:00Z",
        },
    }


def _put_runtime_closeout_fixture_revision(
    store: StateStore,
    task_id: str,
    *,
    manifest_sha256: str,
    typed_acceptance: bool = False,
    available_evidence: list[str] | None = None,
    closeout_acceptance_assertion: str | None = None,
) -> dict[str, object]:
    current = store.task_spec(task_id)
    assert current is not None
    authority_spec = json.loads(json.dumps(current["spec"]))
    authority: dict[str, object] = {}
    if typed_acceptance:
        criterion_id = authority_spec["acceptance"][0]["id"]
        authority["no_run_closeout_acceptance"] = {
            "schema_version": 1,
            "kind": "bureau_runtime_refresh_no_run_acceptance_contract",
            "criteria": {
                criterion_id: {
                    "verifier": "runtime-refresh-no-run-evidence-v1",
                    "required_evidence": ["state-store-integrity"],
                }
            },
        }
    authority_spec.setdefault("metadata", {})["runtime_refresh_authority"] = authority
    staged = store.put_task_spec(
        authority_spec,
        idempotency_key=f"stage-runtime-authority:{task_id}:{current['revision']}",
        expected_revision=current["revision"],
        source="test",
    )
    authority_revision = staged["revision"]
    authority_spec_sha256 = staged["spec_sha256"]

    acceptance_evidence: dict[str, object] | None = None
    if typed_acceptance:
        staged_authority = staged["spec"]["metadata"]["runtime_refresh_authority"]
        contract = bureau_v2.runtime_refresh._validated_no_run_acceptance_contract(
            spec=staged["spec"], authority=staged_authority
        )
        evidence = {
            "schema_version": 1,
            "kind": "bureau_runtime_refresh_no_run_acceptance_evidence",
            "task_id": task_id,
            "task_spec_sha256": authority_spec_sha256,
            "contract_sha256": bureau_v2.runtime_refresh.sha256_bytes(
                bureau_v2.runtime_refresh.canonical_bytes(contract)
            ),
            "criterion_ids": sorted(contract["criteria"]),
            "available_evidence": sorted(
                ["state-store-integrity"]
                if available_evidence is None
                else available_evidence
            ),
            "runtime_result_sha256": "d" * 64,
            "readback_sha256": "1" * 64,
            "lease_release_sha256": "3" * 64,
            "effect_history_sha256": "4" * 64,
            "state_store_root_sha256": "5" * 64,
            "run_evidence_sha256": "6" * 64,
        }
        acceptance_evidence = bureau_v2.runtime_refresh.bind_digest(
            evidence, "evidence_sha256"
        )

    closed = json.loads(json.dumps(staged["spec"]))
    closed["state"] = "verified"
    if closeout_acceptance_assertion is not None:
        closed["acceptance"][0]["assertion"] = closeout_acceptance_assertion
    metadata = closed.setdefault("metadata", {})
    metadata.pop("verification", None)
    runtime_authority = dict(metadata["runtime_refresh_authority"])
    runtime_authority.update(
        _runtime_authority_receipts_fixture(
            task_id,
            authority_revision=authority_revision,
            authority_spec_sha256=authority_spec_sha256,
        )
    )
    metadata["runtime_refresh_authority"] = runtime_authority
    metadata["runtime_closeout"] = _runtime_closeout_fixture(
        task_id,
        manifest_sha256=manifest_sha256,
        authority_revision=authority_revision,
        authority_spec_sha256=authority_spec_sha256,
        acceptance_evidence=acceptance_evidence,
    )
    return store.put_runtime_refresh_no_run_closeout_task_spec(
        closed,
        idempotency_key=f"runtime-refresh-no-run-closeout:{task_id}:{'d' * 64}",
        expected_revision=authority_revision,
    )


def test_runtime_closeout_is_current_verification_only_for_matching_intact_snapshot(
    registry_factory, tmp_path, monkeypatch
):
    source_commit = "e" * 40
    root = _seal_runtime_registry_snapshot(registry_factory(1), source_commit)
    manifest_sha256 = _runtime_registry_manifest_sha256(root)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    _put_runtime_closeout_fixture_revision(
        store, task_id, manifest_sha256=manifest_sha256
    )

    operational = Dispatcher(registry, store).registry
    stamp = verification_stamp(operational, store, task_id)
    assert stamp["kind"] == "bureau_runtime_refresh_snapshot_verification"
    assert stamp["source_commit"] == source_commit
    assert stamp["task_sha256"] == operational.tasks[task_id].sha256
    assert stamp["plan_sha256"] == plan_sha256(operational, operational.tasks[task_id].initiative)
    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["unverified_verified_task_ids"] == []
    assert lifecycle["recommended_state"] == "completion-ready"

    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text(encoding="utf-8"))
    initiative["current_plan"] = {
        "repository": "test",
        "path": "changed-plan.md",
        "commit": "7" * 40,
        "document_sha256": "8" * 64,
    }
    initiative_path.write_text(json.dumps(initiative), encoding="utf-8")

    drifted = lifecycle_diagnostics(registry, store)[0]
    assert drifted["unverified_verified_task_ids"] == [task_id]
    assert drifted["recommended_state"] == "active"


def test_runtime_closeout_typed_acceptance_binding_is_current_verification(
    registry_factory, tmp_path, monkeypatch
):
    source_commit = "e" * 40
    root = _seal_runtime_registry_snapshot(registry_factory(1), source_commit)
    manifest_sha256 = _runtime_registry_manifest_sha256(root)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    _put_runtime_closeout_fixture_revision(
        store,
        task_id,
        manifest_sha256=manifest_sha256,
        typed_acceptance=True,
    )

    operational = Dispatcher(registry, store).registry
    stamp = verification_stamp(operational, store, task_id)

    assert stamp["kind"] == "bureau_runtime_refresh_snapshot_verification"
    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["unverified_verified_task_ids"] == []
    assert lifecycle["recommended_state"] == "completion-ready"


def test_runtime_closeout_incomplete_acceptance_evidence_remains_unverified(
    registry_factory, tmp_path, monkeypatch
):
    source_commit = "e" * 40
    root = _seal_runtime_registry_snapshot(registry_factory(1), source_commit)
    manifest_sha256 = _runtime_registry_manifest_sha256(root)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    _put_runtime_closeout_fixture_revision(
        store,
        task_id,
        manifest_sha256=manifest_sha256,
        typed_acceptance=True,
        available_evidence=[],
    )

    operational = Dispatcher(registry, store).registry
    with pytest.raises(StateError, match="no current verification"):
        verification_stamp(operational, store, task_id)
    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["unverified_verified_task_ids"] == [task_id]
    assert lifecycle["recommended_state"] == "active"


def test_runtime_closeout_snapshot_identity_is_validated_once_per_lifecycle_scan(
    registry_factory, tmp_path, monkeypatch
):
    source_commit = "e" * 40
    root = _seal_runtime_registry_snapshot(registry_factory(2), source_commit)
    manifest_sha256 = _runtime_registry_manifest_sha256(root)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    for task_id in registry.tasks:
        _put_runtime_closeout_fixture_revision(
            store, task_id, manifest_sha256=manifest_sha256
        )

    original = bureau_v2._runtime_registry_snapshot_identity
    calls = 0

    def counted_snapshot_identity(candidate_registry):
        nonlocal calls
        calls += 1
        return original(candidate_registry)

    monkeypatch.setattr(
        bureau_v2, "_runtime_registry_snapshot_identity", counted_snapshot_identity
    )

    lifecycle = lifecycle_diagnostics(registry, store)[0]

    assert lifecycle["unverified_verified_task_ids"] == []
    assert calls == 1


def test_lifecycle_scan_skips_snapshot_validation_without_runtime_closeout(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)

    def unexpected_snapshot_identity(_registry):
        pytest.fail("runtime snapshot identity must stay lazy without a closeout candidate")

    monkeypatch.setattr(
        bureau_v2, "_runtime_registry_snapshot_identity", unexpected_snapshot_identity
    )

    lifecycle_diagnostics(registry, store)


def test_runtime_closeout_later_taskspec_revision_invalidates_verification_stamp(
    registry_factory, tmp_path, monkeypatch
):
    source_commit = "e" * 40
    root = _seal_runtime_registry_snapshot(registry_factory(1), source_commit)
    manifest_sha256 = _runtime_registry_manifest_sha256(root)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    _put_runtime_closeout_fixture_revision(
        store, task_id, manifest_sha256=manifest_sha256
    )

    operational = Dispatcher(registry, store).registry
    assert verification_stamp(operational, store, task_id)["kind"] == (
        "bureau_runtime_refresh_snapshot_verification"
    )

    verified = store.task_spec(task_id)
    assert verified is not None
    revised = json.loads(json.dumps(verified["spec"]))
    revised["acceptance"][0]["assertion"] = "A later acceptance contract must be proven anew."
    store.put_task_spec(
        revised,
        idempotency_key="runtime-closeout-later-acceptance-revision",
        expected_revision=verified["revision"],
        source="test",
    )

    revised_operational = Dispatcher(registry, store).registry
    with pytest.raises(StateError, match="no current verification"):
        verification_stamp(revised_operational, store, task_id)
    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["unverified_verified_task_ids"] == [task_id]
    assert lifecycle["recommended_state"] == "active"


def test_runtime_closeout_evidence_free_authority_revision_drift_remains_unverified(
    registry_factory, tmp_path, monkeypatch
):
    source_commit = "e" * 40
    root = _seal_runtime_registry_snapshot(registry_factory(1), source_commit)
    manifest_sha256 = _runtime_registry_manifest_sha256(root)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    _put_runtime_closeout_fixture_revision(
        store,
        task_id,
        manifest_sha256=manifest_sha256,
        closeout_acceptance_assertion=(
            "A closeout revision cannot silently replace the authority acceptance contract."
        ),
    )

    operational = Dispatcher(registry, store).registry
    with pytest.raises(StateError, match="no current verification"):
        verification_stamp(operational, store, task_id)
    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["unverified_verified_task_ids"] == [task_id]
    assert lifecycle["recommended_state"] == "active"


def test_runtime_closeout_manifest_digest_mismatch_remains_unverified(
    registry_factory, tmp_path, monkeypatch
):
    source_commit = "e" * 40
    root = _seal_runtime_registry_snapshot(registry_factory(1), source_commit)
    manifest_sha256 = _runtime_registry_manifest_sha256(root)
    assert manifest_sha256 != "f" * 64
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    _put_runtime_closeout_fixture_revision(
        store, task_id, manifest_sha256="f" * 64
    )

    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["unverified_verified_task_ids"] == [task_id]
    with pytest.raises(StateError, match="no current verification"):
        verification_stamp(Dispatcher(registry, store).registry, store, task_id)


def test_runtime_closeout_source_commit_mismatch_remains_unverified(
    registry_factory, tmp_path, monkeypatch
):
    root = _seal_runtime_registry_snapshot(registry_factory(1), "9" * 40)
    manifest_sha256 = _runtime_registry_manifest_sha256(root)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    _put_runtime_closeout_fixture_revision(
        store, task_id, manifest_sha256=manifest_sha256
    )

    lifecycle = lifecycle_diagnostics(registry, store)[0]
    assert lifecycle["unverified_verified_task_ids"] == [task_id]
    with pytest.raises(StateError, match="no current verification"):
        verification_stamp(Dispatcher(registry, store).registry, store, task_id)


def test_runtime_drift_check_accepts_validated_runtime_closeout_supersession(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    dispatcher = Dispatcher(registry, store)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    complete_run(registry, store, run["run_id"], {"proof": {"result": "passed"}})

    current = store.task_spec(task_id)
    assert current is not None
    closed = json.loads(json.dumps(current["spec"]))
    closed["state"] = "verified"
    metadata = closed.setdefault("metadata", {})
    metadata.pop("verification", None)
    metadata["runtime_refresh_authority"] = _runtime_authority_receipts_fixture(task_id)
    metadata["runtime_closeout"] = _runtime_closeout_fixture(task_id)
    store.put_task_spec(
        closed,
        idempotency_key="runtime-drift-terminal-runtime-closeout",
        expected_revision=current["revision"],
        source="runtime-refresh-no-run-closeout",
    )
    store.set_initiative_state(next(iter(registry.initiatives)), "completion-ready")

    report = runtime_drift_check(root, state_db=store.path)
    codes = {item["code"] for item in report["findings"]}

    assert report["status"] == "ok"
    assert report["receipts"]["stale_tasks"] == []
    superseded = report["receipts"]["runtime_closeout_receipt_tasks"]
    assert superseded[0]["task_id"] == task_id
    assert superseded[0]["reason"] == "validated-runtime-closeout"
    assert superseded[0]["runtime_result_sha256"] == "d" * 64
    assert "receipt-drift" not in codes
    assert "receipt-drift-superseded-by-runtime-closeout" in codes


def test_runtime_drift_check_rejects_runtime_closeout_for_different_task(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    task_id = next(iter(registry.tasks))
    dispatcher = Dispatcher(registry, store)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    complete_run(registry, store, run["run_id"], {"proof": {"result": "passed"}})

    current = store.task_spec(task_id)
    assert current is not None
    drifted = json.loads(json.dumps(current["spec"]))
    drifted["state"] = "verified"
    metadata = drifted.setdefault("metadata", {})
    metadata.pop("verification", None)
    metadata["runtime_refresh_authority"] = _runtime_authority_receipts_fixture(task_id)
    metadata["runtime_closeout"] = _runtime_closeout_fixture("different-task")
    store.put_task_spec(
        drifted,
        idempotency_key="runtime-drift-foreign-runtime-closeout",
        expected_revision=current["revision"],
        source="test",
    )
    store.set_initiative_state(next(iter(registry.initiatives)), "completion-ready")

    report = runtime_drift_check(root, state_db=store.path)

    assert report["status"] == "blocked"
    assert report["receipts"]["runtime_closeout_receipt_tasks"] == []
    assert report["receipts"]["stale_tasks"][0]["task_id"] == task_id
    assert "receipt-drift" in {item["code"] for item in report["findings"]}


def test_runtime_drift_check_blocks_plan_drift_with_task_spec_authority(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    dispatcher = Dispatcher(registry, store)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    complete_run(registry, store, run["run_id"], {"proof": {"result": "passed"}})

    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text())
    initiative["current_plan"] = {
        "repository": "test",
        "path": "plan.md",
        "commit": "3" * 40,
        "document_sha256": "4" * 64,
    }
    initiative_path.write_text(json.dumps(initiative))
    git_output(root, "add", ".")
    git_output(root, "commit", "-m", "change initiative plan")
    git_output(
        root, "update-ref", "refs/remotes/origin/main", git_output(root, "rev-parse", "HEAD")
    )

    report = runtime_drift_check(root, state_db=store.path)
    stale = report["receipts"]["stale_tasks"]

    assert report["status"] == "blocked"
    assert {item["code"] for item in report["findings"]} >= {"receipt-drift"}
    assert stale[0]["stored_task_sha256"] == stale[0]["current_task_sha256"]
    assert stale[0]["stored_plan_sha256"] != stale[0]["current_plan_sha256"]


def test_runtime_drift_check_keeps_git_bootstrap_receipt_gate(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    task_id = next(iter(registry.tasks))
    assert store.task_spec(task_id) is None
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    complete_run(registry, store, run["run_id"], {"proof": {"result": "passed"}})

    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["title"] = "Git bootstrap task contract drift"
    task_path.write_text(json.dumps(task))
    git_output(root, "add", ".")
    git_output(root, "commit", "-m", "change bootstrap task")
    git_output(
        root, "update-ref", "refs/remotes/origin/main", git_output(root, "rev-parse", "HEAD")
    )

    report = runtime_drift_check(root, state_db=store.path)

    assert report["status"] == "blocked"
    assert report["receipts"]["stale_tasks"][0]["task_id"] == task_id
    assert "receipt-drift" in {item["code"] for item in report["findings"]}


def test_runtime_drift_check_reports_dirty_checkout_and_receipt_drift(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    complete_run(registry, store, run["run_id"], {"proof": {"result": "passed"}})
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["title"] = "Changed after receipt"
    task_path.write_text(json.dumps(task))

    report = runtime_drift_check(root, state_db=store.path)
    codes = {item["code"] for item in report["findings"]}

    assert report["status"] == "blocked"
    assert report["checkout"]["dirty"] is True
    assert any("registry/tasks" in path for path in report["checkout"]["dirty_paths"])
    assert report["receipts"]["stale_tasks"][0]["task_id"] == task["id"]
    assert {"checkout-dirty", "receipt-drift"} <= codes
    assert {item["severity"] for item in report["findings"]} >= {"warning", "blocker"}


def test_runtime_drift_check_treats_stale_state_rows_as_superseded_when_registry_verifies(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    complete_run(registry, store, run["run_id"], {"proof": {"result": "passed"}})

    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["state"] = "verified"
    task["title"] = "Changed after receipt but registry verified"
    metadata = task.setdefault("metadata", {})
    metadata.pop("verification", None)
    metadata["verification"] = {
        "task_sha256": task_revision_sha256(task),
        "plan_sha256": plan_sha256(registry, task["initiative"]),
    }
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))
    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text())
    initiative["state"] = "completion-ready"
    initiative_path.write_text(json.dumps(initiative))
    git_output(root, "add", ".")
    git_output(root, "commit", "-m", "verify task in registry")
    git_output(
        root, "update-ref", "refs/remotes/origin/main", git_output(root, "rev-parse", "HEAD")
    )

    report = runtime_drift_check(root, state_db=store.path)
    codes = {item["code"] for item in report["findings"]}

    assert report["status"] == "ok"
    assert report["receipts"]["stale_tasks"] == []
    assert report["receipts"]["superseded_receipt_tasks"][0]["task_id"] == task["id"]
    assert "receipt-drift" not in codes
    assert "receipt-drift-superseded-by-registry-verification" in codes


def test_runtime_drift_check_reports_untracked_files_when_git_config_hides_them(
    registry_factory, tmp_path
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    subprocess.run(
        ["git", "-C", str(root), "config", "status.showUntrackedFiles", "no"],
        check=True,
    )
    (root / "hidden-untracked.txt").write_text("not tracked\n")
    state = StateStore(tmp_path / "bureau.sqlite3")

    report = runtime_drift_check(root, state_db=state.path)

    assert report["status"] == "warning"
    assert report["checkout"]["dirty"] is True
    assert "?? hidden-untracked.txt" in report["checkout"]["dirty_paths"]
    assert "checkout-dirty" in {item["code"] for item in report["findings"]}


def test_runtime_drift_check_cli_emits_read_only_report(
    registry_factory, tmp_path, capsys
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    state = StateStore(tmp_path / "bureau.sqlite3")

    result = bureau_cli.main(
        [
            "--root",
            str(root),
            "--state-db",
            str(state.path),
            "--json",
            "runtime-drift-check",
        ]
    )
    output = json.loads(capsys.readouterr().out)

    assert result == 0
    assert output["command"] == "runtime-drift-check"
    assert output["read_only"] is True
    assert output["checkout"]["dirty"] is False

def test_explain_next_reports_runtime_truth_for_lifecycle_reopen(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text())
    initiative["state"] = "completed"
    initiative["commitment"] = "completed"
    initiative_path.write_text(json.dumps(initiative))
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["state"] = "planned"
    task["execution"]["policy"] = "review-before-effect"
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))

    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)
    explained = dispatcher.explain_next({"repository"})

    assert explained["selected"] is None
    assert explained["runtime_truth"]["next_task_available"] is False
    assert explained["runtime_truth"]["lifecycle_mismatch"] is True
    assert explained["runtime_truth"]["health_blocks_normal_claim"] is True
    assert explained["runtime_truth"]["repair_task_required"] is True
    assert explained["runtime_truth"]["repair_recommendations"] == [
        {
            "initiative_id": "BUR-TEST-001",
            "declared_state": "completed",
            "recommended_state": "reopen-required",
            "open_task_count": 1,
            "open_tasks": [task["id"]],
        }
    ]


def test_doctor_reports_runtime_truth_for_lifecycle_mismatch(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    initial = Registry.load(root)
    task = json.loads(task_path.read_text())
    task["state"] = "verified"
    task["metadata"] = {
        "verification": {
            "task_sha256": task_revision_sha256(task),
            "plan_sha256": plan_sha256(initial, task["initiative"]),
        }
    }
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)

    doctor = dispatcher.doctor()

    assert doctor["healthy"] is False
    assert doctor["runtime_truth"]["capability_context"] == "not-evaluated"
    assert doctor["runtime_truth"]["lifecycle_mismatch"] is True
    assert doctor["runtime_truth"]["repair_task_required"] is True


def test_no_eligible_cli_paths_expose_runtime_truth(registry_factory, tmp_path, capsys):
    root = registry_factory(1)
    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text())
    initiative["state"] = "completed"
    initiative["commitment"] = "completed"
    initiative_path.write_text(json.dumps(initiative))
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["state"] = "planned"
    task["execution"]["policy"] = "review-before-effect"
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))

    for command in ("claim-next", "checkout-next"):
        result = bureau_cli.main(
            [
                "--root",
                str(root),
                "--state-db",
                str(tmp_path / f"{command}.sqlite3"),
                "--json",
                command,
                "--worker",
                command,
                "--capability",
                "repository",
            ]
        )
        output = json.loads(capsys.readouterr().out)
        truth = output["explain_next"]["runtime_truth"]
        assert result == 1
        assert output["status"] == "no-eligible-task"
        assert output["explain_next"]["selected"] is None
        assert truth["repair_task_required"] is True
        assert truth["repair_recommendations"][0]["open_tasks"] == [task["id"]]


def test_claim_next_cli_exposes_runtime_preflight_truth(
    registry_factory, tmp_path, capsys
):
    root = registry_factory(1)
    head = init_clean_origin_main(root)

    result = bureau_cli.main(
        [
            "--root",
            str(root),
            "--state-db",
            str(tmp_path / "claim.sqlite3"),
            "--json",
            "claim-next",
            "--worker",
            "runtime-truth-worker",
            "--capability",
            "repository",
        ]
    )

    output = json.loads(capsys.readouterr().out)
    runtime_truth = output["runtime_truth"]
    envelope_truth = output["envelope"]["runtime_truth"]
    assert result == 0
    assert output["status"] == "claimed"
    assert runtime_truth["status"] == "clear"
    assert runtime_truth["execution_blocked"] is False
    assert runtime_truth["drift_classification"] == "clean"
    assert runtime_truth["checkout"]["branch"] == "main"
    assert runtime_truth["checkout"]["head"] == head
    assert runtime_truth["checkout"]["base"] == head
    assert runtime_truth["checkout"]["head_equals_base"] is True
    assert runtime_truth["checkout"]["dirty"] is False
    assert envelope_truth == runtime_truth


def test_claim_next_cli_fails_closed_on_dirty_runtime_checkout(
    registry_factory, tmp_path, capsys
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    (root / "dirty-runtime.txt").write_text("dirty", encoding="utf-8")
    state_db = tmp_path / "dirty.sqlite3"

    result = bureau_cli.main(
        [
            "--root",
            str(root),
            "--state-db",
            str(state_db),
            "--json",
            "claim-next",
            "--worker",
            "dirty-worker",
            "--capability",
            "repository",
        ]
    )

    output = json.loads(capsys.readouterr().out)
    runtime_truth = output["runtime_truth"]
    assert result == 2
    assert output["status"] == "runtime-drift-blocked"
    assert output["command"] == "claim-next"
    assert runtime_truth["status"] == "blocked"
    assert runtime_truth["execution_blocked"] is True
    assert runtime_truth["drift_classification"] == "blocked"
    assert "checkout-dirty" in runtime_truth["blocker_codes"]
    assert any("dirty-runtime.txt" in path for path in runtime_truth["checkout"]["dirty_paths"])

    store = StateStore(state_db)
    assert store.list_runs() == []


def test_checkout_next_cli_fails_closed_on_dirty_runtime_checkout(
    registry_factory, tmp_path, capsys
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    (root / "dirty-runtime.txt").write_text("dirty", encoding="utf-8")

    result = bureau_cli.main(
        [
            "--root",
            str(root),
            "--state-db",
            str(tmp_path / "checkout-dirty.sqlite3"),
            "--json",
            "checkout-next",
            "--worker",
            "checkout-dirty-worker",
            "--capability",
            "repository",
            "--base-dir",
            str(tmp_path / "worktrees"),
        ]
    )

    output = json.loads(capsys.readouterr().out)
    assert result == 2
    assert output["status"] == "runtime-drift-blocked"
    assert output["command"] == "checkout-next"
    assert output["runtime_truth"]["execution_blocked"] is True
    assert "checkout-dirty" in output["runtime_truth"]["blocker_codes"]


def test_explain_next_exposes_read_only_lifecycle_repair_candidate(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text())
    initiative["state"] = "completed"
    initiative["commitment"] = "completed"
    initiative_path.write_text(json.dumps(initiative))
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["state"] = "planned"
    task["execution"]["policy"] = "review-before-effect"
    remove_from_queue(root, task["id"])
    task_path.write_text(json.dumps(task))

    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)
    explained = dispatcher.explain_next({"repository"})
    candidates = explained["runtime_truth"]["repair_task_candidates"]

    assert explained["runtime_truth"]["repair_task_required"] is True
    assert explained["runtime_truth"]["repair_task_candidate_count"] == 1
    assert candidates == [
        {
            "kind": "bureau_lifecycle_repair_candidate",
            "id": "lifecycle-repair:BUR-TEST-001",
            "initiative_id": "BUR-TEST-001",
            "title": "Repair lifecycle mismatch for BUR-TEST-001",
            "reason": (
                "Initiative state conflicts with open task states; reconcile "
                "initiative lifecycle before claiming normal work."
            ),
            "declared_state": "completed",
            "recommended_state": "reopen-required",
            "open_task_count": 1,
            "open_tasks": [task["id"]],
            "dispatch_allowed": False,
            "queue_mutation_allowed": False,
            "task_creation_allowed": False,
            "suggested_action": "reconcile_initiative_lifecycle",
        }
    ]


def test_git_read_disables_optional_locks(monkeypatch, tmp_path):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)

    result = bureau_v2._git_read(tmp_path, ["status", "--porcelain=v1"])

    assert calls[0][0][:2] == ["git", "--no-optional-locks"]
    assert result["stdout"] == "ok"


def test_runtime_drift_check_blocks_when_git_status_fails(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    init_clean_origin_main(root)
    state = StateStore(tmp_path / "bureau.sqlite3")
    original_git_read = bureau_v2._git_read

    def fake_git_read(repo: Path, arguments: list[str]) -> dict[str, object]:
        if arguments == ["status", "--porcelain=v1", "--untracked-files=all"]:
            return {"returncode": 128, "stdout": "", "stderr": "fatal: bad index"}
        return original_git_read(repo, arguments)

    monkeypatch.setattr(bureau_v2, "_git_read", fake_git_read)

    report = runtime_drift_check(root, state_db=state.path)
    codes = {item["code"] for item in report["findings"]}

    assert report["status"] == "blocked"
    assert report["checkout"]["dirty"] is None
    assert "checkout-status-unreadable" in codes
    assert "checkout-clean" not in codes


def test_runtime_drift_check_blocks_incomplete_state_db(registry_factory, tmp_path):
    root = registry_factory(1)
    init_clean_origin_main(root)
    state_path = tmp_path / "incomplete.sqlite3"
    connection = sqlite3.connect(state_path)
    connection.execute("PRAGMA user_version=3")
    connection.execute("CREATE TABLE task_status(task_id TEXT)")
    connection.commit()
    connection.close()

    report = runtime_drift_check(root, state_db=state_path)
    codes = {item["code"] for item in report["findings"]}

    assert report["status"] == "blocked"
    assert report["runtime"]["state_available"] is False
    assert report["runtime"]["state_schema_version"] == 3
    assert "state-db-unavailable" in codes

def test_doctor_reports_known_state_root_entries(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)

    report = Dispatcher(registry, store).doctor()["state_root_hygiene"]

    assert report["healthy"] is True
    assert report["unknown_entries"] == []
    known = {entry["name"]: entry["class"] for entry in report["known_entries"]}
    assert known["bureau.sqlite3"] == "sqlite-database"
    assert known["envelopes"] == "envelope-directory"
    assert known["receipts"] == "receipt-directory"


def test_doctor_uses_configured_state_database_name(registry_factory, tmp_path):
    root = registry_factory(1)
    state_root = tmp_path / "custom-state"
    registry = Registry.load(root)
    store = StateStore(state_root / "custom.sqlite3")
    (state_root / "custom.sqlite3-wal").write_text("", encoding="utf-8")
    (state_root / "custom.sqlite3-shm").write_text("", encoding="utf-8")

    report = Dispatcher(registry, store).doctor()["state_root_hygiene"]

    assert report["healthy"] is True
    assert report["unknown_entries"] == []
    known = {entry["name"]: entry["class"] for entry in report["known_entries"]}
    assert known["custom.sqlite3"] == "sqlite-database"
    assert known["custom.sqlite3-wal"] == "sqlite-sidecar"
    assert known["custom.sqlite3-shm"] == "sqlite-sidecar"


def test_doctor_reports_unknown_state_root_file_without_deleting(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    foreign = store.state_root / "foreign-prompt.txt"
    foreign.write_text("not bureau state", encoding="utf-8")

    doctor = Dispatcher(registry, store).doctor(repair=True)

    assert doctor["healthy"] is False
    assert doctor["state_root_hygiene"]["healthy"] is False
    assert doctor["state_root_hygiene"]["unknown_entries"] == [
        {"name": "foreign-prompt.txt", "type": "file", "class": "unknown"}
    ]
    assert foreign.read_text(encoding="utf-8") == "not bureau state"


def test_doctor_reports_unknown_state_root_directory(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1)
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    foreign = store.state_root / "manual-maintenance"
    foreign.mkdir()

    report = Dispatcher(registry, store).doctor()["state_root_hygiene"]

    assert report["healthy"] is False
    assert report["unknown_entries"] == [
        {"name": "manual-maintenance", "type": "directory", "class": "unknown"}
    ]


def test_explain_next_can_be_scoped_to_repository_resource(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)

    explained = dispatcher.explain_next({"repository"}, resource="repo.beta")

    assert explained["resource"] == "repo.beta"
    assert explained["selected"]["task_id"] == "BUR-TEST-001-T002"
    assert all(
        any(
            bureau_v2.legacy.overlaps(resource, "repo.beta", dispatcher.registry.resources)
            for resource in item["claim_resources"]
        )
        for item in explained["frontier"]
    )

def test_what_now_ranks_eligible_tasks_from_registry_truth(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(3, mode="write")
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)

    result = dispatcher.what_now({"repository"}, limit=2)

    assert result["selected"]["task_id"] == "BUR-TEST-001-T001"
    assert [item["task_id"] for item in result["ranked_eligible"]] == [
        "BUR-TEST-001-T001",
        "BUR-TEST-001-T002",
    ]
    assert result["selected"]["rank_key"] == {
        "lane_order": 0,
        "queue_index": 0,
        "task_rank": 0,
        "task_id": "BUR-TEST-001-T001",
    }
    assert result["selected"]["claims"][0]["resource"] == "repo.alpha"
    assert result["ranking_contract"]["does_not_use"] == [
        "raw chat memory",
        "informal plans outside live-register",
    ]
    assert result["live_register"]["summary"]["records"] == 0


def test_what_now_explains_blockers_when_no_task_is_eligible(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)

    result = dispatcher.what_now(set(), limit=3)

    assert result["selected"] is None
    assert result["ranked_eligible"] == []
    assert result["runtime_truth"]["next_task_available"] is False
    assert result["blocker_summary"]["total_blocked"] == 2
    assert result["blocked"][0]["task_id"] == "BUR-TEST-001-T001"
    assert result["blocked"][0]["missing_capabilities"] == ["repository"]
    assert "missing capabilities: repository" in result["blocked"][0]["reasons"]


def test_what_now_compact_projection_omits_high_volume_details(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(3, mode="write")
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)

    result = dispatcher.what_now({"repository"}, limit=2, compact=True)

    assert result["projection"] == "compact"
    assert result["selected"]["task_id"] == "BUR-TEST-001-T001"
    assert "claims" not in result["selected"]
    assert "approval_contract" not in result["selected"]
    assert result["lifecycle"]["total"] == 1
    assert "task_states" not in json.dumps(result["lifecycle"])
    assert "latest_candidates" not in result["live_register"]["summary"]
    assert len(result["blocked"]) <= 2
    assert result["blocker_summary"]["blocked_returned"] <= 2
    assert "repair_task_candidates" not in result["runtime_truth"]
    assert "repair_recommendations" not in result["runtime_truth"]
    assert "repair_task_candidate_count" in result["runtime_truth"]


def test_what_now_compact_projection_reports_blocker_truncation(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(3, mode="write")
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)

    result = dispatcher.what_now(set(), limit=1, compact=True)

    assert result["blocker_summary"]["total_blocked"] == 3
    assert result["blocker_summary"]["blocked_returned"] == 1
    assert result["blocker_summary"]["blocked_truncated"] is True


def test_what_now_compact_excludes_only_inactive_terminal_history(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(6, mode="read")
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    assert run["task_id"] == "BUR-TEST-001-T001"
    # Model terminal effective states, including one inconsistent active run.
    # The actual active run must remain visible for diagnosis, not be repaired here.
    states = {
        "BUR-TEST-001-T001": "verified",
        "BUR-TEST-001-T002": "cancelled",
        "BUR-TEST-001-T003": "superseded",
        "BUR-TEST-001-T004": "verified",
        "BUR-TEST-001-T005": "stale",
        "BUR-TEST-001-T006": "ready",
    }
    monkeypatch.setattr(store, "overlays", lambda connection, registry: states)
    full = dispatcher.what_now(set(), limit=10)
    frontier = dispatcher.frontier(set())
    assert len(frontier) == 6
    assert full["blocker_summary"]["total_blocked"] == 6

    observed = []
    original_reasons = dispatcher.reasons

    def track_reasons(task, *args, **kwargs):
        observed.append(task.id)
        return original_reasons(task, *args, **kwargs)

    monkeypatch.setattr(dispatcher, "reasons", track_reasons)
    compact = dispatcher.what_now(set(), limit=10, compact=True)
    operational_ids = {
        "BUR-TEST-001-T001",
        "BUR-TEST-001-T005",
        "BUR-TEST-001-T006",
    }
    assert {item["task_id"] for item in compact["blocked"]} == operational_ids
    assert set(observed) == operational_ids
    assert compact["blocker_summary"]["total_blocked"] == 3
    assert compact["blocker_summary"]["scope"] == "operational"
    assert "state is cancelled" not in compact["blocker_summary"]["reason_counts"]
    assert any(
        reason.startswith("active run for task ")
        for reason in compact["blocker_summary"]["reason_counts"]
    )
    assert compact["runtime_truth"] == bureau_v2._compact_what_now_runtime_truth(
        full["runtime_truth"]
    )
    assert compact["selected"] is None
    scoped = dispatcher.what_now(set(), resource="repo.beta", limit=10, compact=True)
    assert [item["task_id"] for item in scoped["blocked"]] == ["BUR-TEST-001-T006"]
    assert scoped["blocker_summary"]["total_blocked"] == 1
    assert store.run(run["run_id"])["state"] == "assigned"


def test_what_now_treats_planned_review_before_effect_as_operator_eligible(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["state"] = "planned"
    task["priority"] = {"lane": "next", "rank": 10}
    task["execution"]["policy"] = "review-before-effect"
    task_path.write_text(json.dumps(task))
    queue_path = root / "registry/queue.json"
    queue = json.loads(queue_path.read_text())
    queue["lanes"] = {"now": [], "next": [task["id"]], "later": []}
    queue_path.write_text(json.dumps(queue))
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)

    result = dispatcher.what_now({"repository"})

    assert result["selected"]["task_id"] == task["id"]
    assert result["selected"]["eligible"] is True
    assert result["selected"]["claim_eligible"] is False
    assert result["selected"]["soft_reasons"] == [
        "state is planned",
        "execution is interactive-agent/review-before-effect",
    ]
    assert result["selected"]["blocker_reasons"] == []


def test_what_now_cli_is_read_only_and_json_emits_ranked_answer(
    registry_factory, tmp_path, monkeypatch, capsys
):
    root = registry_factory(1, mode="write")
    state = tmp_path / "state"
    monkeypatch.setenv("BUREAU_STATE_DIR", str(state))

    result = bureau_cli.main(
        [
            "--root",
            str(root),
            "--json",
            "what-now",
            "--capability",
            "repository",
        ]
    )
    output = json.loads(capsys.readouterr().out)

    assert result == 0
    assert output["selected"]["task_id"] == "BUR-TEST-001-T001"
    assert output["does_not_establish"] == [
        "claim authority",
        "workspace creation",
        "dispatch authority",
        "merge readiness",
    ]
    envelope_dir = state / "envelopes"
    assert not envelope_dir.exists() or list(envelope_dir.iterdir()) == []


def test_what_now_cli_compact_flag_selects_compact_projection(
    registry_factory, tmp_path, monkeypatch, capsys
):
    root = registry_factory(1, mode="write")
    monkeypatch.setenv("BUREAU_STATE_DIR", str(tmp_path / "state"))

    result = bureau_cli.main(
        [
            "--root",
            str(root),
            "--json",
            "what-now",
            "--capability",
            "repository",
            "--compact",
        ]
    )
    output = json.loads(capsys.readouterr().out)

    assert result == 0
    assert output["projection"] == "compact"
    assert output["selected"]["task_id"] == "BUR-TEST-001-T001"


def test_what_now_includes_live_register_context(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1, mode="write")
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    from bureau.live_register import live_register_record

    live_register_record(
        registry,
        store,
        kind="candidate_task",
        repo="repo.alpha",
        title="Alpha candidate",
        promotion_required=True,
    )

    result = dispatcher.what_now({"repository"}, resource="repo.alpha")

    assert result["selected"]["task_id"] == "BUR-TEST-001-T001"
    assert result["live_register"]["summary"]["promotion_required_count"] == 1
    assert result["live_register"]["does_not_establish"] == [
        "registry_task_truth",
        "queue_truth",
        "claim_authority",
        "dispatch_authority",
        "merge_readiness",
    ]



def test_resource_scoped_claims_allow_one_ball_per_repository_with_scoped_workers(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)

    alpha = dispatcher.claim_next(
        "worker-alpha", ("repository",), resource="repo.alpha"
    )["run"]
    beta = dispatcher.claim_next(
        "worker-beta", ("repository",), resource="repo.beta"
    )["run"]
    alpha_again = dispatcher.claim_next(
        "worker-alpha", ("repository",), resource="repo.alpha"
    )

    assert alpha["task_id"] == "BUR-TEST-001-T001"
    assert beta["task_id"] == "BUR-TEST-001-T002"
    assert alpha_again["status"] == "existing-assignment"
    assert alpha_again["run"]["task_id"] == alpha["task_id"]
    with pytest.raises(StateError, match="resource-scoped worker id"):
        dispatcher.claim_next("worker-alpha", ("repository",), resource="repo.beta")


def test_repo_balls_projects_current_ball_per_repository(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)

    report = dispatcher.repo_balls({"repository"})

    assert report["read_only"] is True
    assert report["scope"] == "repository"
    assert report["repo_balls"]["repo.alpha"]["status"] == "ready"
    assert (
        report["repo_balls"]["repo.alpha"]["current_ball"]["task_id"]
        == "BUR-TEST-001-T001"
    )
    assert report["repo_balls"]["repo.beta"]["status"] == "ready"
    assert (
        report["repo_balls"]["repo.beta"]["current_ball"]["task_id"]
        == "BUR-TEST-001-T002"
    )




def test_repo_balls_overlays_live_focus_without_changing_current_ball(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    from bureau.live_register import live_register_record

    live_register_record(
        registry,
        store,
        kind="thread_focus",
        thread_id="chat-alpha",
        repo="repo.alpha",
        title="Alpha live focus",
    )

    report = dispatcher.repo_balls({"repository"})

    alpha = report["repo_balls"]["repo.alpha"]
    assert alpha["current_ball"]["task_id"] == "BUR-TEST-001-T001"
    assert alpha["live_register"]["counts"]["active_thread_focus"] == 1
    assert report["summary"]["live_register_repositories"] == 1


def test_live_conflicts_reports_thread_worker_run_conflict(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    from bureau.live_register import live_register_record

    run = dispatcher.claim_next("worker-alpha", ("repository",), resource="repo.alpha")["run"]
    live_register_record(
        registry,
        store,
        kind="thread_focus",
        thread_id="chat-alpha",
        worker_id="worker-alpha",
        repo="repo.alpha",
        title="Conflicting live focus",
    )

    report = dispatcher.live_conflicts({"repository"}, resource="repo.alpha")

    assert report["summary"]["findings"] >= 1
    assert any(
        item["code"] == "live-worker-has-different-active-run"
        and item["run_id"] == run["run_id"]
        for item in report["findings"]
    )



def test_repo_balls_reports_ambiguous_same_repo_active_runs(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(3, mode="read")
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)

    first = dispatcher.claim_next(
        "worker-alpha-1", ("repository",), resource="repo.alpha"
    )["run"]
    second = dispatcher.claim_next(
        "worker-alpha-2", ("repository",), resource="repo.alpha"
    )["run"]
    beta = dispatcher.claim_next(
        "worker-beta", ("repository",), resource="repo.beta"
    )["run"]

    report = dispatcher.repo_balls({"repository"})

    alpha = report["repo_balls"]["repo.alpha"]
    beta_ball = report["repo_balls"]["repo.beta"]
    assert alpha["status"] == "ambiguous"
    assert alpha["current_ball"]["kind"] == "ambiguous_active_runs"
    assert alpha["current_ball"]["run_ids"] == sorted(
        [first["run_id"], second["run_id"]]
    )
    assert alpha["findings"][0]["code"] == "multiple-active-balls-for-repository"
    assert alpha["findings"][0]["severity"] == "blocker"
    assert beta_ball["status"] == "active"
    assert beta_ball["current_ball"]["task_id"] == beta["task_id"]
    assert report["summary"]["ambiguous"] == 1
    assert report["summary"]["active"] == 1


def test_repo_balls_cli_emits_repository_projection(
    registry_factory, tmp_path, capsys
):
    root = registry_factory(2, mode="write")
    state = StateStore(tmp_path / "bureau.sqlite3")

    result = bureau_cli.main(
        [
            "--root",
            str(root),
            "--state-db",
            str(state.path),
            "--json",
            "repo-balls",
            "--capability",
            "repository",
        ]
    )
    output = json.loads(capsys.readouterr().out)

    assert result == 0
    assert output["scope"] == "repository"
    assert (
        output["repo_balls"]["repo.alpha"]["current_ball"]["task_id"]
        == "BUR-TEST-001-T001"
    )


def test_doctor_warns_then_blocks_deprecated_global_bureau_lease(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["execution"]["grabowski_resources"] = ["repo:/home/alex/repos/bureau"]
    task["state"] = "planned"
    task["priority"]["lane"] = "later"
    task_path.write_text(json.dumps(task))
    queue_path = root / "registry/queue.json"
    queue = json.loads(queue_path.read_text())
    task_id = task["id"]
    queue["lanes"]["now"] = []
    queue["lanes"]["later"] = [task_id]
    queue_path.write_text(json.dumps(queue))

    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    warning_report = dispatcher.doctor()
    assert warning_report["lease_scope_blockers"] == []
    assert warning_report["lease_scope_findings"][0]["severity"] == "warning"

    task["state"] = "ready"
    task["priority"]["lane"] = "now"
    task_path.write_text(json.dumps(task))
    queue["lanes"]["later"] = []
    queue["lanes"]["now"] = [task_id]
    queue_path.write_text(json.dumps(queue))

    registry = Registry.load(root)
    blocked = Dispatcher(registry, store).doctor()
    assert blocked["healthy"] is False
    assert blocked["lease_scope_blockers"][0]["task_id"] == task_id


def prepare_coordinated_registry(root: Path) -> str:
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["execution"]["policy"] = "review-before-effect"
    task["execution"]["grabowski_resources"] = [f"path:{root / 'leased-component'}"]
    task_path.write_text(json.dumps(task))
    init_clean_origin_main(root)
    return task["id"]




def declare_runtime_mutation(root: Path, task_id: str) -> None:
    task_path = root / f"registry/tasks/{task_id}.json"
    task = json.loads(task_path.read_text())
    task["execution"]["approval"] = {
        "action_class": "runtime_mutation",
        "required_level": "operator",
        "note": "test-only live runtime effect",
    }
    task_path.write_text(json.dumps(task))

def coordinated_lease_database(
    root: Path,
    intent: dict,
    *,
    omit: set[str] | None = None,
    metadata: dict | None = None,
) -> tuple[dict, Path]:
    database = root / "resources.sqlite3"
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database)
    connection.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute("INSERT INTO metadata VALUES ('schema_version', '1')")
    connection.execute(
        "INSERT INTO metadata VALUES ('resource_lease_contract_version', '1')"
    )
    connection.execute(
        """
        CREATE TABLE leases (
            resource_key TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL,
            purpose TEXT NOT NULL,
            acquired_at_unix INTEGER NOT NULL,
            updated_at_unix INTEGER NOT NULL,
            expires_at_unix INTEGER NOT NULL,
            metadata_sha256 TEXT NOT NULL,
            metadata_json TEXT NOT NULL,
            reclaimed_from_owner TEXT
        )
        """
    )
    now = int(time.time())
    bound_metadata = metadata or {
        "task_id": intent["task_id"],
        "run_id": intent["run_id"],
        "claim_intent_sha256": intent["intent_sha256"],
    }
    metadata_json = json.dumps(
        bound_metadata,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    digest = hashlib.sha256(metadata_json.encode()).hexdigest()
    for key in intent["required_resource_keys"]:
        if key in (omit or set()):
            continue
        connection.execute(
            "INSERT INTO leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (
                key,
                intent["lease_owner_id"],
                "coordinated test",
                now - 30,
                now - 30,
                now + 3600,
                digest,
                metadata_json,
            ),
        )
    connection.commit()
    connection.close()
    database.chmod(0o600)
    return {
        "owner_id": intent["lease_owner_id"],
        "task_id": intent["task_id"],
    }, database


def orphaned_coordinated_run(
    registry_factory, tmp_path, monkeypatch, *, materialize_workspace: bool = False
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    intent = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        approved=True,
        approval_source="test orphan resume",
    )["intent"]
    binding, database = coordinated_lease_database(tmp_path / "lease-db", intent)
    claimed = dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    run_id = claimed["run"]["run_id"]
    if materialize_workspace:
        bureau_v2.create_workspace(
            registry,
            store,
            run_id,
            Path(intent["workspace"]["workspace_path"]).parent,
        )
    with store.immediate() as connection:
        connection.execute(
            "UPDATE runs SET heartbeat_at='2000-01-01T00:00:00Z' WHERE run_id=?",
            (run_id,),
        )
    reconciled = dispatcher.reconcile(stale_after=1)
    assert reconciled["orphaned"] == [run_id]
    orphaned = store.run(run_id)
    assert orphaned["state"] == "orphaned"
    assert orphaned["error"] == bureau_v2.ORPHANED_STALE_WORKER_ERROR
    assert orphaned["reservations"] == []
    return store, dispatcher, intent, database, orphaned


def test_orphan_resume_preserves_run_identity_and_requires_live_original_lease(
    registry_factory, tmp_path, monkeypatch
):
    store, dispatcher, intent, database, orphaned = orphaned_coordinated_run(
        registry_factory, tmp_path, monkeypatch, materialize_workspace=True
    )

    result = dispatcher.resume_orphaned_run(
        orphaned["run_id"],
        worker_id=orphaned["worker_id"],
        expected_updated_at=orphaned["updated_at"],
        expected_task_sha256=orphaned["task_sha256"],
        expected_plan_sha256=orphaned["plan_sha256"],
        expected_envelope_sha256=orphaned["envelope_sha256"],
        resource_db=database,
    )

    resumed = result["run"]
    assert result["status"] == "resumed"
    assert resumed["state"] == "assigned"
    assert resumed["error"] is None
    assert resumed["run_id"] == orphaned["run_id"]
    assert resumed["worker_id"] == orphaned["worker_id"]
    assert resumed["attempt"] == orphaned["attempt"]
    assert resumed["envelope_sha256"] == orphaned["envelope_sha256"]
    assert resumed["task_sha256"] == orphaned["task_sha256"]
    assert resumed["plan_sha256"] == orphaned["plan_sha256"]
    assert sorted(item["resource_id"] for item in resumed["reservations"]) == sorted(
        claim["resource"] for claim in json.loads(
            Path(store.envelope_path(resumed["run_id"])).read_text()
        )["claims"]
    )
    status = coordinated_claim_status(store, resumed["run_id"], resource_db=database)
    assert status["status"] == "coordinated"
    assert status["blocking"] is False
    assert status["lease"]["status"] == "active-bound"
    workspace = bureau_v2.workspace_status(store, resumed["run_id"])
    assert workspace["state"] == "active"
    assert workspace["workspace_path"] == resumed["workspace_path"]
    assert workspace["branch"] == resumed["workspace_branch"]
    with store.connect() as connection:
        event_types = [
            row["event_type"]
            for row in connection.execute(
                "SELECT event_type FROM events WHERE run_id=? ORDER BY event_id",
                (resumed["run_id"],),
            )
        ]
    assert "run-orphan-resumed" in event_types
    assert intent["run_id"] == resumed["run_id"]


def test_orphan_resume_supersedes_prior_bound_heartbeat(
    registry_factory, tmp_path, monkeypatch
):
    store, dispatcher, _intent, database, orphaned = orphaned_coordinated_run(
        registry_factory, tmp_path, monkeypatch
    )
    activity_id = "orphan-resume-bound-heartbeat"
    payload = {
        "kind": BOUND_ACTIVITY_KIND,
        "source": BOUND_ACTIVITY_SOURCE,
        "outcome": BOUND_ACTIVITY_OUTCOME,
        "activity": {
            "activity_id": activity_id,
            "run_id": orphaned["run_id"],
            "task_id": orphaned["task_id"],
            "worker_id": orphaned["worker_id"],
            "task_sha256": orphaned["task_sha256"],
            "plan_sha256": orphaned["plan_sha256"],
            "envelope_sha256": orphaned["envelope_sha256"],
            "external_binding": {"status": "explicitly-unbound"},
        },
        "evidence": {
            "source": BOUND_ACTIVITY_UNBOUND_EVIDENCE_SOURCE,
            "binding_status": "explicitly-unbound",
        },
        "heartbeat_at": orphaned["heartbeat_at"],
    }
    with store.immediate() as connection:
        store.event(
            connection,
            "run-heartbeat",
            payload,
            orphaned["run_id"],
            activity_id=activity_id,
        )

    before = run_heartbeat_projection(store, orphaned["run_id"])
    assert before["status"] == "valid-bound-activity"

    result = dispatcher.resume_orphaned_run(
        orphaned["run_id"],
        worker_id=orphaned["worker_id"],
        expected_updated_at=orphaned["updated_at"],
        expected_task_sha256=orphaned["task_sha256"],
        expected_plan_sha256=orphaned["plan_sha256"],
        expected_envelope_sha256=orphaned["envelope_sha256"],
        resource_db=database,
    )

    projection = run_heartbeat_projection(store, orphaned["run_id"])
    assert result["status"] == "resumed"
    assert projection["status"] == "normal"
    assert projection["activity_id"] is None
    assert projection["heartbeat_at"] == result["run"]["heartbeat_at"]
    with store.connect() as connection:
        latest = connection.execute(
            "SELECT activity_id,payload_json FROM events "
            "WHERE run_id=? AND event_type='run-heartbeat' "
            "ORDER BY event_id DESC LIMIT 1",
            (orphaned["run_id"],),
        ).fetchone()
    assert latest["activity_id"] is None
    assert json.loads(latest["payload_json"])["source"] == "orphan-resume"


def test_orphan_resume_fails_closed_without_live_original_lease(
    registry_factory, tmp_path, monkeypatch
):
    store, dispatcher, _intent, database, orphaned = orphaned_coordinated_run(
        registry_factory, tmp_path, monkeypatch
    )
    connection = sqlite3.connect(database)
    connection.execute("DELETE FROM leases")
    connection.commit()
    connection.close()

    with pytest.raises(StateError, match="orphan resume lease validation failed"):
        dispatcher.resume_orphaned_run(
            orphaned["run_id"],
            worker_id=orphaned["worker_id"],
            expected_updated_at=orphaned["updated_at"],
            expected_task_sha256=orphaned["task_sha256"],
            expected_plan_sha256=orphaned["plan_sha256"],
            expected_envelope_sha256=orphaned["envelope_sha256"],
            resource_db=database,
        )
    unchanged = store.run(orphaned["run_id"])
    assert unchanged["state"] == "orphaned"
    assert unchanged["reservations"] == []


def test_orphan_resume_rejects_stale_run_snapshot_before_effect(
    registry_factory, tmp_path, monkeypatch
):
    store, dispatcher, _intent, database, orphaned = orphaned_coordinated_run(
        registry_factory, tmp_path, monkeypatch
    )
    with pytest.raises(StateError, match="orphan resume run snapshot drift"):
        dispatcher.resume_orphaned_run(
            orphaned["run_id"],
            worker_id=orphaned["worker_id"],
            expected_updated_at="1999-01-01T00:00:00Z",
            expected_task_sha256=orphaned["task_sha256"],
            expected_plan_sha256=orphaned["plan_sha256"],
            expected_envelope_sha256=orphaned["envelope_sha256"],
            resource_db=database,
        )
    unchanged = store.run(orphaned["run_id"])
    assert unchanged["state"] == "orphaned"
    assert unchanged["reservations"] == []


def test_orphan_resume_reloads_authoritative_task_spec_before_effect(
    registry_factory, tmp_path, monkeypatch
):
    store, dispatcher, _intent, database, orphaned = orphaned_coordinated_run(
        registry_factory, tmp_path, monkeypatch
    )
    store.import_registry_task_specs(dispatcher.source_registry)
    current = store.task_spec(orphaned["task_id"])
    assert current is not None
    revised = json.loads(json.dumps(current["spec"]))
    revised["priority"]["rank"] += 1
    store.put_task_spec(
        revised,
        idempotency_key="test-orphan-resume-task-revision",
        expected_revision=current["revision"],
        source="test orphan resume task revision",
    )

    with pytest.raises(StateError, match="orphan resume current TaskSpec differs from run"):
        dispatcher.resume_orphaned_run(
            orphaned["run_id"],
            worker_id=orphaned["worker_id"],
            expected_updated_at=orphaned["updated_at"],
            expected_task_sha256=orphaned["task_sha256"],
            expected_plan_sha256=orphaned["plan_sha256"],
            expected_envelope_sha256=orphaned["envelope_sha256"],
            resource_db=database,
        )
    unchanged = store.run(orphaned["run_id"])
    assert unchanged["state"] == "orphaned"
    assert unchanged["reservations"] == []


def _scope_amendment_fixture(registry_factory, tmp_path, monkeypatch, *, revision_case="add"):
    from datetime import datetime, timedelta, timezone

    root = registry_factory(1, mode="write")
    for name in ("leased-component", "provider-catalog.json", "other.json"):
        (root / name).write_text("{}")
    if (
        revision_case in {"unchanged-repo", "unchanged-published", "unchanged-implicit"}
        or revision_case.startswith("add-projected")
    ):
        resource_path = root / "registry/resources/1.json"
        resource = json.loads(resource_path.read_text())
        if (revision_case in {"unchanged-repo", "unchanged-implicit"}
                or revision_case.startswith("add-projected")):
            resource["grabowski_key"] = f"repo:{root}"
        resource_path.write_text(json.dumps(resource))
        task_path = next((root / "registry/tasks").glob("*.json"))
        spec = json.loads(task_path.read_text())
        spec["claims"][0]["resource"] = "repo"
        task_path.write_text(json.dumps(spec))
    task_id = prepare_coordinated_registry(root)
    if revision_case == "unchanged-implicit":
        spec = json.loads(task_path.read_text())
        del spec["execution"]["grabowski_resources"]
        spec["claims"] = [dict(spec["claims"][0], isolation="worktree")]
        task_path.write_text(json.dumps(spec))
        git_output(root, "add", "registry")
        git_output(root, "commit", "-m", "implicit repository guard")
        git_output(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    if revision_case.startswith("unchanged-multirepo"):
        secondary = tmp_path / "secondary-repo"
        secondary.mkdir()
        (secondary / "edit.py").write_text("pass\n")
        init_clean_origin_main(secondary)
        resource_path = root / "registry/resources/1.json"
        resource = json.loads(resource_path.read_text())
        resource["grabowski_key"] = f"repo:{root}"
        resource_path.write_text(json.dumps(resource))
        (root / "registry/resources/secondary.json").write_text(json.dumps({
            "schema_version": 1, "id": "repo.secondary", "type": "git-repository",
            "parent": "root", "path": str(secondary), "grabowski_key": f"repo:{secondary}",
        }))
        (root / "registry/resources/test-host.json").write_text(json.dumps({
            "schema_version": 1, "id": "host.test-node", "type": "capacity",
            "parent": "root", "capacity": 4,
        }))
        task_path = next((root / "registry/tasks").glob("*.json"))
        spec = json.loads(task_path.read_text())
        spec["execution"]["grabowski_resources"].extend(
            [f"path:{secondary / 'edit.py'}", "host:test-node"]
        )
        spec["claims"][0] = {"resource": "repo", "mode": "write", "isolation": "worktree"}
        spec["claims"].append(
            {"resource": "repo.secondary", "mode": "write", "isolation": "none"}
        )
        if revision_case != "unchanged-multirepo-unbound-host":
            spec["claims"].append(
                {"resource": "host.test-node", "mode": "write", "isolation": "none"}
            )
        task_path.write_text(json.dumps(spec))
        git_output(root, "add", "registry")
        git_output(root, "commit", "-m", "exact multi-repository scope")
        git_output(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    dispatcher = Dispatcher(registry, store)
    if revision_case in {"unchanged-multirepo-bound-baseline", "unchanged-published"}:
        git_output(root, "remote", "add", "origin", str(root))
        identity = bureau_v2._current_followup_identity(root)
        monkeypatch.setattr(
            dispatcher, "_coordinated_claim_approval_extensions",
            lambda task: {"current_baseline_identity_sha256": identity},
        )
    if revision_case.startswith("add-projected"):
        reservation = bureau_v2.OpenPullRequestReservation(
            run_id="open-pr:org/test#2", resource="repo", mode="write-blocker", amount=1,
            repository="org/test", number=2, branch="other",
            base_oid=git_output(root, "rev-parse", "HEAD"), head_oid="e" * 40,
            changed_paths=("other.json",), changed_file_count=1,
            file_scope_sha256="b" * 64, file_scope_complete=True, head_repository="org/test",
            base_branch="main", same_repository_head=True,
        )
        reservations = [reservation]
        monkeypatch.setattr(dispatcher, "_open_pr_reservations", lambda **kw: reservations)
    intent = dispatcher.claim_intent(
        "operator", ("repository",), task_id=task_id,
        approved=True, approval_source="scope amendment regression",
    )["intent"]
    binding, database = coordinated_lease_database(tmp_path / "lease-db", intent)
    claimed = dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    if revision_case.startswith("add-projected"):
        assert intent["required_resource_keys"] == [f"path:{root / 'leased-component'}"]
        assert intent["operator_approval"]["open_pr_nonconflict"]["requires_evidence"]
        reservations.clear()
    run_id = claimed["run"]["run_id"]
    bureau_v2.create_workspace(
        registry, store, run_id, Path(intent["workspace"]["workspace_path"]).parent
    )
    now = datetime.now(timezone.utc)
    future = now + timedelta(hours=2)

    class ExpiredClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return future.astimezone(tz) if tz else future.replace(tzinfo=None)

    if revision_case != "add-projected-active":
        with store.immediate() as connection:
            connection.execute(
                "UPDATE runs SET heartbeat_at=? WHERE run_id=?",
                ((now - timedelta(hours=1)).isoformat(), run_id),
            )
        with monkeypatch.context() as clock:
            clock.setattr(bureau_v2, "datetime", ExpiredClock)
            result = store.reconcile_periodic_runs(resource_db=database)
        assert result["orphaned"] == [run_id]
    orphaned = store.run(run_id)
    current = store.task_spec(task_id)
    assert current is not None
    revised = json.loads(json.dumps(current["spec"]))
    new_key = f"path:{root / 'provider-catalog.json'}"
    if not revision_case.startswith("unchanged"):
        paths = revised["execution"]["grabowski_resources"]
        if revision_case == "remove":
            paths[:] = [new_key]
        elif revision_case == "directory":
            paths.append(f"path:{root / 'registry'}")
        elif revision_case == "outside":
            paths.append(f"path:{root.parent / 'unrelated'}")
        else:
            paths.append(new_key)
        if revision_case == "add-projected-extra":
            paths.append(f"path:{root / 'other.json'}")
        if revision_case == "other_semantics":
            revised["priority"]["rank"] += 1
        # Test fixture for the existing StateStore publication transaction.
        # This is not a production approval receipt.
        store.put_task_spec(
            revised, idempotency_key="operator-intake:" + "a" * 64,
            expected_revision=current["revision"],
            source="operator-intake-reviewed-proposal",
        )
        current = store.task_spec(task_id)
        assert current is not None
        assert current["revision"] > 1
    workspace = Path(orphaned["workspace_path"])
    request = {
        "expected_task_spec_sha256": current["spec_sha256"],
        "expected_workspace_head": git_output(workspace, "rev-parse", "HEAD"),
        "approved": True,
        "approval_source": "scope amendment regression",
        "expected_amendment_sha256": None,
    }
    arguments = {
        "worker_id": orphaned["worker_id"],
        "expected_updated_at": orphaned["updated_at"],
        "expected_task_sha256": orphaned["task_sha256"],
        "expected_plan_sha256": orphaned["plan_sha256"],
        "expected_envelope_sha256": orphaned["envelope_sha256"],
        "resource_db": database,
        "scope_amendment": request,
    }
    return store, dispatcher, orphaned, intent, database, new_key, arguments


def test_active_scope_preimage_binds_existing_owner_and_reservations(
    registry_factory, tmp_path, monkeypatch,
):
    store, dispatcher, run, intent, database, added, args = _scope_amendment_fixture(
        registry_factory, tmp_path, monkeypatch, revision_case="add-projected-active",
    )
    with store.connect() as connection:
        row = connection.execute(
            "SELECT * FROM runs WHERE run_id=?", (run["run_id"],),
        ).fetchone()
        registry, _, _ = bureau_v2._authoritative_task_registry_from_connection(
            dispatcher.source_registry, connection,
        )
        task = registry.tasks[row["task_id"]]
        envelope = json.loads(row["envelope_json"])

        def observe():
            return bureau_v2._active_scope_preimage(connection, row, envelope, task, database)

        before = observe()
        assert before["added_resource_key"] == added
        assert (
            [x["resource_key"] for x in before["lease_snapshots"]]
            == intent["required_resource_keys"]
        )
        assert before == observe()
        for drift in ({"state": "orphaned"}, {"external_id": "foreign"}, {"worker_id": "other"}):
            with pytest.raises(legacy.StateError, match="exact unbound assignment"):
                bureau_v2._active_scope_preimage(
                    connection, {**dict(row), **drift}, envelope, task, database,
                )
        with pytest.raises(legacy.StateError, match="original binding drift"):
            bureau_v2._active_scope_preimage(
                connection, row, envelope, task, tmp_path / "another.sqlite",
            )
        assert connection.total_changes == 0
    workspace = Path(run["workspace_path"])
    edited = workspace / "leased-component"
    edited.write_text("retained work")
    proof = dispatcher.preview_active_scope(run["run_id"], **args)
    assert proof["status"] == "active-scope-preview"
    assert proof["active_preimage"]["added_resource_key"] == added
    assert "intent" not in proof
    with pytest.raises(legacy.StateError, match="preview changed"):
        dispatcher.prepare_active_scope(run["run_id"], preview_sha256="0" * 64, **args)
    def prepare_active():
        return dispatcher.prepare_active_scope(
            run["run_id"], preview_sha256=proof["preview_sha256"], **args,
        )
    first_issuance = store.claim_intent_issuance(run["run_id"])
    proposal = prepare_active()
    assert (
        proposal["intent"]["required_resource_keys"]
        == sorted(intent["required_resource_keys"] + [added])
    )
    assert prepare_active() == proposal
    assert proposal["intent"]["operator_approval"]["active_scope_amendment"] == {
        "previous_intent_sha256": intent["intent_sha256"],
        "previous_envelope_sha256": run["envelope_sha256"],
        "preview_sha256": proof["preview_sha256"],
        "added_resource_key": added,
    }
    assert store.claim_intent_issuance(run["run_id"]) == first_issuance
    assert store.run(run["run_id"]) == run
    assert edited.read_text() == "retained work"
    edited.write_text("new bytes")
    assert (
        dispatcher.preview_active_scope(run["run_id"], **args)["preview_sha256"]
        != proof["preview_sha256"]
    )
    (workspace / "provider-catalog.json").write_text("outside prior grant")
    with pytest.raises(legacy.StateError):
        dispatcher.preview_active_scope(run["run_id"], **args)


def test_active_scope_rejects_clean_committed_addition(registry_factory, tmp_path, monkeypatch):
    _, dispatcher, run, _, _, _, args = _scope_amendment_fixture(
        registry_factory, tmp_path, monkeypatch, revision_case="add-projected-active",
    )
    workspace = Path(run["workspace_path"])
    (workspace / "provider-catalog.json").write_text("outside prior grant")
    bureau_v2._git(workspace, "add", "--", "provider-catalog.json")
    bureau_v2._git(
        workspace, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "-m", "out of scope",
    )
    assert not bureau_v2._git(workspace, "status", "--porcelain").stdout
    args["scope_amendment"]["expected_workspace_head"] = bureau_v2._git(
        workspace, "rev-parse", "HEAD",
    ).stdout.strip()
    with pytest.raises(legacy.StateError, match="original baseline commit"):
        dispatcher.preview_active_scope(run["run_id"], **args)


def test_active_scope_commit_preserves_assignment(registry_factory, tmp_path, monkeypatch):
    store, dispatcher, run, _intent, database, _added, args = _scope_amendment_fixture(
        registry_factory, tmp_path, monkeypatch, revision_case="add-projected-active",
    )
    rid = run["run_id"]
    proof = dispatcher.preview_active_scope(rid, **args)
    proposal = dispatcher.prepare_active_scope(rid, preview_sha256=proof["preview_sha256"], **args)
    args["scope_amendment"]["expected_amendment_sha256"] = proof["preview_sha256"]
    args["prior_snapshots"] = proof["active_preimage"]["lease_snapshots"]
    with pytest.raises(legacy.StateError):
        dispatcher.apply_active_scope(rid, **args)
    assert store.run(rid) == run
    _, successor_db = coordinated_lease_database(tmp_path / "successor-db", proposal["intent"])
    with sqlite3.connect(successor_db) as source:
        rows = source.execute("SELECT * FROM leases").fetchall()
    with sqlite3.connect(database) as target:
        target.execute("DELETE FROM leases")
        target.executemany("INSERT INTO leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        for old in args["prior_snapshots"]:
            target.execute(
                "UPDATE leases SET acquired_at_unix=? WHERE resource_key=?",
                (old["acquired_at_unix"], old["resource_key"]),
            )
    with pytest.raises(legacy.StateError, match="journal"):
        dispatcher.apply_active_scope(rid, **args)
    assert store.run(rid) == run

    journal = database.parent / "bureau-pickup" / "runs" / rid
    for directory in (journal.parent.parent, journal.parent, journal):
        directory.mkdir(mode=0o700, exist_ok=True)
    intent = proposal["intent"]
    identity = {
        "run_id": rid,
        "previous_envelope_sha256": run["envelope_sha256"],
        "previous_intent_sha256": _intent["intent_sha256"],
    }

    def write(name, **payload):
        record = {**identity, **payload}
        path = journal / name
        path.write_text(json.dumps({**record, "receipt_sha256": legacy.sha256_json(record)}))
        path.chmod(0o600)

    write(f"active-scope-{run['envelope_sha256']}.json", proposal=proposal, run=run)
    with sqlite3.connect(database) as source:
        source.row_factory = sqlite3.Row
        rows = source.execute("SELECT * FROM leases ORDER BY resource_key")
        leases = [dict(item) for item in rows]
    snapshots = [{key: item[key] for key in args["prior_snapshots"][0]} for item in leases]
    acquisition = {
        "run_id": rid, "task_id": intent["task_id"], "owner_id": intent["lease_owner_id"],
        "claim_intent_sha256": intent["intent_sha256"],
        "resource_keys": intent["required_resource_keys"], "leases": snapshots,
    }
    acquisition["acquisition_sha256"] = legacy.sha256_json(acquisition)
    name = f"active-scope-acquired-{legacy.sha256_json(snapshots)}.json"
    write(name, amendment_sha256="0" * 64, acquisition=acquisition)
    with pytest.raises(legacy.StateError, match="journal"):
        dispatcher.apply_active_scope(rid, **args)
    assert store.run(rid) == run
    write(name, amendment_sha256=proof["preview_sha256"], acquisition=acquisition)
    applied = dispatcher.apply_active_scope(rid, **args)
    assert applied["status"] == "scope-amended"
    assert applied["scope_amendment"]["previous_envelope_sha256"] == run["envelope_sha256"]
    assert store.run(rid)["state"] == "assigned"
    with store.connect() as connection:
        assert [dict(r) for r in connection.execute(
            "SELECT resource_id,mode,amount,created_at FROM reservations "
            "WHERE run_id=? ORDER BY resource_id",
            (rid,),
        )] == proof["active_preimage"]["reservations"]
    with pytest.raises(legacy.StateError):
        dispatcher.apply_active_scope(rid, **args)


@pytest.mark.parametrize("revision_case", ["add", "add-projected"])
def test_orphan_scope_amendment_preserves_identity_and_original_envelope(
    registry_factory, tmp_path, monkeypatch, revision_case
):
    store, dispatcher, orphaned, original, database, new_key, arguments = (
        _scope_amendment_fixture(
            registry_factory, tmp_path, monkeypatch, revision_case=revision_case
        )
    )
    run_id = orphaned["run_id"]
    prior_envelope = json.loads(store.envelope_path(run_id).read_text())
    prior_issuance = store.claim_intent_issuance(run_id)
    preview = dispatcher.resume_orphaned_run(run_id, **arguments)
    assert preview["status"] == "scope-amendment-preview"
    assert preview["amendment"]["added_resource_keys"] == [new_key]
    assert preview["intent"]["required_resource_keys"] == sorted(
        [*original["required_resource_keys"], new_key]
    )
    assert store.run(run_id) == orphaned
    arguments["scope_amendment"]["expected_amendment_sha256"] = (
        preview["amendment"]["amendment_sha256"]
    )
    # Acquiring the complete new generation is the Grabowski adapter's
    # responsibility. This isolated fixture materializes its exact lease rows.
    _, successor_db = coordinated_lease_database(tmp_path / "successor-db", preview["intent"])
    with sqlite3.connect(successor_db) as source:
        rows = source.execute("SELECT * FROM leases").fetchall()
    with sqlite3.connect(database) as target:
        target.execute("DELETE FROM leases")
        target.executemany("INSERT INTO leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    resumed = dispatcher.resume_orphaned_run(run_id, **arguments)
    assert resumed["status"] == "resumed", resumed
    current = resumed["run"]
    assert current["state"] == "assigned"
    for field in ("run_id", "worker_id", "attempt", "workspace_path", "workspace_branch",
                  "plan_sha256", "dispatch_request_id", "created_at"):
        assert current[field] == orphaned[field]
    assert current["task_sha256"] == preview["intent"]["task_sha256"]
    assert current["envelope_sha256"] != orphaned["envelope_sha256"]
    assert resumed["scope_amendment"]["previous_envelope"] == prior_envelope
    assert store.claim_intent_issuance(run_id) == prior_issuance
    projected = json.loads(store.envelope_path(run_id).read_text())
    assert projected["claim_intent"] == preview["intent"]
    assert bureau_v2.legacy.sha256_json(projected) == current["envelope_sha256"]
    status = coordinated_claim_status(store, run_id, resource_db=database)
    assert status["lease"]["status"] == "active-bound"
    with store.connect() as connection:
        event = connection.execute(
            "SELECT payload_json FROM events WHERE run_id=? "
            "AND event_type='run-orphan-resumed' ORDER BY event_id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        assert json.loads(event["payload_json"])["scope_amendment"]["previous_envelope"] == (
            prior_envelope
        )
    assert store.replay_projection()["authoritative_root_sha256"]


def test_orphan_scope_amendment_closed_projection_rechecks_pr_changes(
    registry_factory, tmp_path, monkeypatch
):
    from dataclasses import replace

    store, dispatcher, orphaned, original, _, _, arguments = _scope_amendment_fixture(
        registry_factory, tmp_path, monkeypatch, revision_case="add-projected"
    )
    run_id = orphaned["run_id"]
    preview = dispatcher.resume_orphaned_run(run_id, **arguments)
    assert not preview["amendment"]["open_pr_nonconflict"]["requires_evidence"]
    arguments["scope_amendment"]["expected_amendment_sha256"] = (
        preview["amendment"]["amendment_sha256"]
    )
    pr = bureau_v2.OpenPullRequestReservation(
        run_id="open-pr:org/test#3", resource="repo", mode="write-blocker", amount=1,
        repository="org/test", number=3, branch="other",
        base_oid=original["workspace"]["baseline_commit"], head_oid="f" * 40,
        changed_paths=("other.json",), changed_file_count=1,
        file_scope_sha256="b" * 64, file_scope_complete=True, head_repository="org/test",
        base_branch="main", same_repository_head=True,
    )
    reservations = [pr]
    monkeypatch.setattr(dispatcher, "_open_pr_reservations", lambda **kw: reservations)
    with pytest.raises(StateError, match="preview changed"):
        dispatcher.resume_orphaned_run(run_id, **arguments)
    for conflict in (
        replace(pr, changed_paths=("provider-catalog.json",)),
        replace(pr, file_scope_complete=False),
    ):
        reservations[:] = [conflict]
        with pytest.raises(StateError, match="eligibility changed"):
            dispatcher.resume_orphaned_run(run_id, **arguments)
    assert store.run(run_id) == orphaned


@pytest.mark.parametrize(
    "case", ["remove", "directory", "outside", "other_semantics", "add-projected-extra"]
)
def test_orphan_scope_amendment_rejects_non_additive_or_non_file_revision(
    registry_factory, tmp_path, monkeypatch, case
):
    store, dispatcher, orphaned, _intent, _database, _key, arguments = (
        _scope_amendment_fixture(registry_factory, tmp_path, monkeypatch, revision_case=case)
    )
    with pytest.raises(StateError, match="scope amendment"):
        dispatcher.resume_orphaned_run(orphaned["run_id"], **arguments)
    assert store.run(orphaned["run_id"]) == orphaned


@pytest.mark.parametrize("case", ["wrong_head", "wrong_revision", "no_approval",
                                  "wrong_preview", "missing_lease", "extra_lease"])
def test_orphan_scope_amendment_rejects_drift_and_inexact_new_lease(
    registry_factory, tmp_path, monkeypatch, case
):
    store, dispatcher, orphaned, _intent, database, _key, arguments = (
        _scope_amendment_fixture(registry_factory, tmp_path, monkeypatch)
    )
    request = arguments["scope_amendment"]
    if case == "wrong_head":
        request["expected_workspace_head"] = "0" * 40
    elif case == "wrong_revision":
        request["expected_task_spec_sha256"] = "0" * 64
    elif case == "no_approval":
        request["approved"] = False
    else:
        preview = dispatcher.resume_orphaned_run(orphaned["run_id"], **arguments)
        request["expected_amendment_sha256"] = preview["amendment"]["amendment_sha256"]
        if case == "wrong_preview":
            request["expected_amendment_sha256"] = "0" * 64
        else:
            missing = (
                {preview["amendment"]["added_resource_keys"][0]}
                if case == "missing_lease" else None
            )
            _, successor_db = coordinated_lease_database(
                tmp_path / "successor-db", preview["intent"], omit=missing
            )
            with sqlite3.connect(successor_db) as source:
                rows = source.execute("SELECT * FROM leases").fetchall()
            if case == "extra_lease":
                rows.append((f"path:{tmp_path / 'extra'}", *rows[0][1:]))
            with sqlite3.connect(database) as target:
                target.execute("DELETE FROM leases")
                target.executemany("INSERT INTO leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    with pytest.raises(StateError, match=r"scope amendment|orphan resume lease"):
        dispatcher.resume_orphaned_run(orphaned["run_id"], **arguments)
    assert store.run(orphaned["run_id"]) == orphaned


@pytest.mark.parametrize("revision_case", [
    "unchanged", "unchanged-repo", "unchanged-dirty", "unchanged-multirepo",
    "unchanged-published", "unchanged-implicit",
])
def test_orphan_same_scope_successor_preserves_run_and_uses_fresh_leases(
    registry_factory, tmp_path, monkeypatch, revision_case
):
    from datetime import datetime, timedelta, timezone

    store, dispatcher, orphaned, original, database, _new_key, arguments = (
        _scope_amendment_fixture(
            registry_factory, tmp_path, monkeypatch,
            revision_case=revision_case,
        )
    )
    run_id = orphaned["run_id"]
    dirty = revision_case in {"unchanged-dirty", "unchanged-multirepo"}
    retained_file = Path(orphaned["workspace_path"]) / "leased-component"
    if dirty:
        retained_file.write_text("preserved original work\n")
    prior_envelope = json.loads(store.envelope_path(run_id).read_text())
    prior_issuance = store.claim_intent_issuance(run_id)
    prior_spec = store.task_spec(orphaned["task_id"])
    # The historical snapshots stay in the original envelope. Live-table
    # history may have been reclaimed by the time the owner requests recovery.
    with sqlite3.connect(database) as target:
        target.execute("DELETE FROM leases")
    if revision_case == "unchanged-implicit":
        assert original["required_resource_keys"] == [f"repo:{original['workspace']['repository']}"]
        clean = retained_file.read_bytes()
        retained_file.write_text("unapproved edit")
        with pytest.raises(StateError):
            dispatcher.resume_orphaned_run(run_id, **arguments)
        assert store.run(run_id) == orphaned
        assert retained_file.read_text() == "unapproved edit"
        retained_file.write_bytes(clean)
    if revision_case == "unchanged-repo":
        # A new open PR can narrow the ordinary *new* claim to file keys.
        # Recovery must still acquire the original guard, with fresh evidence.
        from dataclasses import replace

        reservation = bureau_v2.OpenPullRequestReservation(
            run_id="open-pr:org/test#2", resource="repo", mode="write-blocker", amount=1,
            repository="org/test", number=2, branch="other",
            base_oid=original["workspace"]["baseline_commit"], head_oid="e" * 40,
            changed_paths=("other.json",), changed_file_count=1,
            file_scope_sha256="b" * 64, file_scope_complete=True, head_repository="org/test",
            base_branch="main", same_repository_head=True,
        )
        reservations = [replace(reservation, changed_paths=("leased-component",))]
        monkeypatch.setattr(dispatcher, "_open_pr_reservations", lambda **kw: reservations)
        with pytest.raises(StateError, match="eligibility changed"):
            dispatcher.resume_orphaned_run(run_id, **arguments)
        reservations[:] = [replace(reservation, file_scope_complete=False)]
        with pytest.raises(StateError, match="eligibility changed"):
            dispatcher.resume_orphaned_run(run_id, **arguments)
        reservations[:] = [reservation]
        reviewed = dispatcher.resume_orphaned_run(run_id, **arguments)
        assert reviewed["intent"]["required_resource_keys"] == original["required_resource_keys"]
        assert reviewed["amendment"]["open_pr_nonconflict"]["requires_evidence"]
        bound = arguments["scope_amendment"]
        bound["expected_amendment_sha256"] = reviewed["amendment"]["amendment_sha256"]
        reservations.clear()
        with pytest.raises(StateError, match="preview changed"):
            dispatcher.resume_orphaned_run(run_id, **arguments)
        assert store.run(run_id) == orphaned
        bound["expected_amendment_sha256"] = None
        reservations[:] = [reservation]
    if revision_case == "unchanged-published":
        path = Path(orphaned["workspace_path"])
        retained_file.write_text("published change\n")
        git_output(path, "commit", "-am", "publish own work")
        head = git_output(path, "rev-parse", "HEAD")
        arguments["scope_amendment"]["expected_workspace_head"] = head
        monkeypatch.setattr(bureau_v2, "_github_repository_for_path", lambda repo: "org/test")
        reservation = bureau_v2.OpenPullRequestReservation(
            run_id="open-pr:org/test#1", resource="repo", mode="write-blocker", amount=1,
            repository="org/test", number=1, task_ids=(orphaned["task_id"],),
            branch=orphaned["workspace_branch"], task_binding_status="valid",
            base_oid=original["workspace"]["baseline_commit"], head_oid=head,
            changed_paths=("leased-component",), changed_file_count=1,
            file_scope_sha256="b" * 64, file_scope_complete=True, head_repository="org/test",
            base_branch="main", same_repository_head=True,
        )
        from dataclasses import replace

        reservations = [replace(reservation, head_oid="f" * 40)]
        monkeypatch.setattr(dispatcher, "_open_pr_reservations", lambda **kw: reservations)
        with pytest.raises(StateError, match="checkout head changed"):
            dispatcher.resume_orphaned_run(run_id, **arguments)
        reservations[:] = [replace(reservation, branch="other")]
        with pytest.raises(StateError, match="own PR lineage changed"):
            dispatcher.resume_orphaned_run(run_id, **arguments)
        reservations[:] = [reservation]
    preview = dispatcher.resume_orphaned_run(run_id, **arguments)
    amendment = preview["amendment"]
    assert preview["status"] == "scope-amendment-preview"
    assert amendment["same_scope"] is True
    assert amendment["added_resource_keys"] == []
    assert preview["intent"]["required_resource_keys"] == original["required_resource_keys"]
    assert amendment["previous_lease_binding_sha256"] == (
        prior_envelope["lease_binding"]["lease_binding_sha256"]
    )
    assert preview["intent"]["intent_sha256"] != original["intent_sha256"]
    if revision_case == "unchanged-repo":
        assert f"repo:{original['workspace']['repository']}" in original["required_resource_keys"]
    if revision_case == "unchanged-multirepo":
        assert "host:test-node" in original["required_resource_keys"]
        assert f"path:{tmp_path / 'secondary-repo/edit.py'}" in original["required_resource_keys"]
        assert bureau_v2._uses_declared_repo_scope_projection(
            preview["intent"]["operator_approval"]
        )
    assert amendment["workspace_preimage"]["head"] == (
        arguments["scope_amendment"]["expected_workspace_head"]
    )
    if dirty:
        assert amendment["retained_patch"]["paths"] == ["leased-component"]
        assert amendment["retained_patch"]["previous_run_id"] == run_id
        assert amendment["retained_patch"]["patch_sha256"]
    else:
        assert amendment["retained_patch"] is None
    assert store.run(run_id) == orphaned
    arguments["scope_amendment"]["expected_amendment_sha256"] = amendment["amendment_sha256"]
    with pytest.raises(StateError, match="orphan resume lease"):
        dispatcher.resume_orphaned_run(run_id, **arguments)
    assert store.run(run_id) == orphaned

    recovered_at = datetime.fromtimestamp(
        amendment["orphan_observed_at_unix"] + 30, timezone.utc,
    )
    class RecoveryClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return recovered_at.astimezone(tz) if tz else recovered_at.replace(tzinfo=None)

    monkeypatch.setattr(bureau_v2, "datetime", RecoveryClock)
    monkeypatch.setattr(bureau_v2.runtime_refresh, "utc_now", lambda: recovered_at)
    _, successor_db = coordinated_lease_database(tmp_path / "successor-db", preview["intent"])
    with sqlite3.connect(successor_db) as source:
        rows = source.execute("SELECT * FROM leases").fetchall()
    # New metadata alone must not relabel an old generation as fresh.
    with sqlite3.connect(database) as target:
        target.executemany("INSERT INTO leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        target.execute("UPDATE leases SET expires_at_unix=?",
                       (int((recovered_at + timedelta(hours=1)).timestamp()),))
    with pytest.raises(StateError, match="fresh lease generation"):
        dispatcher.resume_orphaned_run(run_id, **arguments)
    assert store.run(run_id) == orphaned
    with sqlite3.connect(database) as target:
        target.execute("UPDATE leases SET acquired_at_unix=?,updated_at_unix=?",
                       (int(recovered_at.timestamp()), int(recovered_at.timestamp())))
    if revision_case == "unchanged-published":
        guard = f"path:{orphaned['workspace_path']}"
        with sqlite3.connect(database) as target:
            live = target.execute("SELECT * FROM leases LIMIT 1").fetchone()
            target.execute(
                "INSERT INTO leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (guard, "foreign-writer", *live[2:]),
            )
        with pytest.raises(StateError, match="checkout occupied"):
            dispatcher.resume_orphaned_run(run_id, **arguments)
        assert store.run(run_id) == orphaned
        with sqlite3.connect(database) as target:
            target.execute("DELETE FROM leases WHERE resource_key=?", (guard,))
    resumed = dispatcher.resume_orphaned_run(run_id, **arguments)
    assert resumed["status"] == "resumed", resumed
    current = resumed["run"]
    assert current["state"] == "assigned"
    for field in ("run_id", "worker_id", "attempt", "workspace_path", "workspace_branch",
                  "task_sha256", "plan_sha256", "dispatch_request_id", "created_at"):
        assert current[field] == orphaned[field]
    assert current["envelope_sha256"] != orphaned["envelope_sha256"]
    assert resumed["scope_amendment"]["previous_envelope"] == prior_envelope
    assert store.claim_intent_issuance(run_id) == prior_issuance
    assert store.task_spec(orphaned["task_id"]) == prior_spec
    if dirty:
        assert retained_file.read_text() == "preserved original work\n"
        assert resumed["scope_amendment"]["retained_patch"] == amendment["retained_patch"]
    assert coordinated_claim_status(store, run_id, resource_db=database)["lease"]["status"] == (
        "active-bound"
    )
    assert store.replay_projection()["authoritative_root_sha256"]


@pytest.mark.parametrize("case", ["outside", "staged", "untracked", "patch_drift", "unbound_host"])
def test_orphan_same_scope_successor_rejects_unproven_retained_work(
    registry_factory, tmp_path, monkeypatch, case,
):
    store, dispatcher, orphaned, _, _, _, arguments = _scope_amendment_fixture(
        registry_factory, tmp_path, monkeypatch,
        revision_case=("unchanged-multirepo-unbound-host" if case == "unbound_host"
                       else "unchanged-multirepo"),
    )
    run_id = orphaned["run_id"]
    workspace = Path(orphaned["workspace_path"])
    if case == "outside":
        (workspace / "other.json").write_text("unowned change\n")
    elif case == "staged":
        (workspace / "leased-component").write_text("staged change\n")
        git_output(workspace, "add", "leased-component")
    elif case == "untracked":
        (workspace / "unexpected.txt").write_text("untracked change\n")
    elif case == "patch_drift":
        (workspace / "leased-component").write_text("approved preimage\n")
        preview = dispatcher.resume_orphaned_run(run_id, **arguments)
        arguments["scope_amendment"]["expected_amendment_sha256"] = (
            preview["amendment"]["amendment_sha256"]
        )
        (workspace / "leased-component").write_text("changed after preview\n")
    with pytest.raises(StateError, match=(
        "scope amendment preview changed" if case == "patch_drift"
        else "scope amendment forbids broad resource keys" if case == "unbound_host"
        else "retained patch"
    )):
        dispatcher.resume_orphaned_run(run_id, **arguments)
    assert store.run(run_id) == orphaned


def test_orphan_same_scope_successor_rejects_substituted_checkout_before_preview(
    registry_factory, tmp_path, monkeypatch,
):
    store, dispatcher, orphaned, original, _, _, arguments = _scope_amendment_fixture(
        registry_factory, tmp_path, monkeypatch, revision_case="unchanged-multirepo",
    )
    workspace = Path(orphaned["workspace_path"])
    repository = Path(original["workspace"]["repository"])
    retained = tmp_path / "retained-original"
    workspace.rename(retained)
    git_output(tmp_path, "clone", "--no-hardlinks", str(repository), str(workspace))
    git_output(workspace, "switch", "-c", orphaned["workspace_branch"],
               arguments["scope_amendment"]["expected_workspace_head"])
    # The stale linked-worktree registration still names the substituted path.
    assert workspace in bureau_v2._worktree_paths(repository)
    assert git_output(workspace, "rev-parse", "HEAD") == (
        arguments["scope_amendment"]["expected_workspace_head"]
    )
    (workspace / "leased-component").write_text("substituted dirty work\n")
    with pytest.raises(StateError, match="retained workspace repository identity changed"):
        dispatcher.resume_orphaned_run(orphaned["run_id"], **arguments)
    assert store.run(orphaned["run_id"]) == orphaned


def test_orphan_same_scope_successor_rejects_changed_declared_scope_digest(
    registry_factory, tmp_path, monkeypatch,
):
    store, dispatcher, orphaned, original, _, _, arguments = _scope_amendment_fixture(
        registry_factory, tmp_path, monkeypatch, revision_case="unchanged-multirepo",
    )
    assess = bureau_v2._task_open_pr_scope_assessment

    def changed_scope(*args, **kwargs):
        result = assess(*args, **kwargs)
        scope = result["requested_scopes"]["repo.secondary"]
        assert scope["paths"] == original["operator_approval"]["open_pr_nonconflict"][
            "requested_scopes"
        ]["repo.secondary"]["paths"]
        scope["scope_sha256"] = "0" * 64
        material = {key: value for key, value in result.items() if key != "assessment_sha256"}
        result["assessment_sha256"] = bureau_v2.legacy.sha256_json(material)
        return result

    monkeypatch.setattr(bureau_v2, "_task_open_pr_scope_assessment", changed_scope)
    with pytest.raises(StateError, match="original repository scope differs"):
        dispatcher.resume_orphaned_run(orphaned["run_id"], **arguments)
    assert store.run(orphaned["run_id"]) == orphaned


def test_orphan_same_scope_successor_preserves_bound_baseline_identity(
    registry_factory, tmp_path, monkeypatch,
):
    store, dispatcher, orphaned, original, _, _, arguments = _scope_amendment_fixture(
        registry_factory, tmp_path, monkeypatch,
        revision_case="unchanged-multirepo-bound-baseline",
    )
    identity = original["operator_approval"]["current_baseline_identity_sha256"]
    preview = dispatcher.resume_orphaned_run(orphaned["run_id"], **arguments)
    assert preview["intent"]["operator_approval"]["current_baseline_identity_sha256"] == identity
    git_output(Path(original["workspace"]["repository"]), "remote", "set-url", "origin",
               str(tmp_path / "substituted-origin"))
    with pytest.raises(StateError, match="original baseline identity changed"):
        dispatcher.resume_orphaned_run(orphaned["run_id"], **arguments)
    assert store.run(orphaned["run_id"]) == orphaned


def test_orphan_same_scope_successor_requires_authentic_expiry_event(
    registry_factory, tmp_path, monkeypatch
):
    store, dispatcher, orphaned, _intent, _database, _key, arguments = (
        _scope_amendment_fixture(
            registry_factory, tmp_path, monkeypatch, revision_case="unchanged",
        )
    )
    with store.immediate() as connection:
        connection.execute(
            "UPDATE events SET payload_json=? WHERE run_id=? AND event_type='run-orphaned'",
            (json.dumps({"source": "manual"}), orphaned["run_id"]),
        )
    with pytest.raises(StateError, match="proven original lease expiry"):
        dispatcher.resume_orphaned_run(orphaned["run_id"], **arguments)
    assert store.run(orphaned["run_id"]) == orphaned


def test_orphan_resume_honors_runtime_drift_gate_before_effect(
    registry_factory, tmp_path, monkeypatch
):
    store, dispatcher, _intent, database, orphaned = orphaned_coordinated_run(
        registry_factory, tmp_path, monkeypatch
    )
    dispatcher.enforce_runtime_gate = True
    monkeypatch.setattr(
        dispatcher,
        "_runtime_execution_truth",
        lambda: {"execution_blocked": True, "status": "blocked-for-test"},
    )

    result = dispatcher.resume_orphaned_run(
        orphaned["run_id"],
        worker_id=orphaned["worker_id"],
        expected_updated_at=orphaned["updated_at"],
        expected_task_sha256=orphaned["task_sha256"],
        expected_plan_sha256=orphaned["plan_sha256"],
        expected_envelope_sha256=orphaned["envelope_sha256"],
        resource_db=database,
    )

    assert result["status"] == "runtime-drift-blocked"
    assert result["command"] == "orphan-resume"
    unchanged = store.run(orphaned["run_id"])
    assert unchanged["state"] == "orphaned"
    assert unchanged["reservations"] == []


def test_coordinated_claim_intent_records_issuance_and_requires_approval(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    with pytest.raises(NoEligibleTask, match="review-before-effect"):
        dispatcher.claim_intent(
            "operator",
            ("repository",),
            task_id=task_id,
            approved=False,
        )
    assert store.list_runs() == []
    result = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        base_dir=tmp_path / "worktrees",
        approved=True,
        approval_source="test explicit approval",
    )
    assert result["status"] == "claim-intent"
    assert result["ready_supply"]["lease_required"] is True
    assert result["intent"]["operator_approval"]["task_id"] == task_id
    handoff = result["claim_commit_handoff"]
    assert handoff["claim_intent_sha256"] == result["intent"]["intent_sha256"]
    assert handoff["run_id"] == result["intent"]["run_id"]
    assert handoff["task_id"] == task_id
    assert handoff["commit_operation"] == "claim-commit"
    assert handoff["lease_binding_required"] is True
    assert handoff["lease_owner_id"] == result["intent"]["lease_owner_id"]
    assert handoff["required_resource_keys"] == result["intent"]["required_resource_keys"]
    assert handoff["required_lease_metadata"] == {
        "task_id": task_id,
        "run_id": result["intent"]["run_id"],
        "claim_intent_sha256": result["intent"]["intent_sha256"],
    }
    assert handoff["minimum_remaining_seconds"] == 60
    assert store.list_runs() == []
    issuance = store.claim_intent_issuance(result["intent"]["run_id"])
    assert issuance["intent_sha256"] == result["intent"]["intent_sha256"]
    assert issuance["worker_id"] == "operator"
    assert issuance["reviewer"] == "operator"
    assert issuance["action_class"] == "repository_mutation"
    assert issuance["approval_level"] == "operator"
    with store.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM workers").fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM events WHERE event_type=?",
            (bureau_v2.COORDINATED_CLAIM_ISSUED_EVENT,),
        ).fetchone()[0] == 1



def test_coordinated_claim_intent_idempotency_and_unknown_outcome_readback(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    monkeypatch.setattr(
        bureau_v2,
        "_coordinated_grabowski_resource_keys",
        lambda _resources, _task, _open_pr_scope: set(),
    )

    first = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        approved=True,
        approval_source="t005 idempotency",
        idempotency_key="t005:claim:one",
    )
    replay = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        approved=True,
        approval_source="t005 idempotency",
        idempotency_key="t005:claim:one",
    )

    assert first["idempotent_replay"] is False
    assert replay["idempotent_replay"] is True
    assert replay["intent"] == first["intent"]
    contract = first["mutation_contract"]
    assert contract["idempotency_key"] == "t005:claim:one"
    assert contract["expected_task_state"] == "ready"
    assert contract["attempt"] == 1
    assert first["claim_commit_handoff"]["mutation_contract"] == contract
    assert first["claim_commit_handoff"]["claim_intent_readback"] == {
        "operation": "claim-intent-readback",
        "idempotency_key": "t005:claim:one",
    }
    with store.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM events WHERE event_type=?",
            (bureau_v2.COORDINATED_CLAIM_ISSUED_EVENT,),
        ).fetchone()[0] == 1

    readback = bureau_v2.coordinated_claim_intent_readback(
        store, "t005:claim:one"
    )
    assert readback["status"] == "issued-uncommitted"
    assert readback["intent"] == first["intent"]
    assert readback["mutation_contract"] == contract
    assert readback["next_action"] == "claim-commit"
    assert store.list_runs() == []

    claimed = dispatcher.commit_claim_intent(first["intent"], None)
    assert claimed["status"] == "claimed"
    observed = bureau_v2.coordinated_claim_intent_readback(
        store, "t005:claim:one"
    )
    assert observed["status"] == "run-observed"
    assert observed["run"]["run_id"] == first["intent"]["run_id"]
    assert observed["next_action"] == "claim-coordination-status"


def test_coordinated_claim_idempotency_key_rejects_different_request(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)

    dispatcher.claim_intent(
        "operator-a",
        ("repository",),
        task_id=task_id,
        approved=True,
        approval_source="t005 key binding",
        idempotency_key="t005:shared-key",
    )
    with pytest.raises(StateError, match="idempotency key is bound to another mutation"):
        dispatcher.claim_intent(
            "operator-b",
            ("repository",),
            task_id=task_id,
            approved=True,
            approval_source="t005 key binding",
            idempotency_key="t005:shared-key",
        )
    assert store.list_runs() == []


def test_coordinated_claim_commit_rejects_task_spec_revision_cas_drift(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    registry, store, _dispatcher = setup(root, tmp_path, monkeypatch)
    store.import_registry_task_specs(registry)
    dispatcher = Dispatcher(registry, store)
    fixed_runtime_truth = {
        "schema_version": 1,
        "execution_blocked": False,
        "status": "clear",
    }
    monkeypatch.setattr(dispatcher, "_runtime_execution_truth", lambda: fixed_runtime_truth)
    monkeypatch.setattr(
        bureau_v2,
        "_coordinated_grabowski_resource_keys",
        lambda _resources, _task, _open_pr_scope: set(),
    )

    result = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        approved=True,
        idempotency_key="t005:revision-cas",
    )
    contract = result["mutation_contract"]
    assert contract["expected_task_revision"] == 1
    current = store.task_spec(task_id)
    changed = json.loads(json.dumps(current["spec"]))
    changed["title"] = "concurrent TaskSpec revision"
    store.put_task_spec(
        changed,
        idempotency_key="t005:concurrent-spec-change",
        expected_revision=1,
        source="test concurrent mutation",
    )

    with pytest.raises(StateError, match="stale TaskSpec revision CAS"):
        dispatcher.commit_claim_intent(result["intent"], None)
    assert store.list_runs() == []
    with store.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM workers").fetchone()[0] == 0


def test_coordinated_claim_commit_rejects_prior_state_cas_drift(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    fixed_runtime_truth = {
        "schema_version": 1,
        "execution_blocked": False,
        "status": "clear",
    }
    monkeypatch.setattr(dispatcher, "_runtime_execution_truth", lambda: fixed_runtime_truth)
    monkeypatch.setattr(
        bureau_v2,
        "_coordinated_grabowski_resource_keys",
        lambda _resources, _task, _open_pr_scope: set(),
    )

    result = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        approved=True,
        idempotency_key="t005:state-cas",
    )
    task = registry.tasks[task_id]
    with store.immediate() as connection:
        connection.execute(
            "INSERT INTO task_status("
            "task_id,task_sha256,plan_sha256,state,receipt_sha256,updated_at"
            ") VALUES(?,?,?,?,NULL,?)",
            (
                task_id,
                task.sha256,
                plan_sha256(registry, task.initiative),
                "planned",
                bureau_v2.legacy.utc_now(),
            ),
        )

    with pytest.raises(StateError, match="stale prior-state CAS"):
        dispatcher.commit_claim_intent(result["intent"], None)
    assert store.list_runs() == []


def test_coordinated_claim_parallel_same_task_cas_and_disjoint_tasks_continue(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="read")
    for task_path in sorted((root / "registry/tasks").glob("*.json")):
        task = json.loads(task_path.read_text())
        task["execution"]["policy"] = "review-before-effect"
        task["execution"]["grabowski_resources"] = []
        task_path.write_text(json.dumps(task))
    init_clean_origin_main(root)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    monkeypatch.setattr(
        bureau_v2,
        "_coordinated_grabowski_resource_keys",
        lambda _resources, _task, _open_pr_scope: set(),
    )
    first_id, second_id = sorted(registry.tasks)

    same_a = dispatcher.claim_intent(
        "worker-a",
        ("repository",),
        task_id=first_id,
        approved=True,
        idempotency_key="t005:same:a",
    )
    same_b = dispatcher.claim_intent(
        "worker-b",
        ("repository",),
        task_id=first_id,
        approved=True,
        idempotency_key="t005:same:b",
    )
    disjoint = dispatcher.claim_intent(
        "worker-c",
        ("repository",),
        task_id=second_id,
        approved=True,
        idempotency_key="t005:disjoint:c",
    )

    dispatcher.commit_claim_intent(same_a["intent"], None)
    with pytest.raises(StateError, match="stale attempt CAS"):
        dispatcher.commit_claim_intent(same_b["intent"], None)
    second_claim = dispatcher.commit_claim_intent(disjoint["intent"], None)

    active = [run for run in store.list_runs() if run["state"] == "assigned"]
    assert {run["task_id"] for run in active} == {first_id, second_id}
    assert second_claim["run"]["task_id"] == second_id

def test_coordinated_claim_supports_path_leased_worktree_without_broad_claim(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["claims"] = []
    task["execution"]["policy"] = "review-before-effect"
    task["execution"]["workspace_isolation"] = "worktree"
    task["execution"]["grabowski_resources"] = [
        f"path:{root / 'leased-component'}"
    ]
    task_path.write_text(json.dumps(task))
    init_clean_origin_main(root)

    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    intent_result = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task["id"],
        base_dir=tmp_path / "worktrees",
        approved=True,
        approval_source="test exact path-leased worktree",
    )

    assert intent_result["ready_supply"]["workspace_planned"] is True
    assert intent_result["intent"]["required_resource_keys"] == [
        f"path:{root / 'leased-component'}"
    ]
    binding, database = coordinated_lease_database(
        tmp_path, intent_result["intent"]
    )
    claimed = dispatcher.commit_claim_intent(
        intent_result["intent"], binding, resource_db=database
    )
    workspace = bureau_v2.create_workspace(
        registry, store, claimed["run"]["run_id"], tmp_path / "worktrees"
    )
    assert Path(workspace["workspace_path"]).is_dir()
    assert workspace["workspace_branch"].startswith("bureau/")


def test_path_leased_worktree_rejects_broad_repository_resource(
    registry_factory
):
    root = registry_factory(1, mode="write")
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["claims"] = []
    task["execution"]["workspace_isolation"] = "worktree"
    task["execution"]["grabowski_resources"] = [f"repo:{root}"]
    task_path.write_text(json.dumps(task))

    with pytest.raises(
        ValidationError,
        match="path-leased worktree needs exact path resources without broad repo resources",
    ):
        Registry.load(root)


def test_coordinated_claim_intent_uses_origin_main_when_source_head_is_stale(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    stale_head = git_output(root, "rev-parse", "HEAD")
    (root / "fresh-origin-main.txt").write_text("fresh\n")
    git_output(root, "add", "fresh-origin-main.txt")
    git_output(root, "commit", "-m", "advance origin main")
    origin_main = git_output(root, "rev-parse", "HEAD")
    git_output(root, "update-ref", "refs/remotes/origin/main", origin_main)
    git_output(root, "checkout", "--detach", stale_head)
    (root / "dirty-local-only.txt").write_text("dirty\n")

    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)
    result = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        base_dir=tmp_path / "worktrees",
        approved=True,
        approval_source="test clean origin main baseline",
    )

    workspace = result["intent"]["workspace"]
    assert workspace["source_head_at_intent"] == stale_head
    assert workspace["baseline_commit"] == origin_main


def test_coordinated_claim_binds_approval_to_selected_candidate(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    first_path = root / "registry/tasks/BUR-TEST-001-T001.json"
    first = json.loads(first_path.read_text())
    first["execution"]["policy"] = "review-before-effect"
    first["required_capabilities"] = ["repository", "shell"]
    first_path.write_text(json.dumps(first))
    init_clean_origin_main(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)

    result = dispatcher.claim_intent(
        "operator",
        ("repository",),
        approved=True,
        approval_source="test selected candidate approval",
    )

    intent = result["intent"]
    assert intent["task_id"] == "BUR-TEST-001-T002"
    assert intent["operator_approval"]["task_id"] == "BUR-TEST-001-T002"
    assert intent["operator_approval"]["scope"] == ["repository_mutation"]
    issuance = store.claim_intent_issuance(intent["run_id"])
    assert issuance["task_id"] == "BUR-TEST-001-T002"
    assert issuance["approval_sha256"] == bureau_v2.legacy.sha256_json(
        intent["operator_approval"]
    )




def test_coordinated_runtime_claim_accepts_operator_approval(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    declare_runtime_mutation(root, task_id)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)

    result = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        approved=True,
        approval_source="test operator approval",
    )
    intent = result["intent"]
    approval_record = intent["operator_approval"]
    assert approval_record["level"] == "operator"
    assert approval_record["scope"] == ["runtime_mutation"]
    assert approval_record["reference"] == intent["run_id"]
    assert approval_record["task_id"] == task_id
    assert store.list_runs() == []



def test_coordinated_runtime_claim_preserves_declared_break_glass_requirement(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    declare_runtime_mutation(root, task_id)
    task_path = root / "registry" / "tasks" / f"{task_id}.json"
    task = json.loads(task_path.read_text())
    task["execution"]["approval"]["required_level"] = "break_glass"
    task_path.write_text(json.dumps(task))
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)

    with pytest.raises(StateError, match="not accepted for required break_glass"):
        dispatcher.claim_intent(
            "operator",
            ("repository",),
            task_id=task_id,
            approved=True,
            approval_source="test operator approval",
        )

    assert store.list_runs() == []

    intent = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        break_glass=True,
        approval_source="test compatibility break glass",
    )["intent"]
    assert intent["operator_approval"]["level"] == "break_glass"
    assert store.list_runs() == []


def test_coordinated_runtime_claim_rejects_missing_approval(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    declare_runtime_mutation(root, task_id)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)

    with pytest.raises(NoEligibleTask, match="review-before-effect"):
        dispatcher.claim_intent(
            "operator",
            ("repository",),
            task_id=task_id,
            approved=False,
        )

    assert store.list_runs() == []


def test_claim_intent_hard_blocker_precedes_operator_approval(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    declare_runtime_mutation(root, task_id)
    task_path = root / "registry" / "tasks" / f"{task_id}.json"
    preliminary = Registry.load(root)
    task = json.loads(task_path.read_text())
    task["state"] = "verified"
    task["metadata"] = {
        "verification": {
            "task_sha256": task_revision_sha256(task),
            "plan_sha256": plan_sha256(preliminary, task["initiative"]),
        }
    }
    task_path.write_text(json.dumps(task))
    remove_from_queue(root, task_id)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)

    with pytest.raises(NoEligibleTask, match="state is verified"):
        dispatcher.claim_intent(
            "operator",
            ("repository",),
            approved=True,
            approval_source="test operator approval",
        )

    assert store.list_runs() == []


def test_claim_intent_cli_json_accepts_operator_runtime_approval(
    registry_factory, tmp_path, capsys
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    declare_runtime_mutation(root, task_id)
    init_clean_origin_main(root)
    state_db = tmp_path / "claim-intent.sqlite3"

    exit_code = bureau_cli.main(
        [
            "--root",
            str(root),
            "--state-db",
            str(state_db),
            "--json",
            "--json-envelope",
            "claim-intent",
            "--worker",
            "operator",
            "--capability",
            "repository",
            "--task-id",
            task_id,
            "--approve",
            "--approval-source",
            "test operator approval",
        ]
    )

    streams = capsys.readouterr()
    envelope = json.loads(streams.out)
    result = envelope["result"]
    assert exit_code == 0
    assert streams.err == ""
    assert envelope["runtime_identity"]["registry"]["root"] == str(root)
    assert result["status"] == "claim-intent"
    approval_record = result["intent"]["operator_approval"]
    assert approval_record["level"] == "operator"
    assert approval_record["scope"] == ["runtime_mutation"]
    assert approval_record["task_id"] == task_id
    assert StateStore(state_db).list_runs() == []

def test_claim_intent_cli_json_envelopes_lower_level_approval_rejection(
    registry_factory, tmp_path, capsys
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    task_path = root / "registry" / "tasks" / f"{task_id}.json"
    task = json.loads(task_path.read_text())
    task["execution"]["approval"] = {
        "action_class": "queue_mutation",
        "required_level": "reviewed_plan",
        "note": "test-only lower-level approval refusal",
    }
    task_path.write_text(json.dumps(task))
    init_clean_origin_main(root)
    state_db = tmp_path / "claim-intent-rejection.sqlite3"

    exit_code = bureau_cli.main(
        [
            "--root",
            str(root),
            "--state-db",
            str(state_db),
            "--json",
            "--json-envelope",
            "claim-intent",
            "--worker",
            "operator",
            "--capability",
            "repository",
            "--task-id",
            task_id,
            "--approve",
            "--approval-source",
            "test operator approval",
        ]
    )

    streams = capsys.readouterr()
    envelope = json.loads(streams.out)
    failure = envelope["result"]
    assert exit_code == 2
    assert streams.err == ""
    assert failure["kind"] == "bureau_approval_required"
    assert failure["status"] == "approval-required"
    assert failure["code"] == "approval-required"
    assert failure["effect_started"] is False
    assert failure["ambiguity"] is False
    assert failure["retryable"] is False
    assert failure["required_readback"] == []
    assert failure["approval"]["action_classes"] == ["queue_mutation"]
    assert failure["approval"]["required_level"] == "reviewed_plan"
    assert failure["approval"]["evidence"]["level"] == "operator"
    assert StateStore(state_db).list_runs() == []


def test_coordinated_runtime_claim_accepts_explicit_break_glass_compatibility(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    declare_runtime_mutation(root, task_id)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)

    intent = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        break_glass=True,
        approval_source="test explicit break glass",
    )["intent"]

    approval = intent["operator_approval"]
    assert approval["level"] == "break_glass"
    assert approval["scope"] == ["runtime_mutation"]
    assert approval["reference"] == intent["run_id"]
    assert approval["task_id"] == task_id

    binding, database = coordinated_lease_database(tmp_path / "leases", intent)
    claimed = dispatcher.commit_claim_intent(intent, binding, resource_db=database)

    decision = claimed["envelope"]["operator_approval"]
    assert decision["action_class"] == "runtime_mutation"
    assert decision["required_level"] == "operator"
    assert decision["allowed"] is True
    assert decision["evidence"]["level"] == "break_glass"
    assert registry.tasks[task_id].state == "ready"
    assert store.run(intent["run_id"])["state"] == "assigned"


def test_coordinated_runtime_claim_rejects_rehashed_approval_downgrade(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    declare_runtime_mutation(root, task_id)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)

    intent = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        break_glass=True,
    )["intent"]
    intent["operator_approval"]["level"] = "operator"
    intent["intent_sha256"] = bureau_v2.coordinated_claim_intent_sha256(intent)
    binding, database = coordinated_lease_database(tmp_path / "leases", intent)

    with pytest.raises(StateError, match="intent differs from issued identity"):
        dispatcher.commit_claim_intent(intent, binding, resource_db=database)

    assert store.list_runs() == []

def test_coordinated_runtime_claim_rejects_rehashed_scope_widening(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    declare_runtime_mutation(root, task_id)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)

    intent = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        break_glass=True,
    )["intent"]
    intent["operator_approval"]["scope"] = []
    intent["intent_sha256"] = bureau_v2.coordinated_claim_intent_sha256(intent)
    binding, database = coordinated_lease_database(tmp_path / "leases", intent)

    with pytest.raises(StateError, match="intent differs from issued identity"):
        dispatcher.commit_claim_intent(intent, binding, resource_db=database)

    assert store.list_runs() == []


def test_coordinated_runtime_claim_rejects_rehashed_reviewer_drift(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    declare_runtime_mutation(root, task_id)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)

    intent = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        break_glass=True,
    )["intent"]
    intent["operator_approval"]["reviewer"] = "other-worker"
    intent["intent_sha256"] = bureau_v2.coordinated_claim_intent_sha256(intent)
    binding, database = coordinated_lease_database(tmp_path / "leases", intent)

    with pytest.raises(StateError, match="intent differs from issued identity"):
        dispatcher.commit_claim_intent(intent, binding, resource_db=database)

    assert store.list_runs() == []


def test_coordinated_runtime_claim_rejects_worker_and_reviewer_transfer(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    declare_runtime_mutation(root, task_id)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)

    intent = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        break_glass=True,
    )["intent"]
    intent["worker_id"] = "other-worker"
    intent["operator_approval"]["reviewer"] = "other-worker"
    intent["intent_sha256"] = bureau_v2.coordinated_claim_intent_sha256(intent)
    binding, database = coordinated_lease_database(tmp_path / "leases", intent)

    with pytest.raises(StateError, match="intent differs from issued identity"):
        dispatcher.commit_claim_intent(intent, binding, resource_db=database)

    assert store.list_runs() == []


def test_coordinated_read_observation_keeps_logical_reservations_without_repo_lease(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2)
    resource_path = root / "registry/resources/1.json"
    resource = json.loads(resource_path.read_text())
    assert resource["id"] == "repo"
    resource["grabowski_key"] = f"repo:{root}"
    resource_path.write_text(json.dumps(resource))
    for path in (root / "registry/tasks").glob("*.json"):
        spec = json.loads(path.read_text())
        spec["claims"] = [{"resource": "repo", "mode": "read", "isolation": "none"}]
        path.write_text(json.dumps(spec))

    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    for index, task_id in enumerate(sorted(registry.tasks)):
        task = registry.tasks[task_id]
        # Legacy/explicit dispatch projection is unchanged.
        assert bureau_v2.grabowski_resource_keys_for_task(registry.resources, task) == {
            f"repo:{root}"
        }
        result = dispatcher.claim_intent(
            f"reader-{index}", ("repository",), task_id=task_id
        )
        intent = result["intent"]
        assert intent["required_resource_keys"] == []
        assert intent["workspace"] is None
        assert result["claim_commit_handoff"]["lease_binding_required"] is False
        claimed = dispatcher.commit_claim_intent(intent, None)
        handoff = bureau_v2.grabowski_handoff(registry, store, claimed["run"]["run_id"])
        assert handoff["resource_keys"] == []

    with store.connect() as connection:
        reservations = store.reservations(connection)
    assert len(reservations) == 2
    assert all(item.resource == "repo" and item.mode == "read" for item in reservations)
    assert not legacy.claim_conflicts(
        legacy.Claim("repo", "read"), reservations, registry.resources
    )
    assert legacy.claim_conflicts(legacy.Claim("repo", "write"), reservations, registry.resources)


@pytest.mark.parametrize(
    "mode,policy,claim_mode,isolation,extra_execution,expected_repo",
    [
        ("interactive-agent", "autonomous", "read", "none", {}, False),
        ("interactive-agent", "autonomous", "read", "none",
         {"grabowski_resources": ["repo:/tmp/repo"]}, True),
        ("interactive-agent", "autonomous", "read", "worktree", {}, True),
        ("interactive-agent", "autonomous", "read", "none",
         {"workspace_isolation": "worktree"}, True),
        ("interactive-agent", "autonomous", "write", "none", {}, True),
        ("interactive-agent", "autonomous", "exclusive", "none", {}, True),
        ("interactive-agent", "review-before-effect", "read", "none", {}, True),
        ("interactive-agent", "autonomous", "read", "none",
         {"approval": {"action_class": "runtime_mutation"}}, True),
        ("grabowski-task", "autonomous", "read", "none", {"argv": ["/usr/bin/true"]}, True),
        ("grabowski-operation", "autonomous", "read", "none", {"operation": "observe"}, True),
    ],
)
def test_coordinated_read_observation_only_omits_implicit_repo_keys(
    mode, policy, claim_mode, isolation, extra_execution, expected_repo
):
    execution = {
        "mode": mode,
        "policy": policy,
        "grabowski_resources": ["path:/tmp/repo/snapshot"],
        **extra_execution,
    }
    claims = (
        legacy.Claim("repo", claim_mode, isolation=isolation),
        legacy.Claim("component", "read"),
        legacy.Claim("repo.shared", "read"),
        legacy.Claim("component.shared", "read"),
    )
    raw = {"id": "READ-TEST", "execution": execution, "claims": [c.as_dict() for c in claims]}
    task = legacy.Task(
        id="READ-TEST", initiative="TEST", title="Read scope", state="ready",
        depends_on=(), capabilities=(), lane="now", rank=1, execution=execution,
        claims=claims, acceptance=(), raw=raw, sha256="0" * 64,
    )
    resources = {
        "repo": legacy.Resource("repo", "git-repository", None, None,
                                "/tmp/repo", None, "repo:/tmp/repo"),
        "component": legacy.Resource("component", "component", "repo", None,
                                     None, None, "path:/tmp/component"),
        "repo.shared": legacy.Resource("repo.shared", "git-repository", None, None,
                                       "/tmp/shared", None, "repo:/tmp/shared"),
        # A different claim may still need the same concrete key.
        "component.shared": legacy.Resource("component.shared", "component", "repo.shared",
                                            None, None, None, "repo:/tmp/shared"),
    }
    keys = bureau_v2._coordinated_grabowski_resource_keys(resources, task, {})
    expected = set(execution["grabowski_resources"]) | {
        "path:/tmp/component", "repo:/tmp/shared"
    }
    if expected_repo:
        expected.add("repo:/tmp/repo")
    assert keys == expected


def test_coordinated_claim_handoff_does_not_require_absent_lease(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    monkeypatch.setattr(
        bureau_v2,
        "_coordinated_grabowski_resource_keys",
        lambda _resources, _task, _open_pr_scope: set(),
    )

    result = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        approved=True,
    )

    assert result["ready_supply"]["lease_required"] is False
    assert result["intent"]["required_resource_keys"] == []
    handoff = result["claim_commit_handoff"]
    assert handoff["lease_binding_required"] is False
    assert handoff["required_resource_keys"] == []
    assert handoff["required_lease_metadata"] is None
    assert handoff["minimum_remaining_seconds"] is None
    assert store.list_runs() == []


def test_coordinated_claim_commit_binds_live_lease_and_terminal_release(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    intent = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        base_dir=tmp_path / "worktrees",
        approved=True,
    )["intent"]
    binding, database = coordinated_lease_database(tmp_path / "leases", intent)
    claimed = dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    assert claimed["status"] == "claimed"
    assert claimed["run"]["run_id"] == intent["run_id"]
    assert claimed["envelope"]["claim_intent"]["intent_sha256"] == intent["intent_sha256"]
    assert claimed["envelope"]["lease_binding"]["owner_id"] == intent["lease_owner_id"]
    assert claimed["envelope"]["lease_binding"]["resource_lease_contract_version"] == "1"
    historical_envelope = json.loads(json.dumps(claimed["envelope"]))
    historical_envelope["lease_binding"].pop("resource_lease_contract_version")
    historical_envelope["lease_binding"]["lease_binding_sha256"] = "0" * 64
    registry.schemas.validate(
        "execution-envelope", historical_envelope, "historical-v1-envelope"
    )
    active = coordinated_claim_status(store, intent["run_id"], resource_db=database)
    assert active["lease"]["status"] == "active-bound"
    terminal = fail_run(store, intent["run_id"], "test close")
    assert terminal["lease_release"]["required"] is True
    after = coordinated_claim_status(store, intent["run_id"], resource_db=database)
    assert after["lease"]["status"] == "terminal-release-pending"
    assert store.run(intent["run_id"])["reservations"] == []
    assert registry.tasks[task_id].state == "ready"

    connection = sqlite3.connect(database)
    connection.execute("DELETE FROM leases")
    connection.commit()
    connection.close()
    released = coordinated_claim_status(store, intent["run_id"], resource_db=database)
    assert released["lease"]["status"] == "terminal-released-or-expired"
    assert released["lease"]["error"]["code"] == "lease-resources-missing"
    assert "resources" not in released["lease"]


@pytest.mark.parametrize(
    ("state", "external_id", "journal", "blocked"),
    [
        ("succeeded", "heimgewebe/example#7", "legacy", False),
        ("succeeded", "heimgewebe/example#7@" + "a" * 40, "legacy", False),
        ("verifying", "heimgewebe/example#7", "legacy", True),
        ("running", "heimgewebe/example#7", "legacy", True),
        ("succeeded", "github-pr:heimgewebe/example#7@" + "a" * 40, "legacy", True),
        ("succeeded", "heimgewebe/example#7", "writer_retired", True),
        ("succeeded", "heimgewebe/example#7", "publication", True),
        ("succeeded", "heimgewebe/example#7", "retirement_sha256", True),
        ("succeeded", "heimgewebe/example#7", "missing", True),
        ("succeeded", "heimgewebe/example#7", "mismatch", True),
        ("succeeded", "heimgewebe/example#7", "malformed", True),
        ("succeeded", "heimgewebe/example#7", "duplicate", True),
    ],
)
def test_schema6_pr_binding_compatibility(tmp_path, state, external_id, journal, blocked):
    store = StateStore(tmp_path / "bureau.sqlite3")
    now = legacy.utc_now()
    # Historical generic PR bindings predate native writer retirement.
    # Seed only this isolated fixture; opening it must never rewrite the run.
    with store.immediate() as connection:
        connection.execute(
            "INSERT INTO workers(worker_id,kind,capabilities_json,heartbeat_at) "
            "VALUES (?,?,?,?)",
            ("legacy-worker", "interactive-agent", "[]", now),
        )
        connection.execute(
            "INSERT INTO runs(run_id,task_id,worker_id,attempt,state,task_sha256,"
            "envelope_json,envelope_sha256,external_system,external_id,"
            "created_at,updated_at,heartbeat_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("legacy-run", "LEGACY-TASK", "legacy-worker", 1, state, "a" * 64,
             "{}", "b" * 64, "github-pr", external_id, now, now, now),
        )
        binding = {"system": "github-pr", "external_id": external_id}
        if journal in {"writer_retired", "publication", "retirement_sha256"}:
            binding[journal] = True
        elif journal == "mismatch":
            binding["external_id"] = "heimgewebe/other#8"
        raw = "{" if journal == "malformed" else json.dumps(binding)
        if journal != "missing":
            for _ in range(2 if journal == "duplicate" else 1):
                connection.execute(
                    "INSERT INTO events(run_id,event_type,payload_json,created_at) "
                    "VALUES (?,?,?,?)",
                    ("legacy-run", "external-bound", raw, now),
                )

    def snapshot():
        with store.connect() as connection:
            return (
                connection.execute("PRAGMA user_version").fetchone()[0],
                [tuple(row) for row in connection.execute("SELECT * FROM runs")],
                [tuple(row) for row in connection.execute("SELECT * FROM events")],
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='trigger' "
                    "AND name='bureau_pr_verification_state_fence_v1'"
                ).fetchone(),
            )

    before = snapshot()
    assert before[0] == 6 and before[3] is None
    if blocked:
        with pytest.raises(
            RuntimeError, match="PR verification run exists without its schema fence"
        ):
            StateStore(store.path)
    else:
        StateStore(store.path)
    assert snapshot() == before


def _pr_handoff_fixture(
    registry_factory, tmp_path, monkeypatch, *, task_count=1, max_active=20,
):
    from bureau import github_observer

    root = registry_factory(task_count, mode="write", max_active=max_active)
    task_id = prepare_coordinated_registry(root)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    intent = dispatcher.claim_intent(
        "operator", ("repository",), task_id=task_id,
        base_dir=tmp_path / "worktrees", approved=True,
    )["intent"]
    binding, database = coordinated_lease_database(tmp_path / "leases", intent)
    dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    run = bureau_v2.create_workspace(
        registry, store, intent["run_id"], tmp_path / "worktrees"
    )
    head = git_output(Path(run["workspace_path"]), "rev-parse", "HEAD")
    repository = "heimgewebe/example"
    monkeypatch.setattr(bureau_v2, "_github_repository_for_path", lambda path: repository)
    pr = {
        "number": 7,
        "state": "open",
        "draft": False,
        "merged": False,
        "merged_at": None,
        "head": {
            "ref": run["workspace_branch"], "sha": head,
            "repo": {"full_name": repository},
        },
        "base": {"ref": "main", "repo": {"full_name": repository}},
        "body": f"Bureau-Run: {run['run_id']}\\nBureau-Task: {task_id}",
    }
    monkeypatch.setattr(github_observer, "_workspace_github_api_json", lambda *a, **k: pr)
    return registry, store, dispatcher, run, intent, database, head, pr


def _native_pr_release_fixture(intent):
    # Isolated native coordinator receipt fixture, not production release authority.
    return {
        "run_id": intent["run_id"],
        "owner_id": intent["lease_owner_id"],
        "resource_keys": intent["required_resource_keys"],
        "claim_intent_sha256": intent["intent_sha256"],
        "release_confirmed": True,
    }


def test_pr_verification_handoff_preserves_run(registry_factory, tmp_path, monkeypatch):
    registry, store, dispatcher, run, intent, database, head, _ = _pr_handoff_fixture(
        registry_factory, tmp_path, monkeypatch
    )
    run_id = run["run_id"]
    retirement_checks = []

    def retired(current, envelope):
        assert current["run_id"] == run_id
        assert envelope["claim_intent"]["intent_sha256"] == intent["intent_sha256"]
        retirement_checks.append(run_id)

    def handoff():
        return bureau_v2._record_pr_verification_handoff(
            registry, store, run_id, 7, head,
            verify_writer_retired=retired, resource_db=database,
        )

    result = handoff()
    assert result["status"] == "recorded"
    after = result["run"]
    assert after["state"] == "verifying"
    assert after["external_system"] == "github-pr"
    assert after["external_state"] == "running"
    assert after["reservations"] == run["reservations"]
    assert result["release_confirmed"] is False
    pending = coordinated_claim_status(store, run_id, resource_db=database)
    assert pending["release"]["writer_retired"] is True
    assert pending["release"]["confirmed"] is False
    assert pending["lease"]["status"] == "pr-handoff-release-pending"
    assert pending["blocking"] is False
    assert handoff()["status"] == "already-recorded"

    def confirm():
        return bureau_v2._confirm_pr_handoff_owner_release(
            store, run_id, resource_db=database,
            verify_native_release=lambda *_: _native_pr_release_fixture(intent),
        )

    with pytest.raises(StateError, match="original owner still has resource rows"):
        confirm()
    assert store.run(run_id)["reservations"] == run["reservations"]
    # Isolated fixture only: model a completed native CAS release, not expiry.
    with sqlite3.connect(database) as connection:
        connection.execute("DELETE FROM leases WHERE owner_id=?", (intent["lease_owner_id"],))
    missing_readback = coordinated_claim_status(store, run_id, resource_db=database)
    assert missing_readback["lease"]["status"] == "pr-handoff-release-pending"
    assert missing_readback["release"]["confirmed"] is False
    with pytest.raises(StateError, match="native release receipt mismatch"):
        bureau_v2._confirm_pr_handoff_owner_release(
            store, run_id, resource_db=database,
            verify_native_release=lambda *_: {
                **_native_pr_release_fixture(intent), "owner_id": "foreign-owner",
            },
        )
    assert confirm()["status"] == "confirmed"
    confirmed = coordinated_claim_status(store, run_id, resource_db=database)
    assert confirmed["lease"]["status"] == "pr-handoff-release-confirmed"
    assert confirmed["release"]["confirmed"] is True
    assert confirmed["blocking"] is False
    after = store.run(run_id)
    assert after["reservations"] == []
    assert confirm()["status"] == "already-confirmed"
    for key in ("run_id", "worker_id", "attempt", "task_sha256", "plan_sha256",
                "envelope_sha256"):
        assert after[key] == run[key]
    with store.connect() as connection:
        assert connection.execute(
            "SELECT 1 FROM task_status WHERE task_id=?", (run["task_id"],)
        ).fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM receipts WHERE run_id=?", (run_id,)
        ).fetchone() is None
    assert handoff()["status"] == "already-recorded"
    assert len(retirement_checks) == 1
    assert store.replay_projection()["matches_current"] is True
    assert any(
        "active run for task" in reason
        for reason in next(
            item["reasons"] for item in dispatcher.frontier({"repository"}, advisory=True)
            if item["task_id"] == run["task_id"]
        )
    )


def test_active_pr_retirement_accepts_shallow_checkout_but_not_ancestry_or_dirty(
    registry_factory, tmp_path, monkeypatch
):
    registry, store, _, run, intent, database, _, pr = _pr_handoff_fixture(
        registry_factory, tmp_path, monkeypatch,
    )
    workspace = Path(run["workspace_path"])
    git_output(workspace, "commit", "--allow-empty", "-m", "published change")
    head = git_output(workspace, "rev-parse", "HEAD")
    published = tmp_path / "published.git"
    subprocess.run(
        ["git", "clone", "--bare", str(workspace), str(published)],
        capture_output=True, check=True,
    )
    # A real bounded Git fetch in an isolated fixture, not a crafted state flag.
    git_output(workspace, "fetch", "--depth=1", published.as_uri(), "HEAD")
    assert git_output(workspace, "rev-parse", "--is-shallow-repository") == "true"
    assert git_output(workspace, "rev-list", "--count", "HEAD") == "1"
    pr["head"]["sha"] = head
    with pytest.raises(StateError, match="clean attached full checkout"):
        bureau_v2._own_pr_convergence_observation(workspace, run["workspace_branch"])

    def handoff(retired):
        return bureau_v2._record_pr_verification_handoff(
            registry, store, run["run_id"], 7, head,
            verify_writer_retired=retired, resource_db=database,
        )

    dirty = workspace / "untracked-retirement-test"
    dirty.write_text("still writing")
    with pytest.raises(StateError, match="clean attached"):
        handoff(lambda *_: pytest.fail("dirty checkout must not reach retirement"))
    dirty.unlink()

    from bureau.github_observer import OpenPullRequestObservationError
    pr["head"]["sha"] = "0" * 40
    with pytest.raises(OpenPullRequestObservationError, match="PR identity mismatch"):
        handoff(lambda *_: pytest.fail("wrong published head must not reach retirement"))
    pr["head"]["sha"] = head

    def still_writing(*_):
        raise StateError("native writer still running")

    with pytest.raises(StateError, match="native writer still running"):
        handoff(still_writing)
    assert store.run(run["run_id"]) == run

    def retired(current, envelope):
        assert current["run_id"] == run["run_id"]
        assert envelope["claim_intent"]["intent_sha256"] == intent["intent_sha256"]
        return "a" * 64

    result = handoff(retired)
    assert result["status"] == "recorded"
    assert result["run"]["state"] == "verifying"
    assert result["run"]["reservations"] == run["reservations"]
    assert result["publication"]["head_sha"] == head
    assert result["release_confirmed"] is False
    assert store.receipt(run["run_id"]) is None


def test_pr_verification_handoff_releases_worker_slot_not_task_slot(
    registry_factory, tmp_path, monkeypatch
):
    registry, store, _, run, intent, database, head, _ = _pr_handoff_fixture(
        registry_factory, tmp_path, monkeypatch, task_count=2, max_active=1,
    )
    run_id = run["run_id"]
    # Recreate the old index in this isolated test DB, then exercise the
    # native migration; no production state or lease is touched.
    with store.immediate() as connection:
        connection.execute("DROP INDEX one_active_run_per_worker")
        connection.execute(
            "CREATE UNIQUE INDEX one_active_run_per_worker ON runs(worker_id) "
            "WHERE state IN ('assigned','running','verifying')"
        )
    store = StateStore(store.path)
    dispatcher = Dispatcher(registry, store)
    monkeypatch.setattr(dispatcher, "_open_pr_reservations", lambda **_: [])
    other_task = next(task_id for task_id in registry.tasks if task_id != run["task_id"])

    assert dispatcher.claim_next("operator", ("repository",))["run"]["run_id"] == run_id
    bureau_v2._record_pr_verification_handoff(
        registry, store, run_id, 7, head,
        verify_writer_retired=lambda *_: None, resource_db=database,
    )
    assert store.run(run_id)["reservations"] == run["reservations"]
    with pytest.raises(StateError, match="heartbeat precondition failed"):
        store.heartbeat(run_id, "operator")
    # Same task remains occupied, even when the writer has retired.
    with store.connect() as connection:
        index = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='one_active_run_per_task'"
        ).fetchone()
        assert "github-pr" not in index["sql"]
    frontier = dispatcher.frontier({"repository"}, advisory=True)
    original = next(row for row in frontier if row["task_id"] == run["task_id"])
    assert any("active run for task" in reason for reason in original["reasons"])

    # Finish the native release in the fixture, preserving the original run.
    with sqlite3.connect(database) as connection:
        connection.execute("DELETE FROM leases WHERE owner_id=?", (intent["lease_owner_id"],))
    bureau_v2._confirm_pr_handoff_owner_release(
        store, run_id, resource_db=database,
        verify_native_release=lambda *_: _native_pr_release_fixture(intent),
    )
    next_run = dispatcher.claim_next("operator", ("repository",))["run"]
    assert next_run["task_id"] == other_task
    assert next_run["worker_id"] == run["worker_id"]
    assert next_run["run_id"] != run_id
    assert store.run(run_id)["state"] == "verifying"
    assert store.replay_projection()["matches_current"] is True
    # Reopening must preserve the migrated index and both existing runs.
    assert StateStore(store.path).run(next_run["run_id"])["state"] == "assigned"


def test_pr_continuity_needs_every_generation():
    base = dict(resource_key="repo:/test", owner_id="bureau-run:example",
                acquired_at_unix=10, updated_at_unix=11, expires_at_unix=30, metadata_sha256="a"*64)
    old = dict(base, updated_at_unix=19, expires_at_unix=38)
    second = dict(base, acquired_at_unix=39, updated_at_unix=39, expires_at_unix=49,
                  metadata_sha256="b"*64)
    current = dict(second, updated_at_unix=41, expires_at_unix=51)
    links = [[old, second]]
    check = bureau_v2._pr_continuity
    assert check(base, old, [])
    assert check(base, current, links)
    assert not check(base, current, [])
    assert not check(base, current, [[dict(old, expires_at_unix=40), second]])
    assert not check(base, current, [[dict(old, updated_at_unix=True), second]])
    assert not check(base, current, [[dict(old, metadata_sha256="b"*64), second]])
    assert not check(base, current, [[old, dict(second, owner_id="foreign")]])
    assert not check(base, current, [[old, dict(second, resource_key="repo:/other")]])
    assert not check(base, current, [[old, None]])
    assert not check(base, current, links * 2)


def test_pr_verification_handoff_requires_native_retirement(
    registry_factory, tmp_path, monkeypatch
):
    registry, store, _, run, _, database, head, _ = _pr_handoff_fixture(
        registry_factory, tmp_path, monkeypatch
    )

    def still_writing(*_):
        raise StateError("native writer still running")

    with pytest.raises(StateError, match="native writer still running"):
        bureau_v2._record_pr_verification_handoff(
            registry, store, run["run_id"], 7, head,
            verify_writer_retired=still_writing, resource_db=database,
        )
    assert store.run(run["run_id"]) == run
    with pytest.raises(StateError, match="requires native writer handoff"):
        store.bind(run["run_id"], "github-pr", "arbitrary")
    with pytest.raises(StateError, match="requires native writer handoff"):
        store.prepare_dispatch(run["run_id"], "github-pr")


def test_pr_verification_handoff_native_reconcile_and_closeout(
    registry_factory, tmp_path, monkeypatch
):
    registry, store, dispatcher, run, intent, database, head, pr = _pr_handoff_fixture(
        registry_factory, tmp_path, monkeypatch
    )
    run_id = run["run_id"]
    assert store.integrity()["schema_version"] == 6
    bureau_v2._record_pr_verification_handoff(
        registry, store, run_id, 7, head,
        verify_writer_retired=lambda *_: None, resource_db=database,
    )

    assert store.integrity()["schema_version"] == 7
    # The existing schema-6 admission rejects a new verification lifecycle.
    with monkeypatch.context() as legacy_runtime:
        legacy_runtime.setattr(bureau_v2, "SCHEMA_VERSION", 6)
        with pytest.raises(RuntimeError, match="unsupported Bureau state schema 7"):
            StateStore(store.path)
    # Even a connection which was already open before the migration cannot
    # rebind the retired writer or discard its pending release.
    with store.immediate() as connection:
        with pytest.raises(sqlite3.IntegrityError, match="retired PR writer cannot resume"):
            connection.execute(
                "UPDATE runs SET state='running' WHERE run_id=?", (run_id,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="PR owner release is not confirmed"):
            connection.execute(
                "UPDATE runs SET state='failed' WHERE run_id=?", (run_id,),
            )
    assert StateStore(store.path).integrity()["schema_version"] == 7
    assert run_id in dispatcher.reconcile()["refreshed"]
    assert store.run(run_id)["state"] == "verifying"
    scope = f"test:{run['task_id']}:proof"
    evidence = {
        "proof": {
            "schema_version": 1,
            "kind": "bureau.acceptance_evidence",
            "criterion_id": "proof",
            "evidence_type": "manual_observation",
            "source": {"authority": "manual", "reference": "fixture:production"},
            "observed_at": legacy.utc_now(),
            "revision": {
                "task_sha256": run["task_sha256"],
                "plan_sha256": run["plan_sha256"],
                "observation_scope": scope,
            },
            "facts": {
                "accepted": True, "observer": "fixture-observer",
                "observation": "fixture function accepted",
                "observation_scope": scope,
            },
        },
    }

    def close(evidence=evidence):
        return closure_observer.reconcile_run(
            registry, store, run_id, evidence,
            authenticated_criterion_ids={"proof"},
        )

    assert close()["reason"] == "pr-verification-owner-release-pending"
    assert store.receipt(run_id) is None
    # A release reply may be lost after the real CAS. Keep the existing run and
    # reservations pending until the native receipt can be read back.
    with sqlite3.connect(database) as connection:
        connection.execute("DELETE FROM leases WHERE owner_id=?", (intent["lease_owner_id"],))

    def lost_release(*_):
        raise StateError("native release readback unavailable")

    with pytest.raises(StateError, match="native release readback unavailable"):
        bureau_v2._confirm_pr_handoff_owner_release(
            store, run_id, verify_native_release=lost_release, resource_db=database,
        )
    assert close()["reason"] == "pr-verification-owner-release-pending"
    assert store.run(run_id)["state"] == "verifying"
    assert bureau_v2._confirm_pr_handoff_owner_release(
        store, run_id, resource_db=database,
        verify_native_release=lambda *_: _native_pr_release_fixture(intent),
    )["status"] == "confirmed"
    assert close()["reason"] == "pr-verification-merge-pending"
    assert store.receipt(run_id) is None
    with (
        store.immediate() as connection,
        pytest.raises(sqlite3.IntegrityError, match="exact PR merge observation required"),
    ):
        connection.execute(
            "UPDATE runs SET state='succeeded' WHERE run_id=?", (run_id,),
        )
    with pytest.raises(bureau_v2.RunStateConflict, match="exact primary merged"):
        complete_run(registry, store, run_id, evidence)

    pr["head"]["sha"] = "c" * 40
    outcome = dispatcher.reconcile()
    assert any(item["run_id"] == run_id for item in outcome["unobserved"])
    assert store.run(run_id)["external_state"] == "unknown"
    assert close()["reason"] == "pr-verification-observation-unavailable"
    assert store.run(run_id)["state"] == "verifying"

    pr["head"]["sha"] = head
    pr["state"] = "closed"
    assert any(item["run_id"] == run_id for item in dispatcher.reconcile()["unobserved"])
    assert store.run(run_id)["state"] == "verifying"
    pr.update(merged=True, merged_at=legacy.utc_now(), merge_commit_sha="b" * 40)
    assert run_id in dispatcher.reconcile()["verifying"]
    assert close({})["state"] == "open"
    assert store.receipt(run_id) is None
    result = close()
    assert result["state"] == "terminalized"
    assert store.run(run_id)["state"] == "succeeded"
    assert verification_stamp(registry, store, run["task_id"])["receipt_sha256"] == (
        result["completion"]["receipt"]["receipt_sha256"]
    )
    assert store.replay_projection()["matches_current"] is True


@pytest.mark.parametrize(("broad", "other", "blocked"), [
    (False, "path:/repo/src/unrelated", False),
    (False, "repo:/repo:branch:unrelated", False),
    (False, "repo:/repo:branch:original", True),
    (False, "repo:/checkout:branch:unrelated", True),
    (False, "repo:/checkout:branch:original", True),
    (False, "path:/repo/src/owned/name:branch:literal", True),
    (False, "path:/repo/src/owned/child", True),
    (False, "path:/repo/src", True),
    (False, "repo:/repo", True),
    (False, "path:/checkout/unrelated", True),
    (True, "path:/repo/src/unrelated", True),
    (True, "path:/another/src/owned", False),
])
def test_terminal_pr_conflicts_follow_original_scope(broad, other, blocked):
    keys = ["path:/repo/src/owned"]
    if broad:
        keys.append("repo:/repo")
    intent = {"required_resource_keys": keys, "lease_owner_id": "original", "run_id": "run"}
    db = sqlite3.connect(":memory:")
    arguments = db, intent, Path("/checkout"), Path("/repo"), "original"
    try:
        db.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("CREATE TABLE leases (resource_key TEXT, owner_id TEXT, expires_at_unix INT)")
        db.execute("INSERT INTO leases VALUES (?, 'foreign', ?)", (other, int(time.time()) + 600))
        if blocked:
            with pytest.raises(StateError, match="competing writer"):
                bureau_v2._exclude_terminal_writers(*arguments)
        else:
            bureau_v2._exclude_terminal_writers(*arguments)
    finally:
        db.close()


@pytest.mark.parametrize("case", [
    "lost-reply", "missing", "tampered", "claim", "scope", "checkout", "head", "audit",
    "writer", "process", "registry", "rollback", "generation", "release", "drift", "shallow",
])
def test_terminal_pr_handoff(registry_factory, tmp_path, monkeypatch, case):
    from datetime import datetime, timezone

    registry, store, dispatcher, run, intent, database, head, pr = _pr_handoff_fixture(
        registry_factory, tmp_path, monkeypatch,
    )
    run_id = run["run_id"]
    owner = intent["lease_owner_id"]
    keys = intent["required_resource_keys"]
    journal = database.parent / "bureau-pickup" / "runs" / run_id
    for directory in (journal.parent.parent, journal.parent, journal):
        directory.mkdir(mode=0o700)

    def save(name, value):
        digest = legacy.sha256_json(value)
        path = journal / name.format(digest)
        path.write_text(legacy.canonical_json(value), encoding="utf-8")
        path.chmod(0o600)
        return digest

    retirement = {
        "schema_version": 1, "kind": "grabowski.bureau_pr_writer_retirement",
        "identity": {k: run[k] for k in (
            "run_id", "task_id", "worker_id", "task_sha256", "plan_sha256",
            "envelope_sha256", "attempt", "workspace_path", "workspace_branch",
        )},
        "owner_id": owner, "resource_keys": keys, "claim_intent_sha256": intent["intent_sha256"],
        "pull_request": 7, "head_sha": head, "writer_kind": "direct-controller",
        "checkout_blocking": False, "observed_at_unix": int(time.time()) - 2,
        "blocking_counts": {"resource_leases": 0, "tasks": 0, "processes": 0},
    }
    orphan = _orphan_closeout_case(
        {"run_id": run_id, "dispatcher": dispatcher, "store": store},
        release_pickup_leases=False,
    )
    terminal = coordinated_claim_status(store, run_id, resource_db=database)
    binding = terminal["lease"]["binding"]
    release = {
        "owner_id": owner, "force": False, "snapshot_guarded": True,
        "preserved_resource_keys": [], "released_resource_keys": keys,
        "released": [dict(row) for row in binding["lease_snapshots"]],
    }
    audit = {
        "operation": "bureau-pickup-release", "bureau_status": "released",
        "bureau_result_kind": "grabowski_bureau_pickup_release", "ambiguity": False,
        "run_id": run_id, "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    with sqlite3.connect(database) as db:
        if case == "writer":
            db.execute("UPDATE leases SET owner_id='foreign'")
        else:
            db.execute("DELETE FROM leases WHERE owner_id=?", (owner,))
    if case == "claim":
        terminal["claim_intent_sha256"] = "0" * 64
    if case == "scope":
        release["released_resource_keys"] = []
    if case == "checkout":
        retirement["identity"]["workspace_path"] = "/wrong"
    if case == "head":
        pr["head"]["sha"] = "0" * 40
    if case == "audit":
        audit["ambiguity"] = True
    if case == "generation":
        for row in (release["released"][0], binding["lease_snapshots"][0]):
            row["acquired_at_unix"] -= 1
    if case == "release":
        release["force"] = True
    audit["record_sha256"] = legacy.sha256_json(audit)
    pins = bureau_v2.TerminalPRRelease(
        save("pr-retirement-{}.json", retirement), save("terminal-readback.json", terminal),
        save("release-result.json", release), audit["record_sha256"],
    )
    if case == "shallow":
        workspace = Path(run["workspace_path"])
        shallow = Path(git_output(workspace, "rev-parse", "--git-path", "shallow"))
        if not shallow.is_absolute():
            shallow = workspace / shallow
        shallow.write_text(head + "\n")
        assert git_output(workspace, "rev-parse", "--is-shallow-repository") == "true"
    if case == "missing":
        (journal / "release-result.json").unlink()
    if case == "tampered":
        (journal / "terminal-readback.json").write_text("{}")
    if case != "registry":
        monkeypatch.setattr(bureau_v2, "_runtime_registry_snapshot_identity",
                            lambda _: ("a" * 40, "b" * 64))
    if case == "rollback":
        event = store.event

        def fail(conn, kind, payload, rid):
            if kind == "run-heartbeat":
                raise StateError("interrupted")
            return event(conn, kind, payload, rid)

        monkeypatch.setattr(store, "event", fail)

    def observe(current):
        if case == "drift":
            with store.immediate() as conn:
                conn.execute("UPDATE runs SET updated_at='changed' WHERE run_id=?", (run_id,))
        return {"blocking": case == "process", "blocking_counts": retirement["blocking_counts"]}

    def apply(evidence=pins):
        return bureau_v2.record_native_pr_writer_retirement(
            registry, store, run_id, 7, head, pins.retirement_sha256,
            resource_db=database, terminal=evidence, verified_audit=lambda _: audit,
            observe_writers=observe,
        )

    if case == "lost-reply":
        apply()  # Discard the result and reconstruct only from persisted bindings.
        result = apply()
        assert result["status"] == "already-recorded"
        assert result["release_confirmed"] is True
        assert result["run"]["state"] == "verifying"
        assert result["run"]["heartbeat_at"] == orphan["heartbeat_at"]
        assert result["run"]["reservations"] == []
        assert bureau_v2.reconcile_pr_handoff_release(
            store, run_id, resource_db=database,
        )["status"] == "already-confirmed"
        assert store.replay_projection()["matches_current"]
        with pytest.raises(StateError, match="replay evidence mismatch"):
            apply(bureau_v2.replace(pins, release_sha256="0" * 64))
        with sqlite3.connect(database) as db:
            assert not db.execute("SELECT * FROM leases").fetchall()
            assert not db.execute(
                "SELECT * FROM metadata WHERE key LIKE 'bureau-pr-owner-release-%'"
            ).fetchall()
    else:
        from bureau.github_observer import OpenPullRequestObservationError

        with pytest.raises((StateError, OpenPullRequestObservationError, FileNotFoundError)):
            apply()
        current = store.run(run_id)
        assert current["state"] == "orphaned"
        assert current["external_system"] is None
        assert current["heartbeat_at"] == orphan["heartbeat_at"]


@pytest.mark.parametrize("reentered", [False, True, "expiry"])
def test_pr_verification_native_journal_and_atomic_receipt_recovery(
    registry_factory, tmp_path, monkeypatch, reentered,
):
    registry, store, _, run, intent, database, head, pr = _pr_handoff_fixture(
        registry_factory, tmp_path, monkeypatch
    )
    if reentered == "expiry":
        pr.update(
            state="closed", merged=True, merged_at=legacy.utc_now(), merge_commit_sha="b" * 40
        )
    run_id = run["run_id"]
    journal = database.parent / "bureau-pickup" / "runs" / run_id
    journal.parent.parent.mkdir(mode=0o700)
    journal.parent.mkdir(mode=0o700)
    journal.mkdir(mode=0o700)
    proof = {
        "schema_version": 1,
        "kind": "grabowski.bureau_pr_writer_retirement",
        "identity": {
            key: run[key] for key in (
                "run_id", "task_id", "worker_id", "task_sha256", "plan_sha256",
                "envelope_sha256", "attempt", "workspace_path", "workspace_branch",
            )
        },
        "owner_id": intent["lease_owner_id"],
        "claim_intent_sha256": intent["intent_sha256"],
        "resource_keys": intent["required_resource_keys"],
        "pull_request": 7,
        "head_sha": head,
        "writer_kind": "direct-controller",
        "checkout_blocking": False,
        "blocking_counts": {"resource_leases": 0, "tasks": 0, "processes": 0},
        "observed_at_unix": int(time.time()),
    }

    def retire(value):
        digest = legacy.sha256_json(value)
        evidence = journal / f"pr-retirement-{digest}.json"
        evidence.write_text(legacy.canonical_json(value), encoding="utf-8")
        evidence.chmod(0o600)
        return bureau_v2.record_native_pr_writer_retirement(
            registry, store, run_id, 7, head, digest, resource_db=database,
        )

    for directory in (journal.parent.parent, journal.parent, journal):
        directory.chmod(0o755)
        try:
            with pytest.raises(StateError, match="native PR retirement journal unsafe"):
                retire(proof)
            assert store.run(run_id) == run
        finally:
            directory.chmod(0o700)

    with pytest.raises(StateError, match="binding or liveness invalid"):
        retire({**proof, "checkout_blocking": True})
    assert store.run(run_id) == run
    assert retire(proof)["status"] == "recorded"
    assert retire(proof)["status"] == "already-recorded"
    assert bureau_v2.reconcile_pr_handoff_release(
        store, run_id, resource_db=database,
    )["status"] == "release-pending"
    release = coordinated_claim_status(store, run_id, resource_db=database)["release"]
    envelope = bureau_v2._claim_bound_envelope(store, run_id, run["envelope_sha256"])
    receipt = {
        "schema_version": 1,
        "kind": "grabowski.bureau_pr_owner_release",
        **_native_pr_release_fixture(intent),
        "publication_sha256": legacy.sha256_json(release["publication"]),
        "released": envelope["lease_binding"]["lease_snapshots"],
        "released_at_unix": int(time.time()),
    }
    receipt["receipt_sha256"] = legacy.sha256_json(receipt)
    # Isolated fixture for the Resource transaction's atomic output;
    # the Grabowski Resource regression independently executes that CAS.
    receipt_key = "bureau-pr-owner-release-v1:" + run_id
    with sqlite3.connect(database) as connection:
        connection.execute("DELETE FROM leases WHERE owner_id=?", (intent["lease_owner_id"],))
        connection.execute(
            "INSERT INTO metadata VALUES (?, ?)",
            (receipt_key, legacy.canonical_json({**receipt, "receipt_sha256": "0" * 64})),
        )
    with pytest.raises(StateError, match="receipt binding drift"):
        bureau_v2.reconcile_pr_handoff_release(store, run_id, resource_db=database)
    assert store.run(run_id)["reservations"] == run["reservations"]
    if reentered:
        # Exercise the entire receipt reader. The final owner still matches
        # even when an intermediate generation has been omitted.
        first, *others = receipt["released"]
        key = first["resource_key"]

        def successor(previous, digit):
            start = previous["expires_at_unix"] + 1
            return dict(previous, acquired_at_unix=start, updated_at_unix=start,
                        expires_at_unix=start + 60, metadata_sha256=digit * 64)

        middle = successor(first, "b")
        last = successor(middle, "c")
        receipt.pop("receipt_sha256")
        receipt.update(released=[last, *others], released_at_unix=last["updated_at_unix"])
        links = [[first, middle], [middle, last]]
        for history in ({}, {key: links[1:]}, {key: links[:1]}, {"foreign": links}):
            incomplete = dict(receipt, reentries=history)
            incomplete["receipt_sha256"] = legacy.sha256_json(incomplete)
            with sqlite3.connect(database) as connection:
                connection.execute(
                    "UPDATE metadata SET value=? WHERE key=?",
                    (legacy.canonical_json(incomplete), receipt_key),
                )
            with pytest.raises(StateError, match=r"lineage drift|history keys invalid"):
                bureau_v2.reconcile_pr_handoff_release(store, run_id, resource_db=database)
            assert store.run(run_id)["reservations"] == run["reservations"]
        if reentered == "expiry":
            current = store.run(run_id)
            case = legacy.sha256_json([
                "retired-pr-expiry-v1", run_id, intent["intent_sha256"],
                receipt["publication_sha256"], envelope["lease_binding"]["lease_snapshots"],
                receipt["released"], current["reservations"],
            ])
            stamp = max(row["expires_at_unix"] for row in receipt["released"]) + 1
            receipt.update(unproven_history_expiry=case, released_at_unix=stamp)
            monkeypatch.setattr(bureau_v2, "_RETIRED_EXPIRY_END", stamp + 1)

            def verify(**changes):
                candidate = {**receipt, **changes}
                candidate["receipt_sha256"] = legacy.sha256_json(candidate)
                with sqlite3.connect(database) as connection:
                    connection.execute(
                        "UPDATE metadata SET value=? WHERE key=?",
                        (legacy.canonical_json(candidate), receipt_key),
                    )
                return bureau_v2.reconcile_pr_handoff_release(store, run_id, resource_db=database)

            with pytest.raises(StateError, match="expiry decision drift"):
                verify()
            monkeypatch.setattr(bureau_v2, "_RETIRED_EXPIRY_CASE", case)
            for change in [
                {"released_at_unix": stamp - 1}, {"released_at_unix": stamp + 1},
                {"unproven_history_expiry": "0" * 64}, {"reentries": {}},
                {"released": [dict(last, metadata_sha256="e" * 64), *others]},
            ]:
                with pytest.raises(StateError, match="expiry decision drift"):
                    verify(**change)
                assert store.run(run_id)["reservations"] == current["reservations"]
        else:
            receipt["reentries"] = {key: links}
        receipt["receipt_sha256"] = legacy.sha256_json(receipt)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE metadata SET value=? WHERE key=?",
            (legacy.canonical_json(receipt), receipt_key),
        )
    assert bureau_v2.reconcile_pr_handoff_release(
        store, run_id, resource_db=database,
    )["status"] == "confirmed"
    assert bureau_v2.reconcile_pr_handoff_release(
        store, run_id, resource_db=database,
    )["status"] == "already-confirmed"
    assert store.run(run_id)["reservations"] == []
    assert store.run(run_id)["state"] == "verifying"
    assert store.receipt(run_id) is None
    assert store.replay_projection()["matches_current"] is True


def test_coordinated_claim_missing_lease_never_creates_run(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    intent = dispatcher.claim_intent("operator", ("repository",), task_id=task_id, approved=True)[
        "intent"
    ]
    missing = {intent["required_resource_keys"][0]}
    binding, database = coordinated_lease_database(tmp_path / "leases", intent, omit=missing)
    with pytest.raises(StateError, match="lease-resources-missing"):
        dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    assert store.list_runs() == []
    with store.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM workers").fetchone()[0] == 0


def test_coordinated_claim_rejects_task_drift_after_intent(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    intent = dispatcher.claim_intent("operator", ("repository",), task_id=task_id, approved=True)[
        "intent"
    ]
    binding, database = coordinated_lease_database(tmp_path / "leases", intent)
    task_path = root / f"registry/tasks/{task_id}.json"
    task = json.loads(task_path.read_text())
    task["title"] = "drifted after intent"
    task_path.write_text(json.dumps(task))
    changed = Registry.load(root)
    changed_dispatcher = Dispatcher(changed, store)
    with pytest.raises(StateError, match=r"runtime truth changed|task changed"):
        changed_dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    assert store.list_runs() == []


def test_coordinated_workspace_failure_terminalizes_claim(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    intent = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        base_dir=tmp_path / "worktrees",
        approved=True,
    )["intent"]
    binding, database = coordinated_lease_database(tmp_path / "leases", intent)
    destination = Path(intent["workspace"]["workspace_path"])
    destination.mkdir(parents=True)
    with pytest.raises(StateError, match="not registered"):
        dispatcher.checkout_claim_intent(intent, binding, resource_db=database)
    run = store.run(intent["run_id"])
    assert run["state"] == "failed"
    assert run["reservations"] == []
    status = coordinated_claim_status(store, intent["run_id"], resource_db=database)
    assert status["release"]["required"] is True
    assert status["lease"]["status"] == "terminal-release-pending"


def test_coordinated_claim_intent_tamper_is_rejected(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    intent = dispatcher.claim_intent("operator", ("repository",), task_id=task_id, approved=True)[
        "intent"
    ]
    binding, database = coordinated_lease_database(tmp_path / "leases", intent)
    intent["worker_id"] = "tampered"
    with pytest.raises(StateError, match="intent digest mismatch"):
        dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    assert store.list_runs() == []


def test_coordinated_claim_cli_contract_parses_exact_surfaces():
    intent_args = bureau_cli.parser().parse_args(
        [
            "claim-intent",
            "--worker",
            "operator",
            "--task-id",
            "TASK-1",
            "--capability",
            "repository",
            "--approve",
        ]
    )
    assert intent_args.command == "claim-intent"
    assert intent_args.approve is True
    assert intent_args.break_glass is False

    keyed_intent_args = bureau_cli.parser().parse_args(
        [
            "claim-intent",
            "--worker",
            "operator",
            "--idempotency-key",
            "request-1",
        ]
    )
    assert keyed_intent_args.idempotency_key == "request-1"
    readback_args = bureau_cli.parser().parse_args(
        ["claim-intent-readback", "--idempotency-key", "request-1"]
    )
    assert readback_args.command == "claim-intent-readback"
    assert readback_args.idempotency_key == "request-1"

    break_glass_args = bureau_cli.parser().parse_args(
        [
            "claim-intent",
            "--worker",
            "operator",
            "--task-id",
            "TASK-1",
            "--capability",
            "repository",
            "--break-glass",
        ]
    )
    assert break_glass_args.approve is False
    assert break_glass_args.break_glass is True

    with pytest.raises(SystemExit):
        bureau_cli.parser().parse_args(
            [
                "claim-intent",
                "--worker",
                "operator",
                "--approve",
                "--break-glass",
            ]
        )
    commit_args = bureau_cli.parser().parse_args(
        [
            "claim-commit",
            "--intent",
            "intent.json",
            "--lease-binding",
            "lease.json",
            "--workspace",
        ]
    )
    assert commit_args.command == "claim-commit"
    assert commit_args.workspace is True
    status_args = bureau_cli.parser().parse_args(
        ["claim-coordination-status", "BUR-RUN-20260724T000000Z-0000000000"]
    )
    assert status_args.command == "claim-coordination-status"

    with pytest.raises(SystemExit):
        bureau_cli.parser().parse_args(
            [
                "claim-commit",
                "--intent",
                "intent.json",
                "--resource-db",
                "/tmp/forged-resources.sqlite3",
            ]
        )
    with pytest.raises(SystemExit):
        bureau_cli.parser().parse_args(
            [
                "claim-coordination-status",
                "BUR-RUN-20260724T000000Z-0000000000",
                "--resource-db",
                "/tmp/forged-resources.sqlite3",
            ]
        )


def test_coordinated_claim_rejects_workspace_source_head_drift(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    fixed_runtime_truth = {
        "schema_version": 1,
        "execution_blocked": False,
        "status": "clear",
    }
    monkeypatch.setattr(dispatcher, "_runtime_execution_truth", lambda: fixed_runtime_truth)
    intent = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        base_dir=tmp_path / "worktrees",
        approved=True,
    )["intent"]
    binding, database = coordinated_lease_database(tmp_path / "leases", intent)
    (root / "head-drift.txt").write_text("drift", encoding="utf-8")
    git_output(root, "add", "head-drift.txt")
    git_output(root, "commit", "-m", "head drift")
    with pytest.raises(StateError, match="workspace changed after intent"):
        dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    assert store.list_runs() == []
    with store.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM workers").fetchone()[0] == 0


def test_coordinated_claim_rejects_rehashed_workspace_baseline_tamper(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    intent = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        base_dir=tmp_path / "worktrees",
        approved=True,
    )["intent"]
    intent["workspace"]["baseline_commit"] = "0" * 40
    intent["intent_sha256"] = bureau_v2.coordinated_claim_intent_sha256(intent)
    binding, database = coordinated_lease_database(tmp_path / "leases", intent)
    with pytest.raises(StateError, match="intent differs from issued identity"):
        dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    assert store.list_runs() == []


def test_coordinated_active_run_surfaces_live_lease_drift(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    intent = dispatcher.claim_intent("operator", ("repository",), task_id=task_id, approved=True)[
        "intent"
    ]
    binding, database = coordinated_lease_database(tmp_path / "leases", intent)
    dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    connection = sqlite3.connect(database)
    connection.execute("DELETE FROM leases")
    connection.commit()
    connection.close()
    status = coordinated_claim_status(store, intent["run_id"], resource_db=database)
    assert status["blocking"] is True
    assert status["lease"]["status"] == "active-binding-drift"
    assert status["lease"]["error"]["code"] == "lease-resources-missing"


def test_coordinated_claim_retry_recovers_after_intent_expiry_and_reports_drift(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    intent = dispatcher.claim_intent("operator", ("repository",), task_id=task_id, approved=True)[
        "intent"
    ]
    binding, database = coordinated_lease_database(tmp_path / "leases", intent)
    first = dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    assert first["status"] == "claimed"

    real_datetime = bureau_v2.datetime

    class FutureDateTime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return real_datetime.fromtimestamp(intent["expires_at_unix"] + 60, tz=tz)

    monkeypatch.setattr(bureau_v2, "datetime", FutureDateTime)
    retry = dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    assert retry["status"] == "existing-assignment"
    assert retry["blocking"] is False
    assert retry["lease"]["status"] == "active-bound"
    assert len(store.list_runs()) == 1

    connection = sqlite3.connect(database)
    connection.execute("DELETE FROM leases")
    connection.commit()
    connection.close()
    drifted = dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    assert drifted["status"] == "existing-assignment"
    assert drifted["blocking"] is True
    assert drifted["lease"]["status"] == "active-binding-drift"
    assert len(store.list_runs()) == 1


def test_claim_next_rechecks_initiative_state_inside_transaction(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    store.set_initiative_state("BUR-TEST-001", "completed")

    with pytest.raises(NoEligibleTask, match="initiative state is completed"):
        dispatcher.claim_next(
            "stale-initiative-worker",
            ("repository",),
            reconcile_first=False,
        )

    assert store.list_runs() == []


def test_claim_next_binds_envelope_to_fresh_initiative_plan(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1)
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)
    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text())
    initiative["current_plan"] = {
        "repository": root.name,
        "path": "docs/plan.md",
        "commit": "1" * 40,
        "document_sha256": "2" * 64,
    }
    initiative_path.write_text(json.dumps(initiative))

    claimed = dispatcher.claim_next(
        "fresh-plan-worker", ("repository",), reconcile_first=False
    )
    fresh_registry = Registry.load(root)

    assert claimed["envelope"]["plan"] == initiative["current_plan"]
    assert claimed["envelope"]["plan_sha256"] == plan_sha256(
        fresh_registry, "BUR-TEST-001"
    )
    assert claimed["envelope"]["baseline_commit"] == "1" * 40


def test_claim_intent_binds_plan_and_workspace_to_fresh_initiative(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    _registry, _store, dispatcher = setup(root, tmp_path, monkeypatch)
    fixed_runtime_truth = {
        "schema_version": 1,
        "execution_blocked": False,
        "status": "clear",
    }
    monkeypatch.setattr(dispatcher, "_runtime_execution_truth", lambda: fixed_runtime_truth)
    monkeypatch.setattr(
        bureau_v2,
        "_coordinated_grabowski_resource_keys",
        lambda _resources, _task, _open_pr_scope: set(),
    )
    head = git_output(root, "rev-parse", "HEAD")
    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text())
    initiative["current_plan"] = {
        "repository": root.name,
        "path": "docs/plan.md",
        "commit": head,
        "document_sha256": "3" * 64,
    }
    initiative_path.write_text(json.dumps(initiative))

    issued = dispatcher.claim_intent(
        "fresh-plan-operator",
        ("repository",),
        task_id=task_id,
        approved=True,
        approval_source="fresh-plan-regression",
    )
    fresh_registry = Registry.load(root)

    assert issued["intent"]["plan_sha256"] == plan_sha256(
        fresh_registry, "BUR-TEST-001"
    )
    assert issued["intent"]["workspace"]["baseline_commit"] == head
    claimed = dispatcher.commit_claim_intent(issued["intent"], None)
    assert claimed["envelope"]["plan"] == initiative["current_plan"]
    assert claimed["envelope"]["plan_sha256"] == issued["intent"]["plan_sha256"]


def test_commit_claim_intent_rechecks_fresh_initiative_plan(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    head = git_output(root, "rev-parse", "HEAD")
    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text())
    initiative["current_plan"] = {
        "repository": root.name,
        "path": "docs/plan.md",
        "commit": head,
        "document_sha256": "4" * 64,
    }
    initiative_path.write_text(json.dumps(initiative))
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    fixed_runtime_truth = {
        "schema_version": 1,
        "execution_blocked": False,
        "status": "clear",
    }
    monkeypatch.setattr(dispatcher, "_runtime_execution_truth", lambda: fixed_runtime_truth)
    monkeypatch.setattr(
        bureau_v2,
        "_coordinated_grabowski_resource_keys",
        lambda _resources, _task, _open_pr_scope: set(),
    )
    intent = dispatcher.claim_intent(
        "fresh-plan-commit-operator",
        ("repository",),
        task_id=task_id,
        approved=True,
        approval_source="fresh-plan-commit-regression",
    )["intent"]
    initiative["current_plan"]["commit"] = "5" * 40
    initiative_path.write_text(json.dumps(initiative))

    with pytest.raises(StateError, match="plan changed after intent"):
        dispatcher.commit_claim_intent(intent, None)

    assert store.list_runs() == []


def test_commit_claim_intent_rechecks_initiative_state_inside_transaction(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    monkeypatch.setattr(
        bureau_v2,
        "_coordinated_grabowski_resource_keys",
        lambda _resources, _task, _open_pr_scope: set(),
    )

    issued = dispatcher.claim_intent(
        "stale-initiative-operator",
        ("repository",),
        task_id=task_id,
        approved=True,
        approval_source="initiative-state-race-regression",
        idempotency_key="initiative-state-race-regression",
    )
    store.set_initiative_state("BUR-TEST-001", "completed")

    with pytest.raises(StateError, match="initiative state is completed"):
        dispatcher.commit_claim_intent(issued["intent"], None)

    assert store.list_runs() == []


def _insert_runtime_closeout_lease(
    database: Path,
    *,
    state_root: Path,
    run_id: str,
    task_id: str,
) -> tuple[str, str]:
    resource_key = f"path:{(state_root.resolve() / 'runtime-closeout' / run_id)}"
    owner_id = f"bureau-runtime-closeout:{run_id}"
    metadata = {
        "task_id": task_id,
        "run_id": run_id,
        "operation": "runtime-closeout",
    }
    metadata_json = json.dumps(
        metadata,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    digest = hashlib.sha256(metadata_json.encode()).hexdigest()
    now = int(time.time())
    connection = sqlite3.connect(database)
    connection.execute(
        "INSERT INTO leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
        (
            resource_key,
            owner_id,
            "runtime closeout test",
            now - 10,
            now - 10,
            now + 3600,
            digest,
            metadata_json,
        ),
    )
    connection.commit()
    connection.close()
    return resource_key, owner_id


def _prepare_runtime_closeout_case(
    registry_factory,
    tmp_path: Path,
    monkeypatch,
    *,
    with_closeout_lease: bool = True,
    authenticate_evidence: bool = True,
    with_runtime_refresh_authority: bool = False,
):
    from bureau import runtime_identity as runtime_identity_module

    root = registry_factory(1, mode="write")
    task_id = prepare_coordinated_registry(root)
    if with_runtime_refresh_authority:
        (root / "registry/resources/runtime.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "id": "component.bureau.runtime",
                    "type": "component",
                    "parent": "root",
                }
            ),
            encoding="utf-8",
        )
        task_path = root / "registry" / "tasks" / f"{task_id}.json"
        task_raw = json.loads(task_path.read_text(encoding="utf-8"))
        task_raw.setdefault("metadata", {})["runtime_refresh_authority"] = {
            "schema_version": 1,
            "mode": "single-use-target-bound",
            "single_use": True,
            "required_action_class": "runtime_mutation",
            "required_approval_level": "break_glass",
            "required_claim_resource": "component.bureau.runtime",
            "required_task_state": ["ready", "active"],
            "target_binding": "candidate.target_sha256",
            "forbid_foreign_task_substitution": True,
            "forbid_historical_target_reuse": True,
            "successor_task_required_after_terminal": True,
        }
        task_raw["execution"]["approval"] = {
            "action_class": "runtime_mutation",
            "required_level": "operator",
            "note": "test-only runtime refresh authority",
        }
        task_raw["claims"] = [
            {
                "resource": "component.bureau.runtime",
                "mode": "write",
                "isolation": "worktree",
            }
        ]
        task_path.write_text(json.dumps(task_raw), encoding="utf-8")
        git_output(
            root,
            "add",
            str(task_path.relative_to(root)),
            "registry/resources/runtime.json",
        )
        git_output(root, "commit", "-m", "add runtime refresh authority")
        git_output(
            root,
            "update-ref",
            "refs/remotes/origin/main",
            git_output(root, "rev-parse", "HEAD"),
        )
    deployed_commit = git_output(root, "rev-parse", "HEAD")
    _registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    intent = dispatcher.claim_intent(
        "operator",
        ("repository",),
        task_id=task_id,
        base_dir=tmp_path / "worktrees",
        approved=not with_runtime_refresh_authority,
        break_glass=with_runtime_refresh_authority,
    )["intent"]
    binding, database = coordinated_lease_database(
        tmp_path / "leases", intent
    )
    claimed = dispatcher.commit_claim_intent(
        intent, binding, resource_db=database
    )
    run_id = intent["run_id"]

    if with_closeout_lease:
        _insert_runtime_closeout_lease(
            database,
            state_root=store.state_root,
            run_id=run_id,
            task_id=task_id,
        )

    snapshot_root = tmp_path / "runtime-registry-snapshot"
    shutil.copytree(root, snapshot_root, ignore=shutil.ignore_patterns(".git"))

    lag_marker = root / "deploy-lag.txt"
    lag_marker.write_text("main advanced after deployed runtime\n", encoding="utf-8")
    git_output(root, "add", lag_marker.name)
    git_output(root, "commit", "-m", "advance main beyond deployed runtime")
    current_head = git_output(root, "rev-parse", "HEAD")
    git_output(
        root,
        "update-ref",
        "refs/remotes/origin/main",
        current_head,
    )
    assert current_head != deployed_commit
    assert git_output(root, "status", "--porcelain") == ""

    context = {
        "status": "ready",
        "source_commit": deployed_commit,
        "release_id": "test-deployed-release",
        "module_path": str(tmp_path / "release/src/bureau/runtime_identity.py"),
        "launcher_path": str(tmp_path / "bin/bureau"),
        "manifest_path": str(tmp_path / "deployment-manifest.json"),
        "canonical_registry_root": str(snapshot_root),
        "canonical_registry_tree_sha256": "f" * 64,
    }
    monkeypatch.setattr(
        runtime_identity_module,
        "deployed_runtime_closeout_context",
        lambda *, state_path=None: context,
    )

    def exact_identity(registry_root, *, state_path=None, module_path=None):
        exact = Path(registry_root).resolve() == snapshot_root.resolve()
        return {
            "manifest": {"valid": exact},
            "compatibility": {
                "status": "canonical-read-only" if exact else "stale",
                "mutation_allowed": False,
                "reason_codes": ["canonical-registry-read-only"] if exact else ["test-mismatch"],
            },
            "registry": {
                "role": "canonical-runtime-snapshot" if exact else None,
                "head": deployed_commit if exact else current_head,
                "dirty": False,
            },
        }

    monkeypatch.setattr(
        runtime_identity_module,
        "bureau_runtime_identity",
        exact_identity,
    )

    observation_scope = f"test:{task_id}:proof"
    evidence_item = {
        "schema_version": 1,
        "kind": closure_observer.EVIDENCE_KIND,
        "criterion_id": "proof",
        "evidence_type": "manual_observation",
        "source": {
            "authority": "manual",
            "reference": "operator:runtime-closeout-test",
        },
        "observed_at": legacy.utc_now(),
        "revision": {
            "task_sha256": claimed["run"]["task_sha256"],
            "plan_sha256": claimed["run"]["plan_sha256"],
            "observation_scope": observation_scope,
        },
        "facts": {
            "accepted": True,
            "observer": "evidence-producer",
            "observation": "runtime closeout behavior confirmed",
            "observation_scope": observation_scope,
        },
    }
    evidence_directory = store.state_root / closure_observer.EVIDENCE_DIRECTORY
    evidence_directory.mkdir(parents=True, exist_ok=True)
    evidence_path = evidence_directory / f"{run_id}.json"
    evidence_bundle = {
        "schema_version": 1,
        "kind": closure_observer.EVIDENCE_BUNDLE_KIND,
        "run_id": run_id,
        "task_id": task_id,
        "task_sha256": claimed["run"]["task_sha256"],
        "plan_sha256": claimed["run"]["plan_sha256"],
        "evidence": {"proof": evidence_item},
    }
    evidence_path.write_text(json.dumps(evidence_bundle), encoding="utf-8")
    if authenticate_evidence:
        closure_observer.record_manual_acceptance_authentication(
            store,
            run_id,
            "proof",
            expected_evidence_sha256=legacy.sha256_json(evidence_item),
            reviewer="independent-reviewer",
        )
    return {
        "root": root,
        "store": store,
        "dispatcher": dispatcher,
        "intent": intent,
        "claimed": claimed,
        "database": database,
        "run_id": run_id,
        "task_id": task_id,
        "deployed_commit": deployed_commit,
        "current_head": current_head,
        "snapshot_root": snapshot_root,
        "evidence_path": evidence_path,
        "evidence_bundle": evidence_bundle,
        "runtime_identity_module": runtime_identity_module,
        "initial_state": claimed["run"]["state"],
    }


def _orphan_closeout_case(case, *, release_pickup_leases: bool = True):
    with case["store"].immediate() as connection:
        connection.execute(
            "UPDATE runs SET heartbeat_at='2000-01-01T00:00:00Z' WHERE run_id=?",
            (case["run_id"],),
        )
    reconciled = case["dispatcher"].reconcile(stale_after=1)
    assert reconciled["orphaned"] == [case["run_id"]]
    orphaned = case["store"].run(case["run_id"])
    assert orphaned["state"] == "orphaned"
    assert orphaned["error"] == bureau_v2.ORPHANED_STALE_WORKER_ERROR
    assert orphaned["reservations"] == []
    if release_pickup_leases:
        connection = sqlite3.connect(case["database"])
        connection.execute(
            "DELETE FROM leases WHERE owner_id=?",
            (case["intent"]["lease_owner_id"],),
        )
        connection.commit()
        connection.close()
    return orphaned


def _closeout_event_types(case) -> list[str]:
    with case["store"].connect() as connection:
        return [
            str(row["event_type"])
            for row in connection.execute(
                "SELECT event_type FROM events WHERE run_id=? ORDER BY event_id",
                (case["run_id"],),
            ).fetchall()
        ]


def _apply_runtime_refresh_authority_lifecycle(
    case, *, consume_source: str = "runtime-refresh-authority-consumption"
):
    case["store"].import_registry_task_specs(Registry.load(case["root"]))
    baseline = case["store"].task_spec(case["task_id"])
    assert baseline is not None
    baseline_spec = json.loads(json.dumps(baseline["spec"]))
    baseline_sha256 = baseline["spec_sha256"]
    baseline_revision = baseline["revision"]
    intent_sha256 = "1" * 64
    target_sha256 = "2" * 64
    result_sha256 = "3" * 64
    binding = {
        "schema_version": 1,
        "kind": "bureau_runtime_refresh_authority_target_binding",
        "task_id": case["task_id"],
        "authority_revision": baseline_revision,
        "authority_spec_sha256": baseline_sha256,
        "intent_sha256": intent_sha256,
        "target_sha256": target_sha256,
        "bound_at": "2026-08-19T14:57:00Z",
    }
    bound_spec = json.loads(json.dumps(baseline_spec))
    bound_spec["metadata"]["runtime_refresh_authority"]["target_binding_receipt"] = binding
    bound = case["store"].put_task_spec(
        bound_spec,
        idempotency_key=f"runtime-refresh-bind:{case['task_id']}:{intent_sha256}",
        expected_revision=baseline_revision,
        source="runtime-refresh-authority-target-binding",
    )
    consumption = {
        "schema_version": 1,
        "kind": "bureau_runtime_refresh_authority_consumption",
        "task_id": case["task_id"],
        "authority_revision": baseline_revision,
        "authority_spec_sha256": baseline_sha256,
        "intent_sha256": intent_sha256,
        "target_sha256": target_sha256,
        "result_sha256": result_sha256,
        "status": "consumed",
        "consumed_at": "2026-08-19T14:57:06Z",
    }
    consumed_spec = json.loads(json.dumps(bound["spec"]))
    consumed_spec["metadata"]["runtime_refresh_authority"]["consumption"] = consumption
    consumed = case["store"].put_task_spec(
        consumed_spec,
        idempotency_key=f"runtime-refresh-consume:{case['task_id']}:{result_sha256}",
        expected_revision=bound["revision"],
        source=consume_source,
    )
    return {
        "baseline": baseline,
        "bound": bound,
        "consumed": consumed,
        "intent_sha256": intent_sha256,
        "target_sha256": target_sha256,
        "result_sha256": result_sha256,
    }


def test_normal_complete_stays_fail_closed_during_deploy_lag(
    registry_factory, tmp_path, monkeypatch, capsys
):
    case = _prepare_runtime_closeout_case(
        registry_factory, tmp_path, monkeypatch
    )
    evidence_path = tmp_path / "normal-completion-evidence.json"
    evidence_path.write_text(
        json.dumps({"proof": {"result": "passed"}}),
        encoding="utf-8",
    )
    blocked_identity = {
        "registry": {
            "bureau_project": True,
            "dirty": False,
            "root": str(case["root"]),
        },
        "compatibility": {
            "status": "stale",
            "mutation_allowed": False,
            "reason_codes": ["release-registry-identity-mismatch"],
        },
    }
    monkeypatch.setattr(
        bureau_cli, "bureau_runtime_identity", lambda *args, **kwargs: blocked_identity
    )

    result = bureau_cli.main(
        [
            "--root",
            str(case["root"]),
            "--state-root",
            str(case["store"].state_root),
            "--json",
            "complete",
            case["run_id"],
            "--evidence",
            str(evidence_path),
        ]
    )
    output = json.loads(capsys.readouterr().out)

    assert result == 2
    assert output["result"]["status"] == "stale-runtime-blocked"
    assert output["result"]["reason_codes"] == [
        "release-registry-identity-mismatch"
    ]
    assert output["runtime_identity"]["compatibility"]["reason_codes"] == [
        "release-registry-identity-mismatch"
    ]
    assert case["store"].run(case["run_id"])["state"] == case["initial_state"]


def test_runtime_closeout_uses_typed_closure_and_releases_own_leases(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(
        registry_factory, tmp_path, monkeypatch
    )
    preexisting_closeout_root = (
        case["store"].state_root / "runtime-closeout" / case["run_id"]
    )
    preexisting_closeout_root.mkdir(parents=True)

    result = bureau_v2.runtime_closeout(
        case["store"],
        case["run_id"],
        case["evidence_path"],
        resource_db=case["database"],
    )

    assert result["status"] == "succeeded"
    assert result["deployed_source_commit"] == case["deployed_commit"]
    assert result["exact_registry_head"] == case["deployed_commit"]
    assert result["exact_registry_dirty"] is False
    assert result["canonical_registry_root"] == str(case["snapshot_root"])
    assert result["authenticated_criterion_ids"] == ["proof"]
    assert result["authoritative_run_state"] == "succeeded"
    assert result["temporary_resources_removed"] is True
    assert case["store"].run(case["run_id"])["state"] == "succeeded"
    connection = sqlite3.connect(case["database"])
    assert connection.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0
    connection.close()
    assert not preexisting_closeout_root.exists()


def test_runtime_closeout_prefers_state_store_task_over_older_runtime_registry(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(
        registry_factory, tmp_path, monkeypatch
    )
    case["store"].import_registry_task_specs(Registry.load(case["root"]))
    current = case["store"].task_spec(case["task_id"])
    assert current is not None
    assert (
        task_revision_sha256(current["spec"])
        == case["claimed"]["run"]["task_sha256"]
    )

    snapshot_task_path = (
        case["snapshot_root"] / "registry" / "tasks" / f"{case['task_id']}.json"
    )
    stale_snapshot_task = json.loads(snapshot_task_path.read_text())
    stale_snapshot_task["title"] = "older immutable runtime Registry projection"
    snapshot_task_path.write_text(json.dumps(stale_snapshot_task), encoding="utf-8")
    assert (
        task_revision_sha256(stale_snapshot_task)
        != case["claimed"]["run"]["task_sha256"]
    )

    result = bureau_v2.runtime_closeout(
        case["store"],
        case["run_id"],
        case["evidence_path"],
        resource_db=case["database"],
    )

    assert result["status"] == "succeeded"
    assert case["store"].run(case["run_id"])["state"] == "succeeded"


def _apply_repository_identity_rebind_lifecycle(
    case,
    *,
    source: str = "repository-identity-rebind",
    semantic_mutator=None,
    import_registry: bool = True,
):
    if import_registry:
        case["store"].import_registry_task_specs(Registry.load(case["root"]))
    baseline = case["store"].task_spec(case["task_id"])
    assert baseline is not None
    baseline_spec = json.loads(json.dumps(baseline["spec"]))
    repository_claims = [
        claim
        for claim in baseline_spec["claims"]
        if claim.get("mode") == "write" and claim.get("isolation") == "worktree"
    ]
    assert len(repository_claims) == 1
    old_resource_id = repository_claims[0]["resource"]
    new_resource_id = f"{old_resource_id}.rebound"
    old_repository_path = baseline_spec["execution"]["working_repository"]
    new_repository_path = f"{old_repository_path}-rebound"
    preview = task_specs.preview_repository_identity_rebind(
        baseline_spec,
        old_resource_id=old_resource_id,
        new_resource_id=new_resource_id,
        old_repository_path=old_repository_path,
        new_repository_path=new_repository_path,
    )
    resulting_spec = json.loads(json.dumps(preview["spec"]))
    if semantic_mutator is not None:
        semantic_mutator(resulting_spec)
    resulting_sha256 = task_specs.task_spec_digest(resulting_spec)
    idempotency_key = task_specs.repository_identity_rebind_idempotency_key(
        task_id=case["task_id"],
        expected_revision=baseline["revision"],
        expected_spec_sha256=baseline["spec_sha256"],
        resulting_spec_sha256=resulting_sha256,
        old_resource_id=old_resource_id,
        new_resource_id=new_resource_id,
        old_repository_path=old_repository_path,
        new_repository_path=new_repository_path,
    )
    with case["store"].immediate() as connection:
        rebound = task_specs._put_validated_material(
            connection,
            resulting_spec,
            idempotency_key=idempotency_key,
            expected_revision=baseline["revision"],
            source=source,
        )
    return {"baseline": baseline, "rebound": rebound, "idempotency_key": idempotency_key}


def test_runtime_closeout_rejects_repository_rebind_for_active_run(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    lifecycle = _apply_repository_identity_rebind_lifecycle(case)
    assert lifecycle["rebound"]["revision"] == lifecycle["baseline"]["revision"] + 1

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )

    assert exc.value.code == "task-revision-changed"
    assert case["store"].run(case["run_id"])["state"] == case["initial_state"]


def test_runtime_closeout_historical_orphan_accepts_complete_repository_rebind_chain(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    orphaned = _orphan_closeout_case(case)
    first = _apply_repository_identity_rebind_lifecycle(case)
    second = _apply_repository_identity_rebind_lifecycle(case, import_registry=False)
    assert second["rebound"]["revision"] == first["baseline"]["revision"] + 2

    result = bureau_v2.runtime_closeout(
        case["store"],
        case["run_id"],
        case["evidence_path"],
        resource_db=case["database"],
    )

    closed = case["store"].run(case["run_id"])
    assert result["status"] == "succeeded"
    assert result["historical_orphaned_repository_rebind"] is True
    assert result["historical_pickup_lease_status"]["status"] == (
        "terminal-released-or-expired"
    )
    assert closed["run_id"] == orphaned["run_id"]
    assert closed["state"] == "succeeded"
    assert closed["task_sha256"] == orphaned["task_sha256"]
    assert closed["plan_sha256"] == orphaned["plan_sha256"]
    assert closed["envelope_sha256"] == orphaned["envelope_sha256"]
    stored_receipt = case["store"].receipt(case["run_id"])
    assert stored_receipt is not None
    assert stored_receipt["task_sha256"] == orphaned["task_sha256"]
    rebind_verification = stored_receipt["historical_repository_rebind"]
    assert rebind_verification["schema_version"] == 1
    assert rebind_verification["kind"] == "bureau_historical_repository_rebind_verification"
    assert rebind_verification["source_task_sha256"] == orphaned["task_sha256"]
    assert rebind_verification["verified_task_sha256"] != orphaned["task_sha256"]
    assert rebind_verification["baseline_revision"] < rebind_verification["verified_revision"]
    assert rebind_verification["orphan_event_id"] > 0
    assert len(rebind_verification["rebind_chain_sha256"]) == 64
    assert rebind_verification["transition_count"] == (
        rebind_verification["verified_revision"] - rebind_verification["baseline_revision"]
    )
    current_task = case["store"].task_spec(case["task_id"])
    assert current_task is not None
    current_write_claims = [
        claim
        for claim in current_task["spec"]["claims"]
        if claim.get("mode") == "write" and claim.get("isolation") == "worktree"
    ]
    assert len(current_write_claims) == 1
    current_resource_id = current_write_claims[0]["resource"]
    (case["root"] / "registry/resources/current-rebound.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": current_resource_id,
                "type": "component",
                "parent": "repo",
            }
        ),
        encoding="utf-8",
    )
    dispatcher = Dispatcher(Registry.load(case["root"]), case["store"])
    with case["store"].connect() as connection:
        overlays = case["store"].overlays(connection, dispatcher.registry)
        status = connection.execute(
            "SELECT state,task_sha256,plan_sha256 FROM task_status WHERE task_id=?",
            (case["task_id"],),
        ).fetchone()
    assert status is not None
    assert status["state"] == "verified"
    assert status["task_sha256"] == dispatcher.registry.tasks[case["task_id"]].sha256
    assert status["plan_sha256"] == orphaned["plan_sha256"]
    with case["store"].connect() as verification_connection:
        stamp = bureau_v2._current_verification_stamp(
            dispatcher.registry,
            case["task_id"],
            verification_connection.execute(
                "SELECT * FROM task_status WHERE task_id=?", (case["task_id"],)
            ).fetchone(),
            verification_connection,
            None,
        )
    assert stamp is not None
    assert stamp["receipt_sha256"] == stored_receipt["receipt_sha256"]

    legacy_receipt = dict(stored_receipt)
    legacy_receipt.pop("historical_repository_rebind")
    legacy_receipt.pop("receipt_sha256")
    legacy_receipt_sha256 = legacy.sha256_json(legacy_receipt)
    legacy_receipt["receipt_sha256"] = legacy_receipt_sha256
    with case["store"].immediate() as verification_connection:
        verification_connection.execute(
            "UPDATE receipts SET receipt_json=?,receipt_sha256=? WHERE run_id=?",
            (
                legacy.canonical_json(legacy_receipt),
                legacy_receipt_sha256,
                case["run_id"],
            ),
        )
        verification_connection.execute(
            "UPDATE task_status SET receipt_sha256=? WHERE task_id=?",
            (legacy_receipt_sha256, case["task_id"]),
        )
    with case["store"].connect() as verification_connection:
        unbacked_row = verification_connection.execute(
            "SELECT * FROM task_status WHERE task_id=?", (case["task_id"],)
        ).fetchone()
        unbacked_stamp = bureau_v2._current_verification_stamp(
            dispatcher.registry,
            case["task_id"],
            unbacked_row,
            verification_connection,
            None,
        )
        unbacked_overlays = case["store"].overlays(
            verification_connection, dispatcher.registry
        )
    assert unbacked_stamp is None
    assert unbacked_overlays[case["task_id"]] == "stale"
    assert overlays[case["task_id"]] == "verified"
    assert (
        dispatcher._task_reverification_candidate(
            dispatcher.registry.tasks[case["task_id"]], overlays[case["task_id"]]
        )
        is False
    )
    assert "run-orphan-resumed" not in _closeout_event_types(case)


def test_runtime_closeout_historical_orphan_rejects_rebind_that_predates_orphaning(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _apply_repository_identity_rebind_lifecycle(case)
    _orphan_closeout_case(case)

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )

    assert exc.value.code == "task-revision-changed"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"
    assert "run-orphan-resumed" not in _closeout_event_types(case)


def test_runtime_closeout_historical_orphan_rejects_post_orphan_duplicate_of_pre_orphan_rebind(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    lifecycle = _apply_repository_identity_rebind_lifecycle(case)
    with case["store"].connect() as connection:
        original_event = connection.execute(
            "SELECT event_schema_version,payload_json,created_at FROM events "
            "WHERE event_type=? ORDER BY event_id DESC LIMIT 1",
            (task_specs.TASK_SPEC_EVENT_TYPE,),
        ).fetchone()
    assert original_event is not None
    original_payload = task_specs.validate_event_payload(
        json.loads(str(original_event["payload_json"]))
    )
    assert original_payload["revision"] == lifecycle["rebound"]["revision"]

    _orphan_closeout_case(case)
    with case["store"].immediate() as connection:
        connection.execute(
            "INSERT INTO events("
            "run_id,event_type,event_schema_version,activity_id,payload_json,created_at"
            ") VALUES(NULL,?,?,NULL,?,?)",
            (
                task_specs.TASK_SPEC_EVENT_TYPE,
                int(original_event["event_schema_version"]),
                str(original_event["payload_json"]),
                str(original_event["created_at"]),
            ),
        )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"], case["run_id"], case["evidence_path"], resource_db=case["database"]
        )

    assert exc.value.code == "task-revision-changed"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"
    assert "run-orphan-resumed" not in _closeout_event_types(case)


def test_runtime_closeout_historical_orphan_scopes_task_spec_event_scan_to_task(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(case)

    unrelated_payload = json.dumps(
        {
            "schema_version": task_specs.TASK_SPEC_EVENT_SCHEMA_VERSION,
            "task_id": "unrelated-task",
            "revision": 1,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    with case["store"].immediate() as connection:
        for _ in range(256):
            connection.execute(
                "INSERT INTO events("
                "run_id,event_type,event_schema_version,activity_id,payload_json,created_at"
                ") VALUES(NULL,?,?,NULL,?,?)",
                (
                    task_specs.TASK_SPEC_EVENT_TYPE,
                    task_specs.TASK_SPEC_EVENT_SCHEMA_VERSION,
                    unrelated_payload,
                    legacy.utc_now(),
                ),
            )
        connection.execute(
            "INSERT INTO events("
            "run_id,event_type,event_schema_version,activity_id,payload_json,created_at"
            ") VALUES(NULL,?,?,NULL,?,?)",
            (
                task_specs.TASK_SPEC_EVENT_TYPE,
                task_specs.TASK_SPEC_EVENT_SCHEMA_VERSION,
                "not-json",
                legacy.utc_now(),
            ),
        )

    result = bureau_v2.runtime_closeout(
        case["store"],
        case["run_id"],
        case["evidence_path"],
        resource_db=case["database"],
    )

    assert result["status"] == "succeeded"
    assert case["store"].run(case["run_id"])["state"] == "succeeded"


def test_runtime_closeout_historical_orphan_rejects_wrong_error(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(case)
    with case["store"].immediate() as connection:
        connection.execute(
            "UPDATE runs SET error=? WHERE run_id=?",
            ("manually orphaned for another reason", case["run_id"]),
        )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"], case["run_id"], case["evidence_path"], resource_db=case["database"]
        )

    assert exc.value.code == "runtime-closeout-run-not-active"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"


def test_runtime_closeout_historical_orphan_rejects_missing_orphan_event(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(case)
    with case["store"].immediate() as connection:
        connection.execute(
            "DELETE FROM events WHERE run_id=? AND event_type='run-orphaned'",
            (case["run_id"],),
        )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"], case["run_id"], case["evidence_path"], resource_db=case["database"]
        )

    assert exc.value.code == "historical-orphaned-closeout-ineligible"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"


def test_runtime_closeout_historical_orphan_rejects_resumed_lifecycle(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(case)
    with case["store"].immediate() as connection:
        case["store"].event(
            connection, "run-orphan-resumed", {"reason": "test"}, case["run_id"]
        )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"], case["run_id"], case["evidence_path"], resource_db=case["database"]
        )

    assert exc.value.code == "historical-orphaned-closeout-ineligible"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"


@pytest.mark.parametrize("state", ["failed", "cancelled", "succeeded"])
def test_runtime_closeout_historical_orphan_rejects_other_terminal_states(
    registry_factory, tmp_path, monkeypatch, state
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(case)
    with case["store"].immediate() as connection:
        connection.execute(
            "UPDATE runs SET state=? WHERE run_id=?", (state, case["run_id"])
        )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"], case["run_id"], case["evidence_path"], resource_db=case["database"]
        )

    assert exc.value.code == "runtime-closeout-run-not-active"
    assert case["store"].run(case["run_id"])["state"] == state


def test_runtime_closeout_historical_orphan_rechecks_pickup_lease_after_evidence_authentication(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(case)
    original_authenticate = closure_observer.authenticate_state_evidence

    def authenticate_and_reacquire(*args, **kwargs):
        authenticated = original_authenticate(*args, **kwargs)
        metadata = {
            "task_id": case["intent"]["task_id"],
            "run_id": case["intent"]["run_id"],
            "claim_intent_sha256": case["intent"]["intent_sha256"],
        }
        metadata_json = json.dumps(
            metadata, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        metadata_sha256 = hashlib.sha256(metadata_json.encode("utf-8")).hexdigest()
        now = int(time.time())
        connection = sqlite3.connect(case["database"])
        connection.execute(
            "INSERT INTO leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (
                case["intent"]["required_resource_keys"][0],
                case["intent"]["lease_owner_id"],
                "reacquired during evidence authentication",
                now,
                now,
                now + 3600,
                metadata_sha256,
                metadata_json,
            ),
        )
        connection.commit()
        connection.close()
        return authenticated

    monkeypatch.setattr(
        closure_observer, "authenticate_state_evidence", authenticate_and_reacquire
    )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )

    assert exc.value.code == "historical-orphaned-pickup-lease-still-live"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"


def test_runtime_closeout_historical_orphan_holds_pickup_write_barrier_through_terminalization(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(case)
    original_complete = bureau_v2._complete_run_after_typed_evaluation
    barrier_observed = []

    def complete_while_probing_barrier(*args, **kwargs):
        contender = sqlite3.connect(case["database"], timeout=0, isolation_level=None)
        try:
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                contender.execute("BEGIN IMMEDIATE")
            barrier_observed.append(True)
        finally:
            contender.close()
        return original_complete(*args, **kwargs)

    monkeypatch.setattr(
        bureau_v2,
        "_complete_run_after_typed_evaluation",
        complete_while_probing_barrier,
    )

    result = bureau_v2.runtime_closeout(
        case["store"],
        case["run_id"],
        case["evidence_path"],
        resource_db=case["database"],
    )

    assert barrier_observed == [True]
    assert result["status"] == "succeeded"
    assert case["store"].run(case["run_id"])["state"] == "succeeded"


def test_runtime_closeout_historical_orphan_rejects_live_execution_lease(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case, release_pickup_leases=False)
    _apply_repository_identity_rebind_lifecycle(case)

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"], case["run_id"], case["evidence_path"], resource_db=case["database"]
        )

    assert exc.value.code == "historical-orphaned-pickup-lease-still-live"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"


def test_runtime_closeout_historical_orphan_rejects_short_lived_execution_lease(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case, release_pickup_leases=False)
    _apply_repository_identity_rebind_lifecycle(case)
    connection = sqlite3.connect(case["database"])
    cursor = connection.execute(
        "UPDATE leases SET expires_at_unix=? WHERE owner_id=?",
        (int(time.time()) + 20, case["intent"]["lease_owner_id"]),
    )
    assert cursor.rowcount > 0
    connection.commit()
    connection.close()

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"], case["run_id"], case["evidence_path"], resource_db=case["database"]
        )

    assert exc.value.code == "historical-orphaned-pickup-lease-still-live"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"



def test_historical_orphan_pickup_status_rejects_partially_released_execution_leases(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    intent = dict(case["intent"])
    original_key = intent["required_resource_keys"][0]
    second_key = f"{original_key}-second"
    intent["required_resource_keys"] = sorted([original_key, second_key])
    _binding, database = coordinated_lease_database(
        tmp_path / "partial-release-leases", intent
    )
    connection = sqlite3.connect(database)
    cursor = connection.execute(
        "DELETE FROM leases WHERE resource_key=? AND owner_id=?",
        (original_key, intent["lease_owner_id"]),
    )
    assert cursor.rowcount == 1
    connection.commit()
    connection.close()
    status = bureau_v2._historical_pickup_lease_status(
        intent, resource_db=database
    )
    assert status["status"] == "terminal-release-pending"
    assert status["resource_key"] == second_key


def test_runtime_closeout_historical_orphan_rejects_live_execution_lease_metadata_drift(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case, release_pickup_leases=False)
    _apply_repository_identity_rebind_lifecycle(case)
    resource_key = case["intent"]["required_resource_keys"][0]
    connection = sqlite3.connect(case["database"])
    row = connection.execute(
        "SELECT metadata_json FROM leases WHERE resource_key=? AND owner_id=?",
        (resource_key, case["intent"]["lease_owner_id"]),
    ).fetchone()
    assert row is not None
    metadata = json.loads(row[0])
    metadata["run_id"] = "different-still-live-run"
    metadata_json = json.dumps(
        metadata, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    metadata_sha256 = hashlib.sha256(metadata_json.encode("utf-8")).hexdigest()
    cursor = connection.execute(
        "UPDATE leases SET metadata_sha256=?,metadata_json=? "
        "WHERE resource_key=? AND owner_id=?",
        (
            metadata_sha256,
            metadata_json,
            resource_key,
            case["intent"]["lease_owner_id"],
        ),
    )
    assert cursor.rowcount == 1
    connection.commit()
    connection.close()

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"], case["run_id"], case["evidence_path"], resource_db=case["database"]
        )

    assert exc.value.code == "historical-orphaned-pickup-lease-still-live"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"

def test_runtime_closeout_historical_orphan_rejects_newer_active_run_for_same_task(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(case)
    newer_run_id = f"{case['run_id']}-newer"
    with case["store"].immediate() as connection:
        row = connection.execute(
            "SELECT * FROM runs WHERE run_id=?", (case["run_id"],)
        ).fetchone()
        assert row is not None
        newer = dict(row)
        now = legacy.utc_now()
        connection.execute(
            "INSERT INTO workers(worker_id,kind,capabilities_json,heartbeat_at) "
            "VALUES(?,?,?,?)",
            ("newer-same-task-worker", "agent", '["repository"]', now),
        )
        newer.update(
            {
                "run_id": newer_run_id,
                "worker_id": "newer-same-task-worker",
                "state": "running",
                "error": None,
                "dispatch_request_id": None,
                "external_system": None,
                "external_id": None,
                "external_state": None,
                "external_observed_at": None,
                "created_at": now,
                "updated_at": now,
                "heartbeat_at": now,
            }
        )
        columns = list(newer)
        placeholders = ",".join("?" for _ in columns)
        connection.execute(
            f"INSERT INTO runs({','.join(columns)}) VALUES({placeholders})",
            tuple(newer[column] for column in columns),
        )
    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )
    assert exc.value.code == "historical-orphaned-closeout-ineligible"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"
    assert case["store"].run(newer_run_id)["state"] == "running"


def test_runtime_closeout_historical_orphan_rejects_active_reservation(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(case)
    with case["store"].immediate() as connection:
        connection.execute(
            "INSERT INTO reservations(run_id,resource_id,mode,amount,created_at) "
            "VALUES (?,?,?,?,?)",
            (case["run_id"], "repo.synthetic", "write", 1, legacy.utc_now()),
        )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"], case["run_id"], case["evidence_path"], resource_db=case["database"]
        )

    assert exc.value.code == "historical-orphaned-closeout-ineligible"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"


def test_runtime_closeout_historical_orphan_rejects_external_executor_binding(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(case)
    with case["store"].immediate() as connection:
        connection.execute(
            "UPDATE runs SET external_system=?,external_id=? WHERE run_id=?",
            ("test-executor", "still-active", case["run_id"]),
        )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"], case["run_id"], case["evidence_path"], resource_db=case["database"]
        )

    assert exc.value.code == "historical-orphaned-closeout-ineligible"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"


def test_runtime_closeout_historical_orphan_rejects_plan_sha_drift(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(case)
    initiative_id = case["claimed"]["envelope"]["task"]["initiative"]
    initiative_path = case["snapshot_root"] / "registry" / "initiatives" / "main.json"
    initiative = json.loads(initiative_path.read_text(encoding="utf-8"))
    assert initiative["id"] == initiative_id
    initiative["current_plan"] = {"repository": "test-drift", "path": "docs/drift.md"}
    initiative_path.write_text(json.dumps(initiative), encoding="utf-8")

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"], case["run_id"], case["evidence_path"], resource_db=case["database"]
        )

    assert exc.value.code == "plan-revision-changed"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"


@pytest.mark.parametrize(
    "semantic_mutator",
    [
        lambda spec: spec.__setitem__("title", "semantic drift"),
        lambda spec: spec["depends_on"].append("BUR-TEST-001-T999"),
        lambda spec: spec["acceptance"][0].__setitem__("assertion", "changed proof"),
        lambda spec: spec["claims"][1].__setitem__("amount", 2),
        lambda spec: spec["execution"].__setitem__(
            "policy",
            "autonomous"
            if spec["execution"].get("policy") != "autonomous"
            else "review-before-effect",
        ),
    ],
    ids=["title", "dependency", "acceptance", "claim", "execution"],
)
def test_runtime_closeout_rejects_repository_rebind_source_without_semantic_equivalence(
    registry_factory, tmp_path, monkeypatch, semantic_mutator
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(case, semantic_mutator=semantic_mutator)

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )

    assert exc.value.code == "task-revision-changed"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"


def test_runtime_closeout_rejects_repository_rebind_with_wrong_source(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(
        case, source="test-forged-repository-identity-rebind"
    )
    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )
    assert exc.value.code == "task-revision-changed"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"


def test_runtime_closeout_rejects_repository_rebind_without_mutation_receipt(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    lifecycle = _apply_repository_identity_rebind_lifecycle(case)
    with case["store"].immediate() as connection:
        connection.execute(
            "DELETE FROM task_spec_mutations WHERE idempotency_key=?",
            (lifecycle["idempotency_key"],),
        )
    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )
    assert exc.value.code == "task-revision-changed"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"


def test_runtime_closeout_rejects_repository_rebind_with_partial_mutation_receipt(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    lifecycle = _apply_repository_identity_rebind_lifecycle(case)
    with case["store"].immediate() as connection:
        connection.execute(
            "UPDATE task_spec_mutations SET expected_revision=NULL WHERE idempotency_key=?",
            (lifecycle["idempotency_key"],),
        )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )

    assert exc.value.code == "task-revision-changed"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"


def test_runtime_closeout_rejects_repository_rebind_with_mismatched_mutation_receipt(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    lifecycle = _apply_repository_identity_rebind_lifecycle(case)
    with case["store"].immediate() as connection:
        connection.execute(
            "UPDATE task_spec_mutations SET requested_sha256=? WHERE idempotency_key=?",
            ("0" * 64, lifecycle["idempotency_key"]),
        )
    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )

    assert exc.value.code == "task-revision-changed"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"


def test_runtime_closeout_rejects_semantic_drift_after_repository_rebind(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(case)
    current = case["store"].task_spec(case["task_id"])
    assert current is not None
    drifted_spec = json.loads(json.dumps(current["spec"]))
    drifted_spec["title"] = "post-rebind semantic drift"
    with case["store"].immediate() as connection:
        task_specs._put_validated_material(
            connection,
            drifted_spec,
            idempotency_key=f"test-post-rebind-drift:{case['task_id']}",
            expected_revision=current["revision"],
            source="test-post-rebind-semantic-drift",
        )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )

    assert exc.value.code == "task-revision-changed"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"


def test_runtime_closeout_rejects_ambiguous_baseline_before_repository_rebind(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    case["store"].import_registry_task_specs(Registry.load(case["root"]))
    baseline = case["store"].task_spec(case["task_id"])
    assert baseline is not None
    baseline_spec = json.loads(json.dumps(baseline["spec"]))
    drifted_spec = json.loads(json.dumps(baseline_spec))
    drifted_spec["title"] = "temporary semantic drift"

    with case["store"].immediate() as connection:
        drifted = task_specs._put_validated_material(
            connection,
            drifted_spec,
            idempotency_key=f"test-ambiguous-baseline-drift:{case['task_id']}",
            expected_revision=baseline["revision"],
            source="test-semantic-drift",
        )
        restored = task_specs._put_validated_material(
            connection,
            baseline_spec,
            idempotency_key=f"test-ambiguous-baseline-restore:{case['task_id']}",
            expected_revision=drifted["revision"],
            source="test-semantic-return",
        )
    assert restored["spec_sha256"] == baseline["spec_sha256"]
    assert restored["revision"] > baseline["revision"]

    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(case, import_registry=False)

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )

    assert exc.value.code == "task-revision-changed"
    assert case["store"].run(case["run_id"])["state"] == "orphaned"



def test_runtime_closeout_historical_orphan_allows_no_pickup_resource_requirement(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(registry_factory, tmp_path, monkeypatch)
    _orphan_closeout_case(case)
    _apply_repository_identity_rebind_lifecycle(case)
    no_resource_intent = dict(case["intent"])
    no_resource_intent["required_resource_keys"] = []
    no_resource_status = bureau_v2._historical_pickup_lease_status(
        no_resource_intent, resource_db=case["database"]
    )
    assert no_resource_status == {"status": "not-required"}
    monkeypatch.setattr(
        bureau_v2,
        "_historical_pickup_lease_status",
        lambda *_args, **_kwargs: no_resource_status,
    )

    result = bureau_v2.runtime_closeout(
        case["store"],
        case["run_id"],
        case["evidence_path"],
        resource_db=case["database"],
    )

    assert result["status"] == "succeeded"
    assert result["historical_pickup_lease_status"] == {"status": "not-required"}
    assert case["store"].run(case["run_id"])["state"] == "succeeded"

def test_runtime_closeout_accepts_canonical_runtime_refresh_authority_receipts(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(
        registry_factory,
        tmp_path,
        monkeypatch,
        with_runtime_refresh_authority=True,
    )
    lifecycle = _apply_runtime_refresh_authority_lifecycle(case)
    assert lifecycle["consumed"]["revision"] == lifecycle["baseline"]["revision"] + 2
    assert (
        task_revision_sha256(lifecycle["consumed"]["spec"])
        != case["claimed"]["run"]["task_sha256"]
    )

    result = bureau_v2.runtime_closeout(
        case["store"],
        case["run_id"],
        case["evidence_path"],
        resource_db=case["database"],
    )

    assert result["status"] == "succeeded"
    assert case["store"].run(case["run_id"])["state"] == "succeeded"


def test_runtime_closeout_rejects_semantic_drift_after_runtime_refresh_receipts(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(
        registry_factory,
        tmp_path,
        monkeypatch,
        with_runtime_refresh_authority=True,
    )
    lifecycle = _apply_runtime_refresh_authority_lifecycle(case)
    changed = json.loads(json.dumps(lifecycle["consumed"]["spec"]))
    changed["title"] = "concurrent semantic drift after runtime refresh"
    case["store"].put_task_spec(
        changed,
        idempotency_key=f"test-runtime-closeout-post-refresh-drift:{case['task_id']}",
        expected_revision=lifecycle["consumed"]["revision"],
        source="test semantic mutation after runtime refresh",
    )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )

    assert exc.value.code == "task-revision-changed"
    assert case["store"].run(case["run_id"])["state"] == case["initial_state"]


def test_runtime_closeout_rejects_forged_runtime_refresh_mutation_source(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(
        registry_factory,
        tmp_path,
        monkeypatch,
        with_runtime_refresh_authority=True,
    )
    _apply_runtime_refresh_authority_lifecycle(
        case, consume_source="test-forged-runtime-refresh-consumption"
    )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )

    assert exc.value.code == "task-revision-changed"
    assert case["store"].run(case["run_id"])["state"] == case["initial_state"]


def test_runtime_closeout_rejects_true_state_store_task_drift_after_claim(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(
        registry_factory, tmp_path, monkeypatch
    )
    case["store"].import_registry_task_specs(Registry.load(case["root"]))
    current = case["store"].task_spec(case["task_id"])
    assert current is not None
    changed = json.loads(json.dumps(current["spec"]))
    changed["title"] = "concurrent authoritative StateStore revision"
    case["store"].put_task_spec(
        changed,
        idempotency_key=f"test-runtime-closeout-drift:{case['task_id']}",
        expected_revision=current["revision"],
        source="test concurrent StateStore mutation",
    )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )

    assert exc.value.code == "task-revision-changed"
    assert exc.value.details["task_authority"] == "bureau-state-store-task-specs"
    assert exc.value.details["task_spec_revision"] == current["revision"] + 1
    assert case["store"].run(case["run_id"])["state"] == case["initial_state"]


def test_runtime_closeout_cli_routes_through_canonical_runtime_snapshot(
    registry_factory, tmp_path, monkeypatch, capsys
):
    case = _prepare_runtime_closeout_case(
        registry_factory, tmp_path, monkeypatch
    )
    canonical_identity = {
        "registry": {
            "bureau_project": True,
            "role": "canonical-runtime-snapshot",
            "root": str(case["snapshot_root"]),
            "head": case["deployed_commit"],
            "origin_main": case["deployed_commit"],
            "head_equals_origin_main": True,
            "dirty": False,
        },
        "manifest": {
            "valid": True,
            "source_commit": case["deployed_commit"],
            "canonical_registry": {
                "valid": True,
                "root": str(case["snapshot_root"]),
                "source_commit": case["deployed_commit"],
            },
        },
        "compatibility": {
            "status": "canonical-read-only",
            "mutation_allowed": False,
            "reason_codes": ["canonical-registry-read-only"],
        },
    }
    monkeypatch.setattr(
        bureau_cli,
        "resolve_registry_root",
        lambda _value: (case["snapshot_root"], "canonical-runtime-default"),
    )
    monkeypatch.setattr(
        bureau_cli,
        "bureau_runtime_identity",
        lambda *args, **kwargs: json.loads(json.dumps(canonical_identity)),
    )
    monkeypatch.setattr(
        bureau_cli,
        "runtime_closeout",
        lambda store, run_id, evidence_path: bureau_v2.runtime_closeout(
            store,
            run_id,
            evidence_path,
            resource_db=case["database"],
        ),
    )

    result = bureau_cli.main(
        [
            "--state-root",
            str(case["store"].state_root),
            "--json",
            "complete",
            case["run_id"],
            "--evidence",
            str(case["evidence_path"]),
            "--exact-runtime",
        ]
    )
    output = json.loads(capsys.readouterr().out)

    assert result == 0
    assert output["result"]["status"] == "succeeded"
    assert output["result"]["canonical_registry_root"] == str(case["snapshot_root"])
    assert case["store"].run(case["run_id"])["state"] == "succeeded"


def test_runtime_closeout_requires_canonical_evidence_path(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(
        registry_factory, tmp_path, monkeypatch
    )
    copied = tmp_path / "copied-evidence.json"
    copied.write_text(
        json.dumps(case["evidence_bundle"]),
        encoding="utf-8",
    )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            copied,
            resource_db=case["database"],
        )
    assert exc.value.code == "runtime-closeout-evidence-path-invalid"
    assert case["store"].run(case["run_id"])["state"] == case["initial_state"]


def test_runtime_closeout_rejects_symlink_canonical_evidence(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(
        registry_factory, tmp_path, monkeypatch
    )
    target = case["evidence_path"].with_name("evidence-target.json")
    case["evidence_path"].rename(target)
    case["evidence_path"].symlink_to(target)

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )
    assert exc.value.code == "runtime-closeout-evidence-invalid"
    assert case["store"].run(case["run_id"])["state"] == case["initial_state"]


def test_runtime_closeout_rejects_revision_drifted_evidence_bundle(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(
        registry_factory, tmp_path, monkeypatch
    )
    bundle = dict(case["evidence_bundle"])
    bundle["task_sha256"] = "0" * 64
    case["evidence_path"].write_text(json.dumps(bundle), encoding="utf-8")

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )
    assert exc.value.code == "runtime-closeout-evidence-binding-invalid"
    assert case["store"].run(case["run_id"])["state"] == case["initial_state"]


def test_runtime_closeout_requires_independent_evidence_authentication(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(
        registry_factory,
        tmp_path,
        monkeypatch,
        authenticate_evidence=False,
    )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )
    assert exc.value.code == "runtime-closeout-evidence-authentication-unavailable"
    assert case["store"].run(case["run_id"])["state"] == case["initial_state"]
    assert not (
        case["store"].state_root / "runtime-closeout" / case["run_id"]
    ).exists()


def test_runtime_closeout_missing_temporary_lease_stops_before_state_mutation(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(
        registry_factory,
        tmp_path,
        monkeypatch,
        with_closeout_lease=False,
    )

    with pytest.raises(
        bureau_v2.RunStateConflict,
        match="temporary closeout lease",
    ) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )
    assert exc.value.code == "runtime-closeout-temporary-lease-invalid"
    assert case["store"].run(case["run_id"])["state"] == case["initial_state"]


def test_runtime_closeout_missing_pickup_lease_stops_before_state_mutation(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(
        registry_factory, tmp_path, monkeypatch
    )
    missing_key = case["intent"]["required_resource_keys"][0]
    connection = sqlite3.connect(case["database"])
    connection.execute(
        "DELETE FROM leases WHERE resource_key=?",
        (missing_key,),
    )
    connection.commit()
    connection.close()

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )
    assert exc.value.code == "runtime-closeout-pickup-lease-invalid"
    assert case["store"].run(case["run_id"])["state"] == case["initial_state"]


def test_runtime_closeout_dirty_canonical_identity_stops_before_state_mutation(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(
        registry_factory, tmp_path, monkeypatch
    )
    runtime_identity_module = case["runtime_identity_module"]
    monkeypatch.setattr(
        runtime_identity_module,
        "bureau_runtime_identity",
        lambda *args, **kwargs: {
            "manifest": {"valid": True},
            "compatibility": {
                "status": "canonical-read-only",
                "mutation_allowed": False,
                "reason_codes": ["canonical-registry-read-only"],
            },
            "registry": {
                "role": "canonical-runtime-snapshot",
                "head": case["deployed_commit"],
                "dirty": True,
            },
        },
    )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )
    assert exc.value.code == "runtime-closeout-exact-identity-mismatch"
    assert case["store"].run(case["run_id"])["state"] == case["initial_state"]


def test_runtime_closeout_exact_identity_mismatch_stops_before_state_mutation(
    registry_factory, tmp_path, monkeypatch
):
    case = _prepare_runtime_closeout_case(
        registry_factory, tmp_path, monkeypatch
    )
    runtime_identity_module = case["runtime_identity_module"]
    monkeypatch.setattr(
        runtime_identity_module,
        "bureau_runtime_identity",
        lambda *args, **kwargs: {
            "manifest": {"valid": False},
            "compatibility": {
                "status": "stale",
                "mutation_allowed": False,
                "reason_codes": ["release-registry-identity-mismatch"],
            },
            "registry": {
                "head": case["deployed_commit"],
                "dirty": False,
            },
        },
    )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )
    assert exc.value.code == "runtime-closeout-exact-identity-mismatch"
    assert case["store"].run(case["run_id"])["state"] == case["initial_state"]


@pytest.mark.parametrize(
    ("field", "expected_code"),
    [
        ("task_sha256", "task-revision-changed"),
        ("plan_sha256", "plan-revision-changed"),
    ],
)
def test_runtime_closeout_revision_drift_stops_before_state_mutation(
    registry_factory, tmp_path, monkeypatch, field, expected_code
):
    case = _prepare_runtime_closeout_case(
        registry_factory, tmp_path, monkeypatch
    )
    original = bureau_v2._authoritative_close_revision

    def drifted_revision(registry, task_id, *, run_id=None):
        revision = original(registry, task_id, run_id=run_id)
        return bureau_v2.replace(
            revision,
            **{field: "0" * 64},
        )

    monkeypatch.setattr(
        bureau_v2,
        "_authoritative_close_revision",
        drifted_revision,
    )

    with pytest.raises(bureau_v2.RunStateConflict) as exc:
        bureau_v2.runtime_closeout(
            case["store"],
            case["run_id"],
            case["evidence_path"],
            resource_db=case["database"],
        )
    assert exc.value.code == expected_code
    assert case["store"].run(case["run_id"])["state"] == case["initial_state"]

def test_runtime_closeout_cli_contract_parses_exact_runtime_options():
    args = bureau_cli.parser().parse_args(
        [
            "complete",
            "BUR-RUN-TEST",
            "--evidence",
            "/tmp/evidence.json",
            "--exact-runtime",
        ]
    )
    assert args.command == "complete"
    assert args.exact_runtime is True

    with pytest.raises(SystemExit):
        bureau_cli.parser().parse_args(
            [
                "complete",
                "BUR-RUN-TEST",
                "--evidence",
                "/tmp/evidence.json",
                "--exact-runtime",
                "--resource-db",
                "/tmp/fake-resources.sqlite3",
            ]
        )


@pytest.mark.parametrize(
    "scenario",
    [
        "current-missing",
        "explicit-pin",
        "legacy",
        "remote-drift",
        "no-lease",
        "remote-unavailable",
        "object-disappears",
        "wrong-branch",
        "wrong-worktree",
        "remote-replaced",
        "wrong-base-dir",
        "dirty-worktree",
        "clean-replay",
    ],
)
def test_followup_remote_baseline_probe(registry_factory, tmp_path, monkeypatch, scenario):
    from bureau import fetch_orchestration as fetch
    from bureau import repo_scan

    monkeypatch.setattr(
        repo_scan, "DEFAULT_DISCOVERY_REGISTRY", tmp_path / "nonexistent-discovery.json"
    )
    root = registry_factory(1, mode="write")
    tid = prepare_coordinated_registry(root)
    historical = git_output(root, "rev-parse", "HEAD")
    plan = root / "registry/initiatives/main.json"
    v = json.loads(plan.read_text())
    v["current_plan"] = {
        "repository": root.name,
        "path": "docs/plan.md",
        "commit": historical,
        "document_sha256": "3" * 64,
    }
    plan.write_text(json.dumps(v))
    # A real independent remote with a commit that does not exist in the source.
    remote = tmp_path / "remote.git"
    git_output(root, "clone", "--bare", str(root), str(remote))
    git_output(root, "remote", "add", "origin", str(remote))
    writer = tmp_path / "writer"
    git_output(root, "clone", str(remote), str(writer))
    git_output(writer, "config", "user.email", "test@example.invalid")
    git_output(writer, "config", "user.name", "Test")

    def advance(message):
        (writer / "new-module.txt").write_text(message)
        git_output(writer, "add", "new-module.txt")
        git_output(writer, "commit", "-m", message)
        git_output(writer, "push", "origin", "main")
        return git_output(writer, "rev-parse", "HEAD")

    current = advance("current")
    assert (
        subprocess.run(
            ["git", "-C", str(root), "cat-file", "-e", current], capture_output=True
        ).returncode
        != 0
    )
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    spec = json.loads(json.dumps(registry.tasks[tid].raw))
    if scenario == "explicit-pin":
        spec["execution"]["baseline_commit"] = historical
    store.put_task_spec(
        spec,
        idempotency_key="probe-initial",
        expected_revision=None,
        source="legacy-git-import"
        if scenario == "legacy"
        else "operator-intake-authorized-proposal",
    )
    spec["title"] = "Later revision"
    store.put_task_spec(
        spec,
        idempotency_key="probe-second",
        expected_revision=1,
        source="operator-intake-authorized-proposal",
    )
    # Canonical Registry snapshots require the dispatcher's bound runtime identity.
    # Isolate the gate's environment, not the forwarding contract.
    identity = {"test_runtime_identity": True}

    def runtime_gate(*args, **kwargs):
        assert kwargs["runtime_identity"] is identity
        return {"execution_blocked": False}

    monkeypatch.setattr(fetch, "_runtime_gate", runtime_gate)
    dispatcher = Dispatcher(registry, store, runtime_identity=identity)
    if scenario == "remote-unavailable":
        git_output(root, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
        with pytest.raises(bureau_v2.legacy.StateError, match="current baseline"):
            dispatcher.claim_intent(
                "operator",
                ("repository",),
                task_id=tid,
                base_dir=tmp_path / "worktrees",
                approved=True,
            )
        return
    intent = dispatcher.claim_intent(
        "operator", ("repository",), task_id=tid, base_dir=tmp_path / "worktrees", approved=True
    )["intent"]
    expected = historical if scenario in {"explicit-pin", "legacy"} else current
    assert intent["workspace"]["baseline_commit"] == expected
    assert (
        subprocess.run(
            ["git", "-C", str(root), "cat-file", "-e", current], capture_output=True
        ).returncode
        != 0
    )
    if scenario == "remote-drift":
        advance("newer")
    if scenario == "remote-replaced":
        other = tmp_path / "replacement.git"
        git_output(root, "clone", "--bare", str(remote), str(other))
        git_output(root, "remote", "set-url", "origin", str(other))
    if scenario == "object-disappears":
        from contextlib import contextmanager

        original_immediate = store.immediate

        @contextmanager
        def lose_object():
            with original_immediate() as connection:
                # Model an object lost between the out-of-lock import and claim CAS.
                original_git = bureau_v2._git

                def unavailable(repo, *args, **kwargs):
                    if args[:2] == ("cat-file", "-t") and args[2] == current:
                        return subprocess.CompletedProcess(args, 1, "", "missing object")
                    return original_git(repo, *args, **kwargs)

                with monkeypatch.context() as patch:
                    patch.setattr(bureau_v2, "_git", unavailable)
                    yield connection

        monkeypatch.setattr(store, "immediate", lose_object)
    binding, database = coordinated_lease_database(
        tmp_path / "leases",
        intent,
        omit=set(intent["required_resource_keys"]) if scenario == "no-lease" else None,
    )
    if scenario in {"remote-drift", "no-lease", "object-disappears", "remote-replaced"}:
        with pytest.raises(bureau_v2.legacy.StateError, match=r"current baseline|lease"):
            dispatcher.commit_claim_intent(intent, binding, resource_db=database)
        if scenario != "object-disappears":
            assert (
                subprocess.run(
                    ["git", "-C", str(root), "cat-file", "-e", current], capture_output=True
                ).returncode
                != 0
            )
        with store.connect() as c:
            assert (
                c.execute(
                    "SELECT COUNT(*) FROM runs WHERE run_id=?", (intent["run_id"],)
                ).fetchone()[0]
                == 0
            )
        return
    claimed = dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    assert claimed["status"] == "claimed"
    assert claimed["envelope"]["baseline_commit"] == expected
    if scenario in {"wrong-branch", "wrong-worktree"}:
        branch = intent["workspace"]["workspace_branch"]
        destination = Path(intent["workspace"]["workspace_path"])
        if scenario == "wrong-branch":
            git_output(root, "branch", branch, historical)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            git_output(root, "worktree", "add", "-b", branch, str(destination), historical)
        with pytest.raises(bureau_v2.legacy.StateError, match="baseline"):
            bureau_v2.create_workspace(registry, store, intent["run_id"], tmp_path / "worktrees")
        assert git_output(root, "rev-parse", branch) == historical
        assert not store.run(intent["run_id"])["workspace_path"]
        return
    if scenario == "wrong-base-dir":
        wrong_root = tmp_path / "wrong-root"
        with pytest.raises(bureau_v2.legacy.StateError, match="workspace identity"):
            bureau_v2.create_workspace(registry, store, intent["run_id"], wrong_root)
        assert not wrong_root.exists()
        assert not store.run(intent["run_id"])["workspace_path"]
        return
    if scenario in {"dirty-worktree", "clean-replay"}:
        branch = intent["workspace"]["workspace_branch"]
        destination = Path(intent["workspace"]["workspace_path"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        git_output(root, "worktree", "add", "-b", branch, str(destination), current)
        if scenario == "dirty-worktree":
            (destination / "new-module.txt").write_text("unbound changes")
            with pytest.raises(bureau_v2.legacy.StateError, match="dirty"):
                bureau_v2.create_workspace(registry, store, intent["run_id"])
            assert (destination / "new-module.txt").read_text() == "unbound changes"
            assert not store.run(intent["run_id"])["workspace_path"]
            return
    # The current follow-up derives its planned destination without another input.
    base_dir = tmp_path / "worktrees" if scenario in {"explicit-pin", "legacy"} else None
    run = bureau_v2.create_workspace(registry, store, intent["run_id"], base_dir)
    worktree = Path(run["workspace_path"])
    assert str(worktree) == intent["workspace"]["workspace_path"]
    assert git_output(worktree, "rev-parse", "HEAD") == expected
    assert (worktree / "new-module.txt").exists() == (scenario not in {"explicit-pin", "legacy"})
    assert git_output(root, "rev-parse", "HEAD") == historical
    assert git_output(root, "rev-parse", "refs/remotes/origin/main") == historical
    assert not (root / ".git/FETCH_HEAD").exists()


@pytest.mark.parametrize(
    "source,pinned",
    [
        ("operator-intake-authorized-proposal", False),
        ("operator-intake-authorized-proposal", True),
        ("legacy-git-import", False),
    ],
)
def test_claim_next_followup_baseline_requires_native_pickup(
    registry_factory, tmp_path, monkeypatch, source, pinned
):
    root = registry_factory(1, mode="write")
    historical = init_clean_origin_main(root)
    plan_path = root / "registry/initiatives/main.json"
    plan = json.loads(plan_path.read_text())
    plan["current_plan"] = {
        "repository": root.name,
        "path": "docs/plan.md",
        "commit": historical,
        "document_sha256": "3" * 64,
    }
    plan_path.write_text(json.dumps(plan))
    registry, store, _ = setup(root, tmp_path, monkeypatch)
    tid = next(iter(registry.tasks))
    spec = json.loads(json.dumps(registry.tasks[tid].raw))
    if pinned:
        spec["execution"]["baseline_commit"] = historical
    store.put_task_spec(
        spec,
        idempotency_key="claim-next-provenance",
        expected_revision=None,
        source=source,
    )
    dispatcher = Dispatcher(registry, store)
    if source == "operator-intake-authorized-proposal" and not pinned:
        with pytest.raises(NoEligibleTask, match="requires coordinated pickup"):
            dispatcher.claim_next("worker", ("repository",), reconcile_first=False)
        assert not store.list_runs()
    else:
        claimed = dispatcher.claim_next("worker", ("repository",), reconcile_first=False)
        assert claimed["envelope"]["baseline_commit"] == historical


def _declared_multirepo_fixture(tmp_path, *, extra_keys=(), alias=False):
    from types import SimpleNamespace

    roots = (tmp_path / "primary", tmp_path / "secondary")
    for root in roots:
        root.mkdir()
        (root / "edit.py").write_text("pass\n")
    primary, secondary = roots
    files = [f"path:{root / 'edit.py'}" for root in roots]
    execution = {
        "mode": "interactive-agent",
        "policy": "review-before-effect",
        "working_repository": str(primary),
        "grabowski_resources": [*files, *extra_keys],
    }
    resources = {
        key: legacy.Resource(key, "git-repository", None, None, str(root), None, f"repo:{root}")
        for key, root in zip(("repo.primary", "repo.secondary"), roots, strict=True)
    }
    claims = [
        legacy.Claim("repo.primary", "write", isolation="worktree"),
        legacy.Claim("repo.secondary", "write"),
    ]
    if alias:
        resources["component.secondary"] = legacy.Resource(
            "component.secondary", "component", "repo.secondary", None,
            None, None, f"repo:{secondary}",
        )
        claims.append(legacy.Claim("component.secondary", "read"))
    raw = {"id": "MULTI-TEST", "execution": execution, "claims": [c.as_dict() for c in claims]}
    task = legacy.Task(
        id="MULTI-TEST", initiative="TEST", title="Multi-repo scope", state="ready",
        depends_on=(), capabilities=(), lane="now", rank=1, execution=execution,
        claims=tuple(claims), acceptance=(), raw=raw, sha256="0" * 64,
    )
    return task, SimpleNamespace(resources=resources, tasks={}), roots, set(files)


def _declared_multirepo_pr(resource, path, *, complete=True):
    return bureau_v2.OpenPullRequestReservation(
        run_id=f"pr:{resource}:1", resource=resource, mode="write-blocker", amount=1,
        repository=f"test/{resource}", number=1, file_scope_complete=complete,
        changed_paths=(path,), changed_file_count=1,
    )


@pytest.mark.parametrize("with_pr", [False, True])
def test_declared_multirepo_projection_independent_of_open_prs(tmp_path, with_pr):
    task, registry, roots, expected = _declared_multirepo_fixture(tmp_path)
    reservations = (
        [_declared_multirepo_pr(key, "other.py") for key in registry.resources]
        if with_pr else []
    )
    scope = bureau_v2._task_open_pr_scope_assessment(
        task, reservations, registry, declared_repo_scopes=True,
    )
    assert scope["requires_evidence"] is True
    assert bureau_v2._uses_declared_repo_scope_projection({"open_pr_nonconflict": scope})
    assert set(scope["requested_scopes"]) == set(registry.resources)
    assert all(
        item["classification"] == "scope-ready" and item["paths"] == ["edit.py"]
        for item in scope["requested_scopes"].values()
    )
    assert all(
        item["classification"] == "scope-proven-disjoint" for item in scope["reservations"]
    )
    assert bureau_v2._coordinated_grabowski_resource_keys(
        registry.resources, task, scope
    ) == expected
    # A legacy, already issued intent keeps its original broad lease contract.
    old = bureau_v2._task_open_pr_scope_assessment(task, [], registry)
    assert not old["requires_evidence"]
    assert not bureau_v2._uses_declared_repo_scope_projection({"open_pr_nonconflict": old})
    assert bureau_v2._coordinated_grabowski_resource_keys(
        registry.resources, task, old
    ) == expected | {f"repo:{root}" for root in roots}


@pytest.mark.parametrize("complete,path,classification", [
    (True, "edit.py", "scope-conflict"),
    (False, "other.py", "repository-blocked"),
])
def test_declared_multirepo_projection_keeps_pr_conflict_checks(
    tmp_path, complete, path, classification,
):
    task, registry, _, _ = _declared_multirepo_fixture(tmp_path)
    pr = _declared_multirepo_pr("repo.secondary", path, complete=complete)
    scope = bureau_v2._task_open_pr_scope_assessment(
        task, [pr], registry, declared_repo_scopes=True,
    )
    assert scope["reservations"][0]["classification"] == classification


@pytest.mark.parametrize(
    "case", ["explicit", "alias", "unbound", "symlink", "directory", "hardlink"],
)
def test_declared_multirepo_projection_preserves_broad_or_unsafe_scope(tmp_path, case):
    task, registry, roots, expected = _declared_multirepo_fixture(tmp_path, alias=case == "alias")
    primary, secondary = roots
    if case == "explicit":
        task.execution["grabowski_resources"].append(f"repo:{secondary}")
    elif case == "unbound":
        task.execution["grabowski_resources"].append(f"path:{tmp_path / 'outside.py'}")
    elif case == "symlink":
        (secondary / "edit.py").unlink()
        (secondary / "edit.py").symlink_to(primary / "edit.py")
    elif case == "directory":
        (secondary / "edit.py").unlink()
        (secondary / "edit.py").mkdir()
    elif case == "hardlink":
        (secondary / "other.py").hardlink_to(secondary / "edit.py")
    scope = bureau_v2._task_open_pr_scope_assessment(
        task, [], registry, declared_repo_scopes=True,
    )
    keys = bureau_v2._coordinated_grabowski_resource_keys(registry.resources, task, scope)
    assert f"repo:{secondary}" in keys
    assert expected <= keys
    if case == "unbound":
        assert f"repo:{primary}" in keys
    if case in {"explicit", "symlink", "directory", "hardlink"}:
        assert scope["requested_scopes"]["repo.secondary"]["classification"] == "scope-required"


@pytest.mark.parametrize("with_pr", [False, True])
def test_declared_multirepo_preserves_custom_registered_repo_guard(tmp_path, with_pr):
    from dataclasses import replace

    task, registry, _, expected = _declared_multirepo_fixture(tmp_path)
    custom_key = "component:secondary-guard"
    registry.resources["repo.secondary"] = replace(
        registry.resources["repo.secondary"], grabowski_key=custom_key,
    )
    reservations = (
        [_declared_multirepo_pr("repo.secondary", "other.py")] if with_pr else []
    )
    scope = bureau_v2._task_open_pr_scope_assessment(
        task, reservations, registry, declared_repo_scopes=True,
    )
    assert scope["requested_scopes"]["repo.secondary"]["classification"] == "scope-ready"
    assert bureau_v2._coordinated_grabowski_resource_keys(
        registry.resources, task, scope
    ) == expected | {custom_key}


@pytest.mark.parametrize("legacy_issuance", [False, True])
def test_declared_multirepo_coordinated_intent_and_commit(
    registry_factory, tmp_path, monkeypatch, legacy_issuance,
):
    root = registry_factory(1, mode="write")
    second = tmp_path / "secondary-repo"
    second.mkdir()
    (second / "edit.py").write_text("pass\n")
    init_clean_origin_main(second)
    (root / "edit.py").write_text("pass\n")
    resource_path = root / "registry/resources/1.json"
    resource = json.loads(resource_path.read_text())
    resource["grabowski_key"] = f"repo:{root}"
    resource_path.write_text(json.dumps(resource))
    (root / "registry/resources/secondary.json").write_text(json.dumps({
        "schema_version": 1, "id": "repo.secondary", "type": "git-repository",
        "parent": "root", "path": str(second), "grabowski_key": f"repo:{second}",
    }))
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    paths = [f"path:{p / 'edit.py'}" for p in (root, second)]
    task["execution"].update({
        "policy": "review-before-effect", "grabowski_resources": paths,
    })
    task["claims"] = [
        {"resource": "repo", "mode": "write", "isolation": "worktree"},
        {"resource": "repo.secondary", "mode": "write", "isolation": "none"},
    ]
    task_path.write_text(json.dumps(task))
    init_clean_origin_main(root)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    original = bureau_v2._task_open_pr_scope_assessment
    with monkeypatch.context() as m:
        if legacy_issuance:
            def historical(*args, **kwargs):
                kwargs.pop("declared_repo_scopes", None)
                return original(*args, **kwargs)
            m.setattr(bureau_v2, "_task_open_pr_scope_assessment", historical)
        intent = dispatcher.claim_intent(
            "operator", ("repository",), task_id=task["id"], approved=True,
        )["intent"]
    expected = set(paths)
    if legacy_issuance:
        expected.update(f"repo:{p}" for p in (root, second))
    assert set(intent["required_resource_keys"]) == expected
    assert bureau_v2._uses_declared_repo_scope_projection(
        intent["operator_approval"]
    ) is not legacy_issuance
    binding, database = coordinated_lease_database(tmp_path / "multi-repo-leases", intent)
    claimed = dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    handoff = bureau_v2.grabowski_handoff(registry, store, claimed["run"]["run_id"])
    assert set(handoff["resource_keys"]) == expected
    with store.connect() as connection:
        assert {r.resource for r in store.reservations(connection)} >= {"repo", "repo.secondary"}


def _released_pr_verification(registry_factory, tmp_path, monkeypatch):
    registry, store, dispatcher, run, intent, database, head, pr = _pr_handoff_fixture(
        registry_factory, tmp_path, monkeypatch
    )
    bureau_v2._record_pr_verification_handoff(
        registry, store, run["run_id"], 7, head,
        verify_writer_retired=lambda *_: None, resource_db=database,
    )
    with sqlite3.connect(database) as connection:
        connection.execute("DELETE FROM leases WHERE owner_id=?", (intent["lease_owner_id"],))
    bureau_v2._confirm_pr_handoff_owner_release(
        store, run["run_id"], resource_db=database,
        verify_native_release=lambda *_: _native_pr_release_fixture(intent),
    )
    return registry, store, dispatcher, store.run(run["run_id"]), head, pr


def _proof_item(run, observer="fixture-observer"):
    scope = f"test:{run['task_id']}:proof"
    return {
        "schema_version": 1,
        "kind": "bureau.acceptance_evidence",
        "criterion_id": "proof",
        "evidence_type": "manual_observation",
        "source": {"authority": "manual", "reference": "fixture:production"},
        "observed_at": legacy.utc_now(),
        "revision": {
            "task_sha256": run["task_sha256"],
            "plan_sha256": run["plan_sha256"],
            "observation_scope": scope,
        },
        "facts": {
            "accepted": True, "observer": observer,
            "observation": "fixture function accepted",
            "observation_scope": scope,
        },
    }


def _days_after(timestamp: str, days: float) -> str:
    from datetime import timedelta

    moment = legacy.parse_time(timestamp) + timedelta(days=days)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_orphaned_verification_successor_stages_evidence_but_never_reviews(
    registry_factory, tmp_path, monkeypatch
):
    _, store, _, run, _, _ = _released_pr_verification(registry_factory, tmp_path, monkeypatch)
    run_id, worker = run["run_id"], run["worker_id"]
    heartbeat = run["heartbeat_at"]

    def bind(successor, expected, days):
        return bureau_v2.bind_verification_successor(
            store, run_id, successor_worker_id=successor, expected_producer=expected,
            approval_source="operator:test", now=_days_after(heartbeat, days),
        )

    with pytest.raises(StateError, match="not stale"):
        bind("chatgpt-successor", worker, 0.5)
    with pytest.raises(StateError, match="active producer changed"):
        bind("chatgpt-successor", "someone-else", 2)
    with pytest.raises(StateError, match="differ from every earlier producer"):
        bind(worker, worker, 2)
    with pytest.raises(StateError, match="approval source"):
        bureau_v2.bind_verification_successor(
            store, run_id, successor_worker_id="x", expected_producer=worker,
            approval_source=" ",
        )
    receipt = bind("chatgpt-successor", worker, 2)
    assert receipt["producers"] == [worker, "chatgpt-successor"]
    # The frozen run and its envelope are untouched.
    assert store.run(run_id) == run

    item = _proof_item(run)
    with pytest.raises(StateError, match="active producer"):
        closure_observer.record_manual_acceptance_progress(
            store, run_id, "proof", worker_id=worker, item=item,
        )
    staged = closure_observer.record_manual_acceptance_progress(
        store, run_id, "proof", worker_id="chatgpt-successor", item=item,
    )
    assert staged["requires_independent_authentication"] is True
    for producer in (worker, "chatgpt-successor"):
        with pytest.raises(StateError, match="reviewer must differ"):
            closure_observer.record_manual_acceptance_authentication(
                store, run_id, "proof",
                expected_evidence_sha256=staged["evidence_sha256"], reviewer=producer,
            )

    # A successor that just took over is not orphaned yet.
    with pytest.raises(StateError, match="not stale"):
        bind("third", "chatgpt-successor", 0.5)
    # Staged progress is producer activity, recorded separately from the
    # retired writer's frozen heartbeat. Model it 1.8 days after takeover.
    with store.immediate() as connection:
        changed = connection.execute(
            "UPDATE events SET created_at=? WHERE run_id=? AND event_type='run-heartbeat' "
            "AND json_extract(payload_json,'$.source')='verification-producer-progress' "
            "AND json_extract(payload_json,'$.worker_id')='chatgpt-successor'",
            (_days_after(heartbeat, 1.8), run_id),
        ).rowcount
    assert changed == 1
    with pytest.raises(StateError, match="not stale"):
        bind("third", "chatgpt-successor", 2)
    second = bind("third", "chatgpt-successor", 2.9)
    assert second["producers"] == [worker, "chatgpt-successor", "third"]
    with pytest.raises(StateError, match="differ from every earlier producer"):
        bind(worker, "third", 9)
    with pytest.raises(StateError, match="reviewer must differ"):
        closure_observer.record_manual_acceptance_authentication(
            store, run_id, "proof",
            expected_evidence_sha256=staged["evidence_sha256"], reviewer="chatgpt-successor",
        )
    authenticated = closure_observer.record_manual_acceptance_authentication(
        store, run_id, "proof",
        expected_evidence_sha256=staged["evidence_sha256"], reviewer="independent",
    )
    assert authenticated["status"] == "authenticated"
    assert store.replay_projection()["matches_current"] is True


def test_verification_successor_requires_released_pr_writer(
    registry_factory, tmp_path, monkeypatch
):
    registry, store, _, run, _, database, head, _ = _pr_handoff_fixture(
        registry_factory, tmp_path, monkeypatch
    )
    with pytest.raises(StateError, match="verifying PR run"):
        bureau_v2.bind_verification_successor(
            store, run["run_id"], successor_worker_id="s",
            expected_producer=run["worker_id"], approval_source="operator:test",
            now=_days_after(run["heartbeat_at"], 3),
        )
    bureau_v2._record_pr_verification_handoff(
        registry, store, run["run_id"], 7, head,
        verify_writer_retired=lambda *_: None, resource_db=database,
    )
    with pytest.raises(StateError, match="released PR writer"):
        bureau_v2.bind_verification_successor(
            store, run["run_id"], successor_worker_id="s",
            expected_producer=run["worker_id"], approval_source="operator:test",
            now=_days_after(run["heartbeat_at"], 3),
        )


def test_merged_pr_head_successor_unblocks_closeout_only_with_proven_ancestry(
    registry_factory, tmp_path, monkeypatch, capsys
):
    from bureau import github_observer

    registry, store, dispatcher, run, head, pr = _released_pr_verification(
        registry_factory, tmp_path, monkeypatch
    )
    run_id = run["run_id"]
    final = "c" * 40
    comparison = {
        "status": "ahead", "behind_by": 0,
        "merge_base_commit": {"sha": head}, "base_commit": {"sha": head},
    }

    def github(path, **_):
        return comparison if "/compare/" in path else pr

    monkeypatch.setattr(github_observer, "_workspace_github_api_json", github)
    item = _proof_item(run)
    evidence = {"proof": item}

    def close():
        return closure_observer.reconcile_run(
            registry, store, run_id, evidence, authenticated_criterion_ids={"proof"},
        )

    def bind():
        return bureau_v2.bind_pr_head_successor(
            store, run_id, approval_source="operator:test",
        )

    with pytest.raises(StateError, match="proven merge"):
        bind()
    # Further commits were merged after the handoff: the bound head is stale.
    pr["head"]["sha"] = final
    pr.update(state="closed", merged=True, merged_at=legacy.utc_now(),
              merge_commit_sha="b" * 40)
    assert any(i["run_id"] == run_id for i in dispatcher.reconcile()["unobserved"])
    assert close()["reason"] == "pr-verification-observation-unavailable"

    for change in ({"status": "diverged"}, {"behind_by": 1},
                   {"merge_base_commit": {"sha": "d" * 40}}):
        original = dict(comparison)
        comparison.update(change)
        with pytest.raises(StateError, match="PR head successor unproven"):
            bind()
        comparison.clear()
        comparison.update(original)
    assert bureau_v2.pr_head_successor(store, store.run(run_id)) is None

    def progress():
        capsys.readouterr()
        args = [
            "--root", str(registry.root), "--state-root", str(store.state_root),
            "--json", "--json-envelope", "run", run_id, "--progress",
        ]
        assert bureau_cli.main(args) == 0
        answer = json.loads(capsys.readouterr().out)
        assert answer["runtime_identity"]["command_effect_scope"] == "read_only"
        assert answer["result"]["external_id"] == run["external_id"]
        return answer["result"]

    assert "pr_head_successor_sha" not in progress()
    receipt = bind()
    assert progress()["pr_head_successor_sha"] == final
    assert receipt["binding"]["successor_head_sha"] == final
    assert receipt["binding"]["external_id"] == run["external_id"]
    assert bind()["idempotent"] is True
    assert store.run(run_id)["external_id"] == run["external_id"]
    assert run_id in dispatcher.reconcile()["verifying"]
    result = close()
    assert result["state"] == "terminalized"
    assert store.run(run_id)["state"] == "succeeded"
    assert store.replay_projection()["matches_current"] is True


def test_pr_head_successor_event_must_extend_the_bound_identity():
    from bureau import state_events

    payload = {
        "schema_version": 1,
        "kind": state_events.PR_HEAD_SUCCESSOR_KIND,
        "run_id": "RUN",
        "task_id": "TASK",
        "envelope_sha256": "a" * 64,
        "external_id": "github-pr:o/r#7@" + "1" * 40,
        "repository": "o/r",
        "pull_request": 7,
        "bound_head_sha": "1" * 40,
        "successor_head_sha": "2" * 40,
        "merge_commit_sha": "3" * 40,
        "merged_at": "2026-12-15T00:00:00Z",
        "approval_source": "operator:test",
    }
    state_events.validate_event(state_events.PR_HEAD_SUCCESSOR_EVENT_TYPE, payload, "RUN")
    for change in (
        {"pull_request": 8}, {"successor_head_sha": "1" * 40}, {"approval_source": ""},
        {"run_id": "OTHER"}, {"extra": True},
    ):
        with pytest.raises(state_events.StateEventError):
            state_events.validate_event(
                state_events.PR_HEAD_SUCCESSOR_EVENT_TYPE, {**payload, **change}, "RUN",
            )


@pytest.mark.parametrize("change", ["heartbeat", "reservation", "external_id", "state"])
def test_reconcile_observes_without_writer_and_discards_drift(
    registry_factory, tmp_path, monkeypatch, change,
):
    adapter = FakeAdapter("failed")
    store, dispatcher, run = stale_bound_run(
        registry_factory(1), tmp_path, monkeypatch, adapter
    )
    rid = run["run_id"]
    actual = adapter.observe
    wrote = []

    def competing_observation(external_id):
        # A second writer must make immediate progress before observe returns.
        with store.connect() as other:
            other.execute("PRAGMA busy_timeout=0")
            other.execute("BEGIN IMMEDIATE")
            if change == "reservation":
                other.execute("UPDATE reservations SET amount=amount+1 WHERE run_id=?", (rid,))
            else:
                value = {"heartbeat": "2001-01-01T00:00:00Z",
                         "state": "verifying", "external_id": "replacement"}[change]
                key = "heartbeat_at" if change == "heartbeat" else change
                other.execute(f"UPDATE runs SET {key}=? WHERE run_id=?", (value, rid))
            wrote.append(rid)
        return actual(external_id)

    monkeypatch.setattr(adapter, "observe", competing_observation)
    result = dispatcher.reconcile(1)
    assert wrote == [rid]
    if change == "heartbeat":
        assert result["terminal"] == [rid]
        assert result["unobserved"] == []
        assert not store.run(rid)["reservations"]
    else:
        assert result["terminal"] == result["refreshed"] == []
        assert result["unobserved"][0]["reason"] == "assignment changed during reconciliation"
        assert store.run(rid)["reservations"]
    assert adapter.dispatched == []


def test_reconcile_releases_bureau_before_waiting_for_task_lock(
    registry_factory, tmp_path, monkeypatch,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    adapter = FakeAdapter("succeeded")
    store, dispatcher, run = stale_bound_run(
        registry_factory(1), tmp_path, monkeypatch, adapter
    )
    rid = run["run_id"]
    waiting, registration = Event(), Lock()
    actual = adapter.observe

    def observe(external_id):
        waiting.set()
        with registration:
            return actual(external_id)

    monkeypatch.setattr(adapter, "observe", observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with registration:
            result = pool.submit(dispatcher.reconcile, 1)
            assert waiting.wait(5)
            with store.connect() as other:
                other.execute("PRAGMA busy_timeout=0")
                other.execute("BEGIN IMMEDIATE")
                other.execute("UPDATE runs SET external_id='replacement' WHERE run_id=?", (rid,))
        assert not result.result(timeout=5)["verifying"]
    assert store.run(rid)["external_id"] == "replacement"
    assert adapter.dispatched == []


@pytest.mark.parametrize("heartbeat", [False, True])
def test_reconcile_recovery_rechecks_before_binding(
    registry_factory, tmp_path, monkeypatch, heartbeat,
):
    adapter = FakeAdapter()
    store, dispatcher, run = stale_bound_run(
        registry_factory(1), tmp_path, monkeypatch, adapter
    )
    rid = run["run_id"]
    with store.immediate() as db:
        db.execute("UPDATE runs SET external_id=NULL WHERE run_id=?", (rid,))

    def recover(request_id):
        with store.connect() as other:
            other.execute("PRAGMA busy_timeout=0")
            other.execute("BEGIN IMMEDIATE")
            if heartbeat:
                other.execute("UPDATE runs SET heartbeat_at=?, updated_at=? WHERE run_id=?",
                              (legacy.utc_now(), legacy.utc_now(), rid))
            else:
                other.execute("UPDATE runs SET external_id='winner' WHERE run_id=?", (rid,))
        return "recovered-id"

    monkeypatch.setattr(adapter, "recover", recover)
    result = dispatcher.reconcile(1)
    if heartbeat:
        assert result["recovered"] == [rid]
        assert store.run(rid)["external_id"] == "recovered-id"
    else:
        assert result["recovered"] == result["refreshed"] == []
        assert store.run(rid)["external_id"] == "winner"
    assert adapter.dispatched == []

def test_exact_voluntary_return_never_closes_a_changed_assignment(
    registry_factory, tmp_path, monkeypatch,
):
    from bureau.v2 import fail_run

    _, store, dispatcher = setup(registry_factory(1), tmp_path, monkeypatch)
    rid = dispatcher.claim_next("worker", ("repository",))["run"]["run_id"]
    before = store.run(rid)
    for change in ({"attempt": True}, {"attempt": 2}, {"worker_id": "foreign"},
                   {"reservations": []}, {"heartbeat_at": "old"}, {"envelope_sha256": "0"*64}):
        with pytest.raises(StateError, match="unstarted assignment changed"):
            fail_run(
                store, rid, "no effects", "cancelled", expected_assignment={**before, **change},
            )
    assert store.run(rid) == before
    result = fail_run(store, rid, "no effects", "cancelled", expected_assignment=before)
    assert result["state"] == "cancelled"
    assert result["reservations"] == []


def test_voluntary_return_after_binding_is_rejected(registry_factory, tmp_path, monkeypatch):
    from bureau.v2 import fail_run

    _, store, dispatcher = setup(registry_factory(1), tmp_path, monkeypatch)
    rid = dispatcher.claim_next("worker", ("repository",))["run"]["run_id"]
    old = store.run(rid)
    store.bind(rid, "grabowski-task", "registered")
    for snapshot in (old, store.run(rid)):
        with pytest.raises(StateError, match="unstarted assignment changed"):
            fail_run(store, rid, "no effects", "cancelled", expected_assignment=snapshot)
    assert store.run(rid)["external_id"] == "registered"
