"""Typed task closeout for completed direct work, not Bureau run completion.

The default path proves that no run exists. An evidence bundle may opt in
with ``allow_terminal_failed_runs: true`` or ``allow_terminal_orphaned_runs: true``.
Only canonical, fully released coordinated orphans are eligible. Preview and receipt bind every
authoritative run row by run id and SHA-256, in run-id order. Those failures
are not successes: only fresh direct acceptance can verify a ready
TaskSpec. No historical
run, workspace or reservation is mutated. Preview is read-only and apply is
CAS-bound to the exact preview; the original no-run receipt remains unchanged.
"""

from __future__ import annotations

import copy
import json
import os
import stat
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import closure_observer, legacy, runtime_refresh, state_events, task_specs
from .acceptance import (
    PASSED,
    AcceptanceContractError,
    criterion_contract,
    evaluate_acceptance,
    validate_acceptance_contract,
)
from .v2 import (
    StateStore,
    _authoritative_task_registry_from_connection,
    _historical_orphaned_closeout_precondition_reason,
    _historical_pickup_lease_status,
    _validate_coordinated_claim_intent,
    authoritative_task_registry,
    plan_sha256,
    task_revision_sha256,
    verification_stamp,
)

BUNDLE_KIND = "bureau.task_no_run_acceptance_evidence_bundle"
PREVIEW_KIND = "bureau.task_no_run_closeout_preview"
EVALUATION_KIND = "bureau.task_no_run_acceptance_evaluation"
VERIFICATION_KIND = "bureau.task_no_run_closeout_verification"
RECEIPT_KIND = "bureau.task_no_run_closeout_receipt"
SCHEMA_VERSION = 1
MAX_EVIDENCE_BUNDLE_BYTES = 262_144

_DOES_NOT_ESTABLISH = [
    "run_identity",
    "retroactive_claim_authority",
    "synthetic_run_authority",
    "bureau_execution_of_the_completed_work",
    "merge_authority",
    "deployment_authority",
]


def _utc_now(now: str | None = None) -> str:
    if now is not None:
        try:
            parsed = datetime.fromisoformat(now.replace("Z", "+00:00"))
        except (ValueError, OverflowError, OSError) as exc:
            raise legacy.StateError("task no-run closeout now value is invalid") from exc
        if parsed.tzinfo is None:
            raise legacy.StateError("task no-run closeout now value must be timezone-aware")
        return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _reviewer(value: str) -> str:
    reviewer = value.strip()
    if not reviewer or len(reviewer) > 200:
        raise legacy.StateError("task no-run closeout reviewer must contain 1..200 characters")
    return reviewer


def _file_identity(metadata: os.stat_result) -> tuple[int, int, int, int]:
    return (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns)


