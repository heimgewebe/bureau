from __future__ import annotations

import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from bureau import v2 as bureau_v2
from bureau.core import Dispatcher, NoEligibleTask, Registry, StateStore


def _observed_pr_dispatcher(registry, store, monkeypatch, pull_requests):
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD", "1")
    monkeypatch.setattr(
        bureau_v2,
        "_github_repository_for_path",
        lambda _path: "heimgewebe/grabowski",
    )
    monkeypatch.setattr(
        bureau_v2,
        "_github_open_pull_requests",
        lambda _repository, **_kwargs: pull_requests,
    )
    return Dispatcher(registry, store)


def _add_task(root, source_task_id: str, task_id: str, *, rank: int = 1):
    task_path = root / f"registry/tasks/{source_task_id}.json"
    task = json.loads(task_path.read_text())
    task["id"] = task_id
    task["title"] = f"Task {task_id}"
    task["priority"] = {"lane": "now", "rank": rank}
    (root / f"registry/tasks/{task_id}.json").write_text(json.dumps(task))
    queue_path = root / "registry/queue.json"
    queue = json.loads(queue_path.read_text())
    queue["lanes"]["now"].append(task_id)
    queue_path.write_text(json.dumps(queue))



def test_what_now_bounded_advisory_never_waits_for_blocking_github_observer(
    registry_factory, tmp_path, monkeypatch
):
    from time import monotonic

    root = registry_factory(1, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD", "1")
    monkeypatch.setattr(
        bureau_v2, "_github_repository_for_path", lambda _path: "heimgewebe/example",
    )
    called = []

    def blocked_observer(repository, **_kwargs):
        called.append(repository)
        threading.Event().wait(4.0)
        raise bureau_v2.OpenPullRequestObservationError("observer unavailable")

    monkeypatch.setattr(bureau_v2, "_github_open_pull_requests", blocked_observer)
    dispatcher = Dispatcher(registry, store)
    started = monotonic()
    advisory = dispatcher.what_now({"repository"}, compact=True, limit=3)
    elapsed = monotonic() - started

    assert elapsed < 2.0
    assert called == []
    assert advisory["open_pr_observation"]["status"] == "unobserved"
    assert advisory["open_pr_observation"]["mode"] == "offline_fail_closed"
    assert advisory["lifecycle"]["status"] == "unobserved"
    assert advisory["lifecycle"]["total"] is None
    assert advisory["runtime_truth"]["lifecycle_mismatch"] is None
    assert advisory["runtime_truth"]["repair_task_candidate_count"] is None
    assert advisory["runtime_truth"]["repair_details_omitted"] is True
    assert advisory["runtime_truth"]["lifecycle_observed"] is False
    assert advisory["ranked_eligible"] == []
    assert advisory["selected"] is None
    assert advisory["advisory_candidate_count"] == 1
    candidate = advisory["selected_advisory"]
    assert candidate["task_id"] == next(iter(registry.tasks))
    assert advisory["advisory_candidates"] == [candidate]
    assert candidate["advisory_only"] is True
    assert candidate["advisory_uncertainty"] == [
        "open_pr_scope", "lifecycle", "runtime_execution",
    ]
    assert candidate["eligible"] is False
    assert candidate["claim_eligible"] is False
    assert candidate["claim_eligible_with_approval"] is False
    assert candidate["missing_capabilities"] == []
    assert advisory["advisory_contract"]["status"] == "provisional"
    assert advisory["blocked"]
    assert all(card["claim_eligible"] is False for card in advisory["blocked"])
    assert "open PR guard failure" in " ".join(
        advisory["blocked"][0]["blocker_reasons"]
    )
    without_capability = dispatcher.what_now(set(), compact=True)
    assert without_capability["selected_advisory"]["missing_capabilities"] == [
        "repository"
    ]
    assert without_capability["selected"] is None
    assert without_capability["selected_advisory"]["claim_eligible"] is False

    def live_fail_closed(repository, **_kwargs):
        called.append(repository)
        raise bureau_v2.OpenPullRequestObservationError("live observer unavailable")

    monkeypatch.setattr(bureau_v2, "_github_open_pull_requests", live_fail_closed)
    with pytest.raises(NoEligibleTask):
        dispatcher.claim_next("worker", ("repository",))
    assert called == ["heimgewebe/example"]


def test_what_now_bounded_advisory_keeps_injected_pr_provider_authoritative(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD", "1")
    called = []

    def injected_provider(_registry):
        called.append(True)
        return [
            bureau_v2.legacy.Reservation(
                "open-pr:example#42", "repo", "write-blocker", 1,
            )
        ]

    dispatcher = Dispatcher(
        registry, store, open_pr_reservations_provider=injected_provider,
    )
    result = dispatcher.what_now({"repository"}, compact=True)
    assert called == [True]
    assert result["open_pr_observation"]["status"] == "provider_consulted"
    assert result["selected"] is None
    assert result["advisory_candidates"] == []
    assert result["selected_advisory"] is None
    assert "open-pr:example#42" in " ".join(result["blocked"][0]["blocker_reasons"])


def test_what_now_provisional_candidates_exclude_terminal_state(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    task_path = next((root / "registry/tasks").glob("*.json"))
    task = json.loads(task_path.read_text())
    task["state"] = "cancelled"
    task_path.write_text(json.dumps(task))
    queue_path = root / "registry/queue.json"
    queue = json.loads(queue_path.read_text())
    queue["lanes"]["now"] = []
    queue_path.write_text(json.dumps(queue))
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD", "1")

    dispatcher = Dispatcher(registry, store)
    result = dispatcher.what_now({"repository"}, compact=True)
    assert result["open_pr_observation"]["status"] == "unobserved"
    assert result["advisory_candidate_count"] == 0
    assert result["selected_advisory"] is None
    assert result["advisory_candidates"] == []
    assert result["blocked"] == []
    assert result["blocker_summary"]["scope"] == "operational"
    assert result["blocker_summary"]["total_blocked"] == 0

    # Only compact advice drops inactive terminal history. The full view
    # retains the cancelled task and still cannot select it for execution.
    full = dispatcher.what_now({"repository"})
    assert full["selected"] is None
    assert full["selected_advisory"] is None
    assert full["blocked"][0]["effective_state"] == "cancelled"
    assert full["blocker_summary"]["total_blocked"] == 1


def test_open_pull_request_reservation_blocks_repo_write_claim(registry_factory, tmp_path):
    root = registry_factory(1, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _: [
            bureau_v2.legacy.Reservation("open-pr:repo#999", "repo", "write-blocker", 1)
        ],
    )

    frontier = dispatcher.frontier({"repository"})
    assert frontier[0]["eligible"] is False
    assert "open-pr:repo#999" in " ".join(frontier[0]["reasons"])

    with pytest.raises(bureau_v2.legacy.NoEligibleTask) as excinfo:
        dispatcher.claim_next("worker", ("repository",))
    assert "open-pr:repo#999" in str(excinfo.value)


def test_open_pull_request_probe_failure_fails_closed_for_repo_write_claim(
    registry_factory, tmp_path
):
    root = registry_factory(1, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")

    def failing_provider(_registry):
        raise bureau_v2.OpenPullRequestObservationError("unavailable")

    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=failing_provider,
    )

    frontier = dispatcher.frontier({"repository"})
    assert frontier[0]["eligible"] is False
    assert "open PR guard failure" in " ".join(frontier[0]["reasons"])
    with pytest.raises(NoEligibleTask) as excinfo:
        dispatcher.claim_next("worker", ("repository",))
    assert "open PR guard failure" in str(excinfo.value)


@pytest.mark.parametrize(
    ("remote", "expected"),
    [
        ("git@github.com:heimgewebe/bureau.git", "heimgewebe/bureau"),
        ("org-236528253@github.com:heimgewebe/vibe-lab.git", "heimgewebe/vibe-lab"),
        ("https://github.com/heimgewebe/bureau.git", "heimgewebe/bureau"),
        ("ssh://git@github.com/heimgewebe/bureau.git", "heimgewebe/bureau"),
        ("https://example.invalid/heimgewebe/bureau.git", None),
    ],
)
def test_github_repository_from_remote_url(remote, expected):
    assert bureau_v2.github_repository_from_remote_url(remote) == expected


def test_configured_github_slug_does_not_require_local_checkout_for_observation(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    resource_path = root / "registry/resources/1.json"
    resource = json.loads(resource_path.read_text())
    resource["path"] = str(root / "missing-checkout")
    resource["github_slug"] = "heimgewebe/example"
    resource_path.write_text(json.dumps(resource))
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD", "1")

    observed = []

    def repository_for_path(_path):
        raise AssertionError("configured github_slug must bypass local remote discovery")

    def open_pull_requests(repository, **_kwargs):
        observed.append(repository)
        return []

    monkeypatch.setattr(bureau_v2, "_github_repository_for_path", repository_for_path)
    monkeypatch.setattr(bureau_v2, "_github_open_pull_requests", open_pull_requests)

    registry = Registry.load(root)
    reservations = bureau_v2.open_pull_request_reservations(registry)

    assert reservations == []
    assert observed == ["heimgewebe/example"]


def test_local_git_repository_without_origin_is_not_github_observation_failure(tmp_path):
    repository = tmp_path / "local-only"
    subprocess.run(["git", "init", str(repository)], check=True, capture_output=True, text=True)

    assert bureau_v2._github_repository_for_path(repository) is None


def test_origin_lookup_failure_remains_observation_failure(monkeypatch, tmp_path):
    results = iter(
        [
            subprocess.CompletedProcess([], 0, stdout=".git\n", stderr=""),
            subprocess.CompletedProcess([], 0, stdout="origin\n", stderr=""),
            subprocess.CompletedProcess([], 2, stdout="", stderr="broken origin"),
        ]
    )
    monkeypatch.setattr(bureau_v2.subprocess, "run", lambda *args, **kwargs: next(results))

    with pytest.raises(
        bureau_v2.OpenPullRequestObservationError, match="cannot resolve git remote"
    ):
        bureau_v2._github_repository_for_path(tmp_path / "repository")


def test_open_pull_request_reservation_does_not_block_repo_read_claim(registry_factory, tmp_path):
    root = registry_factory(1, mode="read")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _: [
            bureau_v2.legacy.Reservation("open-pr:repo#999", "repo", "write-blocker", 1)
        ],
    )

    frontier = dispatcher.frontier({"repository"})
    assert frontier[0]["eligible"] is True
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    assert run["task_id"] == "BUR-TEST-001-T001"


def _mark_repo_coordination_only_retired(
    root, *, mutation_claims_allowed: bool | None = None
):
    task_path = root / "registry/tasks/BUR-TEST-001-T001.json"
    task = json.loads(task_path.read_text())
    resource_id = task["claims"][0]["resource"]
    for resource_path in (root / "registry/resources").glob("*.json"):
        resource = json.loads(resource_path.read_text())
        if resource["id"] != resource_id:
            continue
        metadata = dict(resource.get("metadata", {}))
        metadata.update({"lifecycle": "retired", "coordination_only": True})
        if mutation_claims_allowed is not None:
            metadata["mutation_claims_allowed"] = mutation_claims_allowed
        resource["metadata"] = metadata
        resource_path.write_text(json.dumps(resource))
        return resource_id
    raise AssertionError(f"claim resource {resource_id} is missing")


def test_retired_coordination_only_resource_blocks_write_claim(
    registry_factory, tmp_path
):
    root = registry_factory(1, mode="write")
    resource_id = _mark_repo_coordination_only_retired(
        root, mutation_claims_allowed=False
    )
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _: [],
    )

    item = dispatcher.frontier({"repository"})[0]
    assert item["eligible"] is False
    assert (
        f"{resource_id} is retired coordination-only; write claim is forbidden"
        in item["reasons"]
    )
    with pytest.raises(NoEligibleTask, match="retired coordination-only"):
        dispatcher.claim_next("worker", ("repository",))


def test_retired_coordination_only_resource_allows_read_claim(
    registry_factory, tmp_path
):
    root = registry_factory(1, mode="read")
    _mark_repo_coordination_only_retired(root, mutation_claims_allowed=False)
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _: [],
    )

    item = dispatcher.frontier({"repository"})[0]
    assert item["eligible"] is True
    claimed = dispatcher.claim_next("worker", ("repository",))["run"]
    assert claimed["task_id"] == item["task_id"]


def test_retired_coordination_only_without_mutation_policy_allows_write_claim(
    registry_factory, tmp_path
):
    root = registry_factory(1, mode="write")
    _mark_repo_coordination_only_retired(root)
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _: [],
    )

    item = dispatcher.frontier({"repository"})[0]
    assert item["eligible"] is True
    claimed = dispatcher.claim_next("worker", ("repository",))["run"]
    assert claimed["task_id"] == item["task_id"]


def test_open_pull_request_observation_failure_is_resource_scoped(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write", max_active=2)

    repo2_path = root / "second-repo"
    repo2_path.mkdir()
    resource_path = root / "registry/resources/5.json"
    resource_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "repo2",
                "type": "git-repository",
                "parent": "root",
                "path": str(repo2_path),
            }
        )
    )
    task_path = root / "registry/tasks/BUR-TEST-001-T002.json"
    task = json.loads(task_path.read_text())
    task["claims"][0]["resource"] = "repo2"
    task_path.write_text(json.dumps(task))

    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD", "1")

    def repository_for_path(path):
        return "heimgewebe/healthy" if path == repo2_path else "heimgewebe/broken"

    def open_pull_requests(repository, **_kwargs):
        if repository == "heimgewebe/broken":
            raise bureau_v2.OpenPullRequestObservationError("broken gh observation")
        return []

    monkeypatch.setattr(bureau_v2, "_github_repository_for_path", repository_for_path)
    monkeypatch.setattr(bureau_v2, "_github_open_pull_requests", open_pull_requests)

    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(registry, store)

    frontier = {item["task_id"]: item for item in dispatcher.frontier({"repository"})}
    blocked_reasons = " ".join(frontier["BUR-TEST-001-T001"]["reasons"])
    eligible_reasons = " ".join(frontier["BUR-TEST-001-T002"]["reasons"])
    assert frontier["BUR-TEST-001-T001"]["eligible"] is False
    assert "repo write blocked by open PR guard failure" in blocked_reasons
    assert "repo" in blocked_reasons
    assert frontier["BUR-TEST-001-T002"]["eligible"] is True
    assert "open PR guard failure" not in eligible_reasons

    claimed = dispatcher.claim_next("worker", ("repository",))["run"]
    assert claimed["task_id"] == "BUR-TEST-001-T002"


def test_ready_lower_rank_sibling_is_gated_by_target_dependency(
    registry_factory, tmp_path
):
    root = registry_factory(2, mode="read", max_active=1)
    initiative_path = root / "registry/initiatives/main.json"
    initiative = json.loads(initiative_path.read_text())
    initiative["commitment"] = "next"
    initiative_path.write_text(json.dumps(initiative))

    t003_id = "BUR-TEST-001-T001"
    t012_id = "BUR-TEST-001-T002"
    t003_path = root / f"registry/tasks/{t003_id}.json"
    t012_path = root / f"registry/tasks/{t012_id}.json"

    t003 = json.loads(t003_path.read_text())
    t003["priority"] = {"lane": "later", "rank": 203}
    t003["depends_on"] = [t012_id]
    t003_path.write_text(json.dumps(t003))

    t012 = json.loads(t012_path.read_text())
    t012["priority"] = {"lane": "later", "rank": 212}
    t012_path.write_text(json.dumps(t012))

    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    store.import_registry_task_specs(registry)
    dispatcher = Dispatcher(registry, store)

    frontier = {item["task_id"]: item for item in dispatcher.frontier({"repository"})}
    assert frontier[t003_id]["eligible"] is False
    assert f"dependency {t012_id} is ready" in " ".join(frontier[t003_id]["reasons"])
    assert frontier[t012_id]["eligible"] is True

    claimed = dispatcher.claim_next("worker", ("repository",))["run"]
    assert claimed["task_id"] == t012_id

    initiative["commitment"] = "later"
    initiative_path.write_text(json.dumps(initiative))
    post_registry = Registry.load(root)
    post_store = StateStore(tmp_path / "post-state" / "bureau.sqlite3")
    post_store.import_registry_task_specs(post_registry)
    current_t012 = post_store.task_spec(t012_id)
    assert current_t012 is not None
    verified_t012 = json.loads(json.dumps(current_t012["spec"]))
    verified_t012["state"] = "verified"
    post_store.put_task_spec(
        verified_t012,
        idempotency_key="t012-verified-after-scheduling-rollback",
        expected_revision=current_t012["revision"],
        source="test",
    )
    post_dispatcher = Dispatcher(post_registry, post_store)
    post_frontier = {
        item["task_id"]: item for item in post_dispatcher.frontier({"repository"})
    }
    post_t003_reasons = " ".join(post_frontier[t003_id]["reasons"])
    assert post_frontier[t003_id]["eligible"] is False
    assert "initiative commitment is later" in post_t003_reasons
    assert f"dependency {t012_id} is verified" not in post_t003_reasons


def test_github_open_pull_requests_requests_label_metadata_and_configured_limit(
    monkeypatch,
):
    captured = {}

    class Completed:
        returncode = 0
        stdout = "[]"
        stderr = ""

    def fake_run(argv, **_kwargs):
        captured["argv"] = argv
        return Completed()

    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_LIMIT", "321")
    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)

    assert bureau_v2._github_open_pull_requests("heimgewebe/bureau") == []
    json_fields = captured["argv"][captured["argv"].index("--json") + 1].split(",")
    assert "labels" in json_fields
    assert captured["argv"][captured["argv"].index("--limit") + 1] == "321"


def test_github_open_pull_requests_inspects_multiple_prs_concurrently_in_order(monkeypatch):
    # File reads for separate PRs overlap while the result order stays stable.
    barrier = threading.Barrier(2)

    class Completed:
        returncode = 0
        stderr = ""

        def __init__(self, stdout):
            self.stdout = stdout

    def fake_run(argv, **_kwargs):
        if argv[1] == "pr":
            return Completed(
                json.dumps(
                    [
                        {
                            "number": number,
                            "title": str(number),
                            "headRefName": f"fix/{number}",
                            "headRefOid": "b" * 40,
                            "baseRefName": "main",
                            "baseRefOid": "a" * 40,
                            "changedFiles": 1,
                            "url": f"https://github.example/pull/{number}",
                            "body": "",
                            "labels": [],
                        }
                        for number in (17, 18)
                    ]
                )
            )
        if argv[-1].endswith("/files?per_page=100"):
            number = int(argv[-1].split("/pulls/")[1].split("/")[0])
            barrier.wait(timeout=5)
            return Completed(json.dumps([[{"filename": f"src/{number}.py", "status": "modified"}]]))
        return Completed(
            json.dumps(
                {
                    "state": "open",
                    "base": {"sha": "a" * 40},
                    "head": {"sha": "b" * 40},
                    "changed_files": 1,
                }
            )
        )

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)
    observed = bureau_v2._github_open_pull_requests("heimgewebe/example")

    assert [item["number"] for item in observed] == [17, 18]
    assert [item["fileScope"]["changed_paths"] for item in observed] == [
        ["src/17.py"],
        ["src/18.py"],
    ]


def test_github_open_pull_requests_cap_reached_fails_closed(monkeypatch):
    class Completed:
        returncode = 0
        stdout = "[{\"number\":1},{\"number\":2}]"
        stderr = ""

    def fake_run(argv, **_kwargs):
        return Completed()

    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_LIMIT", "2")
    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)

    with pytest.raises(bureau_v2.OpenPullRequestObservationError) as excinfo:
        bureau_v2._github_open_pull_requests("heimgewebe/bureau")
    assert "BUREAU_OPEN_PR_CLAIM_GUARD_LIMIT" in str(excinfo.value)
    assert "fails closed" in str(excinfo.value)


def test_open_pr_guard_worker_count_is_bounded(monkeypatch):
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_WORKERS", "1000")
    assert bureau_v2._open_pr_claim_guard_workers(100) == 32

    monkeypatch.delenv("BUREAU_OPEN_PR_CLAIM_GUARD_WORKERS", raising=False)
    assert bureau_v2._open_pr_claim_guard_workers(100) == 16

    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_WORKERS", "invalid")
    assert bureau_v2._open_pr_claim_guard_workers(100) == 16

    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_WORKERS", "0")
    assert bureau_v2._open_pr_claim_guard_workers(3) == 3


