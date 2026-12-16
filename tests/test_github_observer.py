from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from bureau.cli import main
from bureau.github_observer import (
    BINDING_AMBIGUOUS,
    BINDING_BRANCH_FALLBACK,
    BINDING_BUREAU_RUN,
    BINDING_BUREAU_TASK,
    BINDING_UNMATCHED,
    OBSERVATION_DOES_NOT_ESTABLISH,
    OPEN_PULL_REQUEST_LIMIT,
    bind_pull_request,
    extract_markers,
    filter_observation_by_task,
    github_pull_requests,
    observation_is_stale,
    observe_pull_requests,
    observe_run_pr_publication,
    summarize_checks,
)


def pull_request(
    number: int = 7,
    *,
    title: str = "Example",
    body: str = "",
    branch: str = "feat/example",
    review_decision: str = "",
    draft: bool = False,
    rollup: list[dict[str, object]] | None = None,
    state: str = "OPEN",
    labels: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "number": number,
        "title": title,
        "body": body,
        "url": f"https://github.com/heimgewebe/bureau/pull/{number}",
        "state": state,
        "isDraft": draft,
        "headRefName": branch,
        "headRefOid": "a" * 40,
        "baseRefName": "main",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": review_decision,
        "statusCheckRollup": rollup,
        "updatedAt": "2026-07-07T11:00:00Z",
        "labels": labels or [],
    }


def bind(markers, branch="feat/example", *, tasks=(), runs=None, branches=None):
    return bind_pull_request(
        markers,
        branch,
        known_task_ids=set(tasks),
        runs_by_id=runs or {},
        runs_by_branch=branches or {},
    )


def observe(pull_requests, tmp_path: Path, **kwargs):
    return observe_pull_requests(
        tmp_path,
        repository="heimgewebe/bureau",
        pull_requests=pull_requests,
        state_db=tmp_path / "missing.sqlite3",
        **kwargs,
    )


def _publication_fixture():
    run = {
        "run_id": "BUR-RUN-test",
        "task_id": "TASK-1",
        "workspace_branch": "bureau/task-1/test",
        "task_sha256": "1" * 64,
        "plan_sha256": "2" * 64,
        "envelope_sha256": "3" * 64,
    }
    repo = "heimgewebe/bureau"
    pr = {
        "number": 7,
        "state": "open",
        "draft": False,
        "merged": False,
        "merged_at": None,
        "merge_commit_sha": "b" * 40,
        "head": {"ref": run["workspace_branch"], "sha": "a" * 40,
                 "repo": {"full_name": repo}},
        "base": {"ref": "main", "repo": {"full_name": repo}},
        "body": "Bureau-Run: BUR-RUN-test\\nBureau-Task: TASK-1",
    }
    return run, repo, pr


@pytest.mark.parametrize("merged", [False, True])
def test_exact_run_pr_publication_is_observation_only(monkeypatch, merged):
    from bureau import github_observer

    run, repo, pr = _publication_fixture()
    if merged:
        pr.update(state="closed", merged=True, merged_at="2026-12-11T00:00:00Z")
    endpoints = []

    def observe(endpoint, *, diagnostic):
        endpoints.append(endpoint)
        return pr

    monkeypatch.setattr(github_observer, "_workspace_github_api_json", observe)
    fact = observe_run_pr_publication(run, repo, 7, "a" * 40)
    assert endpoints == [f"repos/{repo}/pulls/7"]
    assert fact["publication_state"] == ("merged" if merged else "open")
    assert fact["merge_commit_sha"] == ("b" * 40 if merged else None)
    for key in ("run_id", "task_id", "task_sha256", "plan_sha256", "envelope_sha256"):
        assert fact[key] == run[key]
    assert "writer_stopped" in fact["does_not_establish"]
    assert "lease_release_authority" in fact["does_not_establish"]
    assert "task_completion" in fact["does_not_establish"]


