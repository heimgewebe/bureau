from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from bureau import legacy, runtime_refresh, state_events
from bureau.acceptance import (
    EVIDENCE_KIND,
    PASSED,
    AcceptanceContractError,
    _now,
    criterion_contract,
    evaluate_acceptance,
    evaluate_criterion,
    validate_acceptance_contract,
)
from bureau.v2 import (
    ORPHANED_STALE_WORKER_ERROR,
    PR_VERIFICATION_SYSTEM,
    TERMINAL_STATES,
    OpenPullRequestObservationError,
    RunStateConflict,
    StateStore,
    _complete_run_after_typed_evaluation,
    _load_validated_stored_receipt,
    _merged_pr_publication_matches,
    _observe_bound_run_pr,
    grabowski_execution_pending,
    pr_handoff_release_confirmed,
    pr_head_successor,
    reconcile_pr_handoff_release,
    record_verification_producer_activity,
    verification_producers,
)

ACTIVE_CLOSEOUT_STATES = {"assigned", "running", "verifying"}
TERMINAL_RUN_STATES = set(TERMINAL_STATES)
EVIDENCE_BUNDLE_KIND = "bureau.acceptance_evidence_bundle"
EVIDENCE_DIRECTORY = "acceptance-evidence"
EVIDENCE_QUARANTINE_DIRECTORY = "acceptance-evidence-quarantine"
MAX_EVIDENCE_BUNDLE_BYTES = 1_048_576
INVALID_ACCEPTANCE_DIAGNOSTIC_KIND = "bureau.invalid_acceptance_contract_diagnostic"
MAX_MANUAL_REVIEWER_LENGTH = 200
MAX_MANUAL_AUTHENTICATION_EVENTS_PER_RUN = 1000

Completion = Callable[[Any, StateStore, str, dict[str, Any]], dict[str, Any]]
EvidenceProvider = Callable[[dict[str, Any], dict[str, Any]], Mapping[str, Any]]
AuthenticationRecords = Mapping[str, Mapping[str, Any]]
AuthenticationProvider = Callable[
    [dict[str, Any], dict[str, Any], Mapping[str, Any]], AuthenticationRecords
]
GitHubReader = Callable[[list[str]], Any]
PRODUCTION_AUTHENTICATION_ADAPTERS = {
    "code_merged": "runtime_refresh.gh_json",
    "required_ci_green": "runtime_refresh.gh_json",
}


class EvidenceAdapterUnavailable(RuntimeError):
    """A primary evidence adapter could not produce an authoritative observation."""

    def __init__(
        self,
        *,
        authority: str,
        adapter: str,
        target: Mapping[str, Any],
        detail: str,
    ) -> None:
        super().__init__(detail)
        self.authority = authority
        self.adapter = adapter
        self.target = dict(target)
        self.detail = detail

    def payload(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "kind": "bureau.evidence_adapter_unavailable",
            "authority": self.authority,
            "adapter": self.adapter,
            "target": self.target,
            "detail": self.detail,
            "does_not_establish": [
                "evidence-rejection",
                "evidence-authenticity",
                "task-completion",
            ],
        }


def _load_envelope(
    store: StateStore, run_id: str, expected_sha256: str | None
) -> dict[str, Any]:
    path = store.envelope_path(run_id)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"run envelope is unreadable: {type(exc).__name__}: {exc}") from exc
    if not isinstance(value, dict) or value.get("run_id") != run_id:
        raise ValueError("run envelope does not match run id")
    task = value.get("task")
    if not isinstance(task, dict) or task.get("id") != value.get("task_id"):
        raise ValueError("run envelope task binding is invalid")
    if not isinstance(expected_sha256, str) or legacy.sha256_json(value) != expected_sha256:
        raise ValueError("run envelope integrity mismatch")
    return value


def _invalid_acceptance_observation(
    run: Mapping[str, Any],
    task: Mapping[str, Any],
    error: AcceptanceContractError,
) -> dict[str, Any]:
    repair_action = (
        "Register a new TaskSpec revision with non-empty executable typed acceptance, "
        "then explicitly disposition this legacy run through the normal run lifecycle "
        "and create a new revision-bound run; do not edit the active envelope or treat "
        "this diagnostic as terminal evidence."
    )
    diagnostic: dict[str, Any] = {
        "schema_version": 1,
        "kind": INVALID_ACCEPTANCE_DIAGNOSTIC_KIND,
        "task_id": str(run.get("task_id") or task.get("id") or ""),
        "run_id": str(run.get("run_id") or ""),
        "task_sha256": run.get("task_sha256"),
        "plan_sha256": run.get("plan_sha256"),
        "diagnostics": error.diagnostics,
        "repair_action": repair_action,
        "does_not_establish": [
            "task-completion",
            "terminal-run-state",
            "permission-to-edit-active-envelope",
        ],
    }
    diagnostic["fingerprint"] = legacy.sha256_json(diagnostic)
    return {
        "schema_version": 1,
        "kind": "bureau.closeout_observation",
        "run_id": run.get("run_id"),
        "task_id": run.get("task_id"),
        "state": "open",
        "reason": "invalid-acceptance-contract",
        "diagnostic": diagnostic,
        "mutated": False,
    }


def _bind_run_pr(criteria, publication):
    """Resolve a copy only from the released run's exact primary publication."""
    bound = []
    for criterion in criteria:
        config = criterion["verifier_config"]
        if (
            config["repository"] != publication["repository"]
            or config["base_ref"] != publication["base_ref"]
        ):
            raise legacy.StateError("run PR differs from frozen repository or base")
        target = {key: value for key, value in config.items() if key != "binding"}
        # A journaled head successor names the head that was actually merged.
        head_sha = publication.get("merged_head_sha") or publication["head_sha"]
        target.update(pull_request=publication["pull_request"], head_sha=head_sha)
        bound.append({**criterion, "verifier_config": target})
    return bound