def test_open_pr_observation_parallelizes_distinct_repositories(monkeypatch):
    barrier = threading.Barrier(2)
    calls: list[str] = []
    lock = threading.Lock()

    def observe(repository, **_kwargs):
        with lock:
            calls.append(repository)
        barrier.wait(timeout=2)
        return [{"number": 1, "title": repository}]

    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_WORKERS", "2")
    monkeypatch.setattr(bureau_v2, "_github_open_pull_requests", observe)

    observed, errors = bureau_v2._observe_open_pull_requests(
        ["heimgewebe/alpha", "heimgewebe/beta", "heimgewebe/alpha"]
    )

    assert errors == {}
    assert sorted(calls) == ["heimgewebe/alpha", "heimgewebe/beta"]
    assert sorted(observed) == ["heimgewebe/alpha", "heimgewebe/beta"]


def test_open_pr_observation_keeps_failures_repository_scoped(monkeypatch):
    def observe(repository, **_kwargs):
        if repository == "heimgewebe/broken":
            raise bureau_v2.OpenPullRequestObservationError("unavailable")
        return []

    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_WORKERS", "2")
    monkeypatch.setattr(bureau_v2, "_github_open_pull_requests", observe)

    observed, errors = bureau_v2._observe_open_pull_requests(
        ["heimgewebe/healthy", "heimgewebe/broken"]
    )

    assert observed == {"heimgewebe/healthy": []}
    assert errors == {"heimgewebe/broken": "unavailable"}