@pytest.mark.parametrize(
    "change",
    [
        {"number": 8},
        {"draft": True},
        {"state": "closed"},
        {"state": "closed", "merged": True, "merged_at": "2026-12-11T00:00:00Z",
         "merge_commit_sha": None},
        {"body": "Bureau-Task: TASK-1"},
        {"body": "Bureau-Run: foreign\\nBureau-Task: TASK-1"},
        {"body": "Bureau-Run: BUR-RUN-test\\nBureau-Task: foreign"},
        {"body": "Bureau-Run: BUR-RUN-test\\nBureau-Run: other\\nBureau-Task: TASK-1"},
        {"head": {"ref": "bureau/task-1/test", "sha": "c" * 40,
                  "repo": {"full_name": "heimgewebe/bureau"}}},
        {"head": {"ref": "bureau/task-1/test", "sha": "a" * 40,
                  "repo": {"full_name": "foreign/bureau"}}},
        {"head": {"ref": "other", "sha": "a" * 40,
                  "repo": {"full_name": "heimgewebe/bureau"}}},
        {"base": {"ref": "other", "repo": {"full_name": "heimgewebe/bureau"}}},
    ],
)
def test_run_pr_publication_rejects_ambiguous_or_wrong_identity(monkeypatch, change):
    from bureau import github_observer
    from bureau.v2 import OpenPullRequestObservationError

    run, repo, pr = _publication_fixture()
    pr.update(change)
    monkeypatch.setattr(github_observer, "_workspace_github_api_json", lambda *a, **k: pr)
    with pytest.raises(OpenPullRequestObservationError):
        observe_run_pr_publication(run, repo, 7, "a" * 40)


def test_run_pr_publication_rejects_missing_revision_before_network(monkeypatch):
    from bureau import github_observer
    from bureau.v2 import OpenPullRequestObservationError

    run, repo, _ = _publication_fixture()
    del run["envelope_sha256"]
    monkeypatch.setattr(
        github_observer, "_workspace_github_api_json",
        lambda *a, **k: pytest.fail("invalid local binding must not observe GitHub"),
    )
    with pytest.raises(OpenPullRequestObservationError):
        observe_run_pr_publication(run, repo, 7, "a" * 40)


def fake_gh(tmp_path: Path, script: str) -> str:
    path = tmp_path / "fake-gh"
    path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def test_github_pull_requests_fetches_open_and_complete_lifecycle_history(tmp_path: Path) -> None:
    args_log = tmp_path / "gh-args.log"
    gh = fake_gh(
        tmp_path,
        f"printf '%s\\n' \"$*\" >> '{args_log}'; "
        "case \"$*\" in "
        "*\"--state open\"*) printf '%s\\n' "
        "'[{\"number\":7,\"state\":\"OPEN\"}]' ;; "
        "*\"api --paginate\"*) printf '%s\\n' "
        "'{\"number\":1,\"state\":\"MERGED\",\"updatedAt\":\"2026-06-01T00:00:00Z\"}' "
        "'{\"number\":8,\"state\":\"CLOSED\",\"updatedAt\":\"2026-07-01T00:00:00Z\"}' "
        "'{\"number\":9,\"state\":\"MERGED\",\"updatedAt\":\"2026-07-02T00:00:00Z\"}' ;; "
        "*) exit 9 ;; esac",
    )

    result = github_pull_requests("heimgewebe/bureau", gh_bin=gh)

    assert result["available"] is True
    assert [item["state"] for item in result["pull_requests"]] == ["OPEN"]
    assert [item["number"] for item in result["historical_pull_requests"]] == [1, 8, 9]
    assert [item["state"] for item in result["historical_pull_requests"]] == [
        "MERGED",
        "CLOSED",
        "MERGED",
    ]
    assert result["error"] is None
    calls = args_log.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 2
    assert "--state open" in calls[0]
    assert f"--limit {OPEN_PULL_REQUEST_LIMIT}" in calls[0]
    assert "api --paginate" in calls[1]
    assert "pulls?state=closed&per_page=100" in calls[1]
    assert "--limit" not in calls[1]


