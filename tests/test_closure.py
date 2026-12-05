from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from bureau.closure import (
    AGENT_BRIEF_REQUIRED_FIELDS,
    RepositorySource,
    bind_inventory_candidate,
    inventory_existing_work,
    is_canonical_bureau_task_id,
    load_canonical_task_projection,
    load_canonical_task_states,
    merge_lanes,
    run_closure_cycle,
    select_lanes_for_plan_with_evidence,
    validate_brief,
)


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, text=True, capture_output=True)


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True)
    (repo / "README.md").write_text("main\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "initial")
    git(repo, "switch", "-c", "feat/example")
    (repo / "feature.txt").write_text("feature\n", encoding="utf-8")
    git(repo, "add", "feature.txt")
    git(repo, "commit", "-m", "feature")
    git(repo, "switch", "main")
    return repo


def write_source_registry(tmp_path: Path, repo: Path) -> Path:
    registry = tmp_path / "source-registry.json"
    registry.write_text(
        json.dumps(
            {
                "repositories": [
                    {"name": "repo", "root": str(repo), "source_id": "repo:repo", "enabled": True}
                ]
            }
        ),
        encoding="utf-8",
    )
    return registry


def lane(
    lane_id: str,
    state: str,
    task_id: str | None,
    *,
    repo: str = "/tmp/repo",
    repo_name: str = "repo",
    branch: str = "feat/x",
    finishability: float = 0.5,
) -> dict[str, object]:
    return {
        "lane_id": lane_id,
        "repo": repo,
        "repo_name": repo_name,
        "branch": branch,
        "state": state,
        "task_id": task_id,
        "finishability": finishability,
    }


def test_inventory_finds_unmerged_branch(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    source = RepositorySource("repo", repo, "repo:repo")
    inventory = inventory_existing_work([source])
    assert inventory["candidate_count"] == 1
    candidate = inventory["candidates"][0]
    assert candidate["kind"] == "branch"
    assert candidate["branch"] == "feat/example"
    assert candidate["proposed_state"] == "planned"
    assert candidate["fingerprint"]


def test_run_rejects_unbound_lane_and_records_evidence(tmp_path: Path, monkeypatch) -> None:
    repo = make_repo(tmp_path)
    registry = write_source_registry(tmp_path, repo)
    monkeypatch.setenv("BUREAU_DISCOVERY_REGISTRY", str(registry))
    monkeypatch.setattr("bureau.closure.load_canonical_task_projection", lambda: ({}, {}))
    plan = run_closure_cycle(state_root=tmp_path / "closure")
    assert plan["selected_lane_count"] == 0
    assert plan["briefs"] == []
    assert plan["unbound_selected_rejected_count"] == 1
    rejected = plan["rejected_unbound_lanes"][0]
    assert rejected["branch"] == "feat/example"
    assert rejected["state"] == "planned"
    assert rejected["reason"] == "missing_canonical_bureau_task_id"
    lanes = json.loads((tmp_path / "closure/lanes.json").read_text(encoding="utf-8"))
    assert "existing technical lane" in lanes["lanes"][0]["next_action"]
    assert not lanes["lanes"][0].get("selection_blockers")


def run_binding(task_id: str, worktree: Path, *, eligible: bool = True) -> dict[str, object]:
    return {
        "source": "bureau-state-store-run",
        "task_id": task_id,
        "run_id": "BUR-RUN-test",
        "task_sha256": "a" * 64,
        "plan_sha256": "b" * 64,
        "workspace_path": str(worktree),
        "workspace_branch": "feat/example",
        "eligible": eligible,
    }


def setup_bound_cycle(tmp_path: Path, monkeypatch, state: str):
    repo = make_repo(tmp_path)
    worktree = tmp_path / "bound-worktree"
    git(repo, "worktree", "add", str(worktree), "feat/example")
    registry = write_source_registry(tmp_path, repo)
    monkeypatch.setenv("BUREAU_DISCOVERY_REGISTRY", str(registry))
    task_id = "BUR-2026-001-T999"
    binding = run_binding(task_id, worktree)
    projection = ({task_id: state}, {(str(worktree), "feat/example"): [binding]})
    monkeypatch.setattr("bureau.closure.load_canonical_task_projection", lambda: projection)
    return repo, worktree, task_id


def test_run_selects_bound_lane_and_generates_brief(tmp_path: Path, monkeypatch) -> None:
    from bureau.v2 import closure_bridge_task_ids

    _repo, _worktree, task_id = setup_bound_cycle(tmp_path, monkeypatch, "ready")
    state_root = tmp_path / "closure"
    plan = run_closure_cycle(state_root=state_root)
    assert plan["selected_lane_count"] == 1
    assert plan["unbound_selected_rejected_count"] == 0
    assert plan["canonical_task_bound_count"] == 1
    assert plan["selected_lanes"][0]["task_id"] == task_id
    binding = plan["selected_lanes"][0]["metadata"]["canonical_task_binding"]
    assert binding["run_id"] == "BUR-RUN-test"
    assert closure_bridge_task_ids(state_root / "plan.json") == {task_id}
    brief_path = Path(plan["briefs"][0]["path"])
    brief = json.loads(brief_path.read_text(encoding="utf-8"))
    assert not validate_brief(brief)
    for field in AGENT_BRIEF_REQUIRED_FIELDS:
        assert field in brief


def test_verified_canonical_task_is_not_selected_again(tmp_path: Path, monkeypatch) -> None:
    _repo, worktree, task_id = setup_bound_cycle(tmp_path, monkeypatch, "verified")
    (worktree / "dirty.txt").write_text("preserve this work\n", encoding="utf-8")
    state_root = tmp_path / "closure"
    plan = run_closure_cycle(state_root=state_root)

    assert plan["canonical_task_state_count"] == 1
    assert plan["selected_lane_count"] == 0
    updated = json.loads((state_root / "lanes.json").read_text(encoding="utf-8"))
    bound = [item for item in updated["lanes"] if item.get("task_id") == task_id]
    assert len(bound) == 2  # branch and dirty-worktree candidates
    assert all(item["state"] == "verified" for item in bound)
    assert all(item["metadata"]["canonical_task_state"] == "verified" for item in bound)
    assert (worktree / "dirty.txt").exists()


def test_load_canonical_task_states_uses_authoritative_revision(tmp_path, registry_factory) -> None:
    from bureau.v2 import Registry, StateStore

    root = registry_factory(1)
    registry = Registry.load(root)
    task_id = "BUR-TEST-001-T001"
    db = tmp_path / "state" / "bureau.sqlite3"
    store = StateStore(db)
    store.import_registry_task_specs(registry)
    spec = dict(registry.tasks[task_id].raw)
    assert spec["state"] == "ready"
    spec["state"] = "cancelled"
    store.register_task_spec_with_legacy_import(
        registry, spec, idempotency_key="closure-test-cancel", expected_revision=1, source="test"
    )
    assert Registry.load(root).tasks[task_id].state == "ready"
    assert load_canonical_task_states(root, state_db=db) == {task_id: "cancelled"}


def test_load_real_state_store_run_projection(tmp_path, registry_factory) -> None:
    from bureau.v2 import Dispatcher, Registry, StateStore

    root = registry_factory(1)
    registry = Registry.load(root)
    db = tmp_path / "state" / "bureau.sqlite3"
    store = StateStore(db)
    store.import_registry_task_specs(registry)
    claimed = Dispatcher(registry, store).claim_next("closure-test", ("repository",))
    run = claimed["run"]
    # Deliberately attach synthetic workspace fields to the isolated test DB;
    # no live state or production checkout participates in the fixture.
    worktree = tmp_path / "worktree"
    with store.connect() as connection:
        connection.execute(
            "UPDATE runs SET workspace_path=?, workspace_branch=? WHERE run_id=?",
            (str(worktree), "feat/example", run["run_id"]),
        )
    states, bindings = load_canonical_task_projection(root, state_db=db)
    assert states[run["task_id"]] == "ready"
    binding = bindings[(str(worktree), "feat/example")][0]
    assert binding["task_id"] == run["task_id"]
    assert binding["run_id"] == run["run_id"]
    assert binding["eligible"] is True


def test_unobserved_authority_invalidates_old_plan(tmp_path, monkeypatch) -> None:
    state = tmp_path / "closure"
    state.mkdir()
    (state / "plan.json").write_text(json.dumps({"selected_lane_count": 1}), encoding="utf-8")

    def unavailable():
        raise RuntimeError("StateStore unavailable")

    monkeypatch.setattr("bureau.closure.load_canonical_task_projection", unavailable)
    with pytest.raises(RuntimeError, match="StateStore unavailable"):
        run_closure_cycle(state_root=state)
    plan = json.loads((state / "plan.json").read_text(encoding="utf-8"))
    assert plan["degraded"] is True
    assert plan["selected_lane_count"] == 0
    assert plan["selected_lanes"] == []


def test_binding_does_not_infer_from_branch_or_cross_repository(tmp_path: Path) -> None:
    worktree = tmp_path / "actual"
    binding = run_binding("BUR-2026-001-T999", worktree)
    bindings = {(str(worktree), "feat/example"): [binding]}
    candidate = {"branch": "feat/example", "kind": "branch", "head": "abc"}
    unrelated = {"path": str(tmp_path / "other"), "head": "abc", "dirty": False}
    assert "task_id" not in bind_inventory_candidate(
        dict(candidate), {"feat/example": [unrelated]}, bindings
    )
    tree = {"path": str(worktree), "head": "abc", "dirty": False}
    assert "task_id" not in bind_inventory_candidate(
        {**candidate, "is_cross_repository": True}, {"feat/example": [tree]}, bindings
    )


def test_failed_worktree_status_cannot_establish_binding(tmp_path, monkeypatch) -> None:
    from bureau import closure

    repo, worktree, task_id = setup_bound_cycle(tmp_path, monkeypatch, "ready")
    original_git_stdout = closure.git_stdout

    def status_failure(root, *arguments):
        if root == worktree and arguments == ("status", "--porcelain"):
            return None
        return original_git_stdout(root, *arguments)

    monkeypatch.setattr(closure, "git_stdout", status_failure)
    observed = next(tree for tree in closure.worktrees(repo) if tree["path"] == str(worktree))
    assert "dirty" not in observed
    source = RepositorySource("repo", repo, "repo:repo")
    inventory = inventory_existing_work(
        [source], run_bindings={(str(worktree), "feat/example"): [run_binding(task_id, worktree)]}
    )
    assert all("task_id" not in item for item in inventory["candidates"])


@pytest.mark.parametrize("ambiguous", [False, True])
def test_noncurrent_or_conflicting_run_binding_is_blocked(tmp_path, ambiguous) -> None:
    repo = make_repo(tmp_path)
    worktree = tmp_path / "worktree"
    git(repo, "worktree", "add", str(worktree), "feat/example")
    source = RepositorySource("repo", repo, "repo:repo")
    old_task = "BUR-2026-001-T001"
    bindings = [run_binding(old_task, worktree, eligible=ambiguous)]
    if ambiguous:
        bindings.append(run_binding("BUR-2026-001-T002", worktree))
    inventory = inventory_existing_work(
        [source], run_bindings={(str(worktree), "feat/example"): bindings}
    )
    result = merge_lanes(inventory)
    only = result["lanes"][0]
    assert only["state"] == "blocked"
    assert "canonical_task_binding_conflict" in only["metadata"]
    assert select_lanes_for_plan_with_evidence(result["lanes"])["selected_lanes"] == []


@pytest.mark.parametrize("dirty", [False, True])
def test_resolved_stale_binding_restores_lane(tmp_path, monkeypatch, dirty) -> None:
    _repo, worktree, task_id = setup_bound_cycle(tmp_path, monkeypatch, "ready")
    if dirty:
        (worktree / "dirty.txt").write_text("preserve work", encoding="utf-8")
    key = (str(worktree), "feat/example")
    states = {task_id: "ready"}
    stale = run_binding(task_id, worktree, eligible=False)
    monkeypatch.setattr(
        "bureau.closure.load_canonical_task_projection", lambda: (states, {key: [stale]})
    )
    state = tmp_path / "closure"
    assert run_closure_cycle(state_root=state)["selected_lane_count"] == 0
    before = json.loads((state / "lanes.json").read_text())
    assert all(item["state"] == "blocked" for item in before["lanes"])
    assert all(
        "canonical_task_binding_conflict" in item["metadata"] for item in before["lanes"]
    )
    current = run_binding(task_id, worktree)
    current["run_id"] = "BUR-RUN-current"
    monkeypatch.setattr(
        "bureau.closure.load_canonical_task_projection", lambda: (states, {key: [current, stale]})
    )
    plan = run_closure_cycle(state_root=state)
    assert plan["selected_lane_count"] == 1
    after = json.loads((state / "lanes.json").read_text())
    assert all(item["state"] != "blocked" for item in after["lanes"])
    assert all(
        "canonical_task_binding_conflict" not in item["metadata"] for item in after["lanes"]
    )


@pytest.mark.parametrize("dirty", [False, True])
def test_prless_binding_recovers_after_github_observation_outage(
    tmp_path, monkeypatch, dirty
) -> None:
    repo, worktree, task_id = setup_bound_cycle(tmp_path, monkeypatch, "ready")
    if dirty:
        (worktree / "dirty.txt").write_text("preserve work", encoding="utf-8")
    source = RepositorySource("repo", repo, "repo:repo")
    key = (str(worktree), "feat/example")
    states = {task_id: "ready"}
    stale = run_binding(task_id, worktree, eligible=False)
    current = run_binding(task_id, worktree)
    current["run_id"] = "BUR-RUN-current"
    failed = inventory_existing_work([source], run_bindings={key: [stale]})
    failed["github_observations"] = [
        {"repo": str(repo), "observed_github_state": {"state": "blocked"}}
    ]
    previous = merge_lanes(failed, canonical_task_states=states)
    assert all(item["state"] == "blocked" for item in previous["lanes"])
    assert all(
        item["next_action"] == "resolve conflicting canonical task binding before closure decision"
        for item in previous["lanes"]
    )
    recovered = inventory_existing_work([source], run_bindings={key: [current, stale]})
    recovered["github_observations"] = [
        {"repo": str(repo), "observed_github_state": {"state": "observed", "complete": True}}
    ]
    result = merge_lanes(recovered, previous, canonical_task_states=states)
    assert len(select_lanes_for_plan_with_evidence(result["lanes"])["selected_lanes"]) == 1
    assert all(item["state"] != "blocked" for item in result["lanes"])


def test_previous_pr_keeps_github_observation_blocker(tmp_path, monkeypatch) -> None:
    repo, worktree, task_id = setup_bound_cycle(tmp_path, monkeypatch, "ready")
    source = RepositorySource("repo", repo, "repo:repo")
    key = (str(worktree), "feat/example")
    current = run_binding(task_id, worktree)
    good = inventory_existing_work([source], run_bindings={key: [current]})
    previous = merge_lanes(good)
    old = previous["lanes"][0]
    old["pr"] = 52
    old["observed_github_state"] = {"state": "open"}
    failed = inventory_existing_work([source], run_bindings={key: [current]})
    failed["github_observations"] = [
        {"repo": str(repo), "observed_github_state": {"state": "blocked"}}
    ]
    result = merge_lanes(failed, previous, canonical_task_states={task_id: "ready"})
    item = result["lanes"][0]
    assert item["state"] == "blocked"
    assert item["pr"] == 52
    assert item["next_action"] == "GitHub PR observation blocked; retry before closure decision"
    assert select_lanes_for_plan_with_evidence(result["lanes"])["selected_lanes"] == []


@pytest.mark.parametrize("observation", [
    {"state": "blocked"},
    {"state": "observed", "complete": False},
])
@pytest.mark.parametrize("initially_dirty", [False, True])
def test_task_pr_observation_blocker_applies_to_dirty_alias(
    tmp_path, monkeypatch, observation, initially_dirty
) -> None:
    from bureau.closure import OpenPullRequestObservation

    repo, worktree, task_id = setup_bound_cycle(tmp_path, monkeypatch, "ready")
    source = RepositorySource("repo", repo, "repo:repo")
    bindings = {(str(worktree), "feat/example"): [run_binding(task_id, worktree)]}
    states = {task_id: "ready"}
    pr = {
        "pr": 52,
        "branch": "feat/example",
        "observed_github_state": {
            "state": "open", "merge_state_status": "CLEAN",
            "review_decision": "APPROVED",
        },
    }
    if initially_dirty:
        (worktree / "dirty.txt").write_text("preserve work", encoding="utf-8")
    monkeypatch.setattr(
        "bureau.closure.observe_open_pull_requests",
        lambda root: OpenPullRequestObservation([pr]),
    )
    before = merge_lanes(
        inventory_existing_work([source], run_bindings=bindings),
        canonical_task_states=states,
    )
    assert len(select_lanes_for_plan_with_evidence(before["lanes"])["selected_lanes"]) == 1
    if not initially_dirty:
        (worktree / "dirty.txt").write_text("preserve work", encoding="utf-8")
    monkeypatch.setattr(
        "bureau.closure.observe_open_pull_requests",
        lambda root: OpenPullRequestObservation([], observed=False, complete=False),
    )
    failed = inventory_existing_work([source], run_bindings=bindings)
    failed["github_observations"] = [
        {"repo": str(repo), "observed_github_state": observation}
    ]
    blocked = merge_lanes(failed, before, canonical_task_states=states)
    assert any(item["state"] == "blocked" and item["pr"] == 52 for item in blocked["lanes"])
    assert select_lanes_for_plan_with_evidence(blocked["lanes"])["selected_lanes"] == []
    # A separate task is still eligible. The blocker is neither repository-wide nor permanent.
    unrelated = lane("unrelated", "active", "BUR-2026-001-T998", repo=str(repo))
    assert select_lanes_for_plan_with_evidence(
        [*blocked["lanes"], unrelated]
    )["selected_lanes"] == [unrelated]
    monkeypatch.setattr(
        "bureau.closure.observe_open_pull_requests",
        lambda root: OpenPullRequestObservation([pr]),
    )
    recovered = merge_lanes(
        inventory_existing_work([source], run_bindings=bindings),
        blocked, canonical_task_states=states,
    )
    selected = select_lanes_for_plan_with_evidence(recovered["lanes"])["selected_lanes"]
    assert len(selected) == 1 and selected[0]["task_id"] == task_id


def test_binding_recovery_preserves_unrelated_blocker(tmp_path, monkeypatch) -> None:
    repo, worktree, task_id = setup_bound_cycle(tmp_path, monkeypatch, "ready")
    source = RepositorySource("repo", repo, "repo:repo")
    key = (str(worktree), "feat/example")
    current = run_binding(task_id, worktree)
    good = inventory_existing_work([source], run_bindings={key: [current]})
    lanes = merge_lanes(good)
    old = lanes["lanes"][0]
    old["state"] = "blocked"
    old["next_action"] = "await manual prerequisite"
    stale = inventory_existing_work(
        [source], run_bindings={key: [run_binding(task_id, worktree, eligible=False)]}
    )
    blocked = merge_lanes(stale, lanes)
    assert blocked["lanes"][0]["next_action"] == "await manual prerequisite"
    restored = merge_lanes(good, blocked)
    assert restored["lanes"][0]["state"] == "blocked"
    assert restored["lanes"][0]["next_action"] == "await manual prerequisite"
    assert select_lanes_for_plan_with_evidence(restored["lanes"])["selected_lanes"] == []


def test_lost_current_binding_never_reuses_old_lane(tmp_path, monkeypatch) -> None:
    _repo, worktree, task_id = setup_bound_cycle(tmp_path, monkeypatch, "ready")
    state = tmp_path / "closure"
    assert run_closure_cycle(state_root=state)["selected_lane_count"] == 1
    monkeypatch.setattr(
        "bureau.closure.load_canonical_task_projection", lambda: ({task_id: "ready"}, {})
    )
    assert run_closure_cycle(state_root=state)["selected_lane_count"] == 0
    projection = (
        {task_id: "ready"},
        {(str(worktree), "feat/example"): [run_binding(task_id, worktree)]},
    )
    monkeypatch.setattr("bureau.closure.load_canonical_task_projection", lambda: projection)
    plan = run_closure_cycle(state_root=state)
    assert plan["selected_lane_count"] == 1
    assert "canonical_task_binding_unobserved" not in plan["selected_lanes"][0]["metadata"]


@pytest.mark.parametrize("binding_failure", ["conflict", "unobserved"])
def test_pr_binding_recovery_restores_current_workflow_fields(
    tmp_path, monkeypatch, binding_failure
) -> None:
    from bureau.closure import OpenPullRequestObservation

    _repo, worktree, task_id = setup_bound_cycle(tmp_path, monkeypatch, "ready")
    key = (str(worktree), "feat/example")
    binding = run_binding(task_id, worktree)
    projection = ({task_id: "ready"}, {key: [binding]})
    pr = {
        "pr": 52,
        "branch": "feat/example",
        "observed_github_state": {
            "state": "open", "merge_state_status": "CLEAN",
            "review_decision": "APPROVED",
        },
    }
    monkeypatch.setattr(
        "bureau.closure.observe_open_pull_requests",
        lambda root: OpenPullRequestObservation([pr]),
    )
    state = tmp_path / "closure"
    initial = run_closure_cycle(state_root=state)
    assert initial["selected_lane_count"] == 1
    old = json.loads((state / "lanes.json").read_text())
    old["lanes"][0].update(state="active", next_action="continue earlier work",
                          finishability=0.1)
    (state / "lanes.json").write_text(json.dumps(old))
    preserved = run_closure_cycle(state_root=state)
    assert preserved["selected_lanes"][0]["metadata"]["preserved_lane_state"] == "active"
    unavailable = {key: [run_binding(task_id, worktree, eligible=False)]}
    if binding_failure == "unobserved":
        unavailable = {}
    monkeypatch.setattr(
        "bureau.closure.load_canonical_task_projection",
        lambda: ({task_id: "ready"}, unavailable),
    )
    assert run_closure_cycle(state_root=state)["selected_lane_count"] == 0
    monkeypatch.setattr("bureau.closure.load_canonical_task_projection", lambda: projection)
    recovered = run_closure_cycle(state_root=state)
    assert recovered["selected_lane_count"] == 1
    item = recovered["selected_lanes"][0]
    assert item["next_action"] == item["source_candidate"]["next_best_action"]
    assert item["finishability"] == item["source_candidate"]["finishability"]
    assert "preserved_lane_state" not in item["metadata"]
    assert "github_observation_candidate_state" not in item["metadata"]
    brief = json.loads(Path(recovered["briefs"][0]["path"]).read_text())
    assert brief["goal"] == item["next_action"]


@pytest.mark.parametrize(
    "failure", ["conflict", "unobserved", "github", "incomplete", "disappeared"]
)
def test_operator_pause_survives_transient_failure(tmp_path, monkeypatch, failure) -> None:
    from bureau.closure import OpenPullRequestObservation

    repo, worktree, task_id = setup_bound_cycle(tmp_path, monkeypatch, "ready")
    source = RepositorySource("repo", repo, "repo:repo")
    key = (str(worktree), "feat/example")
    binding = run_binding(task_id, worktree)
    states = {task_id: "ready"}
    pr = {
        "pr": 52, "branch": "feat/example",
        "observed_github_state": {
            "state": "open", "merge_state_status": "CLEAN",
            "review_decision": "APPROVED",
        },
    }
    monkeypatch.setattr(
        "bureau.closure.observe_open_pull_requests",
        lambda root: OpenPullRequestObservation([pr]),
    )
    good = inventory_existing_work([source], run_bindings={key: [binding]})
    initial = merge_lanes(good, canonical_task_states=states)
    held = initial["lanes"][0]
    held.update(state="paused", next_action="operator hold before merge", finishability=0.1)
    bindings = {key: [binding]}
    if failure == "conflict":
        bindings = {key: [run_binding(task_id, worktree, eligible=False)]}
    elif failure == "unobserved":
        bindings = {}
    failed = inventory_existing_work([source], run_bindings=bindings)
    if failure in {"github", "incomplete", "disappeared"}:
        monkeypatch.setattr(
            "bureau.closure.observe_open_pull_requests",
            lambda root: OpenPullRequestObservation([], observed=False, complete=False),
        )
        failed = inventory_existing_work([source], run_bindings=bindings)
        if failure == "incomplete":
            failed["github_observations"] = [{
                "repo": str(repo),
                "observed_github_state": {"state": "observed", "complete": False},
            }]
        elif failure == "disappeared":
            failed["candidates"] = []
    interrupted = merge_lanes(failed, initial, canonical_task_states=states)
    assert interrupted["lanes"][0]["state"] == "paused"
    assert interrupted["lanes"][0]["next_action"] == "operator hold before merge"
    assert select_lanes_for_plan_with_evidence(interrupted["lanes"])["selected_lanes"] == []
    recovered = merge_lanes(good, interrupted, canonical_task_states=states)
    item = recovered["lanes"][0]
    assert item["state"] == "paused"
    assert item["next_action"] == "operator hold before merge"
    assert item["finishability"] == 0.1
    assert select_lanes_for_plan_with_evidence(recovered["lanes"])["selected_lanes"] == []
    # Only an explicit resume removes the operator hold.
    item.update(state="reviewing", next_action="operator resumed")
    resumed = merge_lanes(good, recovered, canonical_task_states=states)
    assert len(select_lanes_for_plan_with_evidence(resumed["lanes"])["selected_lanes"]) == 1


def test_operator_pause_cannot_be_bypassed_by_task_alias(tmp_path, monkeypatch) -> None:
    from bureau.closure import OpenPullRequestObservation

    repo, worktree, task_id = setup_bound_cycle(tmp_path, monkeypatch, "ready")
    source = RepositorySource("repo", repo, "repo:repo")
    bindings = {(str(worktree), "feat/example"): [run_binding(task_id, worktree)]}
    pr = {
        "pr": 52, "branch": "feat/example",
        "observed_github_state": {
            "state": "open", "merge_state_status": "CLEAN",
            "review_decision": "APPROVED",
        },
    }
    monkeypatch.setattr(
        "bureau.closure.observe_open_pull_requests",
        lambda root: OpenPullRequestObservation([pr]),
    )
    states = {task_id: "ready"}
    initial = merge_lanes(
        inventory_existing_work([source], run_bindings=bindings),
        canonical_task_states=states,
    )
    initial["lanes"][0].update(state="paused", next_action="operator hold")
    (worktree / "dirty.txt").write_text("preserve work")
    observed = inventory_existing_work([source], run_bindings=bindings)
    paused = merge_lanes(observed, initial, canonical_task_states=states)
    assert len(paused["lanes"]) == 2
    assert select_lanes_for_plan_with_evidence(paused["lanes"])["selected_lanes"] == []
    unrelated = lane("unrelated", "active", "BUR-2026-001-T998", repo=str(repo))
    selected = select_lanes_for_plan_with_evidence([*paused["lanes"], unrelated])
    assert selected["selected_lanes"] == [unrelated]
    # Completing a task remains authoritative even if a historical lane was paused.
    done = merge_lanes(observed, paused, canonical_task_states={task_id: "verified"})
    assert all(item["state"] == "verified" for item in done["lanes"])


def test_distinct_task_requires_fresh_checkout_identity(tmp_path, monkeypatch) -> None:
    repo, worktree, old_task = setup_bound_cycle(tmp_path, monkeypatch, "ready")
    source = RepositorySource("repo", repo, "repo:repo")
    new_task = "BUR-2026-001-T998"
    key = (str(worktree), "feat/example")
    first = inventory_existing_work(
        [source], run_bindings={key: [run_binding(old_task, worktree)]}
    )
    prior = merge_lanes(first, canonical_task_states={old_task: "ready"})
    states = {old_task: "verified", new_task: "ready"}
    conflicting = inventory_existing_work(
        [source], run_bindings={key: [run_binding(new_task, worktree)]}
    )
    blocked = merge_lanes(conflicting, prior, canonical_task_states=states)
    assert select_lanes_for_plan_with_evidence(blocked["lanes"])["selected_lanes"] == []
    assert blocked["lanes"][0]["metadata"]["canonical_task_binding_conflict"]
    # Preserve the old lane and use a new task-bound branch/worktree, not a JSON edit.
    fresh = tmp_path / "fresh-worktree"
    git(repo, "worktree", "add", "-b", "feat/new-task", str(fresh), "feat/example")
    binding = run_binding(new_task, fresh)
    binding["workspace_branch"] = "feat/new-task"
    inventory = inventory_existing_work(
        [source], run_bindings={
            key: [run_binding(old_task, worktree)],
            (str(fresh), "feat/new-task"): [binding],
        },
    )
    result = merge_lanes(inventory, blocked, canonical_task_states=states)
    selected = select_lanes_for_plan_with_evidence(result["lanes"])["selected_lanes"]
    assert len(selected) == 1
    assert selected[0]["task_id"] == new_task
    assert selected[0]["branch"] == "feat/new-task"
    assert any(item["task_id"] == old_task and item["state"] == "verified"
               for item in result["lanes"])


def test_selection_deduplicates_task_across_candidates() -> None:
    values = [
        lane("branch", "merge_candidate", "BUR-2026-001-T001"),
        lane("dirty", "active", "BUR-2026-001-T001"),
    ]
    assert len(select_lanes_for_plan_with_evidence(values)["selected_lanes"]) == 1


def test_rebinding_clears_derived_unbound_blocker(tmp_path, monkeypatch) -> None:
    from bureau.review_steward import explicit_blockers

    _repo, worktree, task_id = setup_bound_cycle(tmp_path, monkeypatch, "ready")
    state = tmp_path / "closure"
    monkeypatch.setattr("bureau.closure.load_canonical_task_projection", lambda: ({}, {}))
    first = run_closure_cycle(state_root=state)
    assert first["selected_lane_count"] == 0
    before = json.loads((state / "lanes.json").read_text())
    assert explicit_blockers(before["lanes"][0]) == []
    projection = (
        {task_id: "ready"},
        {(str(worktree), "feat/example"): [run_binding(task_id, worktree)]},
    )
    monkeypatch.setattr("bureau.closure.load_canonical_task_projection", lambda: projection)
    recovered = run_closure_cycle(state_root=state)
    assert recovered["selected_lane_count"] == 1
    selected = recovered["selected_lanes"][0]
    assert selected["task_id"] == task_id
    assert explicit_blockers(selected) == []


def test_recomputed_unbound_diagnostic_preserves_other_blockers() -> None:
    from bureau.review_steward import explicit_blockers

    item = lane("bound", "reviewing", "BUR-2026-001-T999")
    item["selection_blockers"] = ["missing_canonical_bureau_task_id", "manual_prerequisite"]
    assert select_lanes_for_plan_with_evidence([item])["selected_lanes"] == [item]
    assert explicit_blockers(item) == ["manual_prerequisite"]
    item["task_id"] = None
    assert select_lanes_for_plan_with_evidence([item])["selected_lanes"] == []
    assert explicit_blockers(item) == ["manual_prerequisite"]


def test_selection_rejects_grabowski_task_id_for_ci_failed_lane() -> None:
    values = [lane("lane-1", "ci_failed", "a4d2e0bc80f749ebb4482961")]
    selection = select_lanes_for_plan_with_evidence(values)
    assert selection["selected_lanes"] == []
    assert selection["unbound_selected_rejected_count"] == 1
    assert selection["rejected_unbound_lanes"][0]["task_id"] == "a4d2e0bc80f749ebb4482961"
    assert not values[0].get("selection_blockers")
    assert "next_action" not in values[0]


def test_legacy_binding_advice_cleared_even_outside_selection_window() -> None:
    selected = lane("first", "merge_candidate", "BUR-2026-001-T999")
    unbound = lane("later", "planned", None)
    unbound["next_action"] = "bind to canonical Bureau task before dispatch"
    unbound["source_candidate"] = {
        "next_best_action": "bind branch to canonical task or create planned closure task"
    }
    unbound["selection_blockers"] = ["missing_canonical_bureau_task_id", "manual_prerequisite"]
    result = select_lanes_for_plan_with_evidence([selected, unbound], {"max_selected_lanes": 1})
    assert result["selected_lanes"] == [selected]
    assert unbound["selection_blockers"] == ["manual_prerequisite"]
    assert "existing technical lane" in unbound["next_action"]


def test_selection_selects_bound_planned_lane() -> None:
    selection = select_lanes_for_plan_with_evidence(
        [lane("lane-1", "planned", "BUR-2026-001-T999")]
    )
    assert [item["lane_id"] for item in selection["selected_lanes"]] == ["lane-1"]
    assert selection["canonical_task_bound_count"] == 1
    assert selection["unbound_selected_rejected_count"] == 0


def test_selection_rejects_unbound_merge_candidate() -> None:
    selection = select_lanes_for_plan_with_evidence([lane("lane-1", "merge_candidate", None)])
    assert selection["selected_lanes"] == []
    assert selection["rejected_unbound_lanes"] == [
        {
            "lane_id": "lane-1",
            "repo_name": "repo",
            "branch": "feat/x",
            "state": "merge_candidate",
            "task_id": None,
            "reason": "missing_canonical_bureau_task_id",
        }
    ]


def test_selection_respects_max_selected_lanes_and_terminal_exclusions() -> None:
    values = [lane(f"lane-{idx}", "discovered", None, branch=f"feat/{idx}") for idx in range(6)]
    values.extend([lane("closed", "closed", "BUR-1"), lane("obsolete", "obsolete", "BUR-2")])
    selection = select_lanes_for_plan_with_evidence(values, limits={"max_selected_lanes": 4})
    assert len(selection["selected_lanes"]) == 4
    assert {item["state"] for item in selection["selected_lanes"]} == {"discovered"}


def test_canonical_task_id_detection() -> None:
    assert is_canonical_bureau_task_id("BUR-2026-001-T999")
    assert not is_canonical_bureau_task_id("a4d2e0bc80f749ebb4482961")
    assert not is_canonical_bureau_task_id(None)


def test_manual_intent_marks_lane(tmp_path: Path) -> None:
    inventory = {
        "candidates": [
            {
                "kind": "branch",
                "repo": "/tmp/repo",
                "repo_name": "repo",
                "branch": "feat/x",
                "fingerprint": "abc",
                "proposed_state": "planned",
                "finishability": 0.5,
            }
        ]
    }
    lanes = merge_lanes(inventory, manual_intents=[{"target": "feat/x", "priority": "high"}])
    assert lanes["lanes"][0]["manual_priority"] == "high"