def test_open_pull_request_body_task_id_blocks_same_task(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(2, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = _observed_pr_dispatcher(
        registry,
        store,
        monkeypatch,
        [
            {
                "number": 99,
                "title": "fix task",
                "headRefName": "fix/other-name",
                "body": "Implements BUR-TEST-001-T001 with evidence.",
                "url": "https://github.example/pr/99",
            }
        ],
    )

    reason_text = " ".join(dispatcher.frontier({"repository"})[0]["reasons"])
    assert "task already implemented by open PR" in reason_text
    assert "repo write blocked by open PR" not in reason_text
    assert "open-pr:heimgewebe/grabowski#99" in reason_text


def test_open_pull_request_task_id_scan_uses_token_boundaries(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    _add_task(root, "BUR-TEST-001-T001", "BUR-TEST-001-T0010")

    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = _observed_pr_dispatcher(
        registry,
        store,
        monkeypatch,
        [
            {
                "number": 103,
                "title": "longer task",
                "headRefName": "feat/bur-test-001-t0010-longer-task",
                "body": "Implements BUR-TEST-001-T0010.",
                "url": "https://github.example/pr/103",
            }
        ],
    )

    frontier = {item["task_id"]: item for item in dispatcher.frontier({"repository"})}
    shorter_reasons = " ".join(frontier["BUR-TEST-001-T001"]["reasons"])
    longer_reasons = " ".join(frontier["BUR-TEST-001-T0010"]["reasons"])

    assert "task already implemented by open PR" not in shorter_reasons
    assert "repo write blocked by open PR" in shorter_reasons
    assert "task already implemented by open PR" in longer_reasons


def test_open_pull_request_body_does_not_match_hyphen_extended_task_id(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    _add_task(root, "BUR-TEST-001-T001", "BUR-TEST-001-T001-EXTRA")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = _observed_pr_dispatcher(
        registry,
        store,
        monkeypatch,
        [
            {
                "number": 105,
                "title": "extended task",
                "headRefName": "fix/no-task-id",
                "body": "Implements BUR-TEST-001-T001-EXTRA.",
                "url": "https://github.example/pr/105",
            }
        ],
    )

    frontier = {item["task_id"]: item for item in dispatcher.frontier({"repository"})}
    shorter_reasons = " ".join(frontier["BUR-TEST-001-T001"]["reasons"])
    longer_reasons = " ".join(frontier["BUR-TEST-001-T001-EXTRA"]["reasons"])

    assert "task already implemented by open PR" not in shorter_reasons
    assert "task already implemented by open PR" in longer_reasons


def test_open_pull_request_branch_suffix_still_matches_shorter_task(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    _add_task(root, "BUR-TEST-001-T001", "BUR-TEST-001-T001-EXTRA")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = _observed_pr_dispatcher(
        registry,
        store,
        monkeypatch,
        [
            {
                "number": 106,
                "title": "branch suffix task",
                "headRefName": "feat/bur-test-001-t001-duplicate-guard",
                "body": "No explicit body reference.",
                "url": "https://github.example/pr/106",
            }
        ],
    )

    frontier = {item["task_id"]: item for item in dispatcher.frontier({"repository"})}
    shorter_reasons = " ".join(frontier["BUR-TEST-001-T001"]["reasons"])
    longer_reasons = " ".join(frontier["BUR-TEST-001-T001-EXTRA"]["reasons"])

    assert "task already implemented by open PR" in shorter_reasons
    assert "task already implemented by open PR" not in longer_reasons


def test_open_pull_request_branch_task_id_blocks_same_task(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = _observed_pr_dispatcher(
        registry,
        store,
        monkeypatch,
        [
            {
                "number": 100,
                "title": "fix task",
                "headRefName": "feat/bur-test-001-t001-duplicate-guard",
                "body": "No explicit body reference.",
                "url": "https://github.example/pr/100",
            }
        ],
    )

    reasons = dispatcher.frontier({"repository"})[0]["reasons"]
    assert "task already implemented by open PR" in " ".join(reasons)
    assert "open-pr:heimgewebe/grabowski#100" in " ".join(reasons)


def test_open_pull_request_label_task_id_blocks_same_task(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = _observed_pr_dispatcher(
        registry,
        store,
        monkeypatch,
        [
            {
                "number": 104,
                "title": "label task",
                "headRefName": "fix/no-task-id",
                "body": "No explicit body reference.",
                "labels": [{"name": "Bureau-Task: BUR-TEST-001-T001"}],
                "url": "https://github.example/pr/104",
            }
        ],
    )

    reasons = dispatcher.frontier({"repository"})[0]["reasons"]
    assert "task already implemented by open PR" in " ".join(reasons)


def test_open_pull_request_metadata_task_id_blocks_same_task(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = _observed_pr_dispatcher(
        registry,
        store,
        monkeypatch,
        [
            {
                "number": 101,
                "title": "metadata task",
                "headRefName": "fix/no-task-id",
                "body": "No explicit body reference.",
                "metadata": {"task_id": "BUR-TEST-001-T001"},
                "url": "https://github.example/pr/101",
            }
        ],
    )

    reasons = dispatcher.frontier({"repository"})[0]["reasons"]
    assert "task already implemented by open PR" in " ".join(reasons)


def test_open_pull_request_set_metadata_task_id_blocks_same_task(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = _observed_pr_dispatcher(
        registry,
        store,
        monkeypatch,
        [
            {
                "number": 107,
                "title": "set metadata task",
                "headRefName": "fix/no-task-id",
                "body": "No explicit body reference.",
                "metadata": {"task_ids": {"BUR-TEST-001-T001"}},
                "url": "https://github.example/pr/107",
            }
        ],
    )

    reasons = dispatcher.frontier({"repository"})[0]["reasons"]
    assert "task already implemented by open PR" in " ".join(reasons)


def test_open_pull_request_structured_label_overrides_branch_heuristic(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = _observed_pr_dispatcher(
        registry,
        store,
        monkeypatch,
        [
            {
                "number": 108,
                "title": "confusing branch",
                "headRefName": "feat/bur-test-001-t002-branch-fallback",
                "body": "No explicit body reference.",
                "labels": [{"name": "Bureau-Task: BUR-TEST-001-T001"}],
                "url": "https://github.example/pr/108",
            }
        ],
    )

    frontier = {item["task_id"]: item for item in dispatcher.frontier({"repository"})}
    first_reasons = " ".join(frontier["BUR-TEST-001-T001"]["reasons"])
    second_reasons = " ".join(frontier["BUR-TEST-001-T002"]["reasons"])
    assert "task already implemented by open PR" in first_reasons
    assert "task already implemented by open PR" not in second_reasons
    assert "repo write blocked by open PR" in second_reasons


def test_open_pull_request_structured_metadata_multiple_tasks_is_binding_violation(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = _observed_pr_dispatcher(
        registry,
        store,
        monkeypatch,
        [
            {
                "number": 109,
                "title": "multi task",
                "headRefName": "fix/no-task-id",
                "body": "No broad body reference.",
                "metadata": {"bureau_tasks": ["BUR-TEST-001-T001", "BUR-TEST-001-T002"]},
                "url": "https://github.example/pr/109",
            }
        ],
    )

    frontier = {item["task_id"]: item for item in dispatcher.frontier({"repository"})}
    for task_id in ("BUR-TEST-001-T001", "BUR-TEST-001-T002"):
        reasons = " ".join(frontier[task_id]["reasons"])
        assert "task already implemented by open PR" not in reasons
        assert "repo write blocked by open PR task binding violation" in reasons
        assert "binding=multiple" in reasons
        assert "task_ids=BUR-TEST-001-T001,BUR-TEST-001-T002" in reasons


def test_open_pull_request_without_task_id_is_binding_violation(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = _observed_pr_dispatcher(
        registry,
        store,
        monkeypatch,
        [
            {
                "number": 110,
                "title": "unbound work",
                "headRefName": "fix/no-task-id",
                "body": "No Bureau task reference.",
                "url": "https://github.example/pr/110",
            }
        ],
    )

    reasons = " ".join(dispatcher.frontier({"repository"})[0]["reasons"])
    assert "repo write blocked by open PR task binding violation" in reasons
    assert "binding=missing" in reasons
    assert "task_id=missing" in reasons
    assert "open PR has no valid Bureau task binding" in reasons


def test_open_pull_request_terminal_task_binding_is_violation(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    task_path = root / "registry/tasks/BUR-TEST-001-T001.json"
    task = json.loads(task_path.read_text())
    task["state"] = "verified"
    task.setdefault("metadata", {})["verification"] = {
        "task_sha256": bureau_v2.task_revision_sha256(task),
        "plan_sha256": bureau_v2.plan_sha256(Registry.load(root), task["initiative"]),
    }
    queue = json.loads((root / "registry/queue.json").read_text())
    for lane in queue["lanes"].values():
        while "BUR-TEST-001-T001" in lane:
            lane.remove("BUR-TEST-001-T001")
    (root / "registry/queue.json").write_text(json.dumps(queue))
    task_path.write_text(json.dumps(task))

    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = _observed_pr_dispatcher(
        registry,
        store,
        monkeypatch,
        [
            {
                "number": 111,
                "title": "terminal task",
                "headRefName": "fix/no-task-id",
                "body": "Bureau-Task: BUR-TEST-001-T001",
                "url": "https://github.example/pr/111",
            }
        ],
    )

    reasons = " ".join(dispatcher.frontier({"repository"})[0]["reasons"])
    assert "repo write blocked by open PR task binding violation" in reasons
    assert "binding=terminal" in reasons
    assert "task_ids=BUR-TEST-001-T001" in reasons
    assert "open PR binds a terminal Bureau task" in reasons


def test_open_pull_request_task_binding_exception_is_not_binding_violation(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = _observed_pr_dispatcher(
        registry,
        store,
        monkeypatch,
        [
            {
                "number": 112,
                "title": "exceptional meta work",
                "headRefName": "chore/meta-pr",
                "body": "Bureau-Task-Binding-Exception: registry-only meta PR",
                "url": "https://github.example/pr/112",
            }
        ],
    )

    reasons = " ".join(dispatcher.frontier({"repository"})[0]["reasons"])
    assert "repo write blocked by open PR: open-pr:heimgewebe/grabowski#112" in reasons
    assert "binding=exception" in reasons
    assert "registry-only meta PR" in reasons
    assert "task binding violation" not in reasons


def test_open_pull_request_task_binding_exception_label_is_schema_visible(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = _observed_pr_dispatcher(
        registry,
        store,
        monkeypatch,
        [
            {
                "number": 113,
                "title": "label exception",
                "headRefName": "chore/meta-pr",
                "body": "No Bureau task reference.",
                "labels": [
                    {"name": "Bureau-Task-Binding-Exception: batch registry repair"}
                ],
                "url": "https://github.example/pr/113",
            }
        ],
    )

    reasons = " ".join(dispatcher.frontier({"repository"})[0]["reasons"])
    assert "binding=exception" in reasons
    assert "batch registry repair" in reasons
    assert "task binding violation" not in reasons

def test_open_pull_request_other_task_distinguishes_repo_wide_blocker(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = _observed_pr_dispatcher(
        registry,
        store,
        monkeypatch,
        [
            {
                "number": 102,
                "title": "other task",
                "headRefName": "feat/bur-test-001-t002-other-task",
                "body": "Implements BUR-TEST-001-T002.",
                "url": "https://github.example/pr/102",
            }
        ],
    )

    frontier = dispatcher.frontier({"repository"})
    first_reasons = " ".join(frontier[0]["reasons"])
    second_reasons = " ".join(frontier[1]["reasons"])
    assert "repo write blocked by open PR" in first_reasons
    assert "task already implemented by open PR" not in first_reasons
    assert "task already implemented by open PR" in second_reasons
    assert "repo write blocked by open PR" not in second_reasons


def test_three_parallel_claims_never_receive_same_task_id(registry_factory, tmp_path, monkeypatch):
    root = registry_factory(3, mode="read", max_active=3)
    monkeypatch.setenv("BUREAU_STATE_DIR", str(tmp_path / "state"))
    registry = Registry.load(root)
    database = tmp_path / "state.sqlite3"
    StateStore(database)

    def claim(index: int) -> str:
        dispatcher = Dispatcher(registry, StateStore(database))
        return dispatcher.claim_next(f"worker-{index}", ("repository",))["run"]["task_id"]

    with ThreadPoolExecutor(max_workers=3) as pool:
        claimed = list(pool.map(claim, range(3)))

    assert len(claimed) == 3
    assert len(set(claimed)) == 3


def test_frontier_reports_active_run_for_task(registry_factory, tmp_path):
    root = registry_factory(1, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _: [],
    )
    run = dispatcher.claim_next("worker-a", ("repository",))["run"]

    reasons = " ".join(dispatcher.frontier({"repository"})[0]["reasons"])
    assert f"active run for task {run['task_id']}" in reasons
    assert run["run_id"] in reasons


def test_existing_assignment_does_not_probe_open_pr_guard(registry_factory, tmp_path):
    root = registry_factory(1, mode="write")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    first = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _: [],
    ).claim_next("worker", ("repository",))

    def failing_provider(_registry):
        raise bureau_v2.OpenPullRequestObservationError("unavailable")

    resumed = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=failing_provider,
    ).claim_next("worker", ("repository",))

    assert resumed["status"] == "existing-assignment"
    assert resumed["run"]["run_id"] == first["run"]["run_id"]


def test_configured_git_repository_without_path_fails_closed_for_claim(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(1, mode="write")
    resource_path = root / "registry/resources/1.json"
    resource = json.loads(resource_path.read_text())
    resource.pop("path", None)
    resource_path.write_text(json.dumps(resource))
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD", "1")

    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(registry, store)

    with pytest.raises(NoEligibleTask) as excinfo:
        dispatcher.claim_next("worker", ("repository",))
    assert "missing path" in str(excinfo.value)


def _split_repository_resources(root):
    alpha_path = root / "alpha-repo"
    beta_path = root / "beta-repo"
    alpha_path.mkdir()
    beta_path.mkdir()
    resources = {
        "1.json": {
            "schema_version": 1,
            "id": "repo",
            "type": "group",
            "parent": "root",
        },
        "2.json": {
            "schema_version": 1,
            "id": "repo.alpha",
            "type": "git-repository",
            "parent": "root",
            "path": str(alpha_path),
        },
        "3.json": {
            "schema_version": 1,
            "id": "repo.beta",
            "type": "git-repository",
            "parent": "root",
            "path": str(beta_path),
        },
    }
    for name, value in resources.items():
        (root / "registry/resources" / name).write_text(json.dumps(value))
    first_path = root / "registry/tasks/BUR-TEST-001-T001.json"
    first = json.loads(first_path.read_text())
    first["claims"].insert(
        1,
        {
            "resource": "repo.beta",
            "mode": "write",
            "isolation": "worktree",
        },
    )
    first_path.write_text(json.dumps(first))
    return alpha_path, beta_path


def test_unbound_open_pr_is_projected_only_to_its_source_repository(
    registry_factory, tmp_path
):
    root = registry_factory(2, mode="write")
    _split_repository_resources(root)
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    reservation = bureau_v2.OpenPullRequestReservation(
        "open-pr:heimgewebe/alpha#9",
        "repo.alpha",
        "write-blocker",
        1,
        repository="heimgewebe/alpha",
        number=9,
        task_binding_status="missing",
        task_binding_reason="open PR has no valid Bureau task binding",
        scope_resources=("repo.alpha",),
    )
    dispatcher = Dispatcher(
        registry, store, open_pr_reservations_provider=lambda _registry: [reservation]
    )

    report = dispatcher.repo_balls({"repository"})
    alpha_task = report["repo_balls"]["repo.alpha"]["lanes"]["now"][0]
    beta_task = report["repo_balls"]["repo.beta"]["lanes"]["now"][0]
    label = "open-pr:heimgewebe/alpha#9"

    assert label in " ".join(alpha_task["reasons"])
    assert label not in " ".join(beta_task["reasons"])
    assert label in " ".join(beta_task["claim_reasons"])
    assert label in " ".join(beta_task["cross_repository_reasons"])
    assert report["repo_balls"]["repo.beta"]["current_ball"]["task_id"] == (
        "BUR-TEST-001-T002"
    )

    live = dispatcher.live_conflicts({"repository"}, resource="repo.beta")
    assert all(label not in " ".join(item.get("reasons", [])) for item in live["findings"])

    what_now = dispatcher.what_now({"repository"}, resource="repo.beta", limit=10)
    assert what_now["selected"]["task_id"] == "BUR-TEST-001-T002"
    first = next(
        item for item in what_now["blocked"] if item["task_id"] == "BUR-TEST-001-T001"
    )
    assert first["blocker_reasons"] == [
        "task has blockers outside selected repository"
    ]
    assert label in " ".join(first["cross_repository_reasons"])


def test_valid_bound_pr_disjoint_source_scope_preserves_read_only_extra_claims(
    registry_factory, tmp_path, monkeypatch
):
    root = registry_factory(2, mode="write")
    alpha_path, beta_path = _split_repository_resources(root)
    second_path = root / "registry/tasks/BUR-TEST-001-T002.json"
    second_task = json.loads(second_path.read_text())
    second_task["claims"][0].update({"resource": "repo.alpha", "mode": "write"})
    second_task["claims"].insert(
        1,
        {
            "resource": "repo.beta",
            "mode": "read",
            "isolation": "worktree",
        },
    )
    second_task["execution"]["working_repository"] = str(alpha_path)
    second_task["execution"]["grabowski_resources"] = [
        f"path:{alpha_path / 'src/feature.py'}"
    ]
    second_path.write_text(json.dumps(second_task))
    registry = Registry.load(root)
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD", "1")

    def repository_for_path(path):
        if path == alpha_path:
            return "heimgewebe/alpha"
        if path == beta_path:
            return "heimgewebe/beta"
        return None

    def pull_requests(repository, **_kwargs):
        if repository == "heimgewebe/alpha":
            return [
                {
                    "number": 10,
                    "title": "implement multi-repository task",
                    "headRefName": "feat/bur-test-001-t001",
                    "body": "Bureau-Task: BUR-TEST-001-T001",
                    "url": "https://github.example/alpha/pull/10",
                    "fileScope": _t068_file_scope(
                        repository="heimgewebe/alpha",
                        number=10,
                        paths=("docs/other.md",),
                    ),
                }
            ]
        return []

    monkeypatch.setattr(bureau_v2, "_github_repository_for_path", repository_for_path)
    monkeypatch.setattr(bureau_v2, "_github_open_pull_requests", pull_requests)
    reservations = bureau_v2.open_pull_request_reservations(registry)
    reservation = next(
        item
        for item in reservations
        if isinstance(item, bureau_v2.OpenPullRequestReservation) and item.number == 10
    )

    assert reservation.scope_resources == ("repo.alpha",)

    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry, store, open_pr_reservations_provider=lambda _registry: reservations
    )
    beta = dispatcher.frontier({"repository"}, resource="repo.beta")
    second = next(item for item in beta if item["task_id"] == "BUR-TEST-001-T002")
    label = "open-pr:heimgewebe/alpha#10"
    assert label not in " ".join(second["reasons"])
    assert label not in " ".join(second["claim_reasons"])
    assert second["cross_repository_reasons"] == []
    assert second["resource_eligible"] is True
    assert second["eligible"] is True

    alpha = dispatcher.frontier({"repository"}, resource="repo.alpha")
    second_alpha = next(
        item for item in alpha if item["task_id"] == "BUR-TEST-001-T002"
    )
    assert label not in " ".join(second_alpha["reasons"])
    evidence = second_alpha["open_pr_scope"]["reservations"][0]
    assert evidence["classification"] == "scope-proven-disjoint"
    assert evidence["conflicting_scope_resources"] == ["repo.alpha"]


def test_bound_pr_additional_repository_scope_remains_fail_closed(
    registry_factory, tmp_path
):
    root = registry_factory(2, mode="write")
    _alpha_path, beta_path = _split_repository_resources(root)
    second_path = root / "registry/tasks/BUR-TEST-001-T002.json"
    second = json.loads(second_path.read_text())
    second["claims"] = [
        {
            "resource": "repo.beta",
            "mode": "write",
            "isolation": "worktree",
        }
    ]
    second["execution"]["working_repository"] = str(beta_path)
    second["execution"]["grabowski_resources"] = [
        f"path:{beta_path / 'src/feature.py'}"
    ]
    second_path.write_text(json.dumps(second))
    registry = Registry.load(root)
    scope = _t068_file_scope(
        repository="heimgewebe/alpha",
        number=10,
        paths=("docs/other.md",),
    )
    reservation = bureau_v2.OpenPullRequestReservation(
        "open-pr:heimgewebe/alpha#10",
        "repo.alpha",
        "write-blocker",
        1,
        repository="heimgewebe/alpha",
        number=10,
        task_ids=("BUR-TEST-001-T001",),
        task_binding_status="valid",
        task_binding_reason="bound multi-repository task",
        scope_resources=("repo.alpha", "repo.beta"),
        base_oid=scope["base_oid"],
        head_oid=scope["head_oid"],
        changed_paths=tuple(scope["changed_paths"]),
        changed_paths_sha256=scope["changed_paths_sha256"],
        changed_file_count=scope["changed_files"],
        file_scope_sha256=scope["file_scope_sha256"],
        file_scope_complete=True,
        file_scope_diagnostic="complete",
    )
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: [reservation],
    )

    item = next(
        item
        for item in dispatcher.frontier({"repository"})
        if item["task_id"] == "BUR-TEST-001-T002"
    )
    evidence = item["open_pr_scope"]["reservations"][0]

    assert item["eligible"] is False
    assert evidence["classification"] == "repository-blocked"
    assert evidence["scope_resources"] == ["repo.alpha", "repo.beta"]
    assert evidence["conflicting_scope_resources"] == ["repo.beta"]
    assert "additional repository resources" in evidence["diagnostic"]
    assert "open-pr:heimgewebe/alpha#10" in " ".join(item["reasons"])

    projected = next(
        item
        for item in dispatcher.frontier(
            {"repository"}, resource="repo.beta"
        )
        if item["task_id"] == "BUR-TEST-001-T002"
    )
    assert "open-pr:heimgewebe/alpha#10" in " ".join(projected["reasons"])


def _t068_bind_task_scope(root, paths, *, task_id="BUR-TEST-001-T001", isolation=None):
    task_path = root / f"registry/tasks/{task_id}.json"
    task = json.loads(task_path.read_text())
    task["execution"]["grabowski_resources"] = list(paths)
    if isolation is not None:
        for claim in task["claims"]:
            if claim["mode"] in {"read", "write"}:
                claim["isolation"] = isolation
    task_path.write_text(json.dumps(task))


def _t068_file_scope(
    repository="heimgewebe/example",
    number=99,
    *,
    paths=("src/other.py",),
    base_oid="a" * 40,
    head_oid="b" * 40,
    files=None,
):
    normalized_files = (
        [{"path": item, "status": "modified"} for item in paths] if files is None else files
    )
    changed_paths = sorted(
        {
            value
            for item in normalized_files
            for value in (item["path"], item.get("previous_path"))
            if value is not None
        }
    )
    changed_paths_sha256 = bureau_v2.legacy.sha256_json(
        {
            "schema_version": bureau_v2.OPEN_PR_SCOPE_SCHEMA_VERSION,
            "changed_paths": changed_paths,
        }
    )
    material = {
        "schema_version": bureau_v2.OPEN_PR_SCOPE_SCHEMA_VERSION,
        "repository": repository,
        "number": number,
        "base_oid": base_oid,
        "head_oid": head_oid,
        "changed_files": len(normalized_files),
        "files": normalized_files,
        "changed_paths": changed_paths,
        "changed_paths_sha256": changed_paths_sha256,
    }
    return {**material, "file_scope_sha256": bureau_v2.legacy.sha256_json(material)}


def _t068_reservation(
    *,
    paths=("src/other.py",),
    number=99,
    base_oid="a" * 40,
    head_oid="b" * 40,
    binding_status="missing",
    task_ids=(),
    binding_reason="fixture binding state",
    scope_resources=("repo",),
):
    scope = _t068_file_scope(number=number, paths=paths, base_oid=base_oid, head_oid=head_oid)
    return bureau_v2.OpenPullRequestReservation(
        f"open-pr:heimgewebe/example#{number}",
        "repo",
        "write-blocker",
        1,
        repository="heimgewebe/example",
        number=number,
        branch="fix/example",
        title="example",
        url=f"https://github.example/pull/{number}",
        task_ids=tuple(task_ids),
        task_binding_status=binding_status,
        task_binding_reason=binding_reason,
        scope_resources=scope_resources,
        base_oid=base_oid,
        head_oid=head_oid,
        changed_paths=tuple(scope["changed_paths"]),
        changed_paths_sha256=scope["changed_paths_sha256"],
        changed_file_count=scope["changed_files"],
        file_scope_sha256=scope["file_scope_sha256"],
        file_scope_complete=True,
        file_scope_diagnostic="complete",
    )


def test_github_open_pull_requests_bind_complete_paginated_rename_scope(monkeypatch):
    calls = []

    class Completed:
        returncode = 0
        stderr = ""

        def __init__(self, stdout):
            self.stdout = stdout

    def fake_run(argv, **_kwargs):
        calls.append(argv)
        if argv[1] == "pr":
            return Completed(
                json.dumps(
                    [
                        {
                            "number": 17,
                            "title": "rename",
                            "headRefName": "fix/rename",
                            "headRefOid": "b" * 40,
                            "baseRefName": "main",
                            "baseRefOid": "a" * 40,
                            "changedFiles": 2,
                            "url": "https://github.example/pull/17",
                            "body": "",
                            "labels": [],
                        }
                    ]
                )
            )
        if argv[-1].endswith("/files?per_page=100"):
            return Completed(
                json.dumps(
                    [
                        [
                            {
                                "filename": "src/new.py",
                                "previous_filename": "src/old.py",
                                "status": "renamed",
                            },
                            {"filename": "tests/test_new.py", "status": "modified"},
                        ]
                    ]
                )
            )
        return Completed(
            json.dumps(
                {
                    "state": "open",
                    "base": {"sha": "a" * 40},
                    "head": {"sha": "b" * 40},
                    "changed_files": 2,
                }
            )
        )

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)

    observed = bureau_v2._github_open_pull_requests("heimgewebe/example")

    assert len(calls) == 3
    assert "headRefOid" in calls[0][calls[0].index("--json") + 1]
    assert calls[1][1:4] == ["api", "--paginate", "--slurp"]
    assert calls[2][1:] == ["api", "repos/heimgewebe/example/pulls/17"]
    scope = observed[0]["fileScope"]
    assert scope["base_oid"] == "a" * 40
    assert scope["head_oid"] == "b" * 40
    assert scope["changed_paths"] == ["src/new.py", "src/old.py", "tests/test_new.py"]
    complete, normalized, diagnostic = bureau_v2._file_scope_from_pull_request(
        observed[0], "heimgewebe/example", 17
    )
    assert complete is True
    assert normalized == scope
    assert diagnostic == "complete"


def test_github_open_pull_requests_reject_invalid_oid_before_file_read(monkeypatch):
    calls = []

    class Completed:
        returncode = 0
        stderr = ""
        stdout = json.dumps(
            [
                {
                    "number": 17,
                    "title": "bad oid",
                    "headRefName": "fix/bad",
                    "headRefOid": "not-an-oid",
                    "baseRefName": "main",
                    "baseRefOid": "a" * 40,
                    "url": "https://github.example/pull/17",
                    "body": "",
                    "labels": [],
                }
            ]
        )

    def fake_run(argv, **_kwargs):
        calls.append(argv)
        return Completed()

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)

    with pytest.raises(bureau_v2.OpenPullRequestObservationError, match="invalid head OID"):
        bureau_v2._github_open_pull_requests("heimgewebe/example")
    assert len(calls) == 1


@pytest.mark.parametrize("payload", ["{}", "[{}]", "not-json"])
def test_github_pull_request_file_pagination_fails_closed(monkeypatch, payload):
    class Completed:
        returncode = 0
        stderr = ""
        stdout = payload

    monkeypatch.setattr(bureau_v2.subprocess, "run", lambda *_args, **_kwargs: Completed())

    with pytest.raises(bureau_v2.OpenPullRequestObservationError):
        bureau_v2._github_pull_request_file_scope(
            "heimgewebe/example",
            17,
            base_oid="a" * 40,
            head_oid="b" * 40,
            expected_changed_files=1,
        )


def test_github_pull_request_file_cap_reached_fails_closed(monkeypatch):
    class Completed:
        returncode = 0
        stderr = ""
        stdout = json.dumps([[{"filename": "src/file.py", "status": "modified"}]])

    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_FILE_LIMIT", "1")
    monkeypatch.setattr(bureau_v2.subprocess, "run", lambda *_args, **_kwargs: Completed())

    with pytest.raises(bureau_v2.OpenPullRequestObservationError, match="FILE_LIMIT"):
        bureau_v2._github_pull_request_file_scope(
            "heimgewebe/example",
            17,
            base_oid="a" * 40,
            head_oid="b" * 40,
            expected_changed_files=1,
        )


def test_file_scope_reader_rejects_files_changed_path_disagreement():
    scope = _t068_file_scope(paths=("src/one.py",))
    scope["files"] = [{"path": "src/two.py", "status": "modified"}]
    material = {key: value for key, value in scope.items() if key != "file_scope_sha256"}
    scope["file_scope_sha256"] = bureau_v2.legacy.sha256_json(material)

    complete, _normalized, diagnostic = bureau_v2._file_scope_from_pull_request(
        {"fileScope": scope}, "heimgewebe/example", 99
    )

    assert complete is False
    assert diagnostic == "open PR files and changed paths disagree"


@pytest.mark.parametrize(
    ("task_path", "pr_path", "eligible", "classification"),
    [
        ("src/feature.py", "src/other.py", True, "scope-proven-disjoint"),
        ("src/feature.py", "src/feature.py", False, "scope-conflict"),
        ("src/package", "src/package/module.py", False, "scope-conflict"),
        ("src/package/module.py", "src/package", False, "scope-conflict"),
        ("src/foo", "src/foobar", True, "scope-proven-disjoint"),
    ],
)
def test_open_pr_scope_uses_path_segments(
    registry_factory, tmp_path, task_path, pr_path, eligible, classification
):
    root = registry_factory(1, mode="write")
    _t068_bind_task_scope(root, [f"path:{root / task_path}"])
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: [_t068_reservation(paths=(pr_path,))],
    )

    item = dispatcher.frontier({"repository"})[0]

    assert item["eligible"] is eligible
    assert item["open_pr_scope"]["reservations"][0]["classification"] == classification
    if eligible:
        assert "repo write blocked by open PR" not in " ".join(item["reasons"])
    else:
        assert "repo write blocked by open PR" in " ".join(item["reasons"])


@pytest.mark.parametrize(
    "scope_kind", ["missing", "broad", "broad-alias", "outside"]
)
def test_open_pr_scope_requires_exact_in_repository_paths(registry_factory, tmp_path, scope_kind):
    root = registry_factory(1, mode="write")
    if scope_kind == "broad":
        _t068_bind_task_scope(root, [f"repo:{root.resolve()}"])
    elif scope_kind == "broad-alias":
        _t068_bind_task_scope(root, [f"repo:{root.resolve()}/."])
    elif scope_kind == "outside":
        _t068_bind_task_scope(root, ["path:/tmp/t068-outside.py"])
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: [_t068_reservation()],
    )

    item = dispatcher.frontier({"repository"})[0]

    assert item["eligible"] is False
    reservation = item["open_pr_scope"]["reservations"][0]
    assert reservation["classification"] == "scope-required"
    assert "classification=scope-required" in " ".join(item["reasons"])


def test_binding_violation_remains_visible_but_disjoint_scope_is_claimable(
    registry_factory, tmp_path
):
    root = registry_factory(1, mode="write")
    _t068_bind_task_scope(root, [f"path:{root / 'src/feature.py'}"])
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: [
            _t068_reservation(paths=("docs/other.md",), binding_status="missing")
        ],
    )

    item = dispatcher.frontier({"repository"})[0]
    reservation = item["open_pr_scope"]["reservations"][0]

    assert item["eligible"] is True
    assert reservation["classification"] == "scope-proven-disjoint"
    assert reservation["task_binding_status"] == "missing"


def test_claim_intent_replaces_broad_repository_lease_with_exact_scope_paths(
    registry_factory, tmp_path
):
    root = registry_factory(1, mode="write")
    task_id = "BUR-TEST-001-T001"
    exact_path = root / "src/feature.py"
    _t068_bind_task_scope(
        root,
        [f"path:{exact_path}"],
        task_id=task_id,
        isolation="none",
    )
    resource_path = next(
        path
        for path in (root / "registry/resources").glob("*.json")
        if json.loads(path.read_text()).get("id") == "repo"
    )
    resource = json.loads(resource_path.read_text())
    resource["grabowski_key"] = f"repo:{root.resolve()}"
    resource_path.write_text(json.dumps(resource))
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: [
            _t068_reservation(paths=("docs/other.md",))
        ],
    )

    result = dispatcher.claim_intent(
        "worker-exact-resource-scope",
        ("repository",),
        task_id=task_id,
        approved=True,
        approval_source="test-t068-resource-scope",
    )

    assert result["intent"]["required_resource_keys"] == [f"path:{exact_path}"]
    assert result["ready_supply"]["open_pr_scope_resource_mode"] == "exact-paths"
    assert f"repo:{root.resolve()}" not in result["intent"]["required_resource_keys"]


@pytest.mark.parametrize("case", [
    "unchanged", "revision", "disjoint-paths", "overlap", "incomplete",
    "same-revision-path-drift", "missing-lease", "foreign-binding",
])
def test_claim_commit_revalidates_disjoint_pr_revision_progress(
    registry_factory, tmp_path, case
):
    from dataclasses import replace

    from test_v2 import coordinated_lease_database

    root = registry_factory(3, mode="write")
    task_id = "BUR-TEST-001-T001"
    key = f"path:{root / 'src/feature.py'}"
    _t068_bind_task_scope(root, [key], task_id=task_id, isolation="none")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    original = _t068_reservation(
        paths=("docs/other.md",), binding_status="valid",
        task_ids=("BUR-TEST-001-T002",), binding_reason="bound to second task",
    )
    current = [original]
    dispatcher = Dispatcher(
        registry, store, open_pr_reservations_provider=lambda _registry: list(current),
    )
    intent = dispatcher.claim_intent(
        "worker-disjoint-revision", ("repository",), task_id=task_id,
        approved=True, approval_source="test-disjoint-revision",
    )["intent"]
    proof = intent["operator_approval"]["open_pr_nonconflict"]
    intent_before = json.loads(json.dumps(intent))
    assert proof["reservations"][0]["classification"] == "scope-proven-disjoint"
    changes = {
        "paths": ("docs/other.md",), "base_oid": "d" * 40, "head_oid": "c" * 40,
        "binding_status": "valid", "task_ids": ("BUR-TEST-001-T002",),
        "binding_reason": "bound to second task",
    }
    if case == "disjoint-paths":
        changes["paths"] = ("docs/new.md", "docs/other.md")
    if case == "overlap":
        changes["paths"] = ("src/feature.py",)
    if case == "same-revision-path-drift":
        changes.update(paths=("docs/new.md",), base_oid="a" * 40, head_oid="b" * 40)
    if case == "foreign-binding":
        changes.update(task_ids=("BUR-TEST-001-T003",), binding_reason="bound to third task")
    if case != "unchanged":
        current[:] = [_t068_reservation(**changes)]
    if case == "incomplete":
        current[:] = [replace(current[0], file_scope_complete=False)]
    binding, database = coordinated_lease_database(
        tmp_path / "leases", intent, omit={key} if case == "missing-lease" else None,
    )
    if case not in {"unchanged", "revision", "disjoint-paths"}:
        with pytest.raises(bureau_v2.legacy.StateError):
            dispatcher.commit_claim_intent(intent, binding, resource_db=database)
        assert store.list_runs() == []
        return
    result = dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    assert result["status"] == "claimed"
    assert result["envelope"]["claim_intent"] == intent_before
    assert intent == intent_before
    assert result["run"]["run_id"] == intent["run_id"]
    approval = result["envelope"]["operator_approval"]
    if case == "unchanged":
        assert "open_pr_nonconflict_at_commit" not in approval
    else:
        fresh = approval["open_pr_nonconflict_at_commit"]
        assert fresh["assessment_sha256"] != proof["assessment_sha256"]
        assert fresh["requested_scopes"] == proof["requested_scopes"]
        assert fresh["reservations"][0]["head_oid"] == changes["head_oid"]
        assert fresh["reservations"][0]["classification"] == "scope-proven-disjoint"
    replay = dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    assert replay["run"]["run_id"] == result["run"]["run_id"]
    assert replay["envelope"] == result["envelope"]
    assert len(store.list_runs()) == 1


def test_claim_commit_rejects_disjoint_pr_task_binding_drift(
    registry_factory, tmp_path
):
    root = registry_factory(3, mode="write")
    task_id = "BUR-TEST-001-T001"
    _t068_bind_task_scope(
        root,
        [f"path:{root / 'src/feature.py'}"],
        task_id=task_id,
        isolation="none",
    )
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    current = [
        _t068_reservation(
            paths=("docs/other.md",),
            binding_status="valid",
            task_ids=("BUR-TEST-001-T002",),
            binding_reason="bound to second task",
        )
    ]
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: list(current),
    )

    intent = dispatcher.claim_intent(
        "worker-binding-drift",
        ("repository",),
        task_id=task_id,
        approved=True,
        approval_source="test-t068-binding-drift",
    )["intent"]
    reservation = intent["operator_approval"]["open_pr_nonconflict"][
        "reservations"
    ][0]
    assert reservation["classification"] == "scope-proven-disjoint"
    assert reservation["task_ids"] == ["BUR-TEST-001-T002"]
    assert reservation["task_binding_reason"] == "bound to second task"

    current[:] = [
        _t068_reservation(
            paths=("docs/other.md",),
            binding_status="valid",
            task_ids=("BUR-TEST-001-T003",),
            binding_reason="bound to third task",
        )
    ]

    with pytest.raises(
        bureau_v2.legacy.StateError,
        match="open PR nonconflict evidence changed after intent",
    ):
        dispatcher.commit_claim_intent(
            intent,
            {"owner_id": intent["lease_owner_id"], "task_id": task_id},
        )

    with store.connect() as connection:
        assert store.active_runs(connection) == []


def test_github_pull_request_file_count_mismatch_fails_closed(monkeypatch):
    class Completed:
        returncode = 0
        stderr = ""
        stdout = json.dumps([[{"filename": "src/file.py", "status": "modified"}]])

    monkeypatch.setattr(bureau_v2.subprocess, "run", lambda *_args, **_kwargs: Completed())

    with pytest.raises(bureau_v2.OpenPullRequestObservationError, match="changedFiles mismatch"):
        bureau_v2._github_pull_request_file_scope(
            "heimgewebe/example",
            17,
            base_oid="a" * 40,
            head_oid="b" * 40,
            expected_changed_files=0,
        )


def test_open_pr_file_scope_overrides_disjoint_declared_components(
    registry_factory, tmp_path
):
    root = registry_factory(1, mode="write")
    resources = root / "registry/resources"
    (resources / "component-a.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "component.a",
                "type": "component",
                "parent": "repo",
                "path": str(root / "src/a"),
                "grabowski_key": str(root / ".scope-a"),
            }
        )
    )
    (resources / "component-b.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "component.b",
                "type": "component",
                "parent": "repo",
                "path": str(root / "src/b"),
                "grabowski_key": str(root / ".scope-b"),
            }
        )
    )
    task_path = root / "registry/tasks/BUR-TEST-001-T001.json"
    task = json.loads(task_path.read_text())
    task["claims"][0]["resource"] = "component.a"
    task["execution"]["grabowski_resources"] = [
        f"path:{root / 'src/feature.py'}"
    ]
    task_path.write_text(json.dumps(task))
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: [
            _t068_reservation(
                paths=("src/feature.py",), scope_resources=("component.b",)
            )
        ],
    )

    item = dispatcher.frontier({"repository"})[0]

    assert item["eligible"] is False
    reservation = item["open_pr_scope"]["reservations"][0]
    assert reservation["classification"] == "scope-conflict"
    assert "classification=scope-conflict" in " ".join(item["reasons"])


def test_commit_rejects_unexpected_nonconflict_evidence(registry_factory, tmp_path):
    root = registry_factory(1, mode="write")
    task_id = "BUR-TEST-001-T001"
    _t068_bind_task_scope(
        root,
        [f"path:{root / 'src/feature.py'}"],
        task_id=task_id,
        isolation="none",
    )
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: [],
    )
    result = dispatcher.claim_intent(
        "worker-unexpected-proof",
        ("repository",),
        task_id=task_id,
        approved=True,
        approval_source="test-t068",
    )
    intent = result["intent"]
    task = registry.tasks[task_id]
    proof = bureau_v2._task_open_pr_scope_assessment(task, [], registry)
    assert proof["requires_evidence"] is False
    intent["operator_approval"]["open_pr_nonconflict"] = proof
    intent["intent_sha256"] = bureau_v2.coordinated_claim_intent_sha256(intent)

    with pytest.raises(
        bureau_v2.legacy.StateError,
        match="intent differs from issued identity",
    ):
        dispatcher.commit_claim_intent(intent, None)

    with store.connect() as connection:
        assert store.active_runs(connection) == []