def test_github_open_pull_request_limit_fails_closed_instead_of_truncating(
    tmp_path: Path,
) -> None:
    gh = fake_gh(
        tmp_path,
        "case \"$*\" in "
        "*\"--state open\"*) python3 -c \"import json; "
        "print(json.dumps([{'number': i, 'state': 'OPEN'} "
        f"for i in range({OPEN_PULL_REQUEST_LIMIT})]))\" ;; "
        "*) exit 9 ;; esac",
    )

    result = github_pull_requests("heimgewebe/bureau", gh_bin=gh)

    assert result["available"] is False
    assert result["pull_requests"] == []
    assert result["historical_pull_requests"] == []
    assert f"observer limit {OPEN_PULL_REQUEST_LIMIT} reached" in result["error"]


def test_github_history_timeout_fails_closed_instead_of_truncating(tmp_path: Path) -> None:
    gh = fake_gh(
        tmp_path,
        "case \"$*\" in "
        "*\"--state open\"*) printf '%s\\n' '[]' ;; "
        "*\"api --paginate\"*) sleep 2; printf '%s\\n' '{}' ;; "
        "*) exit 9 ;; esac",
    )

    result = github_pull_requests("heimgewebe/bureau", gh_bin=gh, timeout=1)

    assert result["available"] is False
    assert result["pull_requests"] == []
    assert result["historical_pull_requests"] == []
    assert "complete GitHub lifecycle history unavailable" in result["error"]



def test_task_filter_scopes_historical_evidence_in_all_health_states() -> None:
    observation = {
        "healthy": True,
        "binding_healthy": False,
        "pull_requests": [
            {"task_id": "TASK-1", "number": 1},
            {"task_id": "TASK-2", "number": 2},
        ],
        "historical_pull_requests": [
            {"task_id": "TASK-1", "number": 11, "state": "MERGED"},
            {"task_id": "TASK-2", "number": 12, "state": "CLOSED"},
        ],
        "hard_findings": [],
    }

    for healthy in (True, False):
        filtered = filter_observation_by_task({**observation, "healthy": healthy}, "TASK-1")
        assert [item["number"] for item in filtered["pull_requests"]] == [1]
        assert [item["number"] for item in filtered["historical_pull_requests"]] == [11]


def test_extract_markers_collects_unique_run_and_task_markers() -> None:
    markers = extract_markers(
        "Bureau-Run: BUR-RUN-20260707T000000Z-abc",
        "Bureau-Task: BUR-2026-005-T003\nBureau-Task: BUR-2026-005-T003",
    )
    assert markers == {
        "runs": ["BUR-RUN-20260707T000000Z-abc"],
        "tasks": ["BUR-2026-005-T003"],
    }


def test_bureau_run_marker_binds_with_full_confidence() -> None:
    runs = {"BUR-RUN-1": {"run_id": "BUR-RUN-1", "task_id": "BUR-X-T001"}}
    binding = bind({"runs": ["BUR-RUN-1"], "tasks": []}, runs=runs)
    assert binding["binding"] == BINDING_BUREAU_RUN
    assert binding["confidence"] == 1.0
    assert binding["task_id"] == "BUR-X-T001"
    assert binding["run_id"] == "BUR-RUN-1"


def test_unknown_run_marker_stays_bound_but_noted() -> None:
    binding = bind({"runs": ["BUR-RUN-404"], "tasks": []})
    assert binding["binding"] == BINDING_BUREAU_RUN
    assert binding["task_id"] is None
    assert "run-marker-not-found-in-state-store" in binding["notes"]


def test_bureau_task_marker_binds_with_lower_confidence() -> None:
    binding = bind({"runs": [], "tasks": ["BUR-X-T001"]}, tasks={"BUR-X-T001"})
    assert binding["binding"] == BINDING_BUREAU_TASK
    assert binding["confidence"] == 0.95
    assert binding["task_id"] == "BUR-X-T001"




def test_structured_label_marker_overrides_branch_fallback(tmp_path: Path) -> None:
    result = observe(
        [
            pull_request(
                8,
                branch="feat/bur-x-t002-branch-fallback",
                labels=[{"name": "Bureau-Task: BUR-X-T001"}],
            )
        ],
        tmp_path,
        registry=type(
            "Registry",
            (),
            {"tasks": {"BUR-X-T001": object(), "BUR-X-T002": object()}},
        )(),
    )
    observation = result["pull_requests"][0]
    assert observation["binding"] == BINDING_BUREAU_TASK
    assert observation["confidence"] == 0.95
    assert observation["task_id"] == "BUR-X-T001"