def _load_bundle(path: Path) -> tuple[dict[str, Any], str]:
    try:
        path_before = path.lstat()
    except OSError as exc:
        raise legacy.StateError(
            f"task no-run closeout evidence bundle is unavailable: {exc}"
        ) from exc
    if not stat.S_ISREG(path_before.st_mode):
        raise legacy.StateError(
            "task no-run closeout evidence bundle must be a regular non-symlink file"
        )
    if path_before.st_size > MAX_EVIDENCE_BUNDLE_BYTES:
        raise legacy.StateError("task no-run closeout evidence bundle exceeds size limit")
    descriptor = -1
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0))
        opened_before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened_before.st_mode)
            or opened_before.st_dev != path_before.st_dev
            or opened_before.st_ino != path_before.st_ino
        ):
            raise legacy.StateError(
                "task no-run closeout evidence bundle changed before descriptor binding"
            )
        chunks: list[bytes] = []
        remaining = MAX_EVIDENCE_BUNDLE_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, min(65_536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        opened_after = os.fstat(descriptor)
        path_after = path.lstat()
    except legacy.StateError:
        raise
    except OSError as exc:
        raise legacy.StateError(
            f"task no-run closeout evidence bundle is unreadable: {exc}"
        ) from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(raw) > MAX_EVIDENCE_BUNDLE_BYTES:
        raise legacy.StateError("task no-run closeout evidence bundle exceeds size limit")
    identity = _file_identity(opened_after)
    if (
        _file_identity(path_before) != identity
        or _file_identity(opened_before) != identity
        or _file_identity(path_after) != identity
        or len(raw) != opened_after.st_size
    ):
        raise legacy.StateError(
            "task no-run closeout evidence bundle changed while its exact bytes were read"
        )
    try:
        bundle = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise legacy.StateError(
            f"task no-run closeout evidence bundle JSON is invalid: {exc}"
        ) from exc
    if not isinstance(bundle, dict):
        raise legacy.StateError("task no-run closeout evidence bundle must be an object")
    return bundle, legacy.sha256_json(bundle)


def _normalized_evaluation(value: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": EVALUATION_KIND,
        "task_id": value.get("task_id"),
        "task_sha256": value.get("task_sha256"),
        "plan_sha256": value.get("plan_sha256"),
        "evaluated_at": value.get("evaluated_at"),
        "state": value.get("state"),
        "criteria": value.get("criteria"),
        "cross_criterion_revision": value.get("cross_criterion_revision"),
        "domains": value.get("domains"),
        "does_not_establish": list(_DOES_NOT_ESTABLISH),
    }


def _validate_bundle_binding(
    bundle: Mapping[str, Any],
    *,
    task_id: str,
    task_sha256: str,
    plan_sha256_value: str,
    criterion_ids: list[str],
) -> Mapping[str, Any]:
    expected = {
        "schema_version": SCHEMA_VERSION,
        "kind": BUNDLE_KIND,
        "task_id": task_id,
        "task_sha256": task_sha256,
        "plan_sha256": plan_sha256_value,
    }
    for key, value in expected.items():
        if bundle.get(key) != value:
            raise legacy.StateError(f"task no-run closeout evidence bundle binding mismatch: {key}")
    evidence = bundle.get("evidence")
    if not isinstance(evidence, Mapping):
        raise legacy.StateError("task no-run closeout evidence must be an object")
    observed_ids = {str(key) for key in evidence}
    expected_ids = set(criterion_ids)
    if observed_ids != expected_ids:
        missing = sorted(expected_ids - observed_ids)
        extra = sorted(observed_ids - expected_ids)
        raise legacy.StateError(
            "task no-run closeout evidence criterion set mismatch"
            f"; missing={missing}; extra={extra}"
        )
    return evidence


def _combined_bundle(path: Path, reuse: tuple[Path, ...]) -> tuple[dict[str, Any], str]:
    """Reuse only explicitly selected, disjoint parts of the same evidence bundle."""
    bundle, digest = _load_bundle(path)
    if not reuse:
        return bundle, digest
    if len(reuse) > 32:
        raise legacy.StateError("too many evidence parts")
    header = {k: v for k, v in bundle.items() if k != "evidence"}
    evidence = bundle.get("evidence")
    if not isinstance(evidence, dict):
        raise legacy.StateError("task no-run closeout evidence must be an object")
    for part in reuse:
        other, _ = _load_bundle(part)
        items = other.pop("evidence", None)
        if legacy.sha256_json(other) != legacy.sha256_json(header) or not isinstance(items, dict):
            raise legacy.StateError("reused evidence bundle binding mismatch")
        if evidence.keys() & items.keys():
            raise legacy.StateError("duplicate criteria in reused evidence")
        evidence.update(items)
        if len(runtime_refresh.canonical_bytes(bundle)) > MAX_EVIDENCE_BUNDLE_BYTES:
            raise legacy.StateError("combined evidence exceeds size limit")
    return bundle, legacy.sha256_json(bundle)


def _observe_prs(criteria: list[dict[str, Any]], now: str | None) -> dict:
    """One read per frozen GitHub target, before taking the SQLite writer lock."""
    observations = {}
    for criterion in criteria:
        contract = criterion_contract(criterion) if isinstance(criterion, Mapping) else None
        if not contract or contract["verifier"] not in {"code_merged", "required_ci_green"}:
            continue
        config = contract["verifier_config"]
        target = (config["repository"], config["pull_request"])
        if target in observations:
            continue
        try:
            detail = runtime_refresh._runtime_refresh_pr_detail(runtime_refresh.gh_json, *target)
        except runtime_refresh.RuntimeRefreshError as exc:
            raise legacy.StateError(f"GitHub observation unavailable: {exc.code}") from exc
        url = f"https://github.com/{target[0]}/pull/{target[1]}"
        if (
            not isinstance(detail, Mapping)
            or detail.get("number") != target[1]
            or str(detail.get("url")).casefold() != url.casefold()
        ):
            raise legacy.StateError("GitHub PR observation missing or mismatched")
        observations[target] = (detail, _utc_now(now))
    return observations


def _github_acceptance(criteria, observations, task_sha256, plan_hash):
    """Derive technical evidence only from the native observer, never from bundle prose."""
    items, bindings = {}, {}
    for criterion in criteria:
        key = criterion["id"]
        contract = criterion_contract(criterion)
        if contract is None or contract["verifier"] not in {"code_merged", "required_ci_green"}:
            raise legacy.StateError(f"unsupported no-run verifier for {key}")
        config = contract["verifier_config"]
        repo, number = config["repository"], config["pull_request"]
        observation = observations.get((repo, number))
        if observation is None:
            raise legacy.StateError("GitHub target changed before validation")
        detail, observed_at = observation
        identity = {"head_sha": config["head_sha"], "base_ref": config["base_ref"]}
        revision = {"task_sha256": task_sha256, "plan_sha256": plan_hash, **identity}
        verifier = contract["verifier"]
        if verifier == "code_merged":
            commit = detail.get("mergeCommit")
            revision["merge_commit_sha"] = (
                commit.get("oid") if isinstance(commit, Mapping) else None
            )
            facts = {
                **identity,
                "merge_commit_sha": revision["merge_commit_sha"],
                "merged": detail.get("state") == "MERGED" and bool(detail.get("mergedAt")),
            }
        else:
            required = config["required_checks"]
            summary = runtime_refresh.summarize_required_checks(
                detail.get("statusCheckRollup"), required
            )
            facts = {
                **identity,
                "complete": True,
                "required_checks": required,
                "checks": [{"name": name, "state": summary[name]["state"]} for name in required],
            }
        ref = closure_observer._github_source_reference(repo, number, identity["head_sha"])
        item = {
            "schema_version": 1,
            "kind": "bureau.acceptance_evidence",
            "criterion_id": key,
            "evidence_type": verifier,
            "observed_at": observed_at,
            "source": {"authority": "github", "reference": ref},
            "revision": revision,
            "facts": facts,
        }
        if not closure_observer._github_evidence_matches_live(criterion, item, detail):
            raise legacy.StateError(f"GitHub live binding mismatch for {key}")
        items[key] = item
        bindings[key] = {
            "authority": "github",
            "observer": "runtime_refresh.gh_json",
            "source_reference": ref,
            "criterion_id": key,
            "live_observation_sha256": legacy.sha256_json(facts),
        }
    return items, bindings


def _manual_authentications(
    criteria: list[Mapping[str, Any]],
    evidence: Mapping[str, Any],
    reviewer: str,
) -> dict[str, dict[str, Any]]:
    authenticated: dict[str, dict[str, Any]] = {}
    for criterion in criteria:
        criterion_id = str(criterion["id"])
        contract = criterion_contract(criterion)
        if contract is None:
            raise legacy.StateError(f"task no-run closeout criterion {criterion_id!r} is not typed")
        if contract.get("verifier") != "manual_observation":
            raise legacy.StateError(
                "task no-run closeout supports only manual_observation criteria; "
                f"criterion {criterion_id!r} uses {contract.get('verifier')!r}"
            )
        item = evidence.get(criterion_id)
        if not isinstance(item, Mapping):
            raise legacy.StateError(
                f"task no-run closeout evidence for {criterion_id!r} is missing"
            )
        facts = item.get("facts")
        observer = facts.get("observer") if isinstance(facts, Mapping) else None
        if not isinstance(observer, str) or not observer.strip():
            raise legacy.StateError(
                f"task no-run closeout evidence producer for {criterion_id!r} is missing"
            )
        observer = observer.strip()
        if observer == reviewer:
            raise legacy.StateError(
                "task no-run closeout reviewer must differ from every evidence producer"
            )
        config = contract.get("verifier_config")
        assert isinstance(config, Mapping)
        authenticated[criterion_id] = {
            "schema_version": SCHEMA_VERSION,
            "kind": "bureau.task_no_run_source_authentication",
            "criterion_id": criterion_id,
            "verifier": "manual_observation",
            "authority": "manual",
            "reviewer": reviewer,
            "observer": observer,
            "observation_scope": config.get("observation_scope"),
            "evidence_sha256": legacy.sha256_json(dict(item)),
        }
    return authenticated


# Version 1 intentionally binds the existing run columns, not future schema additions.
_FAILED_RUN_COLUMNS_V1 = (
    "run_id,task_id,worker_id,attempt,state,task_sha256,envelope_json,envelope_sha256,"
    "external_system,external_id,workspace_path,workspace_branch,error,created_at,"
    "updated_at,heartbeat_at,plan_sha256,dispatch_request_id,external_state,external_observed_at"
)


def _terminal_failed_history(
    connection: Any, task_id: str, *, allow_failed: bool = False,
    allow_orphaned: bool = False, check_live_leases: bool = True,
) -> tuple[list[dict[str, Any]], datetime | None]:
    """Bind terminal rows; live lease checks authorize new closeout only.

    Historical receipt replay must depend on its committed StateStore facts,
    not on the continued availability of the external resource database.
    """
    rows = connection.execute(
        f"SELECT {_FAILED_RUN_COLUMNS_V1} FROM runs WHERE task_id=? ORDER BY run_id",
        (task_id,),
    ).fetchall()
    if not (allow_failed or allow_orphaned):
        if rows:
            raise legacy.StateError(
                f"task no-run closeout refuses task {task_id} because "
                f"{len(rows)} Bureau run(s) exist"
            )
        return [], None
    if not rows:
        raise legacy.StateError("terminal history requires at least one eligible run")
    observed = [
        {
            "run_id": row["run_id"],
            "run_sha256": legacy.sha256_json(dict(row)),
            "run_hash_schema_version": 1,
            **({"run_state": "orphaned"} if row["state"] == "orphaned" else {}),
        }
        for row in rows
    ]
    latest = None
    for row in rows:
        run_id = row["run_id"]
        orphaned = row["state"] == "orphaned" and allow_orphaned
        if (
            not ((row["state"] == "failed" and allow_failed) or orphaned)
            or not isinstance(row["error"], str)
            or not row["error"].strip()
        ):
            raise legacy.StateError(f"terminal failed run required: {run_id}")
        if orphaned:
            reason = _historical_orphaned_closeout_precondition_reason(
                connection, row, check_active_owners=check_live_leases,
            )
            if reason is not None:
                raise legacy.StateError(f"terminal orphan history ineligible: {run_id}: {reason}")
        if any(
            row[key] is not None
            for key in ("external_system", "external_id", "external_state", "external_observed_at")
        ):
            raise legacy.StateError(f"terminal failed run has external execution binding: {run_id}")
        if connection.execute(
            "SELECT 1 FROM reservations WHERE run_id=? LIMIT 1", (run_id,)
        ).fetchone() is not None:
            raise legacy.StateError(f"terminal failed run retains reservations: {run_id}")
        if connection.execute(
            "SELECT 1 FROM receipts WHERE run_id=? LIMIT 1", (run_id,)
        ).fetchone() is not None:
            raise legacy.StateError(f"terminal failed run has a conflicting receipt: {run_id}")
        try:
            envelope = json.loads(row["envelope_json"])
            updated = datetime.fromisoformat(_utc_now(row["updated_at"]).replace("Z", "+00:00"))
        except (ValueError, TypeError, legacy.StateError) as exc:
            raise legacy.StateError(f"terminal failed run history is invalid: {run_id}") from exc
        if not isinstance(envelope, dict) or legacy.sha256_json(envelope) != row["envelope_sha256"]:
            raise legacy.StateError(f"terminal failed run envelope binding mismatch: {run_id}")
        intent = envelope.get("claim_intent")
        binding = envelope.get("lease_binding")
        if orphaned and (not isinstance(intent, dict) or not intent.get("required_resource_keys")):
            raise legacy.StateError(f"terminal orphan requires coordinated lease history: {run_id}")
        if intent is not None:
            try:
                _validate_coordinated_claim_intent(intent)
            except legacy.StateError as exc:
                raise legacy.StateError(
                    f"terminal failed run claim binding invalid: {run_id}"
                ) from exc
            if any(
                intent[key] != row[key]
                for key in ("run_id", "task_id", "worker_id", "task_sha256", "plan_sha256")
            ):
                raise legacy.StateError(f"terminal failed run claim binding mismatch: {run_id}")
            required_keys = intent["required_resource_keys"]
            if required_keys:
                if not isinstance(binding, dict):
                    raise legacy.StateError(f"terminal failed run lease binding missing: {run_id}")
                unsigned = {k: v for k, v in binding.items() if k != "lease_binding_sha256"}
                resource_db = binding.get("resource_db")
                if (
                    binding.get("lease_binding_sha256")
                    != runtime_refresh.sha256_bytes(runtime_refresh.canonical_bytes(unsigned))
                    or binding.get("owner_id") != intent["lease_owner_id"]
                    or binding.get("task_id") != row["task_id"]
                    or binding.get("resource_keys") != required_keys
                    or not isinstance(resource_db, str)
                    or not Path(resource_db).is_absolute()
                ):
                    raise legacy.StateError(
                        f"terminal failed run lease binding mismatch: {run_id}"
                    )
                if check_live_leases:
                    lease = _historical_pickup_lease_status(intent, resource_db=Path(resource_db))
                    if lease.get("status") != "terminal-released-or-expired":
                        raise legacy.StateError(
                            f"terminal failed run retains live or ambiguous pickup leases: {run_id}"
                        )
                    if orphaned:
                        released = lease.get("resources", [])
                        if (
                            sorted(item.get("resource_key") for item in released) != required_keys
                            or any(
                                item.get("status") != "released-or-reassigned"
                                for item in released
                            )
                        ):
                            raise legacy.StateError(
                                f"terminal orphan pickup leases not fully released: {run_id}"
                            )
            elif binding is not None:
                raise legacy.StateError(
                    f"terminal failed run has unexpected pickup leases: {run_id}"
                )
        elif binding is not None:
            raise legacy.StateError(f"terminal failed run has unbound pickup leases: {run_id}")
        latest = updated if latest is None else max(latest, updated)
    return observed, latest


def _history_fields(history: list[dict[str, Any]]) -> dict[str, Any]:
    failed = [item for item in history if item.get("run_state") != "orphaned"]
    orphaned = [item for item in history if item.get("run_state") == "orphaned"]
    result = {}
    if failed:
        result["terminal_failed_runs"] = failed
    if orphaned:
        result["terminal_orphaned_runs"] = orphaned
    return result


def _preview_from_connection(
    registry: Any,
    connection: Any,
    *,
    task_id: str,
    evidence_path: Path,
    reviewer: str,
    now: str | None,
    observations: dict | None,
    reuse: tuple[Path, ...],
    progress: bool = False,
) -> dict[str, Any]:
    effective, authority, revisions = _authoritative_task_registry_from_connection(
        registry, connection
    )
    if task_id not in effective.tasks:
        raise legacy.StateError(f"unknown task {task_id}")
    task = effective.tasks[task_id]
    revision = revisions.get(task_id)
    if not isinstance(revision, dict) or not isinstance(revision.get("revision"), int):
        raise legacy.StateError(
            "task no-run closeout requires an authoritative StateStore TaskSpec revision"
        )
    existing_verification = task.raw.get("metadata", {}).get("verification", {})
    replaying = (
        task.state == "verified"
        and isinstance(existing_verification, Mapping)
        and existing_verification.get("kind") == VERIFICATION_KIND
    )
    if task.state != "ready" and not replaying:
        raise legacy.StateError(
            f"task no-run closeout requires ready state; observed {task.state!r}"
        )
    bundle, bundle_sha256 = _combined_bundle(evidence_path, reuse)
    allow_failed = bundle.get("allow_terminal_failed_runs", False)
    if type(allow_failed) is not bool:
        raise legacy.StateError("terminal failed history opt-in must be a boolean")
    allow_orphaned = bundle.get("allow_terminal_orphaned_runs", False)
    if type(allow_orphaned) is not bool:
        raise legacy.StateError("terminal orphan history opt-in must be a boolean")
    history, latest_failure = _terminal_failed_history(
        connection, task_id, allow_failed=allow_failed,
        allow_orphaned=allow_orphaned, check_live_leases=not replaying,
    )
    status_row = connection.execute(
        "SELECT task_sha256,plan_sha256,state,receipt_sha256 FROM task_status WHERE task_id=?",
        (task_id,),
    ).fetchone()
    if status_row is not None and not replaying:
        raise legacy.StateError(
            "task no-run closeout refuses an existing task_status completion projection"
        )
    try:
        validate_acceptance_contract(task.raw)
    except AcceptanceContractError as exc:
        raise legacy.StateError(
            f"task no-run closeout acceptance contract is invalid: {exc}"
        ) from exc
    criteria = list(task.raw.get("acceptance", []))
    if not criteria:
        raise legacy.StateError("task no-run closeout requires at least one acceptance criterion")
    criterion_ids = [str(item["id"]) for item in criteria]
    stable_task_sha256 = task_revision_sha256(task.raw)
    current_plan_sha256 = plan_sha256(effective, task.initiative)
    technical = [c for c in criteria if c.get("verifier") != "manual_observation"]
    manual = [c for c in criteria if c.get("verifier") == "manual_observation"]
    supplied = bundle.get("evidence")
    if not isinstance(supplied, dict) or set(supplied) - {c["id"] for c in manual}:
        raise legacy.StateError(
            "criterion set mismatch: supplied evidence supports only manual_observation"
        )
    present = [c for c in manual if c["id"] in supplied] if progress else manual
    evidence = _validate_bundle_binding(
        bundle,
        task_id=task_id,
        task_sha256=stable_task_sha256,
        plan_sha256_value=current_plan_sha256,
        criterion_ids=[c["id"] for c in present],
    )
    authentications = _manual_authentications(present, evidence, reviewer)
    if observations is None:  # Read-only preview. Apply always supplies a pre-lock snapshot.
        observations = _observe_prs(technical, now)
    generated, github_bindings = _github_acceptance(
        technical, observations, stable_task_sha256, current_plan_sha256
    )
    authentications.update(github_bindings)
    evidence = {**evidence, **generated}
    evaluated = evaluate_acceptance(
        criteria,
        evidence,
        task_id=task_id,
        run_id="",
        task_sha256=stable_task_sha256,
        plan_sha256=current_plan_sha256,
        now=_utc_now(now),
        authenticated_criterion_ids=set(authentications),
    )
    evaluation = _normalized_evaluation(evaluated)
    if progress:
        for item in evaluation["criteria"]:
            if latest_failure and item.get("state") == PASSED:
                observed = datetime.fromisoformat(
                    _utc_now(item["observed_at"]).replace("Z", "+00:00")
                )
                if observed < latest_failure:
                    item.update(state="unknown", reason="pre-dates-last-failure")
        return {
            "task_id": task_id,
            "status": "observation-only",
            "criteria": evaluation["criteria"],
            "cross_criterion_revision": evaluation["cross_criterion_revision"],
            "last_terminal_failure": latest_failure.isoformat() if latest_failure else None,
            "does_not_establish": ["verification", "apply authority", "claim authority"],
        }
    if evaluation.get("state") != PASSED:
        reasons = [
            f"{item.get('criterion_id')}:{item.get('reason')}"
            for item in evaluation.get("criteria", [])
            if item.get("state") != PASSED
        ]
        raise legacy.StateError(
            "task no-run closeout acceptance is not fully passed: " + ", ".join(reasons)
        )
    if latest_failure is not None:
        for item in evaluation["criteria"]:
            observed_at = datetime.fromisoformat(
                _utc_now(item["observed_at"]).replace("Z", "+00:00")
            )
            if observed_at < latest_failure:
                raise legacy.StateError(
                    "terminal failed history requires acceptance observed after the last failure"
                )
    basis_revision = revision["revision"]
    basis_spec_sha256 = revision["spec_sha256"]
    if replaying:
        prior_receipt = existing_verification.get("receipt")
        if not isinstance(prior_receipt, Mapping):
            raise legacy.StateError("task no-run closeout existing verification receipt is missing")
        stored_receipt_sha256 = prior_receipt.get("receipt_sha256")
        unsigned_receipt = {
            key: value for key, value in prior_receipt.items() if key != "receipt_sha256"
        }
        if (
            not isinstance(stored_receipt_sha256, str)
            or legacy.sha256_json(unsigned_receipt) != stored_receipt_sha256
            or existing_verification.get("receipt_sha256") != stored_receipt_sha256
        ):
            raise legacy.StateError(
                "task no-run closeout existing verification receipt integrity mismatch"
            )
        basis_revision = prior_receipt.get("task_spec_revision")
        basis_spec_sha256 = prior_receipt.get("task_spec_sha256")
        if not isinstance(basis_revision, int) or not isinstance(basis_spec_sha256, str):
            raise legacy.StateError(
                "task no-run closeout existing verification preimage binding is invalid"
            )
        if (
            status_row is None
            or status_row["task_sha256"] != stable_task_sha256
            or status_row["plan_sha256"] != current_plan_sha256
            or status_row["state"] != "verified"
            or status_row["receipt_sha256"] != stored_receipt_sha256
        ):
            raise legacy.StateError(
                "task no-run closeout existing task_status projection binding mismatch"
            )
    preview_basis = {
        "schema_version": SCHEMA_VERSION,
        "kind": PREVIEW_KIND,
        "task_id": task_id,
        "task_spec_revision": basis_revision,
        "task_spec_sha256": basis_spec_sha256,
        "task_sha256": stable_task_sha256,
        "plan_sha256": current_plan_sha256,
        "evidence_bundle_sha256": bundle_sha256,
        "criterion_ids": criterion_ids,
        "reviewer": reviewer,
        "target_state": "verified",
        "no_run_proven": not history,
        "authority_kind": authority.get("kind"),
        "does_not_establish": list(_DOES_NOT_ESTABLISH),
    }
    if github_bindings:
        # Bind stable live facts. Fresh observation times are recorded in the receipt.
        preview_basis["github_bindings_sha256"] = legacy.sha256_json(github_bindings)
    preview_basis.update(_history_fields(history))
    preview_sha256 = legacy.sha256_json(preview_basis)
    return {
        **preview_basis,
        "status": "already-verified" if replaying else "ready-to-apply",
        "preview_sha256": preview_sha256,
        "observed_at": _utc_now(now),
        "evaluation": evaluation,
        "authentications": authentications,
        "bundle": bundle,
        "generated_evidence": generated,
        "existing_verification": dict(existing_verification) if replaying else None,
    }


def preview_task_no_run_closeout(
    registry: Any,
    store: StateStore,
    task_id: str,
    evidence_path: Path,
    *,
    reviewer: str,
    now: str | None = None,
    reuse: tuple[Path, ...] = (),
    progress: bool = False,
) -> dict[str, Any]:
    reviewer_value = _reviewer(reviewer)
    with store.connect() as connection:
        preview = _preview_from_connection(
            registry,
            connection,
            task_id=task_id,
            evidence_path=evidence_path,
            reviewer=reviewer_value,
            now=now, observations=None, reuse=reuse, progress=progress,
        )
    return {
        key: value
        for key, value in preview.items()
        if key not in {"bundle", "generated_evidence", "existing_verification"}
    }


def _receipt(
    preview: Mapping[str, Any], *, reviewer: str, closed_at: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    evaluation = dict(preview["evaluation"])
    authentications = copy.deepcopy(preview["authentications"])
    bundle = copy.deepcopy(preview["bundle"])
    receipt = {
        "schema_version": SCHEMA_VERSION,
        "kind": RECEIPT_KIND,
        "status": "verified",
        "task_id": preview["task_id"],
        "task_spec_revision": preview["task_spec_revision"],
        "task_spec_sha256": preview["task_spec_sha256"],
        "task_sha256": preview["task_sha256"],
        "plan_sha256": preview["plan_sha256"],
        "preview_sha256": preview["preview_sha256"],
        "evidence_bundle_sha256": preview["evidence_bundle_sha256"],
        "reviewer": reviewer,
        "closed_at": closed_at,
        "evidence": bundle["evidence"],
        "evaluation": evaluation,
        "authentications": authentications,
        "does_not_establish": list(_DOES_NOT_ESTABLISH),
    }
    if preview["generated_evidence"]:
        receipt["generated_evidence"] = preview["generated_evidence"]
        receipt["github_bindings_sha256"] = preview["github_bindings_sha256"]
    for key in ("terminal_failed_runs", "terminal_orphaned_runs"):
        if key in preview:
            receipt["no_run_proven"] = False
            receipt[key] = copy.deepcopy(preview[key])
    receipt_sha256 = legacy.sha256_json(receipt)
    verification = {
        "schema_version": SCHEMA_VERSION,
        "kind": VERIFICATION_KIND,
        "task_sha256": preview["task_sha256"],
        "plan_sha256": preview["plan_sha256"],
        "receipt_sha256": receipt_sha256,
        "preview_sha256": preview["preview_sha256"],
        "evidence_bundle_sha256": preview["evidence_bundle_sha256"],
        "reviewer": reviewer,
        "closed_at": closed_at,
        "receipt": {**receipt, "receipt_sha256": receipt_sha256},
        "does_not_establish": list(_DOES_NOT_ESTABLISH),
    }
    return receipt, verification


def _validated_replay(
    preview: Mapping[str, Any], expected_preview_sha256: str
) -> dict[str, Any] | None:
    existing = preview.get("existing_verification")
    if not isinstance(existing, Mapping):
        return None
    if existing.get("preview_sha256") != expected_preview_sha256:
        raise legacy.StateError("task no-run closeout existing verification preview mismatch")
    receipt = existing.get("receipt")
    if not isinstance(receipt, Mapping):
        raise legacy.StateError("task no-run closeout existing verification receipt is missing")
    stored_sha256 = receipt.get("receipt_sha256")
    unsigned = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
    if not isinstance(stored_sha256, str) or legacy.sha256_json(unsigned) != stored_sha256:
        raise legacy.StateError(
            "task no-run closeout existing verification receipt integrity mismatch"
        )
    if existing.get("receipt_sha256") != stored_sha256:
        raise legacy.StateError("task no-run closeout existing verification digest mismatch")
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": RECEIPT_KIND,
        "status": "verified",
        "task_id": preview["task_id"],
        "idempotent": True,
        "receipt_sha256": stored_sha256,
        "verification": dict(existing),
        **(
            {"no_run_proven": False, **{
                key: receipt[key] for key in ("terminal_failed_runs", "terminal_orphaned_runs")
                if key in receipt
            }}
            if "terminal_failed_runs" in receipt or "terminal_orphaned_runs" in receipt
            else {}
        ),
        "preview_sha256": expected_preview_sha256,
        "does_not_establish": list(_DOES_NOT_ESTABLISH),
    }




def _projection_event_rows(connection: Any) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in connection.execute(
            "SELECT event_id,run_id,event_type,event_schema_version,payload_json "
            "FROM events ORDER BY event_id"
        )
    ]