def test_github_open_pull_requests_reject_identity_drift_after_file_read(monkeypatch):
    calls = []

    class Completed:
        returncode = 0
        stderr = ""

        def __init__(self, stdout):
            self.stdout = stdout

    def fake_run(argv, **_kwargs):
        calls.append(argv)
        if argv[1] == "pr":
            return Completed(
                json.dumps(
                    [
                        {
                            "number": 17,
                            "title": "drift",
                            "headRefName": "fix/drift",
                            "headRefOid": "b" * 40,
                            "baseRefName": "main",
                            "baseRefOid": "a" * 40,
                            "changedFiles": 1,
                            "url": "https://github.example/pull/17",
                            "body": "",
                            "labels": [],
                        }
                    ]
                )
            )
        if argv[-1].endswith("/files?per_page=100"):
            return Completed(
                json.dumps([[{"filename": "src/file.py", "status": "modified"}]])
            )
        return Completed(
            json.dumps(
                {
                    "state": "open",
                    "base": {"sha": "a" * 40},
                    "head": {"sha": "c" * 40},
                    "changed_files": 1,
                }
            )
        )

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)

    with pytest.raises(
        bureau_v2.OpenPullRequestObservationError,
        match="identity changed during file observation",
    ):
        bureau_v2._github_open_pull_requests("heimgewebe/example")
    assert len(calls) == 3



@pytest.mark.parametrize("alias_kind", ["dotdot", "symlink", "hardlink"])
def test_open_pr_scope_rejects_filesystem_aliases(
    registry_factory, tmp_path, alias_kind
):
    root = registry_factory(1, mode="write")
    src = root / "src"
    src.mkdir(exist_ok=True)
    target = src / "target.py"
    target.write_text("value = 1\n")
    if alias_kind == "dotdot":
        resource_path = f"{src}/../src/target.py"
    elif alias_kind == "symlink":
        link = src / "link.py"
        link.symlink_to(target.name)
        resource_path = str(link)
    else:
        link = src / "hardlink.py"
        link.hardlink_to(target)
        resource_path = str(link)
    _t068_bind_task_scope(root, [f"path:{resource_path}"])
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: [
            _t068_reservation(paths=("docs/other.md",))
        ],
    )

    item = dispatcher.frontier({"repository"})[0]

    assert item["eligible"] is False
    reservation = item["open_pr_scope"]["reservations"][0]
    assert reservation["classification"] == "scope-required"
    assert "classification=scope-required" in " ".join(item["reasons"])



def test_open_pr_scope_rejects_mixed_inside_and_outside_paths(
    registry_factory, tmp_path
):
    root = registry_factory(1, mode="write")
    inside = root / "src" / "feature.py"
    inside.parent.mkdir(exist_ok=True)
    inside.write_text("value = 1\n")
    _t068_bind_task_scope(
        root,
        [f"path:{inside}", "path:/tmp/t068-outside-alias-candidate"],
    )
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: [
            _t068_reservation(paths=("docs/other.md",))
        ],
    )

    item = dispatcher.frontier({"repository"})[0]

    assert item["eligible"] is False
    reservation = item["open_pr_scope"]["reservations"][0]
    assert reservation["classification"] == "scope-required"
    assert "outside working repository" in reservation["diagnostic"]


_ADOPTION_REPOSITORY = "heimgewebe/example"
_ADOPTION_PR = 77
_ADOPTION_BASE = "a" * 40
_ADOPTION_HEAD = "b" * 40


def _open_pr_adoption_reservation(
    *,
    number=_ADOPTION_PR,
    base_oid=_ADOPTION_BASE,
    head_oid=_ADOPTION_HEAD,
    task_ids=("BUR-TEST-001-T001",),
    task_binding_status="valid",
    task_binding_reason="open PR binds exactly one open Bureau task",
    observation_failed=False,
    scope_resources=("repo",),
):
    return bureau_v2.OpenPullRequestReservation(
        f"open-pr:{_ADOPTION_REPOSITORY}#{number}",
        "repo",
        "write-blocker",
        1,
        repository=_ADOPTION_REPOSITORY,
        number=number,
        task_ids=task_ids,
        task_binding_status=(
            "unknown" if observation_failed else task_binding_status
        ),
        task_binding_reason=(
            "open PR observation failed" if observation_failed else task_binding_reason
        ),
        scope_resources=scope_resources,
        base_oid=base_oid,
        head_oid=head_oid,
        changed_paths=("src/existing.py",),
        changed_paths_sha256="c" * 64,
        changed_file_count=1,
        file_scope_sha256="d" * 64,
        file_scope_complete=not observation_failed,
        file_scope_diagnostic=("complete" if not observation_failed else "GitHub unavailable"),
        observation_failed=observation_failed,
    )


def _configure_open_pr_adoption_registry(root, *, variant="exact"):
    implementation_id = "BUR-TEST-001-T001"
    merge_id = "BUR-TEST-001-T002"
    implementation_path = root / f"registry/tasks/{implementation_id}.json"
    implementation = json.loads(implementation_path.read_text())
    implementation["state"] = "ready" if variant == "unverified-predecessor" else "verified"
    implementation_revision = {
        "schema_version": 1,
        "repository": _ADOPTION_REPOSITORY,
        "pull_request": _ADOPTION_PR,
        "base_sha": _ADOPTION_BASE,
        "head_sha": (
            "c" * 40 if variant == "predecessor-head-drift" else _ADOPTION_HEAD
        ),
    }
    implementation_metadata = {}
    if variant != "missing-implementation-revision":
        implementation_metadata["open_pr_implementation"] = implementation_revision
    if implementation["state"] == "verified":
        implementation["metadata"] = implementation_metadata
        implementation_metadata["verification"] = {
            "task_sha256": bureau_v2.task_revision_sha256(implementation),
            "plan_sha256": bureau_v2.legacy.sha256_json({}),
        }
    if implementation_metadata:
        implementation["metadata"] = implementation_metadata
    implementation_path.write_text(json.dumps(implementation))
    queue_path = root / "registry/queue.json"
    queue = json.loads(queue_path.read_text())
    for lane in queue["lanes"].values():
        while implementation_id in lane:
            lane.remove(implementation_id)
    queue_path.write_text(json.dumps(queue))

    merge_path = root / f"registry/tasks/{merge_id}.json"
    merge = json.loads(merge_path.read_text())
    merge["depends_on"] = [] if variant == "missing-dependency" else [implementation_id]
    merge["claims"] = [
        {
            "resource": "repo",
            "mode": "write" if variant == "nonexclusive" else "exclusive",
            "amount": 1,
            "isolation": "worktree",
        }
    ]
    merge["execution"]["approval"] = {
        "required_level": "operator",
        "action_class": "repository_mutation",
        "note": "test exact open PR adoption",
    }
    contract = {
        "schema_version": 1,
        "repository": _ADOPTION_REPOSITORY,
        "pull_request": _ADOPTION_PR,
        "base_sha": _ADOPTION_BASE,
        "head_sha": _ADOPTION_HEAD,
        "implementation_task": implementation_id,
        "merge_task": merge_id,
    }
    if variant == "wrong-implementation-task":
        contract["implementation_task"] = "BUR-TEST-001-T999"
    elif variant == "wrong-pr":
        contract["pull_request"] = _ADOPTION_PR + 1
    elif variant == "base-drift":
        contract["base_sha"] = "e" * 40
    elif variant == "head-drift":
        contract["head_sha"] = "f" * 40
    elif variant == "extra-contract-field":
        contract["unexpected"] = True
    merge["metadata"] = {"open_pr_adoption": contract}
    merge_path.write_text(json.dumps(merge))
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Bureau Test"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "test baseline"], cwd=root, check=True)
    return Registry.load(root)


def test_exact_open_pr_merge_adoption_is_claimable(registry_factory, tmp_path):
    root = registry_factory(2, mode="write")
    registry = _configure_open_pr_adoption_registry(root)
    task_ids, task_binding_status, task_binding_reason = (
        bureau_v2._pull_request_task_binding(
            {"body": "Bureau-Task: BUR-TEST-001-T001"}, registry
        )
    )
    assert task_ids == ("BUR-TEST-001-T001",)
    assert task_binding_status == "terminal"
    reservation = _open_pr_adoption_reservation(
        task_ids=task_ids,
        task_binding_status=task_binding_status,
        task_binding_reason=task_binding_reason,
    )
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: [reservation],
    )

    frontier = {item["task_id"]: item for item in dispatcher.frontier({"repository"})}
    merge = frontier["BUR-TEST-001-T002"]

    assert merge["eligible"] is True
    assert merge["reasons"] == []
    assessment = merge["open_pr_scope"]
    assert assessment["classification_counts"]["merge-adopted"] == 1
    assert assessment["requires_evidence"] is False
    assert assessment["reservations"][0]["classification"] == "merge-adopted"
    claimed = dispatcher.claim_next("worker-adoption", ("repository",))["run"]
    assert claimed["task_id"] == "BUR-TEST-001-T002"


@pytest.mark.parametrize("terminal_state", ["cancelled", "superseded"])
def test_open_pr_merge_adoption_rejects_nonverified_terminal_predecessor(
    registry_factory, terminal_state
):
    root = registry_factory(2, mode="write")
    registry = _configure_open_pr_adoption_registry(root)
    task_ids, task_binding_status, task_binding_reason = (
        bureau_v2._pull_request_task_binding(
            {"body": "Bureau-Task: BUR-TEST-001-T001"}, registry
        )
    )
    assert task_binding_status == "terminal"
    reservation = _open_pr_adoption_reservation(
        task_ids=task_ids,
        task_binding_status=task_binding_status,
        task_binding_reason=task_binding_reason,
    )
    merge = registry.tasks["BUR-TEST-001-T002"]

    assert (
        bureau_v2._open_pr_merge_adoption_allows(
            merge,
            reservation,
            registry,
            {"BUR-TEST-001-T001": terminal_state},
        )
        is False
    )


@pytest.mark.parametrize(
    "variant",
    [
        "wrong-implementation-task",
        "nonexclusive",
        "unverified-predecessor",
        "missing-dependency",
        "wrong-pr",
        "missing-implementation-revision",
        "base-drift",
        "head-drift",
        "extra-contract-field",
    ],
)
def test_open_pr_merge_adoption_contract_failures_remain_blocking(
    registry_factory, tmp_path, variant
):
    root = registry_factory(2, mode="write")
    registry = _configure_open_pr_adoption_registry(root, variant=variant)
    reservation = _open_pr_adoption_reservation()
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: [reservation],
    )

    merge = next(
        item
        for item in dispatcher.frontier({"repository"})
        if item["task_id"] == "BUR-TEST-001-T002"
    )

    assert merge["eligible"] is False
    assert merge["open_pr_scope"]["classification_counts"]["merge-adopted"] == 0
    assert "open-pr:heimgewebe/example#77" in " ".join(merge["reasons"])


def test_open_pr_merge_adoption_rejects_predecessor_verified_for_old_head(
    registry_factory, tmp_path
):
    root = registry_factory(2, mode="write")
    registry = _configure_open_pr_adoption_registry(
        root, variant="predecessor-head-drift"
    )
    reservation = _open_pr_adoption_reservation()
    predecessor = registry.tasks["BUR-TEST-001-T001"]
    verification = predecessor.raw["metadata"]["verification"]
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: [reservation],
    )

    merge = next(
        item
        for item in dispatcher.frontier({"repository"})
        if item["task_id"] == "BUR-TEST-001-T002"
    )

    assert predecessor.raw["metadata"]["open_pr_implementation"]["head_sha"] == "c" * 40
    assert verification["task_sha256"] == predecessor.sha256
    assert reservation.head_oid == _ADOPTION_HEAD
    assert merge["eligible"] is False
    assert merge["open_pr_scope"]["classification_counts"]["merge-adopted"] == 0
    assert "open-pr:heimgewebe/example#77" in " ".join(merge["reasons"])


def test_open_pr_merge_adoption_rejects_additional_repository_scope(
    registry_factory, tmp_path
):
    root = registry_factory(2, mode="write")
    registry = _configure_open_pr_adoption_registry(root)
    reservation = _open_pr_adoption_reservation(scope_resources=("repo", "repo.beta"))
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: [reservation],
    )

    merge = next(
        item
        for item in dispatcher.frontier({"repository"})
        if item["task_id"] == "BUR-TEST-001-T002"
    )

    assert merge["eligible"] is False
    assert merge["open_pr_scope"]["classification_counts"]["merge-adopted"] == 0


def test_open_pr_merge_adoption_does_not_hide_additional_pr(
    registry_factory, tmp_path
):
    root = registry_factory(3, mode="write")
    registry = _configure_open_pr_adoption_registry(root)
    adopted = _open_pr_adoption_reservation()
    additional = _open_pr_adoption_reservation(
        number=78,
        task_ids=("BUR-TEST-001-T003",),
    )
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: [adopted, additional],
    )

    merge = next(
        item
        for item in dispatcher.frontier({"repository"})
        if item["task_id"] == "BUR-TEST-001-T002"
    )
    by_number = {
        item["number"]: item for item in merge["open_pr_scope"]["reservations"]
    }

    assert merge["eligible"] is False
    assert by_number[77]["classification"] == "merge-adopted"
    assert by_number[78]["classification"] != "merge-adopted"
    assert "open-pr:heimgewebe/example#78" in " ".join(merge["reasons"])
    assert "open-pr:heimgewebe/example#77" not in " ".join(merge["reasons"])


def test_open_pr_merge_adoption_observation_failure_blocks(registry_factory, tmp_path):
    root = registry_factory(2, mode="write")
    registry = _configure_open_pr_adoption_registry(root)
    reservation = _open_pr_adoption_reservation(observation_failed=True)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: [reservation],
    )

    merge = next(
        item
        for item in dispatcher.frontier({"repository"})
        if item["task_id"] == "BUR-TEST-001-T002"
    )

    assert merge["eligible"] is False
    assert "open PR guard failure" in " ".join(merge["reasons"])


def test_open_pr_merge_adoption_claim_commit_rejects_head_drift(
    registry_factory, tmp_path
):
    root = registry_factory(2, mode="write")
    registry = _configure_open_pr_adoption_registry(root)
    current = [_open_pr_adoption_reservation()]
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: list(current),
    )

    result = dispatcher.claim_intent(
        "worker-adoption-drift",
        ("repository",),
        task_id="BUR-TEST-001-T002",
        approved=True,
        approval_source="test-open-pr-adoption",
    )
    intent = result["intent"]
    assessment = result["ready_supply"]["open_pr_scope"]
    assert assessment["reservations"][0]["classification"] == "merge-adopted"
    assert "open_pr_nonconflict" not in intent["operator_approval"]

    current[:] = [_open_pr_adoption_reservation(head_oid="c" * 40)]

    with pytest.raises(
        bureau_v2.legacy.StateError,
        match="coordinated claim eligibility changed",
    ):
        dispatcher.commit_claim_intent(intent, None)

    with store.connect() as connection:
        assert store.active_runs(connection) == []


def _redirect_registry(registry_factory, monkeypatch, resolver):
    """Registry with repo.lenskit as a GitHub redirect onto repo.repoground."""
    root = registry_factory(1, mode="write")
    for name, slug in (("lenskit", "heimgewebe/lenskit"), ("repoground", "heimgewebe/repoground")):
        (root / f"registry/resources/{name}.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "id": f"repo.{name}",
                    "type": "git-repository",
                    "parent": "root",
                    "path": str(root / name),
                    "github_slug": slug,
                }
            ),
            encoding="utf-8",
        )
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD", "1")
    monkeypatch.setattr(bureau_v2, "_github_repository_for_path", lambda _path: None)
    monkeypatch.setattr(
        bureau_v2.github_repository, "github_canonical_slug", resolver
    )
    return root


def _redirected_pull_requests(repository, **_kwargs):
    """Both slugs resolve server-side to the same canonical repository."""
    if repository not in {"heimgewebe/lenskit", "heimgewebe/repoground"}:
        return []
    return [
        {
            "number": 1130,
            "title": "repoground change",
            "headRefName": "feat/repoground",
            "body": "Bureau-Task: BUR-TEST-001-T001",
            "url": "https://github.com/heimgewebe/repoground/pull/1130",
        }
    ]


def test_github_redirect_slug_does_not_create_a_second_pr_reservation(
    registry_factory, monkeypatch
):
    root = _redirect_registry(
        registry_factory,
        monkeypatch,
        lambda slug: "heimgewebe/repoground",
    )
    monkeypatch.setattr(bureau_v2, "_github_open_pull_requests", _redirected_pull_requests)

    registry = Registry.load(root)
    reservations = bureau_v2.open_pull_request_reservations(registry)

    pr_reservations = [
        item
        for item in reservations
        if isinstance(item, bureau_v2.OpenPullRequestReservation) and item.number == 1130
    ]
    assert len(pr_reservations) == 1
    reservation = pr_reservations[0]
    assert reservation.repository == "heimgewebe/repoground"
    assert reservation.resource == "repo.repoground"
    assert reservation.scope_resources == ("repo.repoground", "repo.lenskit")

    rendered = json.dumps([item.__dict__ for item in reservations], default=str)
    assert "heimgewebe/lenskit" not in rendered
    assert not any(
        isinstance(item, bureau_v2.OpenPullRequestReservation) and item.observation_failed
        for item in reservations
    )


def test_github_redirect_missing_task_binding_still_blocks_absorbed_alias_claim(
    registry_factory, monkeypatch
):
    root = _redirect_registry(
        registry_factory,
        monkeypatch,
        lambda slug: "heimgewebe/repoground",
    )
    task_path = root / "registry/tasks/BUR-TEST-001-T001.json"
    task = json.loads(task_path.read_text(encoding="utf-8"))
    task["claims"][0] = {
        "resource": "repo.lenskit",
        "mode": "write",
        "isolation": "worktree",
    }
    task_path.write_text(json.dumps(task), encoding="utf-8")

    def missing_binding(repository, **_kwargs):
        if repository not in {"heimgewebe/lenskit", "heimgewebe/repoground"}:
            return []
        return [
            {
                "number": 1130,
                "title": "repoground change without Bureau binding",
                "headRefName": "feat/repoground",
                "body": "",
                "url": "https://github.com/heimgewebe/repoground/pull/1130",
            }
        ]

    monkeypatch.setattr(bureau_v2, "_github_open_pull_requests", missing_binding)

    registry = Registry.load(root)
    reservations = bureau_v2.open_pull_request_reservations(registry)
    reservation = next(
        item
        for item in reservations
        if isinstance(item, bureau_v2.OpenPullRequestReservation) and item.number == 1130
    )

    assert reservation.resource == "repo.repoground"
    assert reservation.task_binding_status == "missing"
    assert reservation.scope_resources == ("repo.repoground", "repo.lenskit")

    assessment = bureau_v2._task_open_pr_scope_assessment(
        registry.tasks["BUR-TEST-001-T001"], reservations, registry
    )
    item = assessment["reservations"][0]
    assert item["classification"] == "repository-blocked"
    assert item["conflicting_scope_resources"] == ["repo.lenskit"]
    assert "additional repository resources" in item["diagnostic"]