def test_structured_body_marker_accepts_multiple_tasks() -> None:
    markers = extract_markers("Bureau-Tasks: BUR-X-T001, BUR-X-T002")
    assert markers == {"runs": [], "tasks": ["BUR-X-T001", "BUR-X-T002"]}


def test_historical_multi_task_marker_fans_out_without_open_ambiguity(
    tmp_path: Path,
) -> None:
    historical = pull_request(
        19,
        body="Bureau-Run: BUR-RUN-404\nBureau-Tasks: bur_x_t001, BUR_X_T002",
        state="MERGED",
    )
    result = observe(
        [],
        tmp_path,
        historical_pull_requests=[historical],
        registry=type(
            "Registry",
            (),
            {"tasks": {"BUR-X-T001": object(), "BUR-X-T002": object()}},
        )(),
    )

    assert result["pull_requests"] == []
    assert result["binding_healthy"] is True
    assert result["hard_findings"] == []
    history = result["historical_pull_requests"]
    assert [item["task_id"] for item in history] == ["BUR-X-T001", "BUR-X-T002"]
    assert all(item["binding"] == BINDING_BUREAU_TASK for item in history)
    assert all(item["confidence"] == 0.95 for item in history)
    assert all("historical-multi-task-marker-fanout" in item["notes"] for item in history)


def test_historical_single_task_marker_with_run_uses_canonical_registry_id(
    tmp_path: Path,
) -> None:
    historical = pull_request(
        18,
        body="Bureau-Run: BUR-RUN-404\nBureau-Task: bur_x_t001",
        state="MERGED",
    )
    result = observe(
        [],
        tmp_path,
        historical_pull_requests=[historical],
        registry=type(
            "Registry",
            (),
            {"tasks": {"BUR-X-T001": object()}},
        )(),
    )

    assert result["pull_requests"] == []
    assert result["binding_healthy"] is True
    assert result["hard_findings"] == []
    history = result["historical_pull_requests"]
    assert len(history) == 1
    assert history[0]["binding"] == BINDING_BUREAU_RUN
    assert history[0]["task_id"] == "BUR-X-T001"
    assert "task-marker-not-found-in-registry" not in history[0]["notes"]
    assert "run-marker-not-found-in-state-store" in history[0]["notes"]


def test_branch_fallback_yields_weak_confidence() -> None:
    binding = bind(
        {"runs": [], "tasks": []},
        branch="feat/bur-x-t001-observer",
        tasks={"BUR-X-T001", "BUR-X-T002"},
    )
    assert binding["binding"] == BINDING_BRANCH_FALLBACK
    assert binding["confidence"] == 0.55
    assert binding["task_id"] == "BUR-X-T001"
    assert "branch-heuristic-is-weak-evidence" in binding["notes"]


def test_no_match_stays_unmatched() -> None:
    binding = bind({"runs": [], "tasks": []}, branch="feat/unrelated", tasks={"BUR-X-T001"})
    assert binding["binding"] == BINDING_UNMATCHED
    assert binding["confidence"] is None
    assert binding["task_id"] is None


def test_multiple_branch_candidates_fail_closed() -> None:
    binding = bind(
        {"runs": [], "tasks": []},
        branch="feat/bur-x-t001-and-bur-x-t002",
        tasks={"BUR-X-T001", "BUR-X-T002"},
    )
    assert binding["binding"] == BINDING_AMBIGUOUS
    assert binding["ambiguous_reason"] == "multiple-task-candidates-for-branch"
    assert binding["confidence"] is None