def _historical_no_run_task_projections(
    registry: Any,
    connection: Any,
    diff: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    if any(diff.get(key) for key in state_events.PROJECTION_KEYS if key != "tasks"):
        raise legacy.StateError(
            "task no-run closeout replay refuses unrelated StateStore drift"
        )
    task_diff = diff.get("tasks")
    if not isinstance(task_diff, Mapping) or not task_diff:
        raise legacy.StateError(
            "task no-run closeout replay has no historical task projection drift"
        )
    effective, _authority, _revisions = _authoritative_task_registry_from_connection(
        registry, connection
    )
    projections: dict[str, dict[str, Any]] = {}
    for changed_task_id, change in task_diff.items():
        if (
            not isinstance(changed_task_id, str)
            or not isinstance(change, Mapping)
            or change.get("replayed") is not None
            or not isinstance(change.get("current"), Mapping)
        ):
            raise legacy.StateError(
                "task no-run closeout replay refuses unrelated StateStore drift"
            )
        task = effective.tasks.get(changed_task_id)
        if task is None or task.state != "verified":
            raise legacy.StateError(
                "task no-run closeout replay refuses unrelated StateStore drift"
            )
        verification = task.raw.get("metadata", {}).get("verification")
        if not isinstance(verification, Mapping) or verification.get("kind") != VERIFICATION_KIND:
            raise legacy.StateError(
                "task no-run closeout replay refuses unrelated StateStore drift"
            )
        receipt = verification.get("receipt")
        if not isinstance(receipt, Mapping):
            raise legacy.StateError(
                "task no-run closeout replay refuses unrelated StateStore drift"
            )
        receipt_sha256 = receipt.get("receipt_sha256")
        unsigned_receipt = {
            key: value for key, value in receipt.items() if key != "receipt_sha256"
        }
        stable_task_sha256 = task_revision_sha256(task.raw)
        current_plan_sha256 = plan_sha256(effective, task.initiative)
        expected_projection = {
            "task_id": changed_task_id,
            "task_sha256": stable_task_sha256,
            "plan_sha256": current_plan_sha256,
            "state": "verified",
            "receipt_sha256": receipt_sha256,
        }
        if (
            not isinstance(receipt_sha256, str)
            or legacy.sha256_json(unsigned_receipt) != receipt_sha256
            or verification.get("receipt_sha256") != receipt_sha256
            or verification.get("task_sha256") != stable_task_sha256
            or verification.get("plan_sha256") != current_plan_sha256
            or receipt.get("kind") != RECEIPT_KIND
            or receipt.get("status") != "verified"
            or receipt.get("task_id") != changed_task_id
            or receipt.get("task_sha256") != stable_task_sha256
            or receipt.get("plan_sha256") != current_plan_sha256
            or dict(change["current"]) != expected_projection
        ):
            raise legacy.StateError(
                "task no-run closeout replay refuses unrelated StateStore drift"
            )
        try:
            history, _ = _terminal_failed_history(
                connection,
                changed_task_id,
                allow_failed="terminal_failed_runs" in receipt,
                allow_orphaned="terminal_orphaned_runs" in receipt,
                check_live_leases=False,
            )
            receipt_history = {
                key: receipt[key] for key in ("terminal_failed_runs", "terminal_orphaned_runs")
                if key in receipt
            }
            if receipt_history != _history_fields(history) or (
                history and receipt.get("no_run_proven") is not False
            ):
                raise legacy.StateError("terminal history receipt binding mismatch")
        except legacy.StateError as exc:
            raise legacy.StateError(
                "task no-run closeout replay refuses unrelated StateStore drift"
            ) from exc
        projections[changed_task_id] = expected_projection
    return projections


def _append_historical_no_run_projection_delta(
    connection: Any,
    store: StateStore,
    *,
    current: Mapping[str, Any],
    task_projections: Mapping[str, Mapping[str, Any]],
) -> None:
    changes: dict[str, dict[str, Any]] = {
        key: {} for key in state_events.PROJECTION_KEYS
    }
    changes["tasks"] = {
        task_id: dict(task_projections[task_id]) for task_id in sorted(task_projections)
    }
    payload = {
        "schema_version": state_events.EVENT_SCHEMA_VERSION,
        "mode": "delta",
        "trigger": "task-no-run-closeout-replay",
        "changes": changes,
        "root_sha256": state_events.projection_root(current),
    }
    store._insert_event(connection, state_events.PROJECTION_EVENT_TYPE, payload, None)


def _append_historical_no_run_projection_repair(
    connection: Any,
    store: StateStore,
    *,
    assessment: Mapping[str, Any],
    task_id: str,
    reviewer: str,
    expected_preview_sha256: str,
) -> None:
    candidate = assessment.get("candidate")
    candidate_sha256 = assessment.get("candidate_sha256")
    if not isinstance(candidate, Mapping) or not isinstance(candidate_sha256, str):
        raise legacy.StateError("task no-run closeout projection repair assessment is invalid")
    payload = {
        "schema_version": state_events.EVENT_SCHEMA_VERSION,
        "kind": state_events.PROJECTION_REPAIR_KIND,
        "candidate": dict(candidate),
        "candidate_sha256": candidate_sha256,
        "authority": {
            "schema_version": state_events.EVENT_SCHEMA_VERSION,
            "kind": "operator",
            "reviewer": reviewer,
            "reference": f"task-no-run-closeout:{task_id}:{expected_preview_sha256}",
            "reason": "backfill historical verified no-run closeout projection",
        },
    }
    store._insert_event(
        connection, state_events.PROJECTION_REPAIR_EVENT_TYPE, payload, None
    )


def _verify_replayed_projection_matches_current(connection: Any) -> None:
    rows = _projection_event_rows(connection)
    base_rows, _task_spec_rows = task_specs.split_event_rows(rows)
    try:
        replayed = state_events.replay(base_rows)
        current = state_events.current_projection(connection)
    except state_events.StateEventError as exc:
        raise legacy.StateError(str(exc)) from exc
    if replayed["root_sha256"] != state_events.projection_root(current):
        raise legacy.StateError(
            "task no-run closeout replay backfill did not restore StateStore projection"
        )


def _backfill_replayed_task_projection(
    registry: Any,
    connection: Any,
    store: StateStore,
    *,
    task_id: str,
    reviewer: str,
    expected_preview_sha256: str,
) -> bool:
    rows = _projection_event_rows(connection)
    base_rows, _task_spec_rows = task_specs.split_event_rows(rows)
    try:
        current = state_events.current_projection(connection)
        replayed = state_events.replay(base_rows)["projection"]
    except state_events.StateEventError as exc:
        if str(exc) != "projection replay root digest mismatch":
            raise legacy.StateError(str(exc)) from exc
        try:
            current = state_events.current_projection(connection)
            assessment = state_events.projection_repair_candidate(base_rows, current)
        except state_events.StateEventError as repair_exc:
            raise legacy.StateError(str(repair_exc)) from repair_exc
        diff = assessment["candidate"]["diff"]
        if task_id not in diff["tasks"]:
            return False
        _historical_no_run_task_projections(registry, connection, diff)
        _append_historical_no_run_projection_repair(
            connection,
            store,
            assessment=assessment,
            task_id=task_id,
            reviewer=reviewer,
            expected_preview_sha256=expected_preview_sha256,
        )
    else:
        try:
            diff = state_events.projection_diff(replayed, current)
        except state_events.StateEventError as exc:
            raise legacy.StateError(str(exc)) from exc
        if task_id not in diff["tasks"]:
            return False
        task_projections = _historical_no_run_task_projections(
            registry, connection, diff
        )
        _append_historical_no_run_projection_delta(
            connection,
            store,
            current=current,
            task_projections=task_projections,
        )
    _verify_replayed_projection_matches_current(connection)
    return True


def apply_task_no_run_closeout(
    registry: Any,
    store: StateStore,
    task_id: str,
    evidence_path: Path,
    *,
    reviewer: str,
    expected_preview_sha256: str,
    now: str | None = None,
    reuse: tuple[Path, ...] = (),
) -> dict[str, Any]:
    reviewer_value = _reviewer(reviewer)
    if len(expected_preview_sha256) != 64 or any(
        char not in "0123456789abcdef" for char in expected_preview_sha256
    ):
        raise legacy.StateError("task no-run closeout expected preview sha256 is invalid")
    with store.connect() as connection:
        current = task_specs.get_current(connection, task_id)
    criteria = current["spec"].get("acceptance", []) if current else []
    observations = _observe_prs(criteria, now)
    with store.immediate() as connection:
        closed_at = _utc_now(now)
        preview = _preview_from_connection(
            registry,
            connection,
            task_id=task_id,
            evidence_path=evidence_path,
            reviewer=reviewer_value,
            now=closed_at, observations=observations, reuse=reuse,
        )
        if preview["preview_sha256"] != expected_preview_sha256:
            raise legacy.StateError("task no-run closeout preview changed before apply")
        replay = _validated_replay(preview, expected_preview_sha256)
        if replay is not None:
            _backfill_replayed_task_projection(
                registry,
                connection,
                store,
                task_id=task_id,
                reviewer=reviewer_value,
                expected_preview_sha256=expected_preview_sha256,
            )
            return replay
        current = task_specs.get_current(connection, task_id)
        if current is None:
            raise legacy.StateError("task no-run closeout TaskSpec disappeared before apply")
        if (
            current["revision"] != preview["task_spec_revision"]
            or current["spec_sha256"] != preview["task_spec_sha256"]
            or current["spec"].get("state") != "ready"
        ):
            raise legacy.StateError("task no-run closeout TaskSpec changed before apply")
        receipt, verification = _receipt(preview, reviewer=reviewer_value, closed_at=closed_at)
        mutated = copy.deepcopy(current["spec"])
        mutated["state"] = "verified"
        metadata = mutated.setdefault("metadata", {})
        metadata["verification"] = verification
        try:
            changed = task_specs.put(
                connection,
                mutated,
                idempotency_key=(f"task-no-run-closeout:{task_id}:{expected_preview_sha256}"),
                expected_revision=int(current["revision"]),
                source="task-no-run-closeout",
            )
        except task_specs.TaskSpecError as exc:
            raise legacy.StateError(str(exc)) from exc
        readback = task_specs.get_current(connection, task_id)
        if readback is None or readback["revision"] != changed["revision"]:
            raise legacy.StateError("task no-run closeout TaskSpec readback revision mismatch")
        if readback["spec"].get("state") != "verified":
            raise legacy.StateError("task no-run closeout TaskSpec readback is not verified")
        if readback["spec"].get("metadata", {}).get("verification") != verification:
            raise legacy.StateError("task no-run closeout verification readback mismatch")
        connection.execute(
            """
            INSERT INTO task_status(
                task_id,task_sha256,plan_sha256,state,receipt_sha256,updated_at
            ) VALUES(?,?,?,'verified',?,?)
            """,
            (
                task_id,
                preview["task_sha256"],
                preview["plan_sha256"],
                verification["receipt_sha256"],
                closed_at,
            ),
        )
        status_readback = connection.execute(
            "SELECT task_sha256,plan_sha256,state,receipt_sha256 FROM task_status WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if (
            status_readback is None
            or status_readback["task_sha256"] != preview["task_sha256"]
            or status_readback["plan_sha256"] != preview["plan_sha256"]
            or status_readback["state"] != "verified"
            or status_readback["receipt_sha256"] != verification["receipt_sha256"]
        ):
            raise legacy.StateError("task no-run closeout task_status readback mismatch")
        store.append_task_projection_delta(
            connection,
            trigger="task-no-run-closeout",
            task_id=task_id,
        )
    effective, _, _ = authoritative_task_registry(registry, store)
    stamp = verification_stamp(effective, store, task_id)
    if (
        stamp.get("task_sha256") != preview["task_sha256"]
        or stamp.get("plan_sha256") != preview["plan_sha256"]
        or stamp.get("receipt_sha256") != verification["receipt_sha256"]
    ):
        raise legacy.StateError("task no-run closeout consumer verification readback mismatch")
    return {
        **receipt,
        "receipt_sha256": verification["receipt_sha256"],
        "idempotent": False,
        "resulting_task_spec_revision": changed["revision"],
        "resulting_task_spec_sha256": changed["spec_sha256"],
        "verification": verification,
        "verification_stamp": stamp,
    }