def test_github_redirect_provider_failure_blocks_instead_of_guessing(
    registry_factory, monkeypatch
):
    def failing(slug):
        raise bureau_v2.github_repository.RepositoryCanonicalIdentityError(
            "canonical-identity-unavailable", f"gh repo view failed for {slug}"
        )

    root = _redirect_registry(registry_factory, monkeypatch, failing)
    monkeypatch.setattr(bureau_v2, "_github_open_pull_requests", _redirected_pull_requests)

    registry = Registry.load(root)
    reservations = bureau_v2.open_pull_request_reservations(registry)

    blocked = {
        item.resource
        for item in reservations
        if isinstance(item, bureau_v2.OpenPullRequestReservation) and item.observation_failed
    }
    assert blocked == {"repo.lenskit", "repo.repoground"}
    assert not any(
        isinstance(item, bureau_v2.OpenPullRequestReservation) and item.number == 1130
        for item in reservations
    )


def test_pull_requests_contradicting_the_observed_identity_block(registry_factory, monkeypatch):
    root = _redirect_registry(
        registry_factory,
        monkeypatch,
        lambda slug: "heimgewebe/repoground",
    )

    def contradictory(repository, **_kwargs):
        if repository != "heimgewebe/repoground":
            return []
        return [
            {
                "number": 1130,
                "title": "contradictory",
                "headRefName": "feat/x",
                "body": "Bureau-Task: BUR-TEST-001-T001",
                "url": "https://github.com/heimgewebe/somewhere-else/pull/1130",
            }
        ]

    monkeypatch.setattr(bureau_v2, "_github_open_pull_requests", contradictory)

    registry = Registry.load(root)
    reservations = bureau_v2.open_pull_request_reservations(registry)

    failures = [
        item
        for item in reservations
        if isinstance(item, bureau_v2.OpenPullRequestReservation)
        and item.observation_failed
        and item.resource == "repo.repoground"
    ]
    assert len(failures) == 1
    assert "conflicting" in failures[0].diagnostic


def test_open_pr_graphql_files_complete_skips_rest_but_rechecks_identity(monkeypatch):
    calls = []

    class Completed:
        returncode = 0
        stderr = ""

        def __init__(self, stdout):
            self.stdout = json.dumps(stdout)

    def fake_run(argv, **_kwargs):
        calls.append(argv)
        if argv[1] == "pr":
            assert "files" in argv[argv.index("--json") + 1].split(",")
            return Completed(
                [
                    {
                        "number": 22,
                        "baseRefOid": "a" * 40,
                        "headRefOid": "b" * 40,
                        "changedFiles": 2,
                        "files": [
                            {"path": "src/added.py", "changeType": "ADDED"},
                            {"path": "tests/deleted.py", "changeType": "DELETED"},
                        ],
                    }
                ]
            )
        assert argv[1] == "api" and argv[-1].endswith("/pulls/22")
        return Completed(
            {
                "state": "open",
                "base": {"sha": "a" * 40},
                "head": {"sha": "b" * 40},
                "changed_files": 2,
            }
        )

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)
    observed = bureau_v2._github_open_pull_requests("heimgewebe/example")
    assert len(calls) == 2
    assert observed[0]["fileScope"]["files"] == [
        {"path": "src/added.py", "status": "added"},
        {"path": "tests/deleted.py", "status": "removed"},
    ]
    assert observed[0]["fileScope"]["changed_paths"] == [
        "src/added.py", "tests/deleted.py",
    ]


@pytest.mark.parametrize(
    ("graphql_files", "rest_files", "expected_paths"),
    [
        (
            [{"path": "src/new.py", "changeType": "RENAMED"}],
            [
                {
                    "filename": "src/new.py",
                    "previous_filename": "src/old.py",
                    "status": "renamed",
                }
            ],
            ["src/new.py", "src/old.py"],
        ),
        (
            [],
            [{"filename": "src/file.py", "status": "modified"}],
            ["src/file.py"],
        ),
    ],
)
def test_open_pr_graphql_files_rename_or_incomplete_falls_back_to_rest(
    monkeypatch, graphql_files, rest_files, expected_paths
):
    calls = []

    class Completed:
        returncode = 0
        stderr = ""

        def __init__(self, stdout):
            self.stdout = json.dumps(stdout)

    def fake_run(argv, **_kwargs):
        calls.append(argv)
        if argv[1] == "pr":
            return Completed(
                [
                    {
                        "number": 24,
                        "baseRefOid": "a" * 40,
                        "headRefOid": "b" * 40,
                        "changedFiles": 1,
                        "files": graphql_files,
                    }
                ]
            )
        if argv[-1].endswith("/files?per_page=100"):
            return Completed([rest_files])
        return Completed(
            {
                "state": "open",
                "base": {"sha": "a" * 40},
                "head": {"sha": "b" * 40},
                "changed_files": 1,
            }
        )

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)
    observed = bureau_v2._github_open_pull_requests("heimgewebe/example")
    assert len(calls) == 3
    assert observed[0]["fileScope"]["changed_paths"] == expected_paths


def test_open_pr_graphql_files_unsafe_path_still_fails_closed(monkeypatch):
    class Completed:
        returncode = 0
        stderr = ""

        def __init__(self, stdout):
            self.stdout = json.dumps(stdout)

    def fake_run(argv, **_kwargs):
        assert argv[1] == "pr"
        return Completed(
            [
                {
                    "number": 25,
                    "baseRefOid": "a" * 40,
                    "headRefOid": "b" * 40,
                    "changedFiles": 1,
                    "files": [{"path": "../outside", "changeType": "MODIFIED"}],
                }
            ]
        )

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)
    with pytest.raises(bureau_v2.OpenPullRequestObservationError, match="safe repository"):
        bureau_v2._github_open_pull_requests("heimgewebe/example")


def test_open_pr_oversize_file_cap_fails_without_sibling_rest_calls(monkeypatch):
    calls = []

    class Completed:
        returncode = 0
        stderr = ""

        def __init__(self, stdout):
            self.stdout = json.dumps(stdout)

    def fake_run(argv, **_kwargs):
        calls.append(argv)
        assert argv[1] == "pr", "oversize PR must stop before any file/identity REST call"
        return Completed(
            [
                {
                    "number": 238,
                    "baseRefOid": "a" * 40,
                    "headRefOid": "b" * 40,
                    "changedFiles": 1,
                    "files": [{"path": "src/normal.py", "changeType": "MODIFIED"}],
                },
                {
                    "number": 237,
                    "baseRefOid": "a" * 40,
                    "headRefOid": "b" * 40,
                    "changedFiles": 4104,
                    "files": [{"path": "src/first.py", "changeType": "MODIFIED"}],
                },
            ]
        )

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)
    with pytest.raises(bureau_v2.OpenPullRequestObservationError, match="FILE_LIMIT"):
        bureau_v2._github_open_pull_requests("heimgewebe/commonworld")
    assert len(calls) == 1


def _rest_open_pr_row(number=17):
    return {
        "number": number, "state": "open", "title": f"PR {number}",
        "head": {"ref": f"fix/{number}", "sha": "b" * 40},
        "base": {"ref": "main", "sha": "a" * 40},
        "html_url": f"https://github.example/pull/{number}",
        "body": "Bureau-Task: TASK-17", "labels": [{"name": "bureau"}],
    }


def test_open_pr_graphql_rate_limit_uses_complete_rest_scope(monkeypatch):
    calls = []
    identity = {"state": "open", "base": {"sha": "a" * 40},
                "head": {"sha": "b" * 40}, "changed_files": 1}

    def fake_run(argv, **_kwargs):
        calls.append(argv)
        if argv[1] == "pr":
            return subprocess.CompletedProcess(argv, 1, "",
                "GraphQL: API rate limit already exceeded for user ID 123.")
        if argv[-1].endswith("/pulls?state=open&per_page=100"):
            value = [[_rest_open_pr_row()]]
        elif argv[-1].endswith("/files?per_page=100"):
            value = [[{"filename": "src/new.py", "previous_filename": "src/old.py",
                       "status": "renamed"}]]
        else:
            value = identity
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)
    item, = bureau_v2._github_open_pull_requests("heimgewebe/example")
    assert item["headRefOid"] == "b" * 40
    assert item["baseRefOid"] == "a" * 40
    assert item["changedFiles"] == 1
    assert item["body"] == "Bureau-Task: TASK-17"
    assert item["labels"] == [{"name": "bureau"}]
    assert item["fileScope"]["changed_paths"] == ["src/new.py", "src/old.py"]
    assert [cmd[-1] for cmd in calls[1:]] == [
        "repos/heimgewebe/example/pulls?state=open&per_page=100",
        "repos/heimgewebe/example/pulls/17",
        "repos/heimgewebe/example/pulls/17/files?per_page=100",
        "repos/heimgewebe/example/pulls/17",
    ]


@pytest.mark.parametrize("pages, diagnostic", [
    ([], "invalid pagination"),
    ([[], [_rest_open_pr_row()]], "invalid pagination"),
    ([[_rest_open_pr_row(), _rest_open_pr_row()]], "duplicate"),
    ([[{**_rest_open_pr_row(), "labels": None}]], "invalid or duplicate"),
])
def test_open_pr_rest_fallback_rejects_incomplete_metadata(monkeypatch, pages, diagnostic):
    def fake_run(argv, **_kwargs):
        if argv[1] == "pr":
            return subprocess.CompletedProcess(argv, 1, "", "GraphQL rate limit exceeded")
        assert argv[-1].endswith("/pulls?state=open&per_page=100")
        return subprocess.CompletedProcess(argv, 0, json.dumps(pages), "")

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)
    with pytest.raises(bureau_v2.OpenPullRequestObservationError, match=diagnostic):
        bureau_v2._github_open_pull_requests("heimgewebe/example")


def test_open_pr_rest_fallback_rejects_identity_drift_before_files(monkeypatch):
    def fake_run(argv, **_kwargs):
        if argv[1] == "pr":
            return subprocess.CompletedProcess(argv, 1, "", "GraphQL rate limit exceeded")
        if argv[-1].endswith("/pulls?state=open&per_page=100"):
            value = [[_rest_open_pr_row()]]
        else:
            assert argv[-1].endswith("/pulls/17")
            value = {"state": "open", "base": {"sha": "a" * 40},
                     "head": {"sha": "c" * 40}, "changed_files": 1}
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)
    with pytest.raises(bureau_v2.OpenPullRequestObservationError,
                       match="identity changed before file observation"):
        bureau_v2._github_open_pull_requests("heimgewebe/example")


@pytest.mark.parametrize("failure, pages, rest_rc, expected", [
    ("GraphQL rate limit exceeded", [[]], 0, "empty"),
    ("GraphQL rate limit exceeded", [[]], 1, "REST failure"),
    ("authentication failed", [[]], 0, "no fallback"),
    ("GraphQL: secondary rate limit exceeded", [[]], 0, "no fallback"),
    ("GraphQL: rate limit HTTP 429; Retry-After: 60", [[]], 0, "no fallback"),
])
def test_open_pr_rest_fallback_empty_or_failed(monkeypatch, failure, pages, rest_rc, expected):
    calls = []

    def fake_run(argv, **_kwargs):
        calls.append(argv)
        if argv[1] == "pr":
            return subprocess.CompletedProcess(argv, 1, "", failure)
        return subprocess.CompletedProcess(argv, rest_rc, json.dumps(pages), "REST failure")

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)
    if expected == "empty":
        assert bureau_v2._github_open_pull_requests("heimgewebe/example") == []
    else:
        with pytest.raises(bureau_v2.OpenPullRequestObservationError):
            bureau_v2._github_open_pull_requests("heimgewebe/example")
    assert len(calls) == (1 if expected == "no fallback" else 2)


def test_rest_open_pr_pagination_complete_and_bounded(monkeypatch):
    pages = [[_rest_open_pr_row(n) for n in range(1, 101)], [_rest_open_pr_row(101)]]

    def fake_run(argv, **_kwargs):
        assert "--paginate" in argv and "--slurp" in argv
        return subprocess.CompletedProcess(argv, 0, json.dumps(pages), "")

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_LIMIT", "102")
    rows = bureau_v2._github_open_pull_requests_rest("heimgewebe/example")
    assert [row["number"] for row in rows] == list(range(1, 102))
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_LIMIT", "101")
    with pytest.raises(bureau_v2.OpenPullRequestObservationError,
                       match="BUREAU_OPEN_PR_CLAIM_GUARD_LIMIT"):
        bureau_v2._github_open_pull_requests_rest("heimgewebe/example")


@pytest.mark.parametrize(
    "source_complete,target_status,expected",
    [
        (True, "empty", True),
        (True, "disjoint", True),
        (True, "overlap", False),
        (True, "unknown", False),
        (False, "empty", False),
    ],
)
def test_bound_pr_cross_repo_claims_use_independent_observation(
    registry_factory, tmp_path, monkeypatch, source_complete, target_status, expected
):
    root = registry_factory(2, mode="write")
    alpha, beta = _split_repository_resources(root)
    for fixture_repo in (alpha, beta):
        subprocess.run(["git", "init", "-q", str(fixture_repo)], check=True)
        subprocess.run(
            ["git", "-C", str(fixture_repo), "-c", "user.name=Fixture",
             "-c", "user.email=fixture@example.invalid", "commit",
             "--allow-empty", "-qm", "fixture"],
            check=True,
        )
    task_id = "BUR-TEST-001-T002"
    task_path = root / f"registry/tasks/{task_id}.json"
    second = json.loads(task_path.read_text())
    second["execution"]["working_repository"] = str(beta)
    second["execution"]["grabowski_resources"] = [f"path:{beta / 'src/feature.py'}"]
    task_path.write_text(json.dumps(second))
    registry = Registry.load(root)
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD", "1")

    def repo_for_path(path):
        if path == alpha:
            return "heimgewebe/alpha"
        if path == beta:
            return "heimgewebe/beta"
        return None

    def pr(slug, number, paths, *, complete=True):
        result = {
            "number": number,
            "title": "fixture",
            "headRefName": "feat/test",
            "body": "Bureau-Task: BUR-TEST-001-T001",
            "url": f"https://github.com/{slug}/pull/{number}",
        }
        if complete:
            result["fileScope"] = _t068_file_scope(
                repository=slug, number=number, paths=paths
            )
        return result

    def pull_requests(slug, **_kwargs):
        if slug == "heimgewebe/alpha":
            return [pr(slug, 10, ("docs/other.md",), complete=source_complete)]
        if target_status == "unknown":
            raise bureau_v2.OpenPullRequestObservationError("target unavailable")
        if target_status == "overlap":
            return [pr(slug, 11, ("src/feature.py",))]
        if target_status == "disjoint":
            return [pr(slug, 11, ("docs/unrelated.md",))]
        return []

    monkeypatch.setattr(bureau_v2, "_github_repository_for_path", repo_for_path)
    monkeypatch.setattr(bureau_v2, "_github_open_pull_requests", pull_requests)
    reservations = bureau_v2.open_pull_request_reservations(registry)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    dispatcher = Dispatcher(
        registry, store, open_pr_reservations_provider=lambda _: reservations
    )
    item = next(x for x in dispatcher.frontier({"repository"}) if x["task_id"] == task_id)
    assert item["eligible"] is expected, item["reasons"]
    if expected:
        intent = dispatcher.claim_intent(
            "fixture-worker", ("repository",), task_id=task_id, approved=True,
            approval_source="isolated-test-fixture",
        )
        assert isinstance(intent.get("intent"), dict)
    else:
        with pytest.raises(NoEligibleTask):
            dispatcher.claim_intent(
                "fixture-worker", ("repository",), task_id=task_id, approved=True,
                approval_source="isolated-test-fixture",
            )
    regular = bureau_v2.legacy.Reservation("active-fixture-run", "repo.beta", "write", 1)
    reasons = dispatcher.reasons(
        registry.tasks[task_id], {"repository"}, [], [*reservations, regular], {}
    )
    assert any("active-fixture-run" in str(reason) for reason in reasons)


@pytest.mark.parametrize("method", ["claim_next", "claim_intent"])
@pytest.mark.parametrize(
    "scenario", ["missing_capability", "terminal", "live_failure", "live_success"]
)
def test_claim_provider_deferred_until_local_eligibility(
    registry_factory, tmp_path, method, scenario
):
    root = registry_factory(1, mode="write")
    if scenario == "terminal":
        task_file = root / "registry/tasks/BUR-TEST-001-T001.json"
        data = json.loads(task_file.read_text())
        data["state"] = "cancelled"
        task_file.write_text(json.dumps(data))
        queue_file = root / "registry/queue.json"
        queue = json.loads(queue_file.read_text())
        queue["lanes"]["now"] = []
        queue_file.write_text(json.dumps(queue))
    if scenario == "live_success" and method == "claim_intent":
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(
            [
                "git", "-C", str(root), "-c", "user.name=Test",
                "-c", "user.email=test@example.invalid", "commit",
                "--allow-empty", "-qm", "fixture",
            ],
            check=True,
        )
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    calls = []

    def provider(_registry):
        calls.append(1)
        if scenario == "live_failure":
            raise bureau_v2.OpenPullRequestObservationError("test provider unavailable")
        return []

    dispatcher = Dispatcher(registry, store, open_pr_reservations_provider=provider)
    caps = () if scenario == "missing_capability" else ("repository",)
    args = (
        {"task_id": "BUR-TEST-001-T001", "approved": True}
        if method == "claim_intent"
        else {"reconcile_first": False}
    )
    if scenario == "live_success":
        result = getattr(dispatcher, method)("worker", caps, **args)
        assert result["status"] in {"claimed", "claim-intent"}
    else:
        with pytest.raises(NoEligibleTask) as exc:
            getattr(dispatcher, method)("worker", caps, **args)
        if scenario == "live_failure":
            assert "test provider unavailable" in str(exc.value)
        elif scenario == "terminal":
            assert "state is cancelled" in str(exc.value)
        else:
            assert "missing capabilities" in str(exc.value)
    expected = 0 if scenario in {"missing_capability", "terminal"} else 1
    assert len(calls) == expected



@pytest.mark.parametrize("case", [
    "exact", "head-drift", "base-drift", "count-drift", "origin-drift", "missing",
    "new", "duplicate", "invalid", "primary-quota", "secondary-quota",
])
def test_open_pr_multi_identity_readback_is_batched_and_revision_bound(monkeypatch, case):
    calls = []
    rows = [
        {
            "number": n,
            "baseRefOid": "a" * 40,
            "headRefOid": "b" * 40,
            "changedFiles": 1,
            "headRefName": f"fix/{n}",
            "baseRefName": "main",
            "headRepository": {"nameWithOwner": "heimgewebe/example"},
            "isCrossRepository": False,
            "files": [{"path": f"src/{n}.py", "changeType": "MODIFIED"}],
        }
        for n in (17, 18, 19)
    ]

    def fake_run(argv, **_kwargs):
        if argv[1] == "pr":
            fields = argv[argv.index("--json") + 1].split(",")
            if "files" in fields:
                calls.append("inventory")
                value = rows
            else:
                calls.append("identity-batch")
                assert set(fields) == {
                    "number", "baseRefOid", "headRefOid", "changedFiles",
                    "headRefName", "baseRefName", "headRepository", "isCrossRepository",
                }
                assert argv[argv.index("--state") + 1] == "open"
                value = [{k: row[k] for k in fields} for row in rows]
                if case == "head-drift":
                    value[0]["headRefOid"] = "c" * 40
                elif case == "base-drift":
                    value[0]["baseRefOid"] = "c" * 40
                elif case == "count-drift":
                    value[0]["changedFiles"] = 2
                elif case == "origin-drift":
                    value[0]["headRefName"] = "fix/another"
                elif case == "missing":
                    value.pop()
                elif case == "new":
                    value.append({**value[0], "number": 20})
                elif case == "duplicate":
                    value.append(dict(value[0]))
                elif case == "invalid":
                    value[0]["changedFiles"] = True
                elif case == "primary-quota":
                    return subprocess.CompletedProcess(
                        argv, 1, "", "GraphQL: API rate limit exceeded"
                    )
                elif case == "secondary-quota":
                    return subprocess.CompletedProcess(
                        argv, 1, "", "HTTP 429: secondary rate limit"
                    )
            return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")
        assert argv[1] == "api" and "/files?" not in argv[-1]
        calls.append("rest-identity")
        return subprocess.CompletedProcess(argv, 0, json.dumps({
            "state": "open", "base": {"sha": "a" * 40},
            "head": {"sha": "b" * 40}, "changed_files": 1,
        }), "")

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)
    if case in {"exact", "primary-quota"}:
        observed = bureau_v2._github_open_pull_requests("heimgewebe/example")
        assert [item["number"] for item in observed] == [17, 18, 19]
        assert all(item["fileScope"]["changed_files"] == 1 for item in observed)
        assert calls[:2] == ["inventory", "identity-batch"]
        assert calls.count("rest-identity") == (3 if case == "primary-quota" else 0)
    else:
        with pytest.raises(bureau_v2.OpenPullRequestObservationError):
            bureau_v2._github_open_pull_requests("heimgewebe/example")
        assert calls == ["inventory", "identity-batch"]