def test_conflicting_markers_fail_closed() -> None:
    runs = {"BUR-RUN-1": {"run_id": "BUR-RUN-1", "task_id": "BUR-X-T001"}}
    binding = bind({"runs": ["BUR-RUN-1"], "tasks": ["BUR-X-T002"]}, runs=runs)
    assert binding["binding"] == BINDING_AMBIGUOUS
    assert binding["ambiguous_reason"] == "run-marker-task-marker-conflict"
    assert binding["confidence"] is None

    binding = bind({"runs": [], "tasks": ["BUR-X-T001", "BUR-X-T002"]})
    assert binding["binding"] == BINDING_AMBIGUOUS
    assert binding["ambiguous_reason"] == "multiple-bureau-task-markers"


def test_multiple_open_prs_for_one_task_become_ambiguous(tmp_path: Path) -> None:
    result = observe(
        [
            pull_request(1, body="Bureau-Task: BUR-X-T001"),
            pull_request(2, body="Bureau-Task: BUR-X-T001", branch="feat/other"),
        ],
        tmp_path,
    )
    assert result["healthy"] is True
    assert result["binding_healthy"] is False
    assert result["hard_findings"][0]["code"] == "ambiguous-github-binding"
    for observation in result["pull_requests"]:
        assert observation["binding"] == BINDING_AMBIGUOUS
        assert observation["ambiguous_reason"] == "multiple-open-prs-for-task"
        assert observation["confidence"] is None