def evaluate_run(
    store: StateStore,
    run_id: str,
    evidence: Mapping[str, Any],
    *,
    now: str | None = None,
    authenticated_criterion_ids: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    run = store.run(run_id)
    if run.get("state") in TERMINAL_RUN_STATES:
        return {
            "schema_version": 1,
            "kind": "bureau.closeout_observation",
            "run_id": run_id,
            "task_id": run.get("task_id"),
            "state": "already_terminal",
            "mutated": False,
            "receipt": store.receipt(run_id),
        }
    if run.get("state") not in ACTIVE_CLOSEOUT_STATES:
        return {
            "schema_version": 1,
            "kind": "bureau.closeout_observation",
            "run_id": run_id,
            "task_id": run.get("task_id"),
            "state": "open",
            "reason": f"run-state-not-closeout-eligible:{run.get('state')}",
            "mutated": False,
        }
    try:
        envelope = _load_envelope(store, run_id, run.get("envelope_sha256"))
    except ValueError as exc:
        return {
            "schema_version": 1,
            "kind": "bureau.closeout_observation",
            "run_id": run_id,
            "task_id": run.get("task_id"),
            "state": "open",
            "reason": "envelope-unreadable",
            "detail": str(exc),
            "mutated": False,
        }
    task = envelope["task"]
    try:
        validate_acceptance_contract(task)
    except AcceptanceContractError as exc:
        return _invalid_acceptance_observation(run, task, exc)
    criteria = task.get("acceptance")
    if not isinstance(criteria, list):
        criteria = []
    late = [c for c in criteria if c["verifier_config"].get("binding") == "run_pr"]
    publication = None
    generated = {}
    if late:
        pending = {
            "schema_version": 1, "kind": "bureau.closeout_observation",
            "run_id": run_id, "task_id": run["task_id"], "state": "open", "mutated": False,
        }
        if any(c["id"] in evidence for c in late):
            return {**pending, "reason": "run-pr-caller-evidence-forbidden"}
        if run.get("state") != "verifying" or run.get("external_system") != PR_VERIFICATION_SYSTEM:
            return {**pending, "reason": "native-pr-handoff-required"}
        # No recurring GitHub reads while unrelated evidence is outstanding.
        other = {c["id"] for c in criteria if c not in late}
        if other - set(authenticated_criterion_ids or ()) or other - set(evidence):
            return {**pending, "reason": "other-acceptance-evidence-pending"}
        try:
            if not pr_handoff_release_confirmed(store, run):
                return {**pending, "reason": "pr-verification-owner-release-pending"}
            successor_head = pr_head_successor(store, run)
            publication = _observe_bound_run_pr(run, successor_head=successor_head)
            if not _merged_pr_publication_matches(
                run, publication, successor_head=successor_head
            ):
                return {**pending, "reason": "pr-verification-merge-pending"}
            bound = _bind_run_pr(late, publication)
            observations = observe_prs(bound, _now(now).isoformat().replace("+00:00", "Z"))
            detail, _ = observations[publication["repository"], publication["pull_request"]]
            merge = detail.get("mergeCommit")
            if (
                detail.get("state") != "MERGED" or not detail.get("mergedAt")
                or not isinstance(merge, Mapping)
                or merge.get("oid") != publication["merge_commit_sha"]
            ):
                return {**pending, "reason": "pr-verification-merge-drift"}
            generated, bindings = github_acceptance(
                bound, observations, run["task_sha256"], run["plan_sha256"]
            )
        except (legacy.StateError, OpenPullRequestObservationError) as exc:
            return {
                **pending, "reason": "pr-verification-observation-unavailable", "detail": str(exc)
            }
        resolved = {c["id"]: c for c in bound}
        criteria = [resolved.get(c["id"], c) for c in criteria]
        evidence = {**evidence, **generated}
        authenticated_criterion_ids = set(authenticated_criterion_ids or ()) | set(bindings)
    evaluation = evaluate_acceptance(
        criteria,
        evidence,
        task_id=str(run["task_id"]),
        run_id=run_id,
        task_sha256=str(run["task_sha256"]),
        plan_sha256=run.get("plan_sha256"),
        now=now,
        authenticated_criterion_ids=authenticated_criterion_ids,
    )
    result = {
        "schema_version": 1,
        "kind": "bureau.closeout_observation",
        "run_id": run_id,
        "task_id": run.get("task_id"),
        "state": "ready_to_terminalize" if evaluation["state"] == PASSED else "open",
        "mutated": False,
        "evaluation": evaluation,
    }
    if publication is not None:
        if result["state"] == "ready_to_terminalize":
            result["pr_publication"] = publication
            result["run_pr_evidence"] = {
                key: {**item, "_source_authentication": bindings[key]}
                for key, item in generated.items()
            }
        return result
    # Reuse the primary publication observer only when acceptance would
    # otherwise allow completion. A passing functional criterion is not a
    # substitute for observing the exact published PR's real merge.
    if result["state"] == "ready_to_terminalize" and (
        run.get("external_system") == PR_VERIFICATION_SYSTEM
    ):
        try:
            if not pr_handoff_release_confirmed(store, run):
                result.update(state="open", reason="pr-verification-owner-release-pending")
                return result
            publication = _observe_bound_run_pr(
                run, successor_head=pr_head_successor(store, run)
            )
        except (legacy.StateError, OpenPullRequestObservationError) as exc:
            result.update(state="open", reason="pr-verification-observation-unavailable",
                          detail=str(exc))
        else:
            result["pr_publication"] = publication
            if publication["publication_state"] != "merged":
                result.update(state="open", reason="pr-verification-merge-pending")
    return result


def reconcile_run(
    registry: Any,
    store: StateStore,
    run_id: str,
    evidence: Mapping[str, Any],
    *,
    now: str | None = None,
    completion: Completion = _complete_run_after_typed_evaluation,
    authenticated_criterion_ids: set[str] | frozenset[str] | None = None,
    authentication_records: AuthenticationRecords | None = None,
) -> dict[str, Any]:
    observed = evaluate_run(
        store,
        run_id,
        evidence,
        now=now,
        authenticated_criterion_ids=authenticated_criterion_ids,
    )
    if observed["state"] != "ready_to_terminalize":
        return observed
    evaluation = observed.get("evaluation")
    if not isinstance(evaluation, dict) or evaluation.get("automatic_terminalization") is not True:
        return observed

    # The typed evaluator is deliberately not a second writer. It authorizes
    # exactly one call into the existing CAS/idempotent closeout path. That path
    # re-reads the authoritative TaskSpec/plan baseline before mutating state.
    completion_evidence: dict[str, Any] = {}
    authentication_records = authentication_records or {}
    for criterion_id, item in evidence.items():
        if isinstance(item, Mapping):
            copied = dict(item)
            authentication = authentication_records.get(str(criterion_id))
            if isinstance(authentication, Mapping):
                copied["_source_authentication"] = dict(authentication)
            completion_evidence[str(criterion_id)] = copied
        else:
            completion_evidence[str(criterion_id)] = item
    completion_evidence.update(observed.pop("run_pr_evidence", {}))
    if "pr_publication" in observed:
        completed = completion(
            registry, store, run_id, completion_evidence,
            pr_publication=observed["pr_publication"],
        )
    else:
        completed = completion(registry, store, run_id, completion_evidence)
    return {
        **observed,
        "state": "terminalized",
        "mutated": not bool(completed.get("idempotent")),
        "completion": completed,
    }


def reconcile_runs(
    registry: Any,
    store: StateStore,
    evidence_provider: EvidenceProvider,
    *,
    run_ids: list[str] | None = None,
    now: str | None = None,
    completion: Completion = _complete_run_after_typed_evaluation,
    authentication_provider: AuthenticationProvider | None = None,
) -> dict[str, Any]:
    if run_ids is None:
        run_ids = [
            str(run["run_id"])
            for run in store.list_runs()
            if run.get("state") in ACTIVE_CLOSEOUT_STATES
        ]
    observations: list[dict[str, Any]] = []
    for run_id in run_ids:
        run = store.run(run_id)
        if run.get("state") in ACTIVE_CLOSEOUT_STATES and grabowski_execution_pending(run):
            observations.append({
                "schema_version": 1,
                "kind": "bureau.closeout_observation",
                "run_id": run_id,
                "task_id": run.get("task_id"),
                "state": "open",
                "reason": "grabowski-execution-pending",
                "external_state": run.get("external_state"),
                "mutated": False,
            })
            continue
        try:
            envelope = _load_envelope(store, run_id, run.get("envelope_sha256"))
            task = envelope.get("task")
            if not isinstance(task, Mapping):
                raise ValueError("run envelope task is not an object")
            try:
                validate_acceptance_contract(task)
            except AcceptanceContractError as exc:
                observations.append(_invalid_acceptance_observation(run, task, exc))
                continue
            evidence = evidence_provider(run, envelope)
        except Exception as exc:  # source outages are unknown, never success/failure
            observations.append(
                {
                    "schema_version": 1,
                    "kind": "bureau.closeout_observation",
                    "run_id": run_id,
                    "task_id": run.get("task_id"),
                    "state": "open",
                    "reason": "evidence-provider-unavailable",
                    "detail": f"{type(exc).__name__}: {exc}",
                    "mutated": False,
                }
            )
            continue
        if not isinstance(evidence, Mapping):
            observations.append(
                {
                    "schema_version": 1,
                    "kind": "bureau.closeout_observation",
                    "run_id": run_id,
                    "task_id": run.get("task_id"),
                    "state": "open",
                    "reason": "evidence-provider-returned-non-object",
                    "mutated": False,
                }
            )
            continue
        authentication_records: AuthenticationRecords = {}
        if authentication_provider is not None:
            try:
                authentication_records = authentication_provider(run, envelope, evidence)
            except EvidenceAdapterUnavailable as exc:
                observations.append(
                    {
                        "schema_version": 1,
                        "kind": "bureau.closeout_observation",
                        "run_id": run_id,
                        "task_id": run.get("task_id"),
                        "state": "open",
                        "reason": "evidence-adapter-unavailable",
                        "adapter": exc.payload(),
                        "mutated": False,
                    }
                )
                continue
            except Exception as exc:
                observations.append(
                    {
                        "schema_version": 1,
                        "kind": "bureau.closeout_observation",
                        "run_id": run_id,
                        "task_id": run.get("task_id"),
                        "state": "open",
                        "reason": "evidence-authentication-provider-unavailable",
                        "detail": f"{type(exc).__name__}: {exc}",
                        "mutated": False,
                    }
                )
                continue
        authenticated_ids = frozenset(authentication_records)
        try:
            observation = reconcile_run(
                registry,
                store,
                run_id,
                evidence,
                now=now,
                completion=completion,
                authenticated_criterion_ids=authenticated_ids,
                authentication_records=authentication_records,
            )
        except RunStateConflict as exc:
            observations.append(
                {
                    "schema_version": 1,
                    "kind": "bureau.closeout_observation",
                    "run_id": run_id,
                    "task_id": run.get("task_id"),
                    "state": "open",
                    "reason": "completion-conflict",
                    "conflict": exc.payload(),
                    "mutated": False,
                }
            )
            continue
        observations.append(observation)
    terminalized = sum(item.get("state") == "terminalized" for item in observations)
    return {
        "schema_version": 1,
        "kind": "bureau.closeout_reconcile",
        "observed_run_count": len(observations),
        "terminalized_count": terminalized,
        "open_count": sum(item.get("state") == "open" for item in observations),
        "observations": observations,
        "does_not_establish": [
            "evidence-source-availability",
            "merge-authority",
            "deployment-authority",
        ],
    }


def _evidence_directory(store: StateStore) -> Any | None:
    root = store.state_root / EVIDENCE_DIRECTORY
    try:
        metadata = root.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise ValueError("acceptance evidence root must be a real non-symlink directory")
    return root


def _evidence_bundle_path(store: StateStore, run_id: str) -> Any | None:
    root = _evidence_directory(store)
    if root is None:
        return None
    return root / f"{run_id}.json"


def _sha256_json(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _sync_directory(path: Any) -> None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _evidence_quarantine_binding(store: StateStore) -> dict[str, Any]:
    state_root = store.state_root.resolve()
    database = store.path.resolve()
    metadata = state_root.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise ValueError("Bureau state root must be a real directory")
    return {
        "schema_version": 1,
        "kind": "bureau.acceptance_evidence_quarantine_binding",
        "state_root": str(state_root),
        "state_database": str(database),
        "state_root_device": metadata.st_dev,
        "state_root_inode": metadata.st_ino,
    }


def _evidence_quarantine_container(store: StateStore) -> Any:
    container = store.state_root / "receipts"
    metadata = container.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise ValueError(
            "acceptance evidence quarantine container must be a real directory"
        )
    if stat.S_IMODE(metadata.st_mode) & 0o077:
        raise ValueError("acceptance evidence quarantine container must be private")
    return container


def _evidence_quarantine_path(store: StateStore) -> Any:
    binding = _evidence_quarantine_binding(store)
    binding_key = _sha256_json(binding)[:24]
    return _evidence_quarantine_container(store) / (
        f".acceptance-evidence-quarantine-{binding_key}"
    )


def _evidence_quarantine_binding_path(store: StateStore) -> Any:
    root = _evidence_quarantine_path(store)
    return root.with_name(root.name + ".binding.json")


def _read_private_json(path: Any, *, maximum_bytes: int = 16_384) -> Mapping[str, Any]:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor = os.open(path, flags)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("private JSON artifact must be a regular file")
        if metadata.st_size > maximum_bytes:
            raise ValueError("private JSON artifact exceeds size limit")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            payload = handle.read(maximum_bytes + 1)
    finally:
        os.close(descriptor)
    if len(payload) > maximum_bytes:
        raise ValueError("private JSON artifact exceeds size limit")
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("private JSON artifact is unreadable") from exc
    if not isinstance(value, Mapping):
        raise ValueError("private JSON artifact must be an object")
    return value


def _write_private_json(path: Any, value: Mapping[str, Any]) -> None:
    payload = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode(
        "utf-8"
    )
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor = os.open(path, flags, 0o600)
    try:
        view = memoryview(payload)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("short private JSON write")
            view = view[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _evidence_quarantine_directory(store: StateStore, *, create: bool = True) -> Any | None:
    root = _evidence_quarantine_path(store)
    binding = _evidence_quarantine_binding(store)
    binding_path = _evidence_quarantine_binding_path(store)

    root_exists = root.exists() or root.is_symlink()
    try:
        observed_binding = _read_private_json(binding_path)
    except FileNotFoundError:
        if root_exists:
            raise ValueError("acceptance evidence quarantine binding is missing") from None
        if not create:
            return None
        _write_private_json_atomic(
            binding_path,
            binding,
            temporary_prefix=".acceptance-evidence-binding-",
        )
    else:
        if dict(observed_binding) != binding:
            raise ValueError("acceptance evidence quarantine binding mismatch")

    try:
        metadata = root.lstat()
    except FileNotFoundError:
        if not create:
            return None
        root.mkdir(mode=0o700)
        _sync_directory(root.parent)
        metadata = root.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise ValueError(
            "acceptance evidence quarantine root must be a real non-symlink directory"
        )
    if stat.S_IMODE(metadata.st_mode) & 0o077:
        raise ValueError("acceptance evidence quarantine root must be private")
    return root


def _read_unknown_run_evidence_entry(
    entry: Any, *, label: str = "unknown-run acceptance evidence",
) -> tuple[bytes, Mapping[str, Any], str, tuple[int, int, int]]:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        descriptor = os.open(entry, flags)
    except OSError as exc:
        raise ValueError(
            f"{label} is unreadable: {type(exc).__name__}: {exc}"
        ) from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(
                f"{label} must be a regular non-symlink file"
            )
        if metadata.st_size > MAX_EVIDENCE_BUNDLE_BYTES:
            raise ValueError(f"{label} exceeds size limit")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            payload = handle.read(MAX_EVIDENCE_BUNDLE_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(payload) > MAX_EVIDENCE_BUNDLE_BYTES:
        raise ValueError(f"{label} exceeds size limit")
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"{label} is unreadable: {type(exc).__name__}: {exc}"
        ) from exc
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a JSON object")
    identity = (metadata.st_dev, metadata.st_ino, metadata.st_nlink)
    return payload, value, hashlib.sha256(payload).hexdigest(), identity


def read_manual_progress_item(path: Any) -> Mapping[str, Any]:
    """Bounded regular-file read using the existing evidence reader."""
    try:
        _, value, _, _ = _read_unknown_run_evidence_entry(
            path, label="manual progress evidence"
        )
    except (OSError, ValueError) as exc:
        raise legacy.StateError(str(exc)) from exc
    return value


def _quarantine_transaction_manifest(
    store: StateStore,
    entry: Any,
    run_id: str,
    source_sha256: str,
    source_identity: tuple[int, int, int],
) -> dict[str, Any]:
    binding = _evidence_quarantine_binding(store)
    return {
        "schema_version": 1,
        "kind": "bureau.acceptance_evidence_quarantine_transaction",
        "binding_sha256": _sha256_json(binding),
        "source_name": entry.name,
        "run_id": run_id,
        "source_sha256": source_sha256,
        "source_device": source_identity[0],
        "source_inode": source_identity[1],
    }


def _validate_quarantine_transaction_manifest(
    store: StateStore, value: Mapping[str, Any]
) -> dict[str, Any]:
    binding = _evidence_quarantine_binding(store)
    expected_binding_sha256 = _sha256_json(binding)
    checks = [
        value.get("schema_version") == 1,
        value.get("kind") == "bureau.acceptance_evidence_quarantine_transaction",
        value.get("binding_sha256") == expected_binding_sha256,
        isinstance(value.get("source_name"), str),
        isinstance(value.get("run_id"), str),
        isinstance(value.get("source_sha256"), str)
        and len(str(value.get("source_sha256"))) == 64,
        type(value.get("source_device")) is int,
        type(value.get("source_inode")) is int,
    ]
    if not all(checks):
        raise ValueError("acceptance evidence quarantine transaction manifest is invalid")
    source_name = str(value["source_name"])
    if Path(source_name).name != source_name or not source_name:
        raise ValueError("acceptance evidence quarantine source name is invalid")
    return dict(value)


def _create_quarantine_transaction(
    store: StateStore,
    root: Any,
    entry: Any,
    run_id: str,
    source_sha256: str,
    source_identity: tuple[int, int, int],
) -> tuple[Any, dict[str, Any]]:
    transaction = Path(tempfile.mkdtemp(prefix=".pending-", dir=root))
    os.chmod(transaction, 0o700)
    manifest = _quarantine_transaction_manifest(
        store, entry, run_id, source_sha256, source_identity
    )
    temporary_manifest = transaction / ".manifest.tmp"
    final_manifest = transaction / "manifest.json"
    _write_private_json(temporary_manifest, manifest)
    os.replace(temporary_manifest, final_manifest)
    _sync_directory(transaction)
    _sync_directory(root)
    return transaction, manifest


def _replace_quarantine_transaction_manifest(
    transaction: Any, manifest: Mapping[str, Any]
) -> None:
    payload = (
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".manifest-rebind-", suffix=".tmp", dir=transaction
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        view = memoryview(payload)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("short quarantine manifest rebind write")
            view = view[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, transaction / "manifest.json")
    _sync_directory(transaction)
    for stale in transaction.glob(".manifest-rebind-*.tmp"):
        with suppress(OSError):
            stale.unlink()
    _sync_directory(transaction)


def _rebind_quarantine_transaction_to_payload(
    store: StateStore,
    transaction: Any,
    source_path: Any,
    run_id: str,
    payload_sha256: str,
    payload_identity: tuple[int, int, int],
) -> dict[str, Any]:
    manifest = _quarantine_transaction_manifest(
        store, source_path, run_id, payload_sha256, payload_identity
    )
    _replace_quarantine_transaction_manifest(transaction, manifest)
    return manifest


def _freeze_quarantine_payload(
    transaction: Any, payload: bytes
) -> tuple[int, int, int]:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".payload-freeze-", suffix=".tmp", dir=transaction
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        view = memoryview(payload)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("short quarantine payload freeze write")
            view = view[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, transaction / "payload.json")
    _sync_directory(transaction)
    for stale in transaction.glob(".payload-freeze-*.tmp"):
        with suppress(OSError):
            stale.unlink()
    frozen, _, _, frozen_identity = _read_unknown_run_evidence_entry(
        transaction / "payload.json"
    )
    if frozen != payload or frozen_identity[2] != 1:
        raise ValueError("acceptance evidence quarantine payload freeze mismatch")
    _sync_directory(transaction)
    return frozen_identity


def _finalize_preserved_quarantine_transaction(root: Any, transaction: Any) -> Any:
    transaction_id = transaction.name.removeprefix(".pending-")
    destination = root / f"preserved-{transaction_id}"
    if destination.exists():
        raise ValueError("acceptance evidence preservation destination already exists")
    os.rename(transaction, destination)
    _sync_directory(root)
    return destination / "payload.json"


def _write_private_json_atomic(
    path: Any, value: Mapping[str, Any], *, temporary_prefix: str
) -> None:
    payload = (
        json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    if not temporary_prefix or "/" in temporary_prefix:
        raise ValueError("private JSON temporary prefix must be a simple name prefix")
    parent = Path(path).parent
    parent_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    parent_descriptor = os.open(parent, parent_flags)
    temporary_name: str | None = None
    try:
        opened_parent = os.fstat(parent_descriptor)
        linked_parent = parent.lstat()
        if (
            not stat.S_ISDIR(opened_parent.st_mode)
            or stat.S_ISLNK(linked_parent.st_mode)
            or opened_parent.st_dev != linked_parent.st_dev
            or opened_parent.st_ino != linked_parent.st_ino
        ):
            raise ValueError("private JSON parent directory identity is unsafe")
        # Serialize publishers per directory. The kernel releases this lock on
        # process exit, so a crash cannot strand a lock or let one writer clean
        # another writer's in-flight temporary file.
        fcntl.flock(parent_descriptor, fcntl.LOCK_EX)
        file_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        descriptor = -1
        for _ in range(32):
            candidate = f"{temporary_prefix}{secrets.token_hex(16)}.tmp"
            try:
                descriptor = os.open(
                    candidate, file_flags, 0o600, dir_fd=parent_descriptor
                )
                temporary_name = candidate
                break
            except FileExistsError:
                continue
        if descriptor < 0 or temporary_name is None:
            raise FileExistsError("unable to allocate private JSON temporary file")
        try:
            os.fchmod(descriptor, 0o600)
            view = memoryview(payload)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("short private JSON atomic write")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(
            temporary_name,
            Path(path).name,
            src_dir_fd=parent_descriptor,
            dst_dir_fd=parent_descriptor,
        )
        temporary_name = None
        os.fsync(parent_descriptor)
        for stale_name in os.listdir(parent_descriptor):
            if stale_name.startswith(temporary_prefix) and stale_name.endswith(".tmp"):
                with suppress(OSError):
                    os.unlink(stale_name, dir_fd=parent_descriptor)
        os.fsync(parent_descriptor)
    finally:
        if temporary_name is not None:
            with suppress(OSError):
                os.unlink(temporary_name, dir_fd=parent_descriptor)
        os.close(parent_descriptor)


def _preserve_unreadable_quarantine_transaction(
    root: Any,
    transaction: Any,
    *,
    reason: str,
    replace_existing_receipt: bool = False,
) -> Any:
    payload_path = transaction / "payload.json"
    metadata = payload_path.lstat()
    preservation = {
        "schema_version": 1,
        "kind": "bureau.acceptance_evidence_quarantine_preservation",
        "reason": reason,
        "planned_manifest_only": True,
        "payload_device": metadata.st_dev,
        "payload_inode": metadata.st_ino,
        "payload_mode": oct(stat.S_IMODE(metadata.st_mode)),
        "payload_size": metadata.st_size,
        "payload_nlink": metadata.st_nlink,
        "payload_type": (
            "regular"
            if stat.S_ISREG(metadata.st_mode)
            else "symlink"
            if stat.S_ISLNK(metadata.st_mode)
            else "directory"
            if stat.S_ISDIR(metadata.st_mode)
            else "other"
        ),
        "does_not_establish": [
            "payload-content-digest",
            "payload-json-validity",
            "payload-immutability-through-external-links-or-open-descriptors",
        ],
    }
    preservation_path = transaction / "preservation.json"
    if replace_existing_receipt or not preservation_path.exists():
        _write_private_json_atomic(
            preservation_path,
            preservation,
            temporary_prefix=".preservation-",
        )
    _sync_directory(transaction)
    return _finalize_preserved_quarantine_transaction(root, transaction)


def _validate_quarantine_transaction_directory(transaction: Any) -> os.stat_result:
    metadata = transaction.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise ValueError("acceptance evidence quarantine transaction is not a real directory")
    if stat.S_IMODE(metadata.st_mode) & 0o077:
        raise ValueError("acceptance evidence quarantine transaction is not private")
    return metadata


def _read_quarantine_transaction_manifest(store: StateStore, transaction: Any) -> dict[str, Any]:
    _validate_quarantine_transaction_directory(transaction)
    return _validate_quarantine_transaction_manifest(
        store, _read_private_json(transaction / "manifest.json")
    )


def _final_quarantine_directory(
    root: Any, transaction: Any, manifest: Mapping[str, Any]
) -> Any:
    source_name_sha256 = hashlib.sha256(
        str(manifest["source_name"]).encode("utf-8")
    ).hexdigest()[:16]
    transaction_id = transaction.name.removeprefix(".pending-")
    return root / (
        f"item-{source_name_sha256}-{manifest['source_sha256']}-{transaction_id}"
    )


def _finalize_quarantine_transaction(
    store: StateStore,
    root: Any,
    transaction: Any,
    source_path: Any,
    run_id: str,
    manifest: Mapping[str, Any],
) -> tuple[Any, dict[str, Any]]:
    payload_path = transaction / "payload.json"
    payload, _, payload_sha256, _ = _read_unknown_run_evidence_entry(payload_path)
    if payload_sha256 != manifest["source_sha256"]:
        raise ValueError("acceptance evidence quarantine staged payload digest mismatch")
    frozen_identity = _freeze_quarantine_payload(transaction, payload)
    manifest = _rebind_quarantine_transaction_to_payload(
        store, transaction, source_path, run_id, payload_sha256, frozen_identity
    )
    destination = _final_quarantine_directory(root, transaction, manifest)
    if destination.exists():
        raise ValueError("acceptance evidence quarantine destination already exists")
    os.rename(transaction, destination)
    _sync_directory(root)
    return destination / "payload.json", manifest


def _restore_mismatched_quarantine_entry(
    transaction: Any, entry: Any, source_directory: Any
) -> bool:
    payload = transaction / "payload.json"
    try:
        os.link(payload, entry, follow_symlinks=False)
    except (FileExistsError, OSError):
        return False
    _sync_directory(source_directory)
    with suppress(OSError):
        payload.unlink()
        _sync_directory(transaction)
    return True


def _atomic_quarantine_move(source: Any, destination: Any) -> None:
    os.replace(source, destination)


def _cleanup_pre_move_transaction(transaction: Any) -> None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor = os.open(transaction, flags)
    try:
        opened = os.fstat(descriptor)
        linked = transaction.lstat()
        if (
            not stat.S_ISDIR(opened.st_mode)
            or stat.S_ISLNK(linked.st_mode)
            or opened.st_dev != linked.st_dev
            or opened.st_ino != linked.st_ino
            or stat.S_IMODE(opened.st_mode) & 0o077
        ):
            raise ValueError("pre-move quarantine transaction directory is unsafe")
        allowed = {"manifest.json", ".manifest.tmp"}
        entries = set(os.listdir(descriptor))
        if not entries <= allowed:
            raise ValueError("pre-move quarantine transaction contains unexpected artifacts")
        for name in sorted(entries):
            os.unlink(name, dir_fd=descriptor)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    linked_after = transaction.lstat()
    if (linked_after.st_dev, linked_after.st_ino) != (opened.st_dev, opened.st_ino):
        raise ValueError("pre-move quarantine transaction identity changed during cleanup")
    transaction.rmdir()


def _recover_quarantine_transactions(store: StateStore) -> dict[str, Any]:
    result: dict[str, Any] = {
        "recovered_count": 0,
        "recovered_entries": [],
        "abandoned_pre_move_count": 0,
        "errors": [],
    }
    root = _evidence_quarantine_directory(store, create=False)
    if root is None:
        return result
    # Recovery must not depend on the producer directory still existing. A
    # payload-bearing transaction already owns its staged bytes and can be
    # finalized from the durable manifest alone. The lexical source path is
    # needed only for name binding and the no-payload diagnostic below.
    source_root = store.state_root / EVIDENCE_DIRECTORY
    for transaction in sorted(root.iterdir(), key=lambda item: item.name):
        if not transaction.name.startswith(".pending-"):
            continue
        try:
            _validate_quarantine_transaction_directory(transaction)
            manifest_path = transaction / "manifest.json"
            payload = transaction / "payload.json"
            if not manifest_path.exists():
                if payload.exists():
                    raise ValueError(
                        "pending quarantine transaction has payload without manifest"
                    )
                _cleanup_pre_move_transaction(transaction)
                _sync_directory(root)
                result["abandoned_pre_move_count"] += 1
                continue
            manifest = _read_quarantine_transaction_manifest(store, transaction)
            source = source_root / str(manifest["source_name"])
            preservation_path = transaction / "preservation.json"
            if preservation_path.exists():
                try:
                    preservation = _read_private_json(preservation_path)
                except ValueError as preservation_exc:
                    actual = _preserve_unreadable_quarantine_transaction(
                        root,
                        transaction,
                        reason=(
                            "interrupted preservation receipt recovered: "
                            f"{type(preservation_exc).__name__}: {preservation_exc}"
                        ),
                        replace_existing_receipt=True,
                    )
                    result["recovered_count"] += 1
                    result["recovered_entries"].append(
                        {
                            "source_name": manifest["source_name"],
                            "source_sha256": None,
                            "reason": "unreadable-quarantine-payload-preserved",
                            "quarantine_path": str(actual),
                        }
                    )
                    continue
                if preservation.get("kind") != (
                    "bureau.acceptance_evidence_quarantine_preservation"
                ):
                    raise ValueError(
                        "pending quarantine preservation receipt kind mismatch"
                    )
                actual = _finalize_preserved_quarantine_transaction(root, transaction)
                result["recovered_count"] += 1
                result["recovered_entries"].append(
                    {
                        "source_name": manifest["source_name"],
                        "source_sha256": None,
                        "reason": "unreadable-quarantine-payload-preserved",
                        "quarantine_path": str(actual),
                    }
                )
                continue
            if payload.exists() or payload.is_symlink():
                try:
                    _, _, actual_sha256, actual_identity = (
                        _read_unknown_run_evidence_entry(payload)
                    )
                except Exception as payload_exc:
                    actual = _preserve_unreadable_quarantine_transaction(
                        root,
                        transaction,
                        reason=(
                            "interrupted unreadable staged payload: "
                            f"{type(payload_exc).__name__}: {payload_exc}"
                        ),
                    )
                    result["recovered_count"] += 1
                    result["recovered_entries"].append(
                        {
                            "source_name": manifest["source_name"],
                            "source_sha256": None,
                            "reason": "unreadable-quarantine-payload-preserved",
                            "quarantine_path": str(actual),
                        }
                    )
                    continue
                rebound = (
                    actual_sha256 != manifest["source_sha256"]
                    or actual_identity[:2]
                    != (manifest["source_device"], manifest["source_inode"])
                )
                if rebound:
                    manifest = _rebind_quarantine_transaction_to_payload(
                        store,
                        transaction,
                        source,
                        str(manifest["run_id"]),
                        actual_sha256,
                        actual_identity,
                    )
                actual, manifest = _finalize_quarantine_transaction(
                    store,
                    root,
                    transaction,
                    source,
                    str(manifest["run_id"]),
                    manifest,
                )
                result["recovered_count"] += 1
                result["recovered_entries"].append(
                    {
                        "source_name": manifest["source_name"],
                        "source_sha256": manifest["source_sha256"],
                        "reason": (
                            "mismatched-quarantine-payload-recovered"
                            if rebound
                            else "interrupted-quarantine-recovered"
                        ),
                        "quarantine_path": str(actual),
                    }
                )
                continue
            # A manifest-only transaction is safe to retire only while a source
            # entry still exists. If both source and staged payload are absent,
            # preserve the manifest: older fsync ordering could otherwise turn a
            # crash window into silent evidence loss.
            if source.exists() or source.is_symlink():
                _cleanup_pre_move_transaction(transaction)
                _sync_directory(root)
                result["abandoned_pre_move_count"] += 1
                continue
            raise ValueError(
                "manifest-only quarantine transaction has neither source nor staged payload; "
                "preserving transaction for diagnosis"
            )
        except Exception as exc:
            result["errors"].append(
                f"{transaction.name}: {type(exc).__name__}: {exc}"
            )
    return result


def _quarantine_unknown_run_evidence(
    store: StateStore, entry: Any, run_id: str
) -> dict[str, Any]:
    payload, _, source_sha256, source_identity = _read_unknown_run_evidence_entry(entry)
    root = _evidence_quarantine_directory(store)
    if root is None:
        raise ValueError("acceptance evidence quarantine root is unavailable")
    transaction, manifest = _create_quarantine_transaction(
        store, root, entry, run_id, source_sha256, source_identity
    )
    staged_payload = transaction / "payload.json"
    source_directory = entry.parent
    try:
        _atomic_quarantine_move(entry, staged_payload)
        # Persist the destination link before persisting source removal. Otherwise
        # a crash between the two directory fsyncs can lose both directory entries.
        _sync_directory(transaction)
        _sync_directory(source_directory)
    except Exception:
        with suppress(OSError):
            _cleanup_pre_move_transaction(transaction)
            _sync_directory(root)
        raise

    try:
        moved_payload, moved_value, moved_sha256, moved_identity = (
            _read_unknown_run_evidence_entry(staged_payload)
        )
    except Exception as exc:
        restored = _restore_mismatched_quarantine_entry(
            transaction, entry, source_directory
        )
        if restored:
            raise ValueError(
                "unknown-run acceptance evidence changed during quarantine (restored)"
            ) from exc
        preserved = _preserve_unreadable_quarantine_transaction(
            root,
            transaction,
            reason=f"unreadable staged payload: {type(exc).__name__}: {exc}",
        )
        raise ValueError(
            "unknown-run acceptance evidence changed during quarantine "
            f"(opaque-preserved-at:{preserved})"
        ) from exc

    race_resolution: str | None = None
    if (
        moved_identity[:2] != source_identity[:2]
        or moved_payload != payload
        or moved_sha256 != source_sha256
    ):
        restored = _restore_mismatched_quarantine_entry(
            transaction, entry, source_directory
        )
        if restored:
            raise ValueError(
                "unknown-run acceptance evidence changed during quarantine (restored)"
            )
        manifest = _rebind_quarantine_transaction_to_payload(
            store,
            transaction,
            entry,
            run_id,
            moved_sha256,
            moved_identity,
        )
        source_sha256 = moved_sha256
        race_resolution = "staged-payload-preserved"

    destination, manifest = _finalize_quarantine_transaction(
        store, root, transaction, entry, run_id, manifest
    )

    declared_run_id = moved_value.get("run_id")
    canonical_bundle = (
        moved_value.get("schema_version") == 1
        and moved_value.get("kind") == EVIDENCE_BUNDLE_KIND
        and isinstance(declared_run_id, str)
        and bool(declared_run_id)
    )
    result = {
        "run_id": run_id,
        "source_name": entry.name,
        "source_sha256": source_sha256,
        "reason": "unknown-run",
        "classification": (
            "unknown-run-bundle" if canonical_bundle else "unknown-run-json-residue"
        ),
        "declared_run_id": declared_run_id if isinstance(declared_run_id, str) else None,
        "quarantine_path": str(destination),
    }
    if race_resolution is not None:
        result["race_resolution"] = race_resolution
    return result


def retire_terminal_evidence_bundles(registry: Any, store: StateStore) -> dict[str, Any]:
    """Retire validated producer bundles once their run is terminal.

    Succeeded runs require a schema-, digest-, and run-bound durable receipt
    before the producer bundle is removed. Failed, cancelled, and ordinary
    orphaned runs are already terminal in the authoritative StateStore, so their
    producer bundles may be retired after the claim-bound envelope and bundle
    bindings validate. The canonical stale-worker orphan is preserved because
    the narrow historical runtime-closeout corridor still consumes that exact
    authenticated bundle. Failed and cancelled runs retain their producer bundle
    when the existing journal contains a manual attestation: its digest alone
    cannot reconstruct the authenticated source item. Retire those bundles only
    after a schema- and digest-validated successful run of the identical revision.
    Safely classifiable JSON entries whose filename names no authoritative run
    are moved to a content-addressed quarantine. Malformed, unsafe, and nonterminal
    entries remain preserved in place.
    """

    root = store.state_root / EVIDENCE_DIRECTORY
    result: dict[str, Any] = {
        "schema_version": 1,
        "kind": "bureau.acceptance_evidence_retirement",
        "directory": str(root),
        "retired_count": 0,
        "retired_run_ids": [],
        "quarantined_count": 0,
        "quarantined_entries": [],
        "recovered_quarantine_count": 0,
        "recovered_quarantine_entries": [],
        "abandoned_pre_move_count": 0,
        "quarantine_directory": None,
        "preserved_count": 0,
        "errors": [],
    }
    try:
        result["quarantine_directory"] = str(_evidence_quarantine_path(store))
        # Durable transactions are independent of the producer directory and
        # therefore recover before the active evidence root is inspected.
        recovery = _recover_quarantine_transactions(store)
        result["recovered_quarantine_count"] = recovery["recovered_count"]
        result["recovered_quarantine_entries"] = recovery["recovered_entries"]
        result["abandoned_pre_move_count"] = recovery["abandoned_pre_move_count"]
        result["errors"].extend(recovery["errors"])
        validated_root = _evidence_directory(store)
        if validated_root is None:
            return result
        entries = sorted(validated_root.iterdir(), key=lambda item: item.name)
    except (OSError, ValueError) as exc:
        result["errors"].append(f"{type(exc).__name__}: {exc}")
        return result

    for entry in entries:
        if entry.suffix != ".json":
            result["preserved_count"] += 1
            continue
        run_id = entry.stem
        try:
            run = store.run(run_id)
        except legacy.StateError as exc:
            if str(exc) != f"unknown run {run_id}":
                result["preserved_count"] += 1
                result["errors"].append(f"{run_id}: {type(exc).__name__}: {exc}")
                continue
            try:
                quarantine = _quarantine_unknown_run_evidence(store, entry, run_id)
            except Exception as quarantine_exc:
                result["preserved_count"] += 1
                result["errors"].append(
                    f"{run_id}: {type(quarantine_exc).__name__}: {quarantine_exc}"
                )
                continue
            result["quarantined_count"] += 1
            result["quarantined_entries"].append(quarantine)
            continue
        except Exception as exc:
            result["preserved_count"] += 1
            result["errors"].append(f"{run_id}: {type(exc).__name__}: {exc}")
            continue
        state = run.get("state")
        if state not in TERMINAL_RUN_STATES:
            result["preserved_count"] += 1
            continue
        try:
            envelope = _load_envelope(store, run_id, run.get("envelope_sha256"))
            load_state_evidence_bundle(store, run, envelope)
            if (
                state == "orphaned"
                and run.get("error") == ORPHANED_STALE_WORKER_ERROR
            ):
                result["preserved_count"] += 1
                continue
            if state == "succeeded":
                with store.connect() as connection:
                    receipt_row = connection.execute(
                        "SELECT receipt_json,receipt_sha256 FROM receipts WHERE run_id=?",
                        (run_id,),
                    ).fetchone()
                if receipt_row is None:
                    result["preserved_count"] += 1
                    continue
                receipt = _load_validated_stored_receipt(registry, run_id, receipt_row)
                for field in (
                    "task_id",
                    "task_sha256",
                    "plan_sha256",
                    "envelope_sha256",
                ):
                    if receipt.get(field) != run.get(field):
                        raise ValueError(f"stored receipt binding mismatch: {field}")
            elif state in {"failed", "cancelled"}:
                # The journal is the authority; the producer bundle supplies its
                # original bytes. Preserve conservatively even if a later read
                # discovers a mismatch. Never reconstruct evidence from a hash.
                with store.connect() as connection:
                    attested = connection.execute(
                        "SELECT 1 FROM events WHERE run_id=? AND event_type=? LIMIT 1",
                        (run_id, state_events.MANUAL_ACCEPTANCE_AUTHENTICATION_EVENT_TYPE),
                    ).fetchone()
                    successor = connection.execute(
                        "SELECT r.run_id, r.envelope_sha256, p.receipt_json, p.receipt_sha256 "
                        "FROM runs r JOIN receipts p ON p.run_id=r.run_id "
                        "WHERE r.task_id=? AND r.task_sha256=? AND r.plan_sha256=? "
                        "AND r.state='succeeded' ORDER BY r.created_at DESC LIMIT 1",
                        (run["task_id"], run["task_sha256"], run["plan_sha256"]),
                    ).fetchone() if attested is not None else None
                if attested is not None:
                    if successor is None:
                        result["preserved_count"] += 1
                        continue
                    receipt = _load_validated_stored_receipt(
                        registry, successor["run_id"], successor,
                    )
                    if any(receipt.get(field) != run.get(field) for field in (
                        "task_id", "task_sha256", "plan_sha256",
                    )) or receipt.get("envelope_sha256") != successor["envelope_sha256"]:
                        raise ValueError("successor receipt binding mismatch")
            entry.unlink()
        except Exception as exc:
            result["preserved_count"] += 1
            result["errors"].append(f"{run_id}: {type(exc).__name__}: {exc}")
            continue
        result["retired_count"] += 1
        result["retired_run_ids"].append(run_id)
    return result


def load_state_evidence_bundle(
    store: StateStore, run: Mapping[str, Any], envelope: Mapping[str, Any]
) -> Mapping[str, Any]:
    run_id = str(run["run_id"])
    path = _evidence_bundle_path(store, run_id)
    if path is None:
        return {}
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(metadata.st_mode) or path.is_symlink():
        raise ValueError("acceptance evidence bundle must be a regular non-symlink file")
    if metadata.st_size > MAX_EVIDENCE_BUNDLE_BYTES:
        raise ValueError("acceptance evidence bundle exceeds size limit")
    try:
        bundle = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"acceptance evidence bundle is unreadable: {type(exc).__name__}: {exc}"
        ) from exc
    if not isinstance(bundle, dict):
        raise ValueError("acceptance evidence bundle must be a JSON object")
    expected = {
        "schema_version": 1,
        "kind": EVIDENCE_BUNDLE_KIND,
        "run_id": run_id,
        "task_id": run.get("task_id"),
        "task_sha256": run.get("task_sha256"),
        "plan_sha256": run.get("plan_sha256"),
    }
    for key, value in expected.items():
        if bundle.get(key) != value:
            raise ValueError(f"acceptance evidence bundle binding mismatch: {key}")
    task = envelope.get("task")
    if not isinstance(task, Mapping) or task.get("id") != bundle.get("task_id"):
        raise ValueError("acceptance evidence bundle task does not match envelope")
    evidence = bundle.get("evidence")
    if not isinstance(evidence, Mapping):
        raise ValueError("acceptance evidence bundle evidence must be an object")
    return evidence


def _manual_authentication_record(row: Mapping[str, Any]) -> dict[str, Any]:
    try:
        payload = json.loads(str(row["payload_json"]))
        event_schema_version = int(row["event_schema_version"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("manual acceptance authentication event row is invalid") from exc
    if event_schema_version != state_events.EVENT_SCHEMA_VERSION:
        raise ValueError(
            "manual acceptance authentication event schema version is unsupported"
        )
    try:
        state_events.validate_event(
            str(row["event_type"]), payload, row["run_id"]
        )
    except state_events.StateEventError as exc:
        raise ValueError(f"manual acceptance authentication event is invalid: {exc}") from exc
    return {
        **payload,
        "journal": {
            "event_id": int(row["event_id"]),
            "event_type": str(row["event_type"]),
            "event_schema_version": event_schema_version,
            "created_at": str(row["created_at"]),
        },
    }


def _manual_authentication_payload(
    *,
    run: Mapping[str, Any],
    criterion_id: str,
    observation_scope: str,
    evidence_sha256: str,
    reviewer: str,
) -> dict[str, Any]:
    return {
        "schema_version": state_events.EVENT_SCHEMA_VERSION,
        "kind": state_events.MANUAL_ACCEPTANCE_AUTHENTICATION_KIND,
        "run_id": str(run["run_id"]),
        "task_id": str(run["task_id"]),
        "task_sha256": str(run["task_sha256"]),
        "plan_sha256": str(run["plan_sha256"]),
        "envelope_sha256": str(run["envelope_sha256"]),
        "criterion_id": criterion_id,
        "verifier": "manual_observation",
        "observation_scope": observation_scope,
        "evidence_sha256": evidence_sha256,
        "authority": "manual",
        "reviewer": reviewer,
        "observer": reviewer,
    }


def _manual_criterion(
    task: Mapping[str, Any], criterion_id: str
) -> tuple[Mapping[str, Any], str]:
    try:
        validate_acceptance_contract(task)
    except AcceptanceContractError as exc:
        raise legacy.StateError(
            f"run acceptance contract is invalid: {exc}"
        ) from exc
    criteria = task.get("acceptance")
    assert isinstance(criteria, list)
    criterion = next(
        (
            item
            for item in criteria
            if isinstance(item, Mapping) and item.get("id") == criterion_id
        ),
        None,
    )
    if criterion is None:
        raise legacy.StateError(
            f"unknown acceptance criterion {criterion_id!r} for run task"
        )
    contract = criterion_contract(criterion)
    assert contract is not None
    verifier = contract["verifier"]
    if verifier != "manual_observation":
        raise legacy.StateError(
            f"acceptance criterion {criterion_id!r} verifier mismatch: "
            f"expected 'manual_observation', observed {verifier!r}"
        )
    config = contract["verifier_config"]
    assert isinstance(config, Mapping)
    observation_scope = config["observation_scope"]
    assert isinstance(observation_scope, str)
    return criterion, observation_scope


def _validate_manual_evidence_item(
    item: Mapping[str, Any],
    *,
    run: Mapping[str, Any],
    criterion_id: str,
    observation_scope: str,
) -> None:
    if item.get("schema_version") != 1 or item.get("kind") != EVIDENCE_KIND:
        raise legacy.StateError(
            f"manual evidence item {criterion_id!r} schema/kind mismatch"
        )
    if item.get("criterion_id") != criterion_id:
        raise legacy.StateError(
            f"manual evidence item {criterion_id!r} criterion binding mismatch"
        )
    if item.get("evidence_type") != "manual_observation":
        raise legacy.StateError(
            f"manual evidence item {criterion_id!r} verifier binding mismatch"
        )
    source = item.get("source")
    if not isinstance(source, Mapping) or source.get("authority") != "manual":
        raise legacy.StateError(
            f"manual evidence item {criterion_id!r} source authority mismatch"
        )
    revision = item.get("revision")
    if not isinstance(revision, Mapping):
        raise legacy.StateError(
            f"manual evidence item {criterion_id!r} revision binding is missing"
        )
    if revision.get("task_sha256") != run.get("task_sha256"):
        raise legacy.StateError(
            f"manual evidence item {criterion_id!r} task revision mismatch"
        )
    if revision.get("plan_sha256") != run.get("plan_sha256"):
        raise legacy.StateError(
            f"manual evidence item {criterion_id!r} plan revision mismatch"
        )
    if revision.get("observation_scope") != observation_scope:
        raise legacy.StateError(
            f"manual evidence item {criterion_id!r} observation scope mismatch"
        )
    facts = item.get("facts")
    if not isinstance(facts, Mapping) or facts.get("observation_scope") != observation_scope:
        raise legacy.StateError(
            f"manual evidence item {criterion_id!r} fact observation scope mismatch"
        )


def _progress_run_envelope(
    store: StateStore, connection: Any, run_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read both frozen envelope representations before using producer evidence."""
    row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        raise legacy.StateError(f"unknown run {run_id}")
    run = store.public_run(row)
    try:
        stored = json.loads(str(row["envelope_json"]))
        envelope = _load_envelope(store, run_id, str(run["envelope_sha256"]))
    except (OSError, TypeError, ValueError) as exc:
        raise legacy.StateError(f"run {run_id} envelope unreadable: {exc}") from exc
    if stored != envelope or legacy.sha256_json(stored) != run.get("envelope_sha256"):
        raise legacy.StateError(f"run {run_id} envelope differs from authoritative state")
    return run, envelope


def manual_acceptance_progress(
    store: StateStore, run_id: str, *, now: str | None = None
) -> dict[str, Any]:
    """Bounded, read-only selection of current and reusable original manual items."""
    with store.connect() as connection:
        run, envelope = _progress_run_envelope(store, connection, run_id)
        task = envelope.get("task")
        if not isinstance(task, Mapping):
            raise legacy.StateError("run envelope task is invalid")
        try:
            validate_acceptance_contract(task)
        except AcceptanceContractError as exc:
            raise legacy.StateError(str(exc)) from exc
        criteria = {
            c["id"]: c for c in task.get("acceptance", [])
            if (criterion_contract(c) or {}).get("verifier") == "manual_observation"
        }
        rows = connection.execute(
            "SELECT r.run_id FROM runs r WHERE r.task_id=? AND r.task_sha256=? "
            "AND r.plan_sha256=? AND r.run_id<>? AND r.state IN ('failed','cancelled') "
            "AND EXISTS (SELECT 1 FROM events e WHERE e.run_id=r.run_id "
            "AND e.event_type=?) ORDER BY r.created_at DESC, r.run_id DESC LIMIT 33",
            (run["task_id"], run["task_sha256"], run["plan_sha256"], run_id,
             state_events.MANUAL_ACCEPTANCE_AUTHENTICATION_EVENT_TYPE),
        ).fetchall() if criteria else []
        sources = [run_id, *(str(row["run_id"]) for row in rows[:32])]
    items: dict[str, dict[str, Any]] = {
        key: {"current": None, "reusable_sources": []} for key in criteria
    }
    unavailable_sources: list[dict[str, Any]] = []
    for source_id in sources:
        try:
            if source_id == run_id:
                source, source_envelope = run, envelope
            else:
                with store.connect() as connection:
                    source, source_envelope = _progress_run_envelope(
                        store, connection, source_id
                    )
            evidence = load_state_evidence_bundle(store, source, source_envelope)
            if source_id != run_id and not evidence:
                unavailable_sources.append({"run_id": source_id, "reason": "source bundle absent"})
                continue
            manual = {key: evidence[key] for key in criteria if key in evidence}
            unavailable: list[dict[str, Any]] = []
            records = authenticate_state_evidence(
                source, source_envelope, manual, store=store,
                authentication_unavailable=unavailable,
            )
        except (legacy.StateError, OSError, ValueError, AcceptanceContractError) as exc:
            if source_id == run_id:
                raise legacy.StateError(f"current evidence unavailable: {exc}") from exc
            unavailable_sources.append({"run_id": source_id, "reason": str(exc)})
            continue
        if unavailable and source_id != run_id:
            unavailable_sources.append(
                {"run_id": source_id, "reason": "authentication unavailable"}
            )
        for key, criterion in criteria.items():
            item = manual.get(key)
            evaluation = evaluate_criterion(
                criterion, item, task_sha256=run["task_sha256"],
                plan_sha256=run["plan_sha256"], now=now,
                source_authenticated=key in records,
            )
            detail = {
                "run_id": source["run_id"],
                "state": evaluation["state"],
                "reason": evaluation["reason"],
                "evidence_sha256": legacy.sha256_json(item) if isinstance(item, Mapping) else None,
                "event_id": records[key]["journal"]["event_id"] if key in records else None,
            }
            if source["run_id"] == run_id:
                items[key]["current"] = detail
            elif evaluation["state"] == PASSED:
                # Deduplicate identical bytes, but do not choose between distinct
                # observations or transfer a prior run's authentication.
                existing = items[key]["reusable_sources"]
                if not any(row["evidence_sha256"] == detail["evidence_sha256"] for row in existing):
                    existing.append(detail)
    return {
        "schema_version": 1,
        "kind": "bureau.manual_acceptance_progress",
        "run_id": run_id,
        "task_id": run["task_id"],
        "task_sha256": run["task_sha256"],
        "plan_sha256": run["plan_sha256"],
        "criteria": items,
        "prior_runs_scanned": min(len(rows), 32),
        "prior_runs_truncated": len(rows) > 32,
        "unavailable_sources": unavailable_sources,
        "does_not_establish": ["current-run acceptance from prior sources", "claim authority"],
    }


def record_manual_acceptance_progress(
    store: StateStore,
    run_id: str,
    criterion_id: str,
    *,
    worker_id: str,
    item: Mapping[str, Any] | None = None,
    reuse_from: str | None = None,
    expected_existing_sha256: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Stage one producer item, without conferring acceptance or transferring authority.

    Cooperating writers serialize with the StateStore writer lock. The existing
    independent authentication command remains the only source of manual authority.
    A prior unsuccessful run may supply exact, still-valid attested bytes, never
    a new run's attestation. No terminal run or frozen envelope is modified.
    """
    if (item is None) == (reuse_from is None):
        raise legacy.StateError("exactly one evidence item or prior run is required")
    with store.immediate() as connection:
        run, envelope = _progress_run_envelope(store, connection, run_id)
        if (
            run.get("state") not in ACTIVE_CLOSEOUT_STATES
            or verification_producers(connection, run)[-1] != worker_id
        ):
            raise legacy.StateError("manual progress requires the active producer's run")
        task = envelope.get("task")
        if not isinstance(task, Mapping):
            raise legacy.StateError("run envelope task is invalid")
        criterion, scope = _manual_criterion(task, criterion_id)
        original = None
        if reuse_from is not None:
            source, source_envelope = _progress_run_envelope(store, connection, reuse_from)
            if source.get("state") not in {"failed", "cancelled"} or any(
                source.get(field) != run.get(field)
                for field in ("task_id", "task_sha256", "plan_sha256")
            ):
                raise legacy.StateError(
                    "prior evidence requires an unsuccessful identical revision"
                )
            try:
                source_evidence = load_state_evidence_bundle(store, source, source_envelope)
                item = source_evidence.get(criterion_id)
                if not isinstance(item, Mapping):
                    raise legacy.StateError("prior run has no exact criterion evidence")
                unavailable: list[dict[str, Any]] = []
                authenticated = authenticate_state_evidence(
                    source, source_envelope, {criterion_id: item}, store=store,
                    authentication_unavailable=unavailable,
                )
            except (OSError, ValueError, AcceptanceContractError) as exc:
                raise legacy.StateError(f"prior evidence unavailable: {exc}") from exc
            original = authenticated.get(criterion_id)
            if original is None:
                raise legacy.StateError("prior evidence has no matching original attestation")
            evaluation = evaluate_criterion(
                criterion, item, task_sha256=run["task_sha256"],
                plan_sha256=run["plan_sha256"], now=now, source_authenticated=True,
            )
            if evaluation["state"] != PASSED:
                raise legacy.StateError(
                    f"prior evidence is not currently reusable: {evaluation['reason']}"
                )
        if not isinstance(item, Mapping):
            raise legacy.StateError("manual progress evidence must be an object")
        _validate_manual_evidence_item(
            item, run=run, criterion_id=criterion_id, observation_scope=scope,
        )
        if "_source_authentication" in item:
            raise legacy.StateError("producer evidence must not carry authentication claims")
        try:
            evidence = dict(load_state_evidence_bundle(store, run, envelope))
        except (OSError, ValueError) as exc:
            raise legacy.StateError(f"current evidence unavailable: {exc}") from exc
        digest = legacy.sha256_json(item)
        prior = evidence.get(criterion_id)
        prior_digest = legacy.sha256_json(prior) if criterion_id in evidence else None
        if prior_digest != digest:
            if prior_digest != expected_existing_sha256:
                raise legacy.StateError("manual progress existing criterion digest mismatch")
            evidence[criterion_id] = dict(item)
            bundle = {
                "schema_version": 1,
                "kind": EVIDENCE_BUNDLE_KIND,
                **{field: run[field] for field in (
                    "run_id", "task_id", "task_sha256", "plan_sha256"
                )},
                "evidence": evidence,
            }
            content = legacy.canonical_json(bundle) + "\n"
            if len(content.encode("utf-8")) > MAX_EVIDENCE_BUNDLE_BYTES:
                raise legacy.StateError("acceptance evidence bundle exceeds size limit")
            # Same transaction: a failed bundle write rolls the activity back.
            record_verification_producer_activity(
                store, connection, run, worker_id=worker_id,
                criterion_id=criterion_id, evidence_sha256=digest,
            )
            try:
                if _evidence_directory(store) is None:
                    (store.state_root / EVIDENCE_DIRECTORY).mkdir(mode=0o700, exist_ok=True)
                path = _evidence_bundle_path(store, run_id)
                assert path is not None
                legacy.atomic_write(path, content)
                if load_state_evidence_bundle(store, run, envelope) != evidence:
                    raise legacy.StateError("manual progress bundle readback mismatch")
            except (OSError, ValueError) as exc:
                raise legacy.StateError(f"manual progress write unavailable: {exc}") from exc
        return {
            "schema_version": 1,
            "kind": "bureau.manual_acceptance_progress",
            "status": "recorded",
            "run_id": run_id,
            "criterion_id": criterion_id,
            "evidence_sha256": digest,
            "idempotent": prior_digest == digest,
            "source_run_id": reuse_from,
            "source_event_id": original["journal"]["event_id"] if original else None,
            "requires_independent_authentication": True,
        }


def record_manual_acceptance_authentication(
    store: StateStore,
    run_id: str,
    criterion_id: str,
    *,
    expected_evidence_sha256: str,
    reviewer: str,
) -> dict[str, Any]:
    """Append one independent, revision-bound authentication of producer evidence."""
    if (
        not isinstance(expected_evidence_sha256, str)
        or len(expected_evidence_sha256) != 64
        or any(char not in "0123456789abcdef" for char in expected_evidence_sha256)
    ):
        raise legacy.StateError("expected evidence SHA-256 is invalid")
    if not isinstance(reviewer, str):
        raise legacy.StateError("reviewer identity must contain 1-200 characters")
    reviewer = reviewer.strip()
    if not reviewer or len(reviewer) > MAX_MANUAL_REVIEWER_LENGTH:
        raise legacy.StateError("reviewer identity must contain 1-200 characters")
    with store.immediate() as connection:
        row = connection.execute(
            "SELECT * FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
        if row is None:
            raise legacy.StateError(f"unknown run {run_id}")
        run = store.public_run(row)
        if run.get("state") not in ACTIVE_CLOSEOUT_STATES:
            raise legacy.StateError(
                f"run {run_id} is not active for acceptance authentication: "
                f"{run.get('state')}"
            )
        try:
            stored_envelope = json.loads(str(row["envelope_json"]))
        except (TypeError, json.JSONDecodeError) as exc:
            raise legacy.StateError(f"run {run_id} stored envelope JSON is invalid") from exc
        if (
            not isinstance(stored_envelope, dict)
            or legacy.sha256_json(stored_envelope) != run.get("envelope_sha256")
        ):
            raise legacy.StateError(f"run {run_id} stored envelope integrity mismatch")
        try:
            envelope = _load_envelope(store, run_id, str(run["envelope_sha256"]))
        except ValueError as exc:
            raise legacy.StateError(str(exc)) from exc
        if envelope != stored_envelope:
            raise legacy.StateError(f"run {run_id} envelope differs from authoritative state")
        task = envelope.get("task")
        if not isinstance(task, Mapping):
            raise legacy.StateError(f"run {run_id} envelope task is invalid")
        _, observation_scope = _manual_criterion(task, criterion_id)
        try:
            evidence = load_state_evidence_bundle(store, run, envelope)
        except ValueError as exc:
            raise legacy.StateError(str(exc)) from exc
        item = evidence.get(criterion_id)
        if not isinstance(item, Mapping):
            raise legacy.StateError(
                f"current evidence bundle has no object item for criterion {criterion_id!r}"
            )
        evidence_sha256 = legacy.sha256_json(item)
        if evidence_sha256 != expected_evidence_sha256:
            raise legacy.StateError(
                f"manual evidence digest mismatch for criterion {criterion_id!r}: "
                f"expected {expected_evidence_sha256}, observed {evidence_sha256}"
            )
        _validate_manual_evidence_item(
            item,
            run=run,
            criterion_id=criterion_id,
            observation_scope=observation_scope,
        )
        facts = item["facts"]
        assert isinstance(facts, Mapping)
        if reviewer in {facts.get("observer"), *verification_producers(connection, run)}:
            raise legacy.StateError(
                "manual acceptance reviewer must differ from the evidence producer "
                "and run worker"
            )
        payload = _manual_authentication_payload(
            run=run,
            criterion_id=criterion_id,
            observation_scope=observation_scope,
            evidence_sha256=evidence_sha256,
            reviewer=reviewer,
        )
        canonical_payload = legacy.canonical_json(payload)
        identical = connection.execute(
            "SELECT event_id,run_id,event_type,event_schema_version,payload_json,created_at "
            "FROM events WHERE run_id=? AND event_type=? AND payload_json=? "
            "ORDER BY event_id DESC LIMIT 2",
            (
                run_id,
                state_events.MANUAL_ACCEPTANCE_AUTHENTICATION_EVENT_TYPE,
                canonical_payload,
            ),
        ).fetchall()
        for event_row in identical:
            _manual_authentication_record(event_row)
        if len(identical) > 1:
            raise legacy.StateError(
                "manual acceptance authentication journal contains duplicate attestations"
            )
        idempotent = bool(identical)
        if not identical:
            rows = connection.execute(
                "SELECT event_id,run_id,event_type,event_schema_version,payload_json,created_at "
                "FROM events WHERE run_id=? AND event_type=? ORDER BY event_id DESC LIMIT ?",
                (
                    run_id,
                    state_events.MANUAL_ACCEPTANCE_AUTHENTICATION_EVENT_TYPE,
                    MAX_MANUAL_AUTHENTICATION_EVENTS_PER_RUN + 1,
                ),
            ).fetchall()
            for event_row in rows:
                _manual_authentication_record(event_row)
            if len(rows) > MAX_MANUAL_AUTHENTICATION_EVENTS_PER_RUN:
                raise legacy.StateError(
                    "manual acceptance authentication journal bound exceeded"
                )
            if len(rows) == MAX_MANUAL_AUTHENTICATION_EVENTS_PER_RUN:
                raise legacy.StateError(
                    "manual acceptance authentication journal capacity reached"
                )
            store.event(
                connection,
                state_events.MANUAL_ACCEPTANCE_AUTHENTICATION_EVENT_TYPE,
                payload,
                run_id,
            )
            identical = connection.execute(
                "SELECT event_id,run_id,event_type,event_schema_version,payload_json,created_at "
                "FROM events WHERE run_id=? AND event_type=? AND payload_json=? "
                "ORDER BY event_id DESC LIMIT 2",
                (
                    run_id,
                    state_events.MANUAL_ACCEPTANCE_AUTHENTICATION_EVENT_TYPE,
                    canonical_payload,
                ),
            ).fetchall()
        if len(identical) != 1:
            raise legacy.StateError(
                "manual acceptance authentication journal write did not read back uniquely"
            )
        authentication = _manual_authentication_record(identical[0])
    return {
        "schema_version": 1,
        "kind": "bureau.manual_acceptance_authentication_receipt",
        "status": "authenticated",
        "idempotent": idempotent,
        "authentication": authentication,
    }


def observe_prs(criteria: list[dict[str, Any]], observed_at: str) -> dict:
    """One read per frozen GitHub target, before taking the SQLite writer lock."""
    observations = {}
    for criterion in criteria:
        contract = criterion_contract(criterion) if isinstance(criterion, Mapping) else None
        if not contract or contract["verifier"] not in {"code_merged", "required_ci_green"}:
            continue
        config = contract["verifier_config"]
        if config.get("binding") == "run_pr":
            raise legacy.StateError("run_pr requires a released native PR handoff")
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
        observations[target] = (detail, observed_at)
    return observations


def github_acceptance(criteria, observations, task_sha256, plan_hash):
    """Derive technical evidence only from the native observer, never from bundle prose."""
    items, bindings = {}, {}
    for criterion in criteria:
        key = criterion["id"]
        contract = criterion_contract(criterion)
        if contract is None or contract["verifier"] not in {"code_merged", "required_ci_green"}:
            raise legacy.StateError(f"unsupported GitHub verifier for {key}")
        config = contract["verifier_config"]
        if config.get("binding") == "run_pr":
            raise legacy.StateError("run_pr requires a released native PR handoff")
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
        ref = _github_source_reference(repo, number, identity["head_sha"])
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
        if not _github_evidence_matches_live(criterion, item, detail):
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


def _github_source_reference(repository: str, pull_request: int, head_sha: str) -> str:
    return f"github-pr:{repository}#{pull_request}@{head_sha}"


def _github_evidence_matches_live(
    criterion: Mapping[str, Any],
    evidence: Mapping[str, Any],
    detail: Mapping[str, Any],
) -> bool:
    contract = criterion_contract(criterion)
    if contract is None:
        return False
    verifier = contract.get("verifier")
    config = contract.get("verifier_config")
    if verifier not in {"code_merged", "required_ci_green"} or not isinstance(config, Mapping):
        return False
    repository = config.get("repository")
    pull_request = config.get("pull_request")
    head_sha = config.get("head_sha")
    base_ref = config.get("base_ref")
    if (
        not isinstance(repository, str)
        or not isinstance(pull_request, int)
        or not isinstance(head_sha, str)
        or not isinstance(base_ref, str)
        or detail.get("number") != pull_request
        or detail.get("headRefOid") != head_sha
        or detail.get("baseRefName") != base_ref
    ):
        return False
    source = evidence.get("source")
    if not isinstance(source, Mapping):
        return False
    if source.get("authority") != "github" or source.get("reference") != _github_source_reference(
        repository, pull_request, head_sha
    ):
        return False
    facts = evidence.get("facts")
    if not isinstance(facts, Mapping):
        return False

    if verifier == "code_merged":
        merge_commit = detail.get("mergeCommit")
        merge_sha = merge_commit.get("oid") if isinstance(merge_commit, Mapping) else None
        expected = {
            "merged": detail.get("state") == "MERGED" and bool(detail.get("mergedAt")),
            "head_sha": head_sha,
            "base_ref": base_ref,
            "merge_commit_sha": merge_sha,
        }
        return all(facts.get(key) == value for key, value in expected.items())

    required_checks = config.get("required_checks")
    if not isinstance(required_checks, list) or not required_checks:
        return False
    summary = runtime_refresh.summarize_required_checks(
        detail.get("statusCheckRollup"), required_checks
    )
    claimed_rows = facts.get("checks")
    if facts.get("complete") is not True or not isinstance(claimed_rows, list):
        return False
    if facts.get("base_ref") != base_ref:
        return False
    if facts.get("required_checks") not in (None, required_checks):
        return False
    claimed: dict[str, str] = {}
    for row in claimed_rows:
        if not isinstance(row, Mapping):
            return False
        name = row.get("name")
        state = row.get("state")
        if not isinstance(name, str) or not isinstance(state, str) or name in claimed:
            return False
        claimed[name] = state.lower()
    return all(claimed.get(name) == summary[name]["state"] for name in required_checks)



_RUNTIME_CONTAINMENT_REPO = "heimgewebe/grabowski"
_RUNTIME_CONTAINMENT_ADAPTER = "grabowski_deployment_identity+git-merge-base"
_RUNTIME_IDENTITY_WORKER = r"""
import asyncio
import json
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from grabowski_client_snapshot import _mcp_tool_payload

async def read():
    async with streamablehttp_client("http://127.0.0.1:18181/mcp") as (r, w, _):
        async with ClientSession(r, w) as client:
            await client.initialize()
            payload = _mcp_tool_payload(
                await client.call_tool("grabowski_deployment_identity", {
                    "reason": "Bureau runtime containment observation",
                    "user_intent": "Authenticate existing Bureau runtime acceptance",
                }), label="deployment identity",
            )
            print(json.dumps({key: payload.get(key) for key in (
                "identity", "integrity_contract", "integrity", "serving_process",
            )}, allow_nan=False))

asyncio.run(asyncio.wait_for(read(), timeout=20))
"""


def _verified_serving_head(payload: Mapping[str, Any]) -> str:
    identity = payload.get("identity")
    integrity = payload.get("integrity")
    serving = payload.get("serving_process")
    required_integrity = (
        "manifest_parse_valid", "manifest_schema_valid", "repo_head_valid",
        "agent_instructions_identity_valid", "runtime_binding_valid",
        "environment_compatibility_valid", "provenance_valid", "artifact_integrity_valid",
    )
    if (
        payload.get("integrity_contract") != "nixos-immutable-v1"
        or not isinstance(identity, Mapping)
        or not isinstance(integrity, Mapping)
        or not isinstance(serving, Mapping)
        or any(integrity.get(key) is not True for key in required_integrity)
        or identity.get("completion_status") != "complete"
    ):
        raise ValueError("Grabowski immutable deployment integrity unavailable")
    head = identity.get("repo_head")
    release = identity.get("release_id")
    if (
        not isinstance(head, str) or re.fullmatch(r"[0-9a-f]{40}", head) is None
        or not isinstance(release, str) or not release
        or serving.get("process_identity_known") is not True
        or serving.get("manifest_identity_known") is not True
        or serving.get("process_repo_head") != head
        or serving.get("manifest_repo_head") != head
        or serving.get("process_release_id") != release
        or serving.get("manifest_release_id") != release
        or serving.get("matches_deployed_manifest") is not True
        or serving.get("serves_deployed_release") is not True
        or serving.get("stale") is not False
        or serving.get("role") != "active"
    ):
        raise ValueError("Grabowski serving process does not prove active deployment identity")
    return head


def _git_runtime_contains(repo: Path, required: str, observed: str) -> bool:
    if any(re.fullmatch(r"[0-9a-f]{40}", value) is None for value in (required, observed)):
        raise ValueError("runtime containment requires exact commit hashes")
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"}

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "--no-replace-objects", "-C", str(repo), *args],
            env=env, capture_output=True, text=True, timeout=10, check=False,
        )

    origin = git("config", "--local", "--get", "remote.origin.url")
    if origin.returncode or origin.stdout.strip() not in {
        "git@github.com:heimgewebe/grabowski.git",
        "ssh://git@github.com/heimgewebe/grabowski.git",
        "https://github.com/heimgewebe/grabowski.git",
        "https://github.com/heimgewebe/grabowski",
    }:
        raise ValueError("runtime containment repository origin unavailable")
    for sha in (required, observed):
        obj = git("cat-file", "-t", sha)
        if obj.returncode or obj.stdout.strip() != "commit":
            raise ValueError("runtime containment commit object unavailable")
    result = git("merge-base", "--is-ancestor", required, observed)
    if result.returncode not in (0, 1):
        raise ValueError("runtime commit ancestry unavailable")
    return result.returncode == 0


def _observe_grabowski_runtime_containment(required: str) -> dict[str, Any]:
    from bureau.grabowski_adapter import _active_grabowski_python

    try:
        interpreter = _active_grabowski_python()
        if interpreter is None:
            raise ValueError("active Grabowski interpreter unavailable")
        result = subprocess.run(
            [str(interpreter), "-I", "-B", "-c", _RUNTIME_IDENTITY_WORKER],
            capture_output=True, text=True, timeout=25, check=False,
        )
        if result.returncode or len(result.stdout) > 1024 * 1024:
            raise ValueError("Grabowski serving identity read unavailable")
        payload = json.loads(result.stdout)
        if not isinstance(payload, Mapping):
            raise ValueError("Grabowski serving identity response invalid")
        observed = _verified_serving_head(payload)
        observed_at = legacy.utc_now()
        contains = _git_runtime_contains(Path.home() / "repos/grabowski", required, observed)
        return {
            "repository": _RUNTIME_CONTAINMENT_REPO,
            "observed_at": observed_at,
            "facts": {
                "required_commit": required,
                "observed_commit": observed,
                "contains_required_commit": contains,
            },
            "deployment_identity_sha256": legacy.sha256_json(payload),
        }
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise EvidenceAdapterUnavailable(
            authority="grabowski", adapter=_RUNTIME_CONTAINMENT_ADAPTER,
            target={"repository": _RUNTIME_CONTAINMENT_REPO, "required_commit": required},
            detail=str(exc),
        ) from exc


RuntimeContainmentReader = Callable[[str], Mapping[str, Any]]


def _runtime_containment_item(
    run: Mapping[str, Any], criterion_id: str, required: str, live: Mapping[str, Any],
) -> dict[str, Any]:
    facts = live.get("facts")
    observed = facts.get("observed_commit") if isinstance(facts, Mapping) else None
    if (
        live.get("repository") != _RUNTIME_CONTAINMENT_REPO
        or not isinstance(facts, Mapping)
        or facts.get("required_commit") != required
        or not isinstance(observed, str) or re.fullmatch(r"[0-9a-f]{40}", observed) is None
        or type(facts.get("contains_required_commit")) is not bool
        or not isinstance(live.get("observed_at"), str)
    ):
        raise ValueError("runtime containment observation binding invalid")
    return {
        "schema_version": 1, "kind": EVIDENCE_KIND, "criterion_id": criterion_id,
        "evidence_type": "runtime_commit_contains",
        "source": {
            "authority": "grabowski",
            "reference": f"grabowski-runtime:{_RUNTIME_CONTAINMENT_REPO}@{observed}",
        },
        "observed_at": live["observed_at"],
        "revision": {
            "task_sha256": run.get("task_sha256"), "plan_sha256": run.get("plan_sha256"),
            "required_commit": required, "observed_commit": observed,
        },
        "facts": dict(facts),
    }


def _add_runtime_containment_evidence(
    run: Mapping[str, Any], envelope: Mapping[str, Any], evidence: Mapping[str, Any],
    reader: RuntimeContainmentReader,
) -> dict[str, Any]:
    result = dict(evidence)
    task = envelope.get("task")
    criteria = task.get("acceptance") if isinstance(task, Mapping) else None
    for criterion in criteria if isinstance(criteria, list) else ():
        if not isinstance(criterion, Mapping):
            continue
        contract = criterion_contract(criterion)
        if contract is None or contract["verifier"] != "runtime_commit_contains":
            continue
        config = contract["verifier_config"]
        criterion_id = criterion.get("id")
        if (
            config.get("repository") != _RUNTIME_CONTAINMENT_REPO
            or not isinstance(criterion_id, str)
            or criterion_id in result
        ):
            continue
        required = config["required_commit"]
        result[criterion_id] = _runtime_containment_item(
            run, criterion_id, required, reader(required)
        )
    return result


def authenticate_state_evidence(
    run: dict[str, Any],
    envelope: dict[str, Any],
    evidence: Mapping[str, Any],
    *,
    github: GitHubReader = runtime_refresh.gh_json,
    store: StateStore | None = None,
    authentication_unavailable: list[dict[str, Any]] | None = None,
    runtime_reader: RuntimeContainmentReader = _observe_grabowski_runtime_containment,
) -> dict[str, dict[str, Any]]:
    """Authenticate bundle claims against primary observers.

    The bundle itself never grants authority. GitHub-backed criteria are
    authenticated by a fresh locally authenticated ``gh`` readback against the
    criterion-frozen repository, PR and head. Manual observations are
    authenticated only by an exact digest- and revision-bound StateStore journal
    attestation. A claimed criterion whose declared verifier has no production
    authentication adapter is reported explicitly as adapter-unavailable; it is
    never silently treated as rejected evidence.
    """
    task = envelope.get("task")
    criteria = task.get("acceptance") if isinstance(task, Mapping) else None
    if not isinstance(criteria, list):
        return {}
    authenticated: dict[str, dict[str, Any]] = {}
    manual_records: list[dict[str, Any]] | None = None
    cache: dict[tuple[str, int], Mapping[str, Any] | None] = {}
    for criterion in criteria:
        if not isinstance(criterion, Mapping):
            continue
        criterion_id = criterion.get("id")
        contract = criterion_contract(criterion)
        if not isinstance(criterion_id, str) or contract is None:
            continue
        verifier = contract.get("verifier")
        config = contract.get("verifier_config")
        claimed = evidence.get(criterion_id)
        if not isinstance(config, Mapping) or not isinstance(claimed, Mapping):
            continue
        if verifier == "manual_observation":
            evidence_sha256 = legacy.sha256_json(claimed)
            observation_scope = config.get("observation_scope")
            expected_payload = {
                "run_id": run.get("run_id"),
                "task_id": run.get("task_id"),
                "task_sha256": run.get("task_sha256"),
                "plan_sha256": run.get("plan_sha256"),
                "envelope_sha256": run.get("envelope_sha256"),
                "criterion_id": criterion_id,
                "verifier": "manual_observation",
                "observation_scope": observation_scope,
                "evidence_sha256": evidence_sha256,
                "authority": "manual",
            }
            if store is not None and manual_records is None:
                with store.connect() as connection:
                    rows = connection.execute(
                        "SELECT event_id,run_id,event_type,event_schema_version,"
                        "payload_json,created_at FROM events "
                        "WHERE run_id=? AND event_type=? ORDER BY event_id DESC LIMIT ?",
                        (
                            run.get("run_id"),
                            state_events.MANUAL_ACCEPTANCE_AUTHENTICATION_EVENT_TYPE,
                            MAX_MANUAL_AUTHENTICATION_EVENTS_PER_RUN + 1,
                        ),
                    ).fetchall()
                if len(rows) > MAX_MANUAL_AUTHENTICATION_EVENTS_PER_RUN:
                    raise legacy.StateError(
                        "manual acceptance authentication journal bound exceeded"
                    )
                # Validate each journal entry once per reconciliation. Match each
                # item independently, preserving the original oldest-match rule.
                manual_records = [_manual_authentication_record(row) for row in rows]
            match = next((
                record for record in reversed(manual_records or [])
                if all(record.get(key) == value for key, value in expected_payload.items())
            ), None)
            if match:
                authenticated[criterion_id] = dict(match)
                continue
            unavailable = EvidenceAdapterUnavailable(
                authority="manual",
                adapter=(
                    "StateStore.events:"
                    f"{state_events.MANUAL_ACCEPTANCE_AUTHENTICATION_EVENT_TYPE}"
                ),
                target=expected_payload,
                detail=(
                    "no matching manual acceptance source attestation exists for "
                    "the exact current evidence digest and run revision"
                ),
            )
            if authentication_unavailable is None:
                raise unavailable
            authentication_unavailable.append(unavailable.payload())
            continue
        if (
            verifier == "runtime_commit_contains"
            and config.get("repository") == _RUNTIME_CONTAINMENT_REPO
        ):
            required = config["required_commit"]
            live = runtime_reader(required)
            expected = _runtime_containment_item(run, criterion_id, required, live)
            if all(claimed.get(key) == expected[key] for key in (
                "schema_version", "kind", "criterion_id", "evidence_type",
                "source", "revision", "facts",
            )):
                authenticated[criterion_id] = {
                    "schema_version": 1,
                    "kind": "bureau.acceptance_source_authentication",
                    "criterion_id": criterion_id,
                    "authority": "grabowski",
                    "observer": _RUNTIME_CONTAINMENT_ADAPTER,
                    "source_reference": expected["source"]["reference"],
                    "target": {
                        "repository": _RUNTIME_CONTAINMENT_REPO,
                        "required_commit": required,
                    },
                    "live_facts": expected["facts"],
                    "live_observation_sha256": legacy.sha256_json(live),
                }
            continue
        adapter = PRODUCTION_AUTHENTICATION_ADAPTERS.get(str(verifier))
        if adapter is None:
            authorities = contract.get("authorities")
            permitted_authorities = (
                [str(item) for item in authorities]
                if isinstance(authorities, tuple)
                else []
            )
            raise EvidenceAdapterUnavailable(
                authority="unbound",
                adapter=f"missing:{verifier}",
                target={
                    "criterion_id": criterion_id,
                    "verifier": verifier,
                    "permitted_authorities": permitted_authorities,
                },
                detail=(
                    "no production authentication adapter is registered for verifier "
                    f"{verifier}"
                ),
            )
        repository = config.get("repository")
        pull_request = config.get("pull_request")
        if not isinstance(repository, str) or not isinstance(pull_request, int):
            continue
        cache_key = (repository, pull_request)
        if cache_key not in cache:
            target = {"repository": repository, "pull_request": pull_request}
            try:
                detail = github(
                    [
                        "pr",
                        "view",
                        str(pull_request),
                        "--repo",
                        repository,
                        "--json",
                        "number,state,isDraft,mergedAt,mergeCommit,headRefOid,baseRefName,statusCheckRollup,url",
                    ]
                )
            except Exception as exc:
                raise EvidenceAdapterUnavailable(
                    authority="github",
                    adapter="runtime_refresh.gh_json",
                    target=target,
                    detail=f"{type(exc).__name__}: {exc}",
                ) from exc
            if not isinstance(detail, Mapping):
                raise EvidenceAdapterUnavailable(
                    authority="github",
                    adapter="runtime_refresh.gh_json",
                    target=target,
                    detail=f"invalid adapter response type: {type(detail).__name__}",
                )
            cache[cache_key] = detail
        detail = cache[cache_key]
        if detail is not None and _github_evidence_matches_live(criterion, claimed, detail):
            live_facts: dict[str, Any]
            if verifier == "code_merged":
                merge_commit = detail.get("mergeCommit")
                live_facts = {
                    "merged": detail.get("state") == "MERGED" and bool(detail.get("mergedAt")),
                    "merged_at": detail.get("mergedAt"),
                    "head_sha": detail.get("headRefOid"),
                    "base_ref": detail.get("baseRefName"),
                    "merge_commit_sha": (
                        merge_commit.get("oid") if isinstance(merge_commit, Mapping) else None
                    ),
                }
            else:
                required_checks = config.get("required_checks")
                assert isinstance(required_checks, list)
                live_facts = {
                    "head_sha": detail.get("headRefOid"),
                    "base_ref": detail.get("baseRefName"),
                    "required_checks": runtime_refresh.summarize_required_checks(
                        detail.get("statusCheckRollup"), required_checks
                    ),
                }
            canonical_live = {
                "repository": repository,
                "pull_request": pull_request,
                "base_ref": config["base_ref"],
                "verifier": verifier,
                "facts": live_facts,
            }
            authenticated[criterion_id] = {
                "schema_version": 1,
                "kind": "bureau.acceptance_source_authentication",
                "criterion_id": criterion_id,
                "authority": "github",
                "observer": adapter,
                "source_reference": _github_source_reference(
                    repository, pull_request, str(config["head_sha"])
                ),
                "target": {
                    "repository": repository,
                    "pull_request": pull_request,
                    "head_sha": config["head_sha"],
                    "base_ref": config["base_ref"],
                },
                "live_facts": live_facts,
                "live_observation_sha256": hashlib.sha256(
                    runtime_refresh.canonical_bytes(canonical_live)
                ).hexdigest(),
            }
    return authenticated


def reconcile_state_evidence(
    registry: Any,
    store: StateStore,
    *,
    run_ids: list[str] | None = None,
    now: str | None = None,
    completion: Completion = _complete_run_after_typed_evaluation,
    github: GitHubReader = runtime_refresh.gh_json,
    runtime_reader: RuntimeContainmentReader = _observe_grabowski_runtime_containment,
) -> dict[str, Any]:
    """Consume typed bundles and native runtime observations from the StateStore root.

    The existing Bureau reconcile service is the production caller and remains
    the only StateStore writer. Native runtime criteria use the primary observer;
    other absent or invalid evidence remains open.
    """

    retirement_before = retire_terminal_evidence_bundles(registry, store)

    runtime_cache: dict[str, Mapping[str, Any]] = {}

    def read_runtime(required: str) -> Mapping[str, Any]:
        if required not in runtime_cache:
            runtime_cache[required] = runtime_reader(required)
        return runtime_cache[required]

    def provider(run: dict[str, Any], envelope: dict[str, Any]) -> Mapping[str, Any]:
        runtime_cache.clear()
        if run.get("external_system") == PR_VERIFICATION_SYSTEM:
            reconcile_pr_handoff_release(store, str(run["run_id"]))
        evidence = load_state_evidence_bundle(store, run, envelope)
        return _add_runtime_containment_evidence(run, envelope, evidence, read_runtime)

    unavailable_by_run: dict[str, list[dict[str, Any]]] = {}

    def authentication_provider(
        run: dict[str, Any], envelope: dict[str, Any], evidence: Mapping[str, Any]
    ) -> AuthenticationRecords:
        unavailable: list[dict[str, Any]] = []
        records = authenticate_state_evidence(
            run,
            envelope,
            evidence,
            github=github,
            store=store,
            authentication_unavailable=unavailable,
            runtime_reader=read_runtime,
        )
        if unavailable:
            unavailable_by_run[str(run["run_id"])] = unavailable
        return records

    result = reconcile_runs(
        registry,
        store,
        provider,
        run_ids=run_ids,
        now=now,
        completion=completion,
        authentication_provider=authentication_provider,
    )
    for observation in result["observations"]:
        unavailable = unavailable_by_run.get(str(observation.get("run_id")))
        if unavailable and observation.get("state") == "open":
            observation["reason"] = "evidence-authentication-unavailable"
            observation["authentication_unavailable"] = unavailable
            if len(unavailable) == 1:
                observation["adapter"] = unavailable[0]
    retirement_after = retire_terminal_evidence_bundles(registry, store)
    result["evidence_directory"] = str(store.state_root / EVIDENCE_DIRECTORY)
    result["evidence_retirement"] = {
        "before": retirement_before,
        "after": retirement_after,
        "retired_count": (
            retirement_before["retired_count"] + retirement_after["retired_count"]
        ),
        "quarantined_count": (
            retirement_before["quarantined_count"]
            + retirement_after["quarantined_count"]
        ),
    }
    result["writer"] = "bureau-reconcile"
    return result