@pytest.mark.parametrize("method", ["claim_next", "claim_intent"])
@pytest.mark.parametrize(
    "resource,mode,conflicts",
    [
        ("repo.alpha", "read", False),
        ("local.component", "write", False),
        ("repo.alpha", "write", True),
        ("repo.alpha", "exclusive", True),
        ("root", "write", True),
    ],
)
def test_native_claim_observes_prs_only_if_claim_can_conflict(
    registry_factory, tmp_path, monkeypatch, method, resource, mode, conflicts
):
    root = registry_factory(1)
    (root / "registry/resources/local.json").write_text(json.dumps({
        "schema_version": 1, "id": "local.component",
        "type": "component", "parent": "root",
    }))
    task_id = "BUR-TEST-001-T001"
    task_path = root / f"registry/tasks/{task_id}.json"
    spec = json.loads(task_path.read_text())
    spec["claims"] = [{"resource": resource, "mode": mode, "isolation": "none"}]
    task_path.write_text(json.dumps(spec))
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD", "1")
    monkeypatch.setattr(
        bureau_v2, "_github_repository_for_path", lambda _: "heimgewebe/example"
    )
    calls = []

    def unavailable(repository, **_kwargs):
        calls.append(repository)
        raise bureau_v2.OpenPullRequestObservationError("fixture PR provider unavailable")

    monkeypatch.setattr(bureau_v2, "_github_open_pull_requests", unavailable)
    dispatcher = Dispatcher(registry, store)
    args = (
        {"task_id": task_id, "approved": True}
        if method == "claim_intent"
        else {"reconcile_first": False}
    )
    if conflicts:
        with pytest.raises(NoEligibleTask, match="fixture PR provider unavailable"):
            getattr(dispatcher, method)("worker", ("repository",), **args)
        assert calls == ["heimgewebe/example"]
    else:
        result = getattr(dispatcher, method)("worker", ("repository",), **args)
        assert result["status"] in {"claimed", "claim-intent"}
        assert calls == []
        if method == "claim_intent":
            scope = result["ready_supply"]["open_pr_scope"]
            assert scope["reservations"] == []
            assert not scope["requires_evidence"]


@pytest.mark.parametrize("custom_provider", [False, True])
def test_coordinated_read_claim_keeps_reservation_without_native_pr_observation(
    registry_factory, tmp_path, monkeypatch, custom_provider
):
    root = registry_factory(1)
    task_id = "BUR-TEST-001-T001"
    task_path = root / f"registry/tasks/{task_id}.json"
    spec = json.loads(task_path.read_text())
    spec["claims"] = [{"resource": "repo", "mode": "read", "isolation": "none"}]
    task_path.write_text(json.dumps(spec))
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD", "1")
    monkeypatch.setattr(
        bureau_v2, "_github_repository_for_path", lambda _: "heimgewebe/example"
    )
    calls = []

    def unavailable(repository, **_kwargs):
        calls.append(repository)
        raise bureau_v2.OpenPullRequestObservationError("fixture provider unavailable")

    def explicit_provider(registry):
        calls.append("explicit")
        return bureau_v2._repo_write_guard_failure_reservations(
            registry, "fixture explicit provider"
        )

    monkeypatch.setattr(bureau_v2, "_github_open_pull_requests", unavailable)
    dispatcher = Dispatcher(
        registry, store,
        open_pr_reservations_provider=explicit_provider if custom_provider else None,
    )
    result = dispatcher.claim_intent("reader", ("repository",), task_id=task_id)
    intent = result["intent"]
    assert intent["required_resource_keys"] == []
    assert intent["workspace"] is None
    assert result["ready_supply"]["open_pr_scope"]["reservations"] == []
    claimed = dispatcher.commit_claim_intent(intent, None)
    assert claimed["status"] == "claimed"
    with store.connect() as connection:
        reservations = store.reservations(connection)
    assert len(reservations) == 1
    assert reservations[0].resource == "repo"
    assert reservations[0].mode == "read"
    assert calls == (["explicit", "explicit"] if custom_provider else [])



@pytest.mark.parametrize("workers", [1, 16])
def test_primary_quota_latch_limits_inflight_requests(monkeypatch, workers):
    # Exercise per-repository fallback after an inconclusive optional preflight.
    monkeypatch.setattr(
        bureau_v2, "_batch_empty_open_pr_observation", lambda _: ({}, {}, False)
    )
    repositories = [f"heimgewebe/fixture-{n}" for n in range(46)]
    calls = []
    lock = threading.Lock()
    barrier = threading.Barrier(workers)

    def run(argv, **kwargs):
        with lock:
            calls.append(tuple(argv))
            graphql = sum(call[1] == "pr" for call in calls)
        if argv[1] == "pr":
            if graphql <= workers:
                barrier.wait(timeout=5)
            return subprocess.CompletedProcess(
                argv, 1, "", "GraphQL: API rate limit already exceeded for user ID 123."
            )
        assert argv[-1].endswith("/pulls?state=open&per_page=100")
        return subprocess.CompletedProcess(argv, 0, "[[]]", "")

    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_WORKERS", str(workers))
    monkeypatch.setattr(bureau_v2.subprocess, "run", run)
    seen, errors = bureau_v2._observe_open_pull_requests(repositories)
    assert seen == {repository: [] for repository in repositories}
    assert errors == {}
    assert sum(call[1] == "pr" for call in calls) == workers
    assert sum(call[1] != "pr" for call in calls) == 46


def test_primary_quota_latch_checked_by_delayed_workers_and_reset(monkeypatch):
    # Exercise per-repository fallback after an inconclusive optional preflight.
    monkeypatch.setattr(
        bureau_v2, "_batch_empty_open_pr_observation", lambda _: ({}, {}, False)
    )
    repositories = [f"heimgewebe/fixture-{n}" for n in range(46)]
    calls = []
    lock = threading.Lock()
    ready = threading.Event()
    original = bureau_v2._github_open_pull_requests

    def staged(repository, **kwargs):
        if repository != repositories[0]:
            assert ready.wait(5)
        return original(repository, **kwargs)

    def run(argv, **kwargs):
        with lock:
            calls.append(tuple(argv))
        if argv[1] == "pr":
            assert argv[argv.index("--repo") + 1] == repositories[0]
            return subprocess.CompletedProcess(
                argv, 1, "", "GraphQL: API rate limit exceeded"
            )
        assert argv[-1].endswith("/pulls?state=open&per_page=100")
        ready.set()
        return subprocess.CompletedProcess(argv, 0, "[[]]", "")

    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_WORKERS", "16")
    monkeypatch.setattr(bureau_v2, "_github_open_pull_requests", staged)
    monkeypatch.setattr(bureau_v2.subprocess, "run", run)
    for _ in range(2):
        calls.clear()
        ready.clear()
        seen, errors = bureau_v2._observe_open_pull_requests(repositories)
        assert seen == {repository: [] for repository in repositories}
        assert errors == {}
        assert sum(call[1] == "pr" for call in calls) == 1
        assert sum(call[1] != "pr" for call in calls) == 46


@pytest.mark.parametrize(
    "diagnostic,expected",
    [
        ("GraphQL: API rate limit exceeded", True),
        ("GraphQL: API rate limit already exceeded for user ID 123.", True),
        ("graphql_rate_limit", True),
        ("GraphQL: secondary rate limit exceeded", False),
        ("GraphQL: API rate limit exceeded (HTTP 429)", False),
        ("GraphQL: API rate limit exceeded; Retry-After: 2", False),
        ("GraphQL: Resource not accessible by integration", False),
        ("GraphQL: temporary upstream failure", False),
        ("GraphQL: rate limit unavailable", False),
        ("API rate limit exceeded", False),
        ("connection refused", False),
    ],
)
def test_primary_quota_latch_requires_unambiguous_diagnostic(diagnostic, expected):
    assert bureau_v2._github_graphql_primary_exhausted(diagnostic) is expected


@pytest.mark.parametrize("mode", ["primary", "secondary", "other"])
def test_primary_quota_latch_set_during_batch_revalidation(monkeypatch, mode):
    rows = [
        {
            "number": n, "baseRefOid": "a" * 40, "headRefOid": "b" * 40,
            "changedFiles": 1,
            "files": [{"path": f"src/{n}.py", "changeType": "MODIFIED"}],
        }
        for n in (17, 18)
    ]
    calls = []

    def run(argv, **kwargs):
        if argv[1] == "pr":
            repository = argv[argv.index("--repo") + 1]
            fields = argv[argv.index("--json") + 1].split(",")
            calls.append(("inventory" if "files" in fields else "batch", repository))
            if repository.endswith("/a"):
                if "files" in fields:
                    return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")
                detail = {
                    "primary": "GraphQL: API rate limit exceeded",
                    "secondary": "HTTP 429 secondary rate limit",
                    "other": "GraphQL: temporary upstream failure",
                }[mode]
                return subprocess.CompletedProcess(argv, 1, "", detail)
            assert repository.endswith("/b")
            assert mode != "primary", "known exhausted GraphQL must not be called"
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        endpoint = argv[-1]
        if endpoint.endswith("/pulls?state=open&per_page=100"):
            calls.append(("rest-inventory", endpoint))
            return subprocess.CompletedProcess(argv, 0, "[[]]", "")
        calls.append(("rest-identity", endpoint))
        return subprocess.CompletedProcess(
            argv, 0, json.dumps({
                "state": "open", "base": {"sha": "a" * 40},
                "head": {"sha": "b" * 40}, "changed_files": 1,
            }), ""
        )

    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_WORKERS", "1")
    monkeypatch.setattr(bureau_v2.subprocess, "run", run)
    seen, errors = bureau_v2._observe_open_pull_requests(["heimgewebe/a", "heimgewebe/b"])
    graphql = sum(kind in ("inventory", "batch") for kind, _ in calls)
    rest = len(calls) - graphql
    assert (graphql, rest, len(errors)) == {
        "primary": (2, 3, 0), "secondary": (3, 0, 1), "other": (3, 2, 0)
    }[mode]
    assert seen["heimgewebe/b"] == []
    if mode == "secondary":
        assert set(errors) == {"heimgewebe/a"}
    else:
        assert [item["number"] for item in seen["heimgewebe/a"]] == [17, 18]
        assert all(item["fileScope"]["changed_files"] == 1 for item in seen["heimgewebe/a"])



@pytest.mark.parametrize("case", ["same", "fork", "changed", "missing", "ambiguous"])
def test_open_pr_head_origin_revalidated_with_existing_readback(monkeypatch, case):
    repo = "heimgewebe/example"
    head_repo = repo if case != "fork" else "other/example"
    row = {
        "number": 17, "title": "continuation", "headRefName": "fix/owned",
        "headRefOid": "b" * 40, "baseRefName": "main", "baseRefOid": "a" * 40,
        "changedFiles": 1, "url": "https://github.com/heimgewebe/example/pull/17",
        "body": "", "labels": [], "headRepository": {"nameWithOwner": head_repo},
        "isCrossRepository": case == "fork",
    }
    if case == "ambiguous":
        row["isCrossRepository"] = True
    detail = {
        "state": "open", "base": {"sha": "a" * 40, "ref": "main", "repo": {"full_name": repo}},
        "head": {
            "sha": "b" * 40, "ref": "fix/changed" if case == "changed" else "fix/owned",
            "repo": {"full_name": head_repo},
        },
        "changed_files": 1,
    }
    if case == "missing":
        detail["head"]["repo"] = None
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "pr":
            value = [row]
        elif argv[-1].endswith("/files?per_page=100"):
            value = [[{"filename": "src/file.py", "status": "modified"}]]
        else:
            value = detail
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)
    if case == "changed":
        with pytest.raises(bureau_v2.OpenPullRequestObservationError, match="head origin changed"):
            bureau_v2._github_open_pull_requests(repo)
    else:
        observed = bureau_v2._github_open_pull_requests(repo)[0]
        if case in {"missing", "ambiguous"}:
            assert observed["headOrigin"] is None
        else:
            assert observed["headOrigin"] == {
                "head_repository": head_repo, "head_branch": "fix/owned",
                "base_branch": "main", "cross_repository": case == "fork",
            }
    assert len(calls) == 3