def test_gh_missing_binary_is_blocked(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BUREAU_GH_BIN", str(tmp_path / "does-not-exist"))
    result = observe_pull_requests(
        tmp_path, repository="heimgewebe/bureau", state_db=tmp_path / "missing.sqlite3"
    )
    assert result["healthy"] is False
    assert "gh unavailable" in result["blocked_reason"]
    assert result["pull_requests"] == []


def test_gh_error_is_blocked(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BUREAU_GH_BIN", fake_gh(tmp_path, "echo boom >&2; exit 1"))
    result = observe_pull_requests(
        tmp_path, repository="heimgewebe/bureau", state_db=tmp_path / "missing.sqlite3"
    )
    assert result["healthy"] is False
    assert "boom" in result["blocked_reason"]


def test_gh_invalid_json_is_blocked(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BUREAU_GH_BIN", fake_gh(tmp_path, "echo not-json"))
    result = observe_pull_requests(
        tmp_path, repository="heimgewebe/bureau", state_db=tmp_path / "missing.sqlite3"
    )
    assert result["healthy"] is False
    assert "invalid JSON" in result["blocked_reason"]


def test_unresolvable_repository_is_blocked(tmp_path: Path) -> None:
    result = observe_pull_requests(tmp_path, state_db=tmp_path / "missing.sqlite3")
    assert result["healthy"] is False
    assert result["repository"] is None


def test_checks_summaries() -> None:
    assert summarize_checks(None)["summary"] == "ci_unknown"
    assert summarize_checks([])["summary"] == "ci_unknown"
    pending = [{"name": "ci", "status": "IN_PROGRESS", "conclusion": None}]
    assert summarize_checks(pending)["summary"] == "ci_pending"
    passed = [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}]
    assert summarize_checks(passed)["summary"] == "ci_passed"
    skipped = [{"name": "optional", "status": "COMPLETED", "conclusion": "SKIPPED"}]
    assert summarize_checks(skipped)["summary"] == "ci_unknown"
    neutral = [{"name": "optional", "status": "COMPLETED", "conclusion": "NEUTRAL"}]
    assert summarize_checks(neutral)["summary"] == "ci_unknown"
    success_with_skipped = [*passed, *skipped]
    assert summarize_checks(success_with_skipped)["summary"] == "ci_passed"
    failed = [*passed, {"name": "lint", "status": "COMPLETED", "conclusion": "FAILURE"}]
    assert summarize_checks(failed)["summary"] == "ci_failed"
    failed_with_skipped = [*skipped, {"name": "lint", "conclusion": "FAILURE"}]
    assert summarize_checks(failed_with_skipped)["summary"] == "ci_failed"
    mixed = [*pending, {"name": "lint", "conclusion": "FAILURE"}]
    assert summarize_checks(mixed)["summary"] == "ci_failed"
    status_context = [{"context": "external", "state": "PENDING"}]
    assert summarize_checks(status_context)["summary"] == "ci_pending"


def test_ci_pass_does_not_establish_correctness(tmp_path: Path) -> None:
    result = observe(
        [
            pull_request(
                3,
                body="Bureau-Task: BUR-X-T001",
                rollup=[{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
        ],
        tmp_path,
    )
    observation = result["pull_requests"][0]
    assert observation["checks"]["summary"] == "ci_passed"
    assert "ci_sufficiency" in result["does_not_establish"]
    assert "task_completion" in result["does_not_establish"]
    assert set(OBSERVATION_DOES_NOT_ESTABLISH) <= set(result["does_not_establish"])


def test_changes_requested_blocks_review(tmp_path: Path) -> None:
    result = observe(
        [pull_request(4, review_decision="CHANGES_REQUESTED", draft=True)], tmp_path
    )
    observation = result["pull_requests"][0]
    assert observation["review_blocked"] is True
    assert observation["is_draft"] is True
    result = observe([pull_request(5, review_decision="APPROVED")], tmp_path)
    assert result["pull_requests"][0]["review_blocked"] is False


def test_stale_observation_is_detectable() -> None:
    fresh = {"observed_at": "2026-07-07T12:00:00Z"}
    assert (
        observation_is_stale(fresh, max_age_seconds=600, now="2026-07-07T12:05:00Z") is False
    )
    assert (
        observation_is_stale(fresh, max_age_seconds=600, now="2026-07-07T13:00:00Z") is True
    )
    assert observation_is_stale({}, max_age_seconds=600, now="2026-07-07T12:00:00Z") is True
    assert (
        observation_is_stale(
            {"observed_at": "garbage"}, max_age_seconds=600, now="2026-07-07T12:00:00Z"
        )
        is True
    )


def test_state_store_unavailable_is_noted_not_fatal(tmp_path: Path) -> None:
    result = observe([pull_request(6, body="Bureau-Task: BUR-X-T001")], tmp_path)
    assert result["healthy"] is True
    assert result["binding_healthy"] is True
    assert any("state-store-unavailable" in note for note in result["notes"])


def test_cli_github_observe_ambiguous_binding_exits_nonzero(
    registry_factory, tmp_path: Path, capsys, monkeypatch
) -> None:
    root = registry_factory()
    payload = json.dumps(
        [
            pull_request(
                1,
                body="Bureau-Task: BUR-TEST-001-T001",
                branch="feat/one",
            ),
            pull_request(
                2,
                body="Bureau-Task: BUR-TEST-001-T001",
                branch="feat/two",
            ),
        ]
    )
    fake = fake_gh(tmp_path, f"cat <<'JSON'\n{payload}\nJSON")
    monkeypatch.setenv("BUREAU_GH_BIN", fake)
    code = main(
        [
            "--root",
            str(root),
            "--state-root",
            str(root / "no-state"),
            "--json",
            "github-observe",
            "--repo",
            "heimgewebe/bureau",
        ]
    )
    assert code == 1
    value = json.loads(capsys.readouterr().out)
    assert value["healthy"] is True
    assert value["binding_healthy"] is False
    assert value["hard_findings"][0]["code"] == "ambiguous-github-binding"


def test_cli_github_observe_task_filter_recomputes_binding_health(
    registry_factory, tmp_path: Path, capsys, monkeypatch
) -> None:
    root = registry_factory()
    payload = json.dumps(
        [
            pull_request(
                1,
                body="Bureau-Task: BUR-TEST-001-T001",
                branch="feat/clean",
            ),
            pull_request(
                2,
                body="Bureau-Task: BUR-TEST-001-T002",
                branch="feat/ambiguous-one",
            ),
            pull_request(
                3,
                body="Bureau-Task: BUR-TEST-001-T002",
                branch="feat/ambiguous-two",
            ),
        ]
    )
    fake = fake_gh(tmp_path, f"cat <<'JSON'\n{payload}\nJSON")
    monkeypatch.setenv("BUREAU_GH_BIN", fake)
    code = main(
        [
            "--root",
            str(root),
            "--state-root",
            str(root / "no-state"),
            "--json",
            "github-observe",
            "--repo",
            "heimgewebe/bureau",
            "--task-id",
            "BUR-TEST-001-T001",
        ]
    )
    assert code == 0
    value = json.loads(capsys.readouterr().out)
    assert value["healthy"] is True
    assert value["binding_healthy"] is True
    assert value["hard_findings"] == []
    assert [item["number"] for item in value["pull_requests"]] == [1]

    code = main(
        [
            "--root",
            str(root),
            "--state-root",
            str(root / "no-state"),
            "--json",
            "github-observe",
            "--repo",
            "heimgewebe/bureau",
            "--task-id",
            "BUR-TEST-001-T002",
        ]
    )
    assert code == 1
    value = json.loads(capsys.readouterr().out)
    assert value["binding_healthy"] is False
    assert {item["number"] for item in value["pull_requests"]} == {2, 3}
    assert {item["code"] for item in value["hard_findings"]} == {
        "ambiguous-github-binding"
    }


@pytest.mark.parametrize("merged", [True, False])
@pytest.mark.parametrize("valid", [True, False])
def test_restore_lineage_requires_proven_history_and_keeps_live_binding(monkeypatch, merged, valid):
    from bureau import github_observer
    from bureau.v2 import OpenPullRequestObservationError

    run, repo, pr = _publication_fixture()
    bound, newer, merge, tip = (letter * 40 for letter in "abcd")
    run.update(state="verifying", external_system="github-pr",
               external_id=f"github-pr:{repo}#7@{bound}")
    pr.update(state="closed", merged=merged)
    if merged:
        pr.update(merged_at="2026-12-15T20:16:51Z", merge_commit_sha=merge)
        pr["head"]["sha"] = newer
    comparisons = []

    def observe(endpoint, *, diagnostic):
        if endpoint == f"repos/{repo}/pulls/7":
            return pr
        if endpoint == f"repos/{repo}/commits/main":
            return {"sha": tip}
        comparisons.append(endpoint)
        base = endpoint.split("/compare/")[1].split("...")[0]
        return {
            "status": "ahead", "behind_by": 0, "base_commit": {"sha": base},
            "merge_base_commit": {"sha": base if valid else "f" * 40},
        }

    monkeypatch.setattr(github_observer, "_workspace_github_api_json", observe)
    with pytest.raises(OpenPullRequestObservationError):
        observe_run_pr_publication(run, repo, 7, bound)
    if not valid:
        with pytest.raises(OpenPullRequestObservationError, match="ancestry"):
            github_observer.observe_restored_pr_lineage(run)
        return
    fact = github_observer.observe_restored_pr_lineage(run)
    assert fact["integrated_sha"] == (merge if merged else bound)
    assert "run_completion" in fact["does_not_establish"]
    edges = [(bound, newer), (merge, tip)] if merged else [(bound, tip)]
    assert comparisons == [f"repos/{repo}/compare/{a}...{b}?per_page=1" for a, b in edges]


@pytest.mark.parametrize("case", ["foreign", "open", "changed", "outage"])
def test_restore_lineage_rejects_unproven_publications(monkeypatch, case):
    from bureau import github_observer
    from bureau.v2 import OpenPullRequestObservationError

    run, repo, pr = _publication_fixture()
    run.update(state="verifying", external_system="github-pr",
               external_id=f"github-pr:{repo}#7@" + "a" * 40)
    if case != "open":
        pr["state"] = "closed"
    if case == "foreign":
        pr["body"] = "Bureau-Run: other\nBureau-Task: TASK-1"
    if case == "changed":
        pr["head"]["sha"] = "c" * 40

    def observe(endpoint, *, diagnostic):
        if endpoint.endswith("/pulls/7"):
            return pr
        assert case == "outage"
        raise OpenPullRequestObservationError("API unavailable")

    monkeypatch.setattr(github_observer, "_workspace_github_api_json", observe)
    with pytest.raises(OpenPullRequestObservationError):
        github_observer.observe_restored_pr_lineage(run)