@pytest.mark.parametrize(
    "case",
    [
        "exact",
        "orphaned-exact",
        "orphaned-exact-independent-git-writer",
        "orphaned-dirty",
        "orphaned-dirty-approved",
        "orphaned-dirty-digest-mismatch",
        "orphaned-dirty-staged",
        "orphaned-dirty-hidden",
        "orphaned-dirty-content-drift",
        "orphaned-dirty-foreign-lease",
        "orphaned-inflight",
        "orphaned-external",
        "orphaned-missing-event",
        "orphaned-head-drift",
        "remote-ahead",
        "remote-ahead-dirty",
        "remote-ahead-missing-lease",
        "remote-ahead-hidden-index",
        "remote-ahead-inflight",
        "remote-ahead-post-effect-failure",
        "remote-ahead-late-foreign",
        "remote-ahead-independent-lease-writer",
        "remote-ahead-independent-state-writer",
        "remote-ahead-independent-git-writer",
        "remote-ahead-late-lineage-drift",
        "remote-ahead-ignored-file",
        "remote-ahead-ignored-directory",
        "remote-ahead-ignored-ancestor",
        "remote-ahead-ignored-unrelated",
        "remote-ahead-not-materialized",
        "remote-ahead-partial-effect",
        "remote-ahead-late-index-missing",
        "remote-ahead-materialized-foreign-lease",
        "remote-diverged",
        "fork",
        "missing-origin",
        "wrong-task",
        "incomplete",
        "scope-escape",
        "head-drift",
        "base-drift",
        "dirty",
        "dirty-approved",
        "dirty-digest-mismatch",
        "dirty-wrong-run",
        "dirty-staged",
        "dirty-untracked",
        "dirty-content-drift",
        "dirty-lost",
        "dirty-prior-scope",
        "dirty-current-scope",
        "missing-lease",
        "missing-canonical-branch-lease",
        "missing-physical-branch-lease",
        "other-pr-conflict",
        "ordinary-unapproved",
        "automatic",
        "legacy-path",
        "cleanup-race",
        "scope-drift",
        "foreign-lease",
        "foreign-canonical-branch-lease",
        "foreign-physical-branch-lease",
        "ambiguous-second",
        "revised-intake",
        "repeat-transfer",
        "same-run-clean",
        "same-run-dirty",
        "same-run-repeated",
        "same-run-repeated-duplicate",
        "same-run-repeated-completed",
        "same-run-unscoped",
        "same-run-staged",
        "same-run-untracked",
        "same-run-hidden",
        "same-run-head-drift",
        "same-run-pr-scope-drift",
        "same-run-missing-lease",
        "same-run-foreign-lease",
        "same-run-conflict",
        "same-run-hardlink",
        "same-run-preimage-drift",
        "same-run-lease-expiry-after-validation",
        "same-run-foreign-owner-after-validation",
        "same-run-independent-state-writer",
        "same-run-lineage-drift-before-cas",
    ],
)
def test_own_pr_continuation_reuses_exact_terminal_workspace(
    registry_factory, tmp_path, monkeypatch, case
):
    import hashlib
    from dataclasses import replace
    from pathlib import Path

    from test_v2 import coordinated_lease_database, git_output, init_clean_origin_main

    root = registry_factory(1, mode="write")
    task_id = "BUR-TEST-001-T001"
    scope_path = root / "src/feature.py"
    other_path = root / "src/other.py"
    prior_scope = [f"path:{scope_path}"]
    if case in {"dirty-prior-scope", "dirty-current-scope", "same-run-unscoped"}:
        other_path.parent.mkdir(exist_ok=True)
        other_path.write_text("original tracked file")
    if case == "dirty-current-scope":
        prior_scope.append(f"path:{other_path}")
    if case.startswith("remote-ahead-ignored-"):
        prior_scope.append(f"path:{other_path}")
        (root / ".gitignore").write_text("src/other.py\n")
    _t068_bind_task_scope(root, prior_scope, isolation="worktree")
    baseline = init_clean_origin_main(root)
    git_output(root, "remote", "add", "origin", "git@github.com:heimgewebe/example.git")
    registry = Registry.load(root)
    store = StateStore(tmp_path / "state" / "bureau.sqlite3")
    current = []
    if case == "revised-intake":
        spec = json.loads(json.dumps(registry.tasks[task_id].raw))
        spec["execution"]["baseline_commit"] = baseline
        store.put_task_spec(
            spec,
            idempotency_key="own-pr-intake-r1",
            expected_revision=None,
            source="operator-intake-authorized-proposal",
        )
    dispatcher = Dispatcher(
        registry,
        store,
        open_pr_reservations_provider=lambda _registry: list(current),
    )
    prior_intent = dispatcher.claim_intent(
        "prior-worker",
        ("repository",),
        task_id=task_id,
        approved=True,
    )["intent"]
    old_binding, old_db = coordinated_lease_database(tmp_path / "old-leases", prior_intent)
    prior = dispatcher.checkout_claim_intent(
        prior_intent,
        old_binding,
        resource_db=old_db,
    )["run"]
    workspace = Path(prior["workspace_path"])
    branch = prior["workspace_branch"]
    (workspace / "src").mkdir(exist_ok=True)
    (workspace / "src/feature.py").write_text("first useful change")
    git_output(workspace, "add", "src/feature.py")
    git_output(workspace, "commit", "-m", "publish real change")
    head = git_output(workspace, "rev-parse", "HEAD")
    if case.startswith("orphaned-"):
        # Exercise the actual native stale-run transition in this isolated DB.
        assert prior["run_id"] in dispatcher.reconcile(stale_after=-1)["orphaned"]
        assert store.run(prior["run_id"])["state"] == "orphaned"
        if case == "orphaned-external":
            with store.immediate() as connection:
                connection.execute(
                    "UPDATE runs SET external_system='test',external_id='still-bound' "
                    "WHERE run_id=?",
                    (prior["run_id"],),
                )
        if case == "orphaned-missing-event":
            with store.immediate() as connection:
                connection.execute(
                    "DELETE FROM events WHERE run_id=? AND event_type='run-orphaned'",
                    (prior["run_id"],),
                )
        if case == "orphaned-dirty":
            (workspace / "src/feature.py").write_text("unverified local change")
        if case == "orphaned-inflight":
            git_dir = Path(git_output(workspace, "rev-parse", "--absolute-git-dir"))
            (git_dir / "CHERRY_PICK_HEAD").write_text(head + "\n")
    else:
        bureau_v2.fail_run(store, prior["run_id"], "published PR; work remains")
        bureau_v2.preserve_workspace(store, prior["run_id"], "open PR")
    if case == "revised-intake":
        del spec["execution"]["baseline_commit"]
        store.put_task_spec(
            spec,
            idempotency_key="own-pr-intake-r2",
            expected_revision=1,
            source="operator-intake-authorized-proposal",
        )
        dispatcher = Dispatcher(
            registry,
            store,
            open_pr_reservations_provider=lambda _registry: list(current),
        )
    pr = replace(
        _t068_reservation(
            paths=("src/feature.py",),
            base_oid=baseline,
            head_oid=head,
            binding_status="valid",
            task_ids=(task_id,),
        ),
        branch=branch,
        head_repository="heimgewebe/example",
        base_branch="main",
        same_repository_head=True,
    )
    local_head = head
    if case.startswith("remote-"):
        remote_checkout = tmp_path / "remote-pr-head"
        remote_parent = baseline if case == "remote-diverged" else head
        git_output(root, "worktree", "add", "--detach", str(remote_checkout), remote_parent)
        (remote_checkout / "src").mkdir(exist_ok=True)
        (remote_checkout / "src/feature.py").write_text("published descendant")
        git_output(remote_checkout, "add", "src/feature.py")
        if case in {"remote-ahead-ignored-file", "remote-ahead-ignored-directory",
                    "remote-ahead-ignored-ancestor"}:
            target = remote_checkout / "src/other.py"
            if case == "remote-ahead-ignored-ancestor":
                target.mkdir()
                target = target / "child"
            target.write_text("published tracked content")
            git_output(remote_checkout, "add", "-f", str(target.relative_to(remote_checkout)))
            pr = replace(
                pr, changed_paths=("src/feature.py", str(target.relative_to(remote_checkout))),
            )
        git_output(remote_checkout, "commit", "-m", "remote-only advance")
        head = git_output(remote_checkout, "rev-parse", "HEAD")
        git_output(root, "worktree", "remove", str(remote_checkout))
        pr = replace(pr, head_oid=head)
        if case.startswith("remote-ahead-ignored-"):
            ignored = workspace / "src/other.py"
            if case == "remote-ahead-ignored-directory":
                ignored.mkdir()
                ignored = ignored / "child"
            ignored.write_text("local ignored data")
            assert not git_output(workspace, "status", "--porcelain")
        if case == "remote-ahead-dirty":
            (workspace / "src/feature.py").write_text("local uncommitted work")
        if case == "remote-ahead-hidden-index":
            git_output(workspace, "update-index", "--assume-unchanged", "src/feature.py")
        if case == "remote-ahead-inflight":
            git_dir = Path(git_output(workspace, "rev-parse", "--absolute-git-dir"))
            (git_dir / "CHERRY_PICK_HEAD").write_text(head + "\n")
    if case == "orphaned-head-drift":
        pr = replace(pr, head_oid=baseline)
    if case == "fork":
        pr = replace(pr, head_repository="foreign/example", same_repository_head=False)
    if case == "missing-origin":
        pr = replace(pr, head_repository="", same_repository_head=False)
    if case == "wrong-task":
        pr = replace(pr, task_ids=("BUR-TEST-001-T002",))
    if case == "incomplete":
        pr = replace(pr, file_scope_complete=False)
    if case == "scope-escape":
        pr = replace(pr, changed_paths=("src/feature.py", "src/foreign.py"))
    if case == "dirty":
        (workspace / "src/feature.py").write_text("unpublished foreign change")
    dirty_approved = case.startswith(("dirty-", "orphaned-dirty-"))
    if dirty_approved:
        (workspace / "src/feature.py").write_text("retained approved change")
        paths = ["src/feature.py"]
        if case in {"dirty-prior-scope", "dirty-current-scope"}:
            (workspace / "src/other.py").write_text("approved but out of one scope")
            paths.append("src/other.py")
        patch = subprocess.check_output(
            ["git", "-C", str(workspace), "diff", "--binary", "--no-ext-diff",
             "--no-textconv", "--no-renames", "--no-color", "HEAD", "--"],
        )
        spec = json.loads(json.dumps(registry.tasks[task_id].raw))
        if case == "dirty-prior-scope":
            spec["execution"]["grabowski_resources"].append(f"path:{other_path}")
        if case == "dirty-current-scope":
            spec["execution"]["grabowski_resources"].remove(f"path:{other_path}")
        spec.setdefault("metadata", {})["own_pr_retained_patch"] = {
            "schema_version": 1,
            "previous_run_id": prior["run_id"] if case != "dirty-wrong-run" else "wrong-run",
            "head_oid": head,
            "paths": paths,
            "patch_sha256": (
                hashlib.sha256(patch).hexdigest()
                if not case.endswith("-digest-mismatch") else "0" * 64
            ),
        }
        store.put_task_spec(
            spec,
            idempotency_key="own-pr-approved-retained-patch-r1",
            expected_revision=None,
            source="operator-intake-authorized-proposal",
        )
        dispatcher = Dispatcher(
            registry, store,
            open_pr_reservations_provider=lambda _registry: list(current),
        )
        if case.endswith("-staged"):
            git_output(workspace, "add", "src/feature.py")
        if case == "orphaned-dirty-hidden":
            git_output(workspace, "update-index", "--assume-unchanged", "src/feature.py")
        if case == "dirty-untracked":
            (workspace / "unexpected.txt").write_text("foreign")
        if case == "dirty-lost":
            (workspace / "src/feature.py").write_text("first useful change")
    current[:] = [pr]
    if case == "other-pr-conflict":
        current.append(_t068_reservation(number=100, paths=("src/feature.py",)))
    if case == "ambiguous-second":
        current.append(
            _t068_reservation(
                number=101,
                paths=("docs/other.md",),
                binding_status="exception",
                task_ids=(task_id, "BUR-TEST-001-T002"),
            )
        )
    if case == "legacy-path":
        with pytest.raises(NoEligibleTask):
            dispatcher.claim_next("new-worker", ("repository",))
        return
    if case in {
        "fork",
        "orphaned-dirty",
        "orphaned-dirty-digest-mismatch",
        "orphaned-dirty-staged",
        "orphaned-dirty-hidden",
        "orphaned-inflight",
        "orphaned-external",
        "orphaned-missing-event",
        "orphaned-head-drift",
        "remote-ahead-dirty",
        "remote-ahead-hidden-index",
        "remote-ahead-inflight",
        "remote-ahead-ignored-file",
        "remote-ahead-ignored-directory",
        "remote-ahead-ignored-ancestor",
        "remote-diverged",
        "missing-origin",
        "wrong-task",
        "incomplete",
        "scope-escape",
        "dirty",
        "dirty-digest-mismatch",
        "dirty-wrong-run",
        "dirty-staged",
        "dirty-untracked",
        "dirty-lost",
        "dirty-prior-scope",
        "dirty-current-scope",
        "other-pr-conflict",
        "ordinary-unapproved",
        "automatic",
        "ambiguous-second",
    }:
        with pytest.raises(NoEligibleTask):
            dispatcher.claim_intent(
                "new-worker",
                ("repository",),
                task_id=None if case == "automatic" else task_id,
                approved=case != "ordinary-unapproved",
            )
        assert len(store.list_runs()) == 1
        if case.startswith("remote-ahead-ignored-"):
            assert ignored.read_text() == "local ignored data"
            assert git_output(workspace, "rev-parse", "HEAD") == local_head
        return
    intent = dispatcher.claim_intent(
        "new-worker",
        ("repository",),
        task_id=task_id,
        approved=True,
    )["intent"]
    proof = intent["operator_approval"]["own_pr_continuation"]
    assert proof["previous_run_id"] == prior["run_id"]
    if case.startswith("orphaned-exact"):
        assert "fast_forward" not in proof
        assert "retained_patch" not in proof
    if dirty_approved:
        assert proof["retained_patch"] == spec["metadata"]["own_pr_retained_patch"]
    if case.startswith("orphaned-dirty-"):
        assert proof["previous_run_state"] == "orphaned"
        assert proof["orphaned_checkout"]["head"] == head
        assert "fast_forward" not in proof
    assert intent["workspace"]["workspace_path"] == str(workspace)
    assert intent["workspace"]["workspace_branch"] == branch
    assert intent["workspace"]["baseline_commit"] == head
    assert git_output(workspace, "rev-parse", "HEAD") == local_head  # intent is read-only
    workspace_key = f"path:{workspace}"
    canonical_branch_key = f"repo:{root.resolve()}:branch:{branch}"
    physical_branch_key = f"repo:{workspace}:branch:{branch}"
    assert {workspace_key, canonical_branch_key, physical_branch_key}.issubset(
        intent["required_resource_keys"]
    )
    lease_cases = {
        "missing-lease": workspace_key,
        "remote-ahead-missing-lease": workspace_key,
        "missing-canonical-branch-lease": canonical_branch_key,
        "missing-physical-branch-lease": physical_branch_key,
        "foreign-lease": workspace_key,
        "orphaned-dirty-foreign-lease": workspace_key,
        "foreign-canonical-branch-lease": canonical_branch_key,
        "foreign-physical-branch-lease": physical_branch_key,
    }
    if case in {"dirty-content-drift", "orphaned-dirty-content-drift"}:
        (workspace / "src/feature.py").write_text("different unpublished change")
    if case == "head-drift":
        current[:] = [replace(pr, head_oid="c" * 40)]
    if case == "base-drift":
        current[:] = [replace(pr, base_oid="d" * 40)]
    if case == "scope-drift":
        current[:] = [replace(pr, file_scope_sha256="e" * 64)]
    if case == "cleanup-race":
        # Model a competing cleanup completing before the claim transaction.
        bureau_v2.cleanup_workspace(store, prior["run_id"], force=True)
    binding, db = coordinated_lease_database(
        tmp_path / "new-leases",
        intent,
        omit=(
            {lease_cases[case]}
            if case.startswith("missing-") or case == "remote-ahead-missing-lease"
            else None
        ),
    )
    if case.startswith("foreign-") or case == "orphaned-dirty-foreign-lease":
        import sqlite3

        with sqlite3.connect(db) as connection:
            connection.execute(
                "UPDATE leases SET owner_id='foreign-live-owner' WHERE resource_key=?",
                (lease_cases[case],),
            )
    if case in {
        "head-drift", "base-drift", "cleanup-race", "scope-drift", "dirty-content-drift",
        "orphaned-dirty-content-drift",
    } | lease_cases.keys():
        with pytest.raises(bureau_v2.legacy.StateError):
            dispatcher.commit_claim_intent(intent, binding, resource_db=db)
        assert len(store.list_runs()) == 1
        if case != "cleanup-race":
            assert git_output(workspace, "rev-parse", "HEAD") == local_head
        return
    if case.startswith("remote-ahead"):
        assert proof["fast_forward"]["materialization"] == "operator-branch-cas-v1"
        assert proof["fast_forward"]["preimage"]["head"] == local_head
        # The real Git effect belongs to the lease-owning pickup operator.
        # Bureau itself must never move HEAD, even when the intent is valid.
        with pytest.raises(bureau_v2.legacy.StateError, match="not materialized"):
            dispatcher.commit_claim_intent(intent, binding, resource_db=db)
        assert len(store.list_runs()) == 1
        assert git_output(workspace, "rev-parse", "HEAD") == local_head
        if case == "remote-ahead-not-materialized":
            return
        if case == "remote-ahead-partial-effect":
            git_dir = Path(git_output(workspace, "rev-parse", "--absolute-git-dir"))
            (git_dir / "index.lock").write_text("interrupted Git effect")
            (workspace / "src/feature.py").write_text("published descendant")
            with pytest.raises(bureau_v2.legacy.StateError):
                dispatcher.commit_claim_intent(intent, binding, resource_db=db)
            assert len(store.list_runs()) == 1
            assert git_output(workspace, "rev-parse", "HEAD") == local_head
            assert (git_dir / "index.lock").read_text() == "interrupted Git effect"
            assert (workspace / "src/feature.py").read_text() == "published descendant"
            return
        git_output(workspace, "merge", "--ff-only", "--no-autostash",
                   "--no-overwrite-ignore", head)
        if case == "remote-ahead-materialized-foreign-lease":
            import sqlite3

            with sqlite3.connect(db) as connection:
                connection.execute(
                    "UPDATE leases SET owner_id='foreign-live-owner' WHERE resource_key=?",
                    (workspace_key,),
                )
            with pytest.raises(bureau_v2.legacy.StateError):
                dispatcher.commit_claim_intent(intent, binding, resource_db=db)
            assert len(store.list_runs()) == 1
            assert git_output(workspace, "rev-parse", "HEAD") == head
            return
    if case == "remote-ahead-late-foreign":
        observe_prs = dispatcher._open_pr_reservations
        observations = 0

        def late_foreign(*args, **kwargs):
            nonlocal observations
            observations += 1
            observed = observe_prs(*args, **kwargs)
            if observations > 1:
                observed.append(_t068_reservation(number=100, paths=("src/feature.py",)))
            return observed

        monkeypatch.setattr(dispatcher, "_open_pr_reservations", late_foreign)
        with pytest.raises(bureau_v2.legacy.StateError, match="scope changed"):
            dispatcher.commit_claim_intent(intent, binding, resource_db=db)
        assert len(store.list_runs()) == 1
        assert git_output(workspace, "rev-parse", "HEAD") == head
        return
    if case in {"remote-ahead-independent-lease-writer",
                "remote-ahead-independent-state-writer"}:
        import sqlite3

        observe_prs = dispatcher._open_pr_reservations
        observations = 0

        def independent_writer(*args, **kwargs):
            nonlocal observations
            observations += 1
            observed = observe_prs(*args, **kwargs)
            if observations > 1:
                # Actual independent write during the final provider observation.
                if case == "remote-ahead-independent-lease-writer":
                    with sqlite3.connect(db, timeout=0) as writer:
                        writer.execute("INSERT INTO metadata(key,value) VALUES (?,?)",
                                       ("unrelated-writer-observed", "yes"))
                else:
                    with sqlite3.connect(store.path, timeout=0) as writer:
                        writer.execute(
                            "CREATE TABLE IF NOT EXISTS unrelated_writer_observed (value TEXT)"
                        )
                        writer.execute("INSERT INTO unrelated_writer_observed VALUES ('yes')")
            return observed

        monkeypatch.setattr(dispatcher, "_open_pr_reservations", independent_writer)
    if case == "remote-ahead-late-index-missing":
        git_dir = Path(git_output(workspace, "rev-parse", "--absolute-git-dir"))
        index_path = git_dir / "index"
        index_bytes = index_path.read_bytes()
        index_path.unlink()
        try:
            with pytest.raises(bureau_v2.legacy.StateError):
                dispatcher.commit_claim_intent(intent, binding, resource_db=db)
        finally:
            index_path.write_bytes(index_bytes)
        assert len(store.list_runs()) == 1
        assert git_output(workspace, "rev-parse", "HEAD") == head
        return
    if case == "remote-ahead-post-effect-failure":
        # The completed checkout is independently recoverable even when
        # a claim response or the entire old claim attempt is lost.
        assert len(store.list_runs()) == 1
        assert git_output(workspace, "rev-parse", "HEAD") == head
        intent = dispatcher.claim_intent(
            "recovery-worker", ("repository",), task_id=task_id, approved=True,
        )["intent"]
        assert "fast_forward" not in intent["operator_approval"]["own_pr_continuation"]
        binding, db = coordinated_lease_database(tmp_path / "recovery-leases", intent)
    if case.endswith("-independent-git-writer"):
        import sqlite3

        original_git = bureau_v2._own_pr_convergence_git
        with sqlite3.connect(store.path) as writer:
            writer.execute("CREATE TABLE unrelated_git_writer (value TEXT)")

        def git_with_independent_writer(*args):
            with sqlite3.connect(store.path, timeout=0) as writer:
                writer.execute("INSERT INTO unrelated_git_writer VALUES ('yes')")
            return original_git(*args)

        monkeypatch.setattr(bureau_v2, "_own_pr_convergence_git", git_with_independent_writer)
    if case == "remote-ahead-late-lineage-drift":
        from contextlib import contextmanager

        original_immediate = store.immediate

        @contextmanager
        def drift_before_cas():
            with original_immediate() as writer:
                writer.execute(
                    "UPDATE workspaces SET state='cleaned' WHERE run_id=?", (prior["run_id"],),
                )
            with original_immediate() as connection:
                yield connection

        monkeypatch.setattr(store, "immediate", drift_before_cas)
        with pytest.raises(bureau_v2.legacy.StateError):
            dispatcher.commit_claim_intent(intent, binding, resource_db=db)
        assert len(store.list_runs()) == 1
        assert git_output(workspace, "rev-parse", "HEAD") == head
        return
    result = dispatcher.checkout_claim_intent(intent, binding, resource_db=db)
    assert result["status"] == "claimed"
    run = result["run"]
    assert run["run_id"] != prior["run_id"]
    assert run["workspace_path"] == str(workspace)
    assert run["workspace_branch"] == branch
    assert git_output(workspace, "rev-parse", "HEAD") == head
    assert (workspace / "src/feature.py").read_text() == (
        "retained approved change" if dirty_approved
        else "published descendant" if case.startswith("remote-ahead") else "first useful change"
    )
    if case == "remote-ahead-independent-lease-writer":
        import sqlite3

        with sqlite3.connect(db) as reader:
            assert reader.execute(
                "SELECT value FROM metadata WHERE key=?", ("unrelated-writer-observed",),
            ).fetchone() == ("yes",)
    if case == "remote-ahead-independent-state-writer":
        import sqlite3

        with sqlite3.connect(store.path) as reader:
            assert reader.execute(
                "SELECT value FROM unrelated_writer_observed",
            ).fetchone() == ("yes",)
    assert bureau_v2.workspace_status(store, prior["run_id"])["state"] == "transferred"
    assert bureau_v2.workspace_status(store, run["run_id"])["state"] == "active"
    if case.startswith("same-run-"):
        import sqlite3

        if case != "same-run-clean":
            (workspace / "src/feature.py").write_text("exact retained same-run change")
        if case == "same-run-unscoped":
            (workspace / "src/other.py").write_text("outside original claim scope")
        if case == "same-run-staged":
            git_output(workspace, "add", "src/feature.py")
        if case == "same-run-untracked":
            (workspace / "untracked.txt").write_text("unknown local content")
        if case == "same-run-hidden":
            git_output(workspace, "update-index", "--assume-unchanged", "src/feature.py")
        if case == "same-run-hardlink":
            (tmp_path / "outside-worktree").hardlink_to(workspace / "src/feature.py")
        if case == "same-run-head-drift":
            current[:] = [replace(pr, head_oid=baseline)]
        if case == "same-run-pr-scope-drift":
            current[:] = [replace(pr, file_scope_sha256="e" * 64)]
        if case == "same-run-conflict":
            current.append(_t068_reservation(number=100, paths=("src/feature.py",)))
        if case in {"same-run-missing-lease", "same-run-foreign-lease"}:
            with sqlite3.connect(db) as connection:
                if case == "same-run-missing-lease":
                    connection.execute("DELETE FROM leases WHERE resource_key=?", (workspace_key,))
                else:
                    connection.execute(
                        "UPDATE leases SET owner_id='foreign-live-owner' WHERE resource_key=?",
                        (workspace_key,),
                    )
        assert run["run_id"] in dispatcher.reconcile(stale_after=-1)["orphaned"]
        orphan = store.run(run["run_id"])
        before = (workspace / "src/feature.py").read_bytes()
        before_status = git_output(workspace, "status", "--porcelain")
        if case in {
            "same-run-preimage-drift",
            "same-run-lease-expiry-after-validation",
            "same-run-foreign-owner-after-validation",
        }:
            validate = bureau_v2.runtime_refresh.validate_live_lease_binding
            validations = 0

            def changing_preimage(*args, **kwargs):
                nonlocal validations
                result = validate(*args, **kwargs)
                validations += 1
                if validations == 1:
                    if case == "same-run-preimage-drift":
                        (workspace / "src/feature.py").write_text(
                            "concurrent change during validation"
                        )
                    else:
                        with sqlite3.connect(db) as writer:
                            if case == "same-run-lease-expiry-after-validation":
                                writer.execute(
                                    "UPDATE leases SET expires_at_unix=0 WHERE owner_id=?",
                                    (intent["lease_owner_id"],),
                                )
                            else:
                                writer.execute(
                                    "UPDATE leases SET owner_id='foreign-live-owner' "
                                    "WHERE resource_key=?",
                                    (workspace_key,),
                                )
                return result

            monkeypatch.setattr(
                bureau_v2.runtime_refresh, "validate_live_lease_binding", changing_preimage
            )
        if case == "same-run-independent-state-writer":
            original_git = bureau_v2._own_pr_convergence_git
            with sqlite3.connect(store.path) as writer:
                writer.execute("CREATE TABLE unrelated_resume_writer (value TEXT)")

            def git_with_independent_resume_writer(*args):
                with sqlite3.connect(store.path, timeout=0) as writer:
                    writer.execute("INSERT INTO unrelated_resume_writer VALUES ('yes')")
                return original_git(*args)

            monkeypatch.setattr(
                bureau_v2, "_own_pr_convergence_git", git_with_independent_resume_writer
            )
        if case == "same-run-lineage-drift-before-cas":
            from contextlib import contextmanager

            original_immediate = store.immediate

            @contextmanager
            def drift_before_resume_cas():
                with original_immediate() as writer:
                    writer.execute(
                        "UPDATE workspaces SET state='preserved' WHERE run_id=?",
                        (run["run_id"],),
                    )
                with original_immediate() as connection:
                    yield connection

            monkeypatch.setattr(store, "immediate", drift_before_resume_cas)

        def resume():
            return dispatcher.resume_orphaned_run(
                run["run_id"],
                worker_id=orphan["worker_id"],
                expected_updated_at=orphan["updated_at"],
                expected_task_sha256=orphan["task_sha256"],
                expected_plan_sha256=orphan["plan_sha256"],
                expected_envelope_sha256=orphan["envelope_sha256"],
                resource_db=db,
            )
        if case in {
            "same-run-clean", "same-run-dirty", "same-run-repeated",
            "same-run-independent-state-writer",
        } or case.startswith("same-run-repeated-"):
            resumed = resume()
            assert resumed["status"] == "resumed"
            assert resumed["run"]["run_id"] == run["run_id"]
            assert resumed["run"]["state"] == "assigned"
            assert resumed["lease_binding"]["owner_id"] == intent["lease_owner_id"]
            with store.connect() as connection:
                payload = json.loads(connection.execute(
                    "SELECT payload_json FROM events WHERE run_id=? "
                    "AND event_type='run-orphan-resumed'",
                    (run["run_id"],),
                ).fetchone()[0])
            assert payload["own_pr_recovery"]["checkout"]["head"] == head
            assert bool(payload["own_pr_recovery"]["retained_patch"]) == (case != "same-run-clean")
            if case.startswith("same-run-repeated"):
                assert run["run_id"] in dispatcher.reconcile(stale_after=-1)["orphaned"]
                orphan = store.run(run["run_id"])
                if case != "same-run-repeated":
                    invalid_event = (
                        "run-orphaned" if case.endswith("-duplicate") else "run-completed"
                    )
                    with store.immediate() as connection:
                        store.event(connection, invalid_event, {}, run["run_id"])
                    with pytest.raises(bureau_v2.legacy.StateError):
                        resume()
                    assert store.run(run["run_id"])["state"] == "orphaned"
                    assert (workspace / "src/feature.py").read_bytes() == before
                    assert git_output(workspace, "rev-parse", "HEAD") == head
                    return
                repeated = resume()
                assert repeated["status"] == "resumed"
                assert repeated["run"]["run_id"] == run["run_id"]
                assert repeated["run"]["state"] == "assigned"
                assert repeated["lease_binding"]["owner_id"] == intent["lease_owner_id"]
                with store.connect() as connection:
                    lifecycle = [
                        row["event_type"]
                        for row in connection.execute(
                            "SELECT event_type FROM events WHERE run_id=? "
                            "AND event_type IN ('run-orphaned','run-orphan-resumed') "
                            "ORDER BY event_id",
                            (run["run_id"],),
                        )
                    ]
                assert lifecycle == ["run-orphaned", "run-orphan-resumed"] * 2
            if case == "same-run-independent-state-writer":
                with sqlite3.connect(store.path) as reader:
                    assert reader.execute(
                        "SELECT COUNT(*) FROM unrelated_resume_writer"
                    ).fetchone()[0] > 0
        else:
            with pytest.raises(bureau_v2.legacy.StateError):
                resume()
            assert store.run(run["run_id"])["state"] == "orphaned"
        assert (workspace / "src/feature.py").read_bytes() == (
            b"concurrent change during validation" if case == "same-run-preimage-drift" else before
        )
        assert git_output(workspace, "status", "--porcelain") == before_status
        assert git_output(workspace, "rev-parse", "HEAD") == head
        assert len(store.list_runs()) == 2
        return
    if case.endswith("-independent-git-writer"):
        import sqlite3

        with sqlite3.connect(store.path) as reader:
            assert reader.execute("SELECT COUNT(*) FROM unrelated_git_writer").fetchone()[0] > 0
    if case == "remote-ahead-ignored-unrelated":
        assert ignored.read_text() == "local ignored data"
    if case.startswith("orphaned-exact"):
        assert store.run(prior["run_id"])["state"] == "orphaned"
    with pytest.raises(bureau_v2.legacy.StateError, match="transferred"):
        bureau_v2.cleanup_workspace(store, prior["run_id"], force=True)
    with pytest.raises(bureau_v2.legacy.StateError, match="transferred"):
        bureau_v2.preserve_workspace(store, prior["run_id"], "stale cleanup")
    replay = dispatcher.commit_claim_intent(intent, binding, resource_db=db)
    assert replay["run"]["run_id"] == run["run_id"]
    assert len(store.list_runs()) == 2
    assert workspace.is_dir()
    if case == "repeat-transfer":
        bureau_v2.fail_run(store, run["run_id"], "more work remains")
        bureau_v2.preserve_workspace(store, run["run_id"], "open PR")
        third = dispatcher.claim_intent(
            "third-worker",
            ("repository",),
            task_id=task_id,
            approved=True,
        )["intent"]
        third_binding, third_db = coordinated_lease_database(tmp_path / "third", third)
        again = dispatcher.checkout_claim_intent(third, third_binding, resource_db=third_db)
        assert again["run"]["workspace_path"] == str(workspace)
        assert again["run"]["workspace_branch"] == branch
        assert third["operator_approval"]["own_pr_continuation"]["previous_run_id"] == run["run_id"]
        assert bureau_v2.workspace_status(store, prior["run_id"])["state"] == "transferred"
        assert bureau_v2.workspace_status(store, run["run_id"])["state"] == "transferred"
        assert bureau_v2.workspace_status(store, again["run"]["run_id"])["state"] == "active"

@pytest.mark.parametrize("case", [
    "disjoint", "commit-drift", "commit-binding", "same-source", "bound-extra",
    "unknown-binding", "fork",
    "missing-origin", "alias", "drift", "rest-failure", "unscoped", "small",
    "complete",
])
def test_large_pr_file_fallback_only_deferred_for_proven_irrelevant_scope(
    registry_factory, monkeypatch, tmp_path, case,
):
    root = registry_factory(2, mode="write")
    alpha, beta = _split_repository_resources(root)
    task_a = root / "registry/tasks/BUR-TEST-001-T001.json"
    first = json.loads(task_a.read_text())
    if case != "bound-extra":
        first["claims"] = [
            claim for claim in first["claims"] if claim["resource"] != "repo.beta"
        ]
    first["execution"]["working_repository"] = str(alpha)
    task_a.write_text(json.dumps(first))
    task_b = root / "registry/tasks/BUR-TEST-001-T002.json"
    second = json.loads(task_b.read_text())
    if case in {"same-source", "drift", "rest-failure"}:
        second["claims"][0]["resource"] = "repo.alpha"
        second["execution"]["working_repository"] = str(alpha)
        second["execution"]["grabowski_resources"] = [f"path:{alpha / 'docs/target.md'}"]
    else:
        second["execution"]["working_repository"] = str(beta)
        second["execution"]["grabowski_resources"] = [f"path:{beta / 'docs/target.md'}"]
    if case in {"disjoint", "commit-drift", "commit-binding"}:
        second["claims"][0]["isolation"] = "none"
    task_b.write_text(json.dumps(second))
    registry = Registry.load(root)
    target = registry.tasks["BUR-TEST-001-T002"]
    repo = "heimgewebe/alpha"
    head_repo = "other/alpha" if case == "fork" else repo
    changed = 2 if case == "small" else 101
    paths = [f"src/file-{i}.py" for i in range(changed)]
    files = [
        {"path": name, "changeType": "MODIFIED"}
        for name in paths[:changed if case == "complete" else min(changed - 1, 100)]
    ]
    row = {
        "number": 253, "title": "large PR",
        "url": f"https://github.com/{repo}/pull/253",
        "headRefName": "fix/large", "baseRefName": "main",
        "headRefOid": "b" * 40, "baseRefOid": "a" * 40,
        "headRepository": {"nameWithOwner": head_repo},
        "isCrossRepository": case == "fork",
        "changedFiles": changed, "files": files, "labels": [],
        "body": "" if case == "unknown-binding" else "Bureau-Task: BUR-TEST-001-T001",
    }
    calls = []
    late_pr = False
    real_run = subprocess.run

    def fake_run(argv, **kwargs):
        if argv[0] != "gh":
            return real_run(argv, **kwargs)
        if argv[1] == "pr":
            slug = argv[argv.index("--repo") + 1]
            calls.append(("inventory", slug))
            value = [row] if slug == repo or case == "alias" else []
            if late_pr and slug == "heimgewebe/beta":
                value = [{
                    **row, "number": 254, "url": f"https://github.com/{slug}/pull/254",
                    "headRepository": {"nameWithOwner": slug},
                    "body": f"Bureau-Task: {target.id}",
                }]
        elif argv[-1].endswith("/files?per_page=100"):
            calls.append(("files", argv[-1]))
            if case == "rest-failure":
                return subprocess.CompletedProcess(argv, 1, "", "provider unavailable")
            raw = [{"filename": name, "status": "modified"} for name in paths]
            value = [raw[i:i+100] for i in range(0, len(raw), 100)]
        else:
            assert argv[-1].endswith(("/pulls/253", "/pulls/254"))
            identity_repo = "heimgewebe/beta" if argv[-1].endswith("/pulls/254") else repo
            identity_head_repo = identity_repo if identity_repo != repo else head_repo
            calls.append(("identity", argv[-1]))
            drift = case == "drift" and any(kind == "files" for kind, _ in calls)
            value = {
                "state": "open", "changed_files": changed,
                "base": {"sha": "a" * 40, "ref": "main", "repo": {"full_name": identity_repo}},
                "head": {
                    "sha": ("c" if drift else "b") * 40, "ref": "fix/large",
                    "repo": None if case == "missing-origin" else {"full_name": identity_head_repo},
                },
            }
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    monkeypatch.setenv("BUREAU_GH_BIN", "gh")
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD", "1")
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_WORKERS", "1")
    monkeypatch.setattr(
        bureau_v2, "_github_repository_for_path",
        lambda path: repo if path == alpha else "heimgewebe/beta" if path == beta else None,
    )
    if case == "alias":
        monkeypatch.setattr(bureau_v2.github_repository, "github_canonical_slug", lambda _: repo)
    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)
    reservations = bureau_v2.open_pull_request_reservations(
        registry, target_task=None if case == "unscoped" else target,
    )
    assert {slug for kind, slug in calls if kind == "inventory"} == {repo, "heimgewebe/beta"}
    file_calls = sum(kind == "files" for kind, _ in calls)
    expected_file_calls = 0 if case in {
        "disjoint", "commit-drift", "commit-binding", "complete",
    } else 1
    assert file_calls == expected_file_calls
    if case in {"drift", "rest-failure"}:
        assert any(
            item.observation_failed and item.resource == "repo.alpha" for item in reservations
        )
        assert not any(item.file_scope_complete for item in reservations)
        return
    pr, = [item for item in reservations if item.number == 253]
    if case in {"disjoint", "commit-drift", "commit-binding"}:
        assert not pr.file_scope_complete
        assert pr.file_scope_sha256 == ""
        assert pr.changed_paths == ()
        assert pr.base_oid == "a" * 40 and pr.head_oid == "b" * 40
        assert pr.changed_file_count == changed
        assert "deferred" in pr.file_scope_diagnostic
        assessment = bureau_v2._task_open_pr_scope_assessment(target, reservations, registry)
        assert assessment["reservations"] == []
        assert not assessment["requires_evidence"]
        # The same incomplete observation cannot authorize a conflicting task.
        other = bureau_v2._task_open_pr_scope_assessment(
            registry.tasks["BUR-TEST-001-T001"], reservations, registry,
        )
        assert other["reservations"][0]["classification"] == "repository-blocked"
        assert sum(kind == "identity" for kind, _ in calls) == 1

        # Exercise the native public coordinated-claim path, not only its
        # inventory provider. All mutations stay in isolated test databases.
        from test_v2 import coordinated_lease_database

        calls.clear()
        store = StateStore(tmp_path / "state" / "bureau.sqlite3")
        dispatcher = Dispatcher(registry, store)
        issued = dispatcher.claim_intent(
            "worker-large-pr", ("repository",), task_id=target.id, approved=True,
        )
        intent = issued["intent"]
        assert not issued["ready_supply"]["open_pr_scope"]["reservations"]
        assert not any(kind == "files" for kind, _ in calls)
        binding, db = coordinated_lease_database(tmp_path / "leases", intent)
        if case == "commit-drift":
            late_pr = True
            with pytest.raises(bureau_v2.legacy.StateError):
                dispatcher.commit_claim_intent(intent, binding, resource_db=db)
            assert any(kind == "files" for kind, _ in calls)
            assert store.list_runs() == []
        else:
            if case == "commit-binding":
                # A cross-repository task marker alone is not a conflict once
                # complete file evidence and independent target observation
                # prove that the PR belongs only to its source repository.
                row["body"] = f"Bureau-Task: {target.id}"
            result = dispatcher.commit_claim_intent(intent, binding, resource_db=db)
            assert result["status"] == "claimed"
            assert result["run"]["run_id"] == intent["run_id"]
            assert any(kind == "files" for kind, _ in calls) == (case == "commit-binding")
            before_replay = list(calls)
            replay = dispatcher.commit_claim_intent(intent, binding, resource_db=db)
            assert replay["run"]["run_id"] == intent["run_id"]
            assert calls == before_replay
            assert len(store.list_runs()) == 1
    else:
        assert pr.file_scope_complete
        assert pr.changed_file_count == changed
        assert len(pr.changed_paths) == changed
        if case == "alias":
            assert "repo.beta" in pr.scope_resources
        if case == "same-source":
            assessment = bureau_v2._task_open_pr_scope_assessment(target, reservations, registry)
            assert assessment["reservations"][0]["classification"] == "scope-proven-disjoint"


def test_targeted_deferred_file_scopes_are_resolved_concurrently(
    registry_factory, monkeypatch,
):
    from threading import Barrier, Lock

    root = registry_factory(2, mode="write")
    alpha, beta = _split_repository_resources(root)
    registry = Registry.load(root)
    target = registry.tasks["BUR-TEST-001-T002"]
    slugs = ("heimgewebe/alpha", "heimgewebe/beta")

    def row(repo, number):
        return {
            "number": number, "headRefName": "fix/large", "title": "large PR",
            "url": f"https://github.com/{repo}/pull/{number}",
            "baseRefOid": "a" * 40, "headRefOid": "b" * 40,
            "changedFiles": 101, "files": [], "fileScopeDeferred": True,
        }

    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD", "1")
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_WORKERS", "2")
    monkeypatch.setattr(
        bureau_v2, "_github_repository_for_path",
        lambda path: slugs[0] if path == alpha else slugs[1] if path == beta else None,
    )
    monkeypatch.setattr(
        bureau_v2, "_observe_open_pull_requests",
        lambda repositories, **kwargs: (
            {slugs[0]: [row(slugs[0], 253)], slugs[1]: [row(slugs[1], 254)]}, {},
        ),
    )
    barrier = Barrier(2, timeout=5)
    lock = Lock()
    calls = []

    def resolve(repo, number, **kwargs):
        with lock:
            calls.append((repo, number))
        barrier.wait()
        raise bureau_v2.OpenPullRequestObservationError(f"unavailable {repo}")

    monkeypatch.setattr(bureau_v2, "_github_pull_request_file_scope", resolve)
    reservations = bureau_v2.open_pull_request_reservations(registry, target_task=target)
    assert sorted(calls) == [(slugs[0], 253), (slugs[1], 254)]
    assert [item.resource for item in reservations] == ["repo.alpha", "repo.beta"]
    assert all(item.observation_failed for item in reservations)


def _native_scope_git_fixture(path):
    def git(*args):
        return subprocess.run(
            ["git", "-C", str(path), *args],
            capture_output=True, text=True, check=True,
        ).stdout.strip()

    git("init")
    git("config", "user.name", "Bureau test")
    git("config", "user.email", "bureau@example.invalid")
    git("remote", "add", "origin", "https://github.com/heimgewebe/alpha.git")
    (path / "old.txt").write_text("rename contents\n")
    (path / "keep.txt").write_text("before\n")
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")
    (path / "old.txt").rename(path / "new.txt")
    (path / "keep.txt").write_text("after\n")
    git("add", "-A")
    git("commit", "-m", "head")
    return base, git("rev-parse", "HEAD")


@pytest.mark.parametrize("case", [
    "valid", "graft", "missing-object", "wrong-origin", "count", "drift", "fork", "lower-cap",
])
def test_targeted_oversize_pr_scope_uses_complete_local_git(
    registry_factory, monkeypatch, case,
):
    root = registry_factory(2, mode="write")
    alpha, beta = _split_repository_resources(root)
    base, head = _native_scope_git_fixture(alpha)
    repository = "heimgewebe/alpha"
    target_id = "BUR-TEST-001-T001"
    task_path = root / f"registry/tasks/{target_id}.json"
    task = json.loads(task_path.read_text())
    task["execution"]["working_repository"] = str(alpha)
    task_path.write_text(json.dumps(task))
    registry = Registry.load(root)
    target = registry.tasks[target_id]
    if case == "wrong-origin":
        subprocess.run(
            ["git", "-C", str(alpha), "remote", "set-url", "origin",
             "https://github.com/other/alpha.git"], check=True,
        )
    if case == "graft":
        (alpha / ".git/info/grafts").write_text(head + "\n")
    if case == "missing-object":
        head = "b" * 40
    changed = 4 if case == "count" else 3
    head_repo = "other/alpha" if case == "fork" else repository
    row = {
        "number": 253, "title": "large PR",
        "url": f"https://github.com/{repository}/pull/253",
        "headRefName": "fix/large", "baseRefName": "main",
        "headRefOid": head, "baseRefOid": base,
        "headRepository": {"nameWithOwner": head_repo},
        "isCrossRepository": case == "fork",
        "changedFiles": changed, "files": [], "labels": [],
        "body": f"Bureau-Task: {target_id}",
    }
    real_run = subprocess.run
    identity_calls = []

    def fake_run(argv, **kwargs):
        if argv[0] != "gh":
            return real_run(argv, **kwargs)
        if argv[1] == "pr":
            value = [row]
        else:
            assert argv[-1].endswith("/pulls/253"), "must not use truncated files API"
            identity_calls.append(argv[-1])
            value = {
                "state": "open", "changed_files": changed,
                "base": {"sha": base, "ref": "main", "repo": {"full_name": repository}},
                "head": {
                    "sha": "c" * 40 if case == "drift" and len(identity_calls) > 1 else head,
                    "ref": "fix/large", "repo": {"full_name": head_repo},
                },
            }
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    monkeypatch.setenv("BUREAU_GH_BIN", "gh")
    monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD", "1")
    monkeypatch.delenv("BUREAU_OPEN_PR_CLAIM_GUARD_FILE_LIMIT", raising=False)
    monkeypatch.setattr(bureau_v2, "DEFAULT_OPEN_PR_FILE_LIMIT", 2)
    monkeypatch.setattr(bureau_v2, "MAX_OPEN_PR_FILE_LIMIT", 2)
    if case == "lower-cap":
        monkeypatch.setenv("BUREAU_OPEN_PR_CLAIM_GUARD_FILE_LIMIT", "1")
    monkeypatch.setattr(
        bureau_v2, "_github_repository_for_path",
        lambda path: repository if path == alpha else "heimgewebe/beta" if path == beta else None,
    )
    monkeypatch.setattr(bureau_v2.subprocess, "run", fake_run)

    def observe(repositories, **kwargs):
        try:
            rows = bureau_v2._github_open_pull_requests(repository, **kwargs)
        except bureau_v2.OpenPullRequestObservationError as exc:
            return {}, {repository: str(exc)}
        return {repository: rows, "heimgewebe/beta": []}, {}

    monkeypatch.setattr(bureau_v2, "_observe_open_pull_requests", observe)
    reservations = bureau_v2.open_pull_request_reservations(registry, target_task=target)
    if case in {"valid", "graft"}:
        pr, = [item for item in reservations if item.number == 253]
        assert pr.file_scope_complete
        assert pr.changed_file_count == 3
        assert pr.changed_paths == ("keep.txt", "new.txt", "old.txt")
        assert pr.task_binding_status == "valid"
        assert pr.same_repository_head
        assert len(identity_calls) == 2
    else:
        assert any(item.observation_failed for item in reservations)
        assert not any(item.file_scope_complete for item in reservations)
        if case == "lower-cap":
            assert not identity_calls
