from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import uuid
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing, contextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import lru_cache
from itertools import pairwise
from pathlib import Path, PurePosixPath
from threading import Event
from typing import Any

from . import (
    github_repository,
    legacy,
    registry_snapshot,
    runtime_refresh,
    state_events,
    task_specs,
)
from .acceptance import AcceptanceContractError, validate_acceptance_contract
from .adapters import AdapterRegistry
from .approval import (
    ApprovalEvidence,
    break_glass_approval,
    explicit_operator_approval,
    require_approval,
    task_approval_contract,
)
from .coordination_scope import (
    coordination_scope_for_task,
    coordination_scope_sha256,
    validate_coordination_scope,
)
from .generation_closeout import validate_generation_closeout
from .rlens_policy import (
    evaluate_task_rlens_policy,
    rlens_policy_block_reason,
    task_rlens_context_ref,
)
from .schema_validation import DocumentSchemaError, SchemaSet
from .state_root_artifacts import (
    acceptance_evidence_directory_valid,
    completion_evidence_directory_valid,
    reviewed_plan_directory_valid,
)

# The native task bridge reports transport and response failures as RuntimeError.
_DISPATCH_ERRORS = (
    RuntimeError, OSError, subprocess.SubprocessError, UnicodeError, json.JSONDecodeError,
)


def _dispatch_id(value: object) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise RuntimeError("missing or invalid external dispatch id")
    return value


# Version 7 is needed only once the new PR verification lifecycle is used.
# An installation without such runs remains compatible with version 6.
BASE_SCHEMA_VERSION = 6
SCHEMA_VERSION = 7
PR_VERIFICATION_SYSTEM = "github-pr"
# A native PR binding means the writer is retired, not that acceptance passed.
# The separate per-task unique index and resource reservations stay intact.
_WORKER_ACTIVE_SQL = (
    "state IN ('assigned','running','verifying') "
    "AND NOT (state='verifying' AND external_system IS 'github-pr')"
)
TERMINAL_STATES = {"succeeded", "failed", "cancelled", "orphaned"}
EVIDENCE_TYPES: dict[str, type | tuple[type, ...]] = {
    "object": dict,
    "string": str,
    "boolean": bool,
    "number": (int, float),
    "array": list,
}

AGENT_BRIEF_REQUIRED_FIELDS = (
    "goal",
    "context_summary",
    "target_files_or_search_scope",
    "acceptance_criteria",
    "non_goals",
    "allowed_changes",
    "forbidden_changes",
    "validation_commands",
    "expected_handoff_format",
)
EXTERNAL_AGENT_MARKERS = ("codex", "claude", "cline", "agy", "gemini", "jules")
COORDINATED_CLAIM_INTENT_SCHEMA_VERSION = 1
COORDINATED_CLAIM_INTENT_TTL_SECONDS = 300
COORDINATED_CLAIM_MIN_LEASE_SECONDS = 60
COORDINATED_CLAIM_ISSUED_EVENT = "coordinated-claim-intent-issued"
COORDINATED_CLAIM_ISSUANCE_SCHEMA_VERSION = 2
COORDINATED_CLAIM_MUTATION_SCHEMA_VERSION = 1
COORDINATED_CLAIM_IDEMPOTENCY_MAX_LENGTH = 512
ORPHANED_STALE_WORKER_ERROR = "stale worker without external executor"


def _task_from_authoritative_spec(
    spec: dict[str, Any], digest: str, *, decoded_json: bool = False,
) -> legacy.Task:
    acceptance: list[dict[str, Any]] = []
    for index, criterion in enumerate(spec.get("acceptance", []), 1):
        if isinstance(criterion, str):
            acceptance.append({"id": f"criterion-{index}", "assertion": criterion})
        elif isinstance(criterion, dict):
            acceptance.append(dict(criterion))
        else:
            raise legacy.StateError(
                f"invalid acceptance criterion in authoritative TaskSpec {spec.get('id')!r}"
            )
    priority = spec.get("priority") if isinstance(spec.get("priority"), dict) else {}
    return legacy.Task(
        id=str(spec.get("id", "")),
        initiative=str(spec.get("initiative", "")),
        title=str(spec.get("title", "")),
        state=str(spec.get("state", "")),
        depends_on=tuple(spec.get("depends_on", [])),
        capabilities=tuple(sorted(set(spec.get("required_capabilities", [])))),
        lane=str(priority.get("lane", "later")),
        rank=int(priority.get("rank", 1000)),
        execution=dict(spec.get("execution", {})),
        claims=tuple(legacy.Claim.from_raw(value) for value in spec.get("claims", [])),
        acceptance=tuple(acceptance),
        raw=spec,
        # StateStore owns the full TaskSpec revision, including mutable lifecycle
        # state. Runs keep the existing revision-stable task digest so the
        # current closeout CAS remains compatible until T007 migrates it.
        sha256=(
            _decoded_task_revision_sha256(spec) if decoded_json else task_revision_sha256(spec)
        ),
    )


def _state_store_initiative_registry(
    registry: Registry,
    store: StateStore | None,
    *,
    connection: sqlite3.Connection | None = None,
) -> tuple[Registry, dict[str, Any]]:
    valid_states = {
        "inbox",
        "candidate",
        "committed",
        "active",
        "waiting",
        "completion-ready",
        "completed",
        "dropped",
    }
    if connection is None:
        if store is None:
            raise legacy.StateError("StateStore connection is required")
        with store.connect() as read_connection:
            return _state_store_initiative_registry(
                registry, store, connection=read_connection
            )
    rows = list(
        connection.execute(
            "SELECT initiative_id,state,updated_at FROM initiative_status "
            "ORDER BY initiative_id"
        )
    )
    known: dict[str, str] = {}
    unknown: list[str] = []
    for row in rows:
        initiative_id = str(row["initiative_id"])
        state = str(row["state"])
        if initiative_id not in registry.initiatives:
            unknown.append(initiative_id)
            continue
        if state not in valid_states:
            raise legacy.StateError(
                f"initiative {initiative_id} has invalid StateStore state {state}"
            )
        known[initiative_id] = state
    if not known:
        return registry, {
            "kind": "git-registry-fallback",
            "state_count": 0,
            "unknown_initiative_status_ids": unknown,
        }
    projected = copy.copy(registry)
    projected.initiatives = {
        initiative_id: replace(
            initiative, state=known.get(initiative_id, initiative.state)
        )
        for initiative_id, initiative in registry.initiatives.items()
    }
    return projected, {
        "kind": "bureau-state-store-initiative-status",
        "state_count": len(known),
        "initiative_ids": sorted(known),
        "unknown_initiative_status_ids": unknown,
    }


def _legacy_git_task_projection_sha256(registry: Registry) -> str:
    return legacy.sha256_json(
        {
            "schema_version": 1,
            "tasks": {
                task.id: task_specs.task_spec_digest(task.raw)
                for task in registry.tasks.values()
            },
        }
    )


def _authoritative_task_registry_from_connection(
    registry: Registry, connection: sqlite3.Connection
) -> tuple[Registry, dict[str, Any], dict[str, dict[str, Any]]]:
    """Overlay Git contracts with the canonical StateStore view from one connection."""
    initiative_registry, initiative_authority = _state_store_initiative_registry(
        registry, None, connection=connection
    )
    try:
        projection = task_specs.current_projection(connection)
    except task_specs.TaskSpecError as exc:
        raise legacy.StateError(str(exc)) from exc

    state_tasks = projection["tasks"]
    if not state_tasks:
        revisions = {
            task.id: {
                "revision": None,
                "spec_sha256": task.sha256,
                "spec": task.raw,
            }
            for task in initiative_registry.tasks.values()
        }
        authority = {
            "kind": "legacy-git-bootstrap",
            "task_count": len(revisions),
            "task_spec_root_sha256": legacy.sha256_json(
                {task_id: item["spec_sha256"] for task_id, item in sorted(revisions.items())}
            ),
            "legacy_git_task_projection_sha256": _legacy_git_task_projection_sha256(
                initiative_registry
            ),
            "git_projection_only_task_ids": [],
            "initiative_authority": initiative_authority,
            "does_not_establish": ["state_store_task_spec_authority"],
        }
        return initiative_registry, authority, revisions

    tasks: dict[str, legacy.Task] = {}
    revisions: dict[str, dict[str, Any]] = {}
    for task_id, item in sorted(state_tasks.items()):
        spec = item["spec"]
        digest = str(item["spec_sha256"])
        if task_specs.task_spec_digest(spec) != digest:
            raise legacy.StateError(f"authoritative TaskSpec digest drift for {task_id}")
        task = _task_from_authoritative_spec(spec, digest, decoded_json=True)
        if task.id != task_id:
            raise legacy.StateError(f"authoritative TaskSpec id drift for {task_id}")
        tasks[task_id] = task
        revisions[task_id] = {
            "revision": int(item["revision"]),
            "spec_sha256": digest,
            "spec": spec,
        }

    children_by_parent: dict[str, list[str]] = {}
    for task in tasks.values():
        if task.initiative not in initiative_registry.initiatives:
            raise legacy.StateError(
                f"authoritative TaskSpec {task.id} references unknown initiative {task.initiative}"
            )
        for dependency in task.depends_on:
            if dependency not in tasks:
                raise legacy.StateError(
                    f"authoritative TaskSpec {task.id} references unknown dependency {dependency}"
                )
        metadata = task.raw.get("metadata")
        parent_task = metadata.get("parent_task") if isinstance(metadata, dict) else None
        if parent_task is not None:
            if not isinstance(parent_task, str) or parent_task not in tasks:
                raise legacy.StateError(
                    f"authoritative TaskSpec {task.id} references unknown parent task {parent_task}"
                )
            if parent_task == task.id:
                raise legacy.StateError(f"authoritative TaskSpec {task.id} cannot parent itself")
            children_by_parent.setdefault(parent_task, []).append(task.id)
        for claim in task.claims:
            if claim.resource not in initiative_registry.resources:
                raise legacy.StateError(
                    f"authoritative TaskSpec {task.id} references unknown resource {claim.resource}"
                )

    projected = copy.copy(initiative_registry)
    projected.tasks = tasks
    projected._children_by_parent = {
        parent_task: tuple(sorted(child_tasks))
        for parent_task, child_tasks in children_by_parent.items()
    }
    git_only = sorted(set(registry.tasks) - set(tasks))
    authority = {
        "kind": "bureau-state-store-task-specs",
        "task_count": len(tasks),
        "task_spec_root_sha256": task_specs.projection_root(projection),
        "git_projection_only_task_ids": git_only,
        "initiative_authority": initiative_authority,
        "does_not_establish": ["git_task_payload_authority"],
    }
    return projected, authority, revisions


def authoritative_task_registry(
    registry: Registry, store: StateStore
) -> tuple[Registry, dict[str, Any], dict[str, dict[str, Any]]]:
    """Overlay Git contracts with StateStore lifecycle truth for operational dispatch."""
    with store.connect() as connection:
        return _authoritative_task_registry_from_connection(registry, connection)


def coordinated_claim_intent_sha256(intent: dict[str, Any]) -> str:
    payload = json.loads(json.dumps(intent))
    payload.pop("intent_sha256", None)
    return legacy.sha256_json(payload)




def _coordinated_task_action_class(task: legacy.Task) -> str:
    contract = task_approval_contract(task.raw)
    action_class = contract.get("action_class")
    if not isinstance(action_class, str) or not action_class:
        raise legacy.StateError(
            f"task {task.id} has no executable approval action class"
        )
    return action_class


def _coordinated_task_declared_required_level(task: legacy.Task) -> str | None:
    contract = task_approval_contract(task.raw)
    declared = contract.get("declared")
    if not isinstance(declared, dict):
        return None
    required_level = declared.get("required_level")
    if isinstance(required_level, str) and required_level:
        return required_level
    return None


def _coordinated_claim_approval(
    task: legacy.Task,
    *,
    worker_id: str,
    run_id: str,
    approved: bool,
    break_glass: bool,
    source: str,
) -> tuple[ApprovalEvidence, dict[str, Any]]:
    if approved and break_glass:
        raise legacy.StateError(
            "coordinated claim approval must choose operator or break-glass authority"
        )
    action_class = _coordinated_task_action_class(task)
    if break_glass:
        approval = break_glass_approval(
            source=source,
            approved=True,
            reviewer=worker_id,
            reference=run_id,
            task_id=task.id,
            scope=action_class,
            note="explicit coordinated claim break-glass approval",
        )
    else:
        approval = explicit_operator_approval(
            source=source,
            approved=approved,
            reviewer=worker_id,
            reference=run_id,
            task_id=task.id,
            scope=action_class,
        )
    decision = require_approval(
        action_class,
        approval,
        expected_reference=run_id,
        task_id=task.id,
        required_level_override=_coordinated_task_declared_required_level(task),
    )
    return approval, decision


def _coordinated_approval_from_dict(data: dict[str, Any]) -> ApprovalEvidence:
    if data.get("schema_version") != 1:
        raise legacy.StateError("coordinated claim approval schema is invalid")
    level = data.get("level")
    source = data.get("source")
    reviewer = data.get("reviewer")
    reference = data.get("reference")
    task_id = data.get("task_id")
    if not all(
        isinstance(value, str) and value
        for value in (source, reviewer, reference, task_id)
    ):
        raise legacy.StateError("coordinated claim approval identity is incomplete")
    common = {
        "source": source,
        "approved": data.get("approved") is True,
        "reviewer": reviewer,
        "reference": reference,
        "task_id": task_id,
        "scope": data.get("scope"),
        "note": data.get("note"),
    }
    if level == "operator":
        return explicit_operator_approval(**common)
    if level == "break_glass":
        return break_glass_approval(**common)
    raise legacy.StateError(
        f"unsupported coordinated claim approval level {level or '<missing>'}"
    )

def _validate_coordinated_claim_mutation_contract(contract: dict[str, Any]) -> None:
    required = {
        "schema_version",
        "idempotency_key",
        "request_sha256",
        "expected_task_revision",
        "expected_task_spec_sha256",
        "expected_task_state",
        "attempt",
    }
    if not isinstance(contract, dict) or set(contract) != required:
        raise legacy.StateError("coordinated claim mutation contract fields are not exact")
    if contract.get("schema_version") != COORDINATED_CLAIM_MUTATION_SCHEMA_VERSION:
        raise legacy.StateError("unsupported coordinated claim mutation contract schema")
    key = contract.get("idempotency_key")
    if (
        not isinstance(key, str)
        or not key
        or len(key) > COORDINATED_CLAIM_IDEMPOTENCY_MAX_LENGTH
    ):
        raise legacy.StateError("coordinated claim idempotency key is invalid")
    request_sha256 = contract.get("request_sha256")
    if (
        not isinstance(request_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", request_sha256) is None
    ):
        raise legacy.StateError("coordinated claim request digest is invalid")
    revision = contract.get("expected_task_revision")
    if revision is not None and (
        not isinstance(revision, int) or isinstance(revision, bool) or revision < 1
    ):
        raise legacy.StateError("coordinated claim expected task revision is invalid")
    spec_sha256 = contract.get("expected_task_spec_sha256")
    if (
        not isinstance(spec_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", spec_sha256) is None
    ):
        raise legacy.StateError("coordinated claim expected TaskSpec digest is invalid")
    state = contract.get("expected_task_state")
    if not isinstance(state, str) or not state:
        raise legacy.StateError("coordinated claim expected task state is invalid")
    attempt = contract.get("attempt")
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        raise legacy.StateError("coordinated claim expected attempt is invalid")


def _coordinated_claim_issuance(
    intent: dict[str, Any],
    action_class: str,
    mutation_contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    approval = intent["operator_approval"]
    base = {
        "run_id": intent["run_id"],
        "task_id": intent["task_id"],
        "worker_id": intent["worker_id"],
        "reviewer": approval["reviewer"],
        "action_class": action_class,
        "approval_level": approval["level"],
        "approval_sha256": legacy.sha256_json(approval),
        "intent_sha256": intent["intent_sha256"],
        "expires_at_unix": intent["expires_at_unix"],
    }
    if mutation_contract is None:
        return {"schema_version": 1, **base}
    _validate_coordinated_claim_mutation_contract(mutation_contract)
    return {
        "schema_version": COORDINATED_CLAIM_ISSUANCE_SCHEMA_VERSION,
        **base,
        "mutation_contract": json.loads(legacy.canonical_json(mutation_contract)),
        "intent": json.loads(legacy.canonical_json(intent)),
    }


def _validated_coordinated_claim_issuance(issuance: dict[str, Any]) -> dict[str, Any]:
    base_fields = {
        "schema_version",
        "run_id",
        "task_id",
        "worker_id",
        "reviewer",
        "action_class",
        "approval_level",
        "approval_sha256",
        "intent_sha256",
        "expires_at_unix",
    }
    if not isinstance(issuance, dict):
        raise legacy.StateError("coordinated claim issuance must be an object")
    schema_version = issuance.get("schema_version")
    if schema_version == 1:
        if set(issuance) != base_fields:
            raise legacy.StateError("coordinated claim issuance fields are not exact")
    elif schema_version == COORDINATED_CLAIM_ISSUANCE_SCHEMA_VERSION:
        if set(issuance) != base_fields | {"mutation_contract", "intent"}:
            raise legacy.StateError("coordinated claim issuance fields are not exact")
    else:
        raise legacy.StateError("coordinated claim issuance schema is invalid")
    text_fields = base_fields - {"schema_version", "expires_at_unix"}
    if not all(
        isinstance(issuance.get(field), str) and issuance[field]
        for field in text_fields
    ):
        raise legacy.StateError("coordinated claim issuance identity is incomplete")
    if not isinstance(issuance.get("expires_at_unix"), int):
        raise legacy.StateError("coordinated claim issuance expiry is invalid")
    if schema_version == COORDINATED_CLAIM_ISSUANCE_SCHEMA_VERSION:
        contract = issuance.get("mutation_contract")
        intent = issuance.get("intent")
        _validate_coordinated_claim_mutation_contract(contract)
        _validate_coordinated_claim_intent(intent)
        expected = _coordinated_claim_issuance(
            intent, issuance["action_class"], contract
        )
        if issuance != expected:
            raise legacy.StateError("coordinated claim issuance binding is invalid")
    return issuance


def _validate_coordinated_claim_intent(intent: dict[str, Any]) -> None:
    required = {
        "schema_version",
        "run_id",
        "task_id",
        "worker_id",
        "kind",
        "capabilities",
        "resource",
        "task_sha256",
        "plan_sha256",
        "required_resource_keys",
        "lease_owner_id",
        "created_at",
        "expires_at_unix",
        "workspace",
        "operator_approval",
        "runtime_truth_sha256",
        "does_not_establish",
        "intent_sha256",
    }
    if not isinstance(intent, dict) or set(intent) != required:
        raise legacy.StateError("coordinated claim intent fields are not exact")
    if intent.get("schema_version") != COORDINATED_CLAIM_INTENT_SCHEMA_VERSION:
        raise legacy.StateError("unsupported coordinated claim intent schema")
    digest = intent.get("intent_sha256")
    if digest != coordinated_claim_intent_sha256(intent):
        raise legacy.StateError("coordinated claim intent digest mismatch")
    run_id = intent.get("run_id")
    if (
        not isinstance(run_id, str)
        or re.fullmatch(r"BUR-RUN-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{10}", run_id) is None
    ):
        raise legacy.StateError("coordinated claim intent run id is invalid")
    keys = intent.get("required_resource_keys")
    if not isinstance(keys, list) or keys != sorted(set(keys)):
        raise legacy.StateError("coordinated claim resource keys are not canonical")
    capabilities = intent.get("capabilities")
    if not isinstance(capabilities, list) or capabilities != sorted(set(capabilities)):
        raise legacy.StateError("coordinated claim capabilities are not canonical")
    expires_at = intent.get("expires_at_unix")
    if not isinstance(expires_at, int):
        raise legacy.StateError("coordinated claim expiry is invalid")
    if not isinstance(intent.get("operator_approval"), dict):
        raise legacy.StateError("coordinated claim approval is invalid")
    if not isinstance(intent.get("does_not_establish"), list):
        raise legacy.StateError("coordinated claim nonclaims are invalid")


def coordinated_claim_commit_handoff(
    intent: dict[str, Any],
    mutation_contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Project the exact lease- and CAS-bound input required by claim-commit."""
    required_keys = list(intent["required_resource_keys"])
    lease_required = bool(required_keys)
    handoff = {
        "schema_version": 1,
        "claim_intent_sha256": intent["intent_sha256"],
        "run_id": intent["run_id"],
        "task_id": intent["task_id"],
        "commit_operation": "claim-commit",
        "lease_binding_required": lease_required,
        "lease_owner_id": intent["lease_owner_id"],
        "required_resource_keys": required_keys,
        "required_lease_metadata": (
            {
                "task_id": intent["task_id"],
                "run_id": intent["run_id"],
                "claim_intent_sha256": intent["intent_sha256"],
            }
            if lease_required
            else None
        ),
        "minimum_remaining_seconds": (
            COORDINATED_CLAIM_MIN_LEASE_SECONDS if lease_required else None
        ),
        "does_not_establish": [
            "Grabowski lease acquisition",
            "Bureau claim",
            "workspace creation",
            "dispatch authority",
        ],
    }
    if mutation_contract is not None:
        _validate_coordinated_claim_mutation_contract(mutation_contract)
        handoff["mutation_contract"] = json.loads(
            legacy.canonical_json(mutation_contract)
        )
        handoff["claim_intent_readback"] = {
            "operation": "claim-intent-readback",
            "idempotency_key": mutation_contract["idempotency_key"],
        }
    return handoff


def _coordinated_claim_request_sha256(
    *,
    worker_id: str,
    capabilities: tuple[str, ...],
    kind: str,
    task_id: str | None,
    resource: str | None,
    base_dir: Path | None,
    approved: bool,
    break_glass: bool,
    approval_source: str,
) -> str:
    return legacy.sha256_json(
        {
            "schema_version": 1,
            "operation": "claim-intent",
            "worker_id": worker_id,
            "capabilities": sorted(set(capabilities)),
            "kind": kind,
            "task_id": task_id,
            "resource": resource,
            "base_dir": str(base_dir.expanduser().resolve()) if base_dir else None,
            "approved": approved,
            "break_glass": break_glass,
            "approval_source": approval_source,
        }
    )


def _coordinated_claim_auto_idempotency_key(
    request_sha256: str, renewal: int = 0
) -> str:
    suffix = "" if renewal == 0 else f":renewal:{renewal}"
    return f"claim-intent:{request_sha256}{suffix}"


def _initial_task_source(connection: sqlite3.Connection, task_id: str) -> str | None:
    row = connection.execute(
        "SELECT source FROM task_spec_revisions WHERE task_id=? AND revision=1",
        (task_id,),
    ).fetchone()
    return str(row["source"]) if row is not None else None


def _uses_current_followup_baseline(task: legacy.Task, initial_source: str | None) -> bool:
    return (
        task.execution.get("baseline_commit") is None
        and initial_source == "operator-intake-authorized-proposal"
        and _task_uses_worktree_workspace(task)
    )


def _current_followup_baseline_plan(
    registry: Registry,
    store: StateStore,
    task: legacy.Task,
    *,
    runtime_identity: dict[str, Any] | None,
) -> dict[str, Any]:
    # Reuse canonical repository/remote resolution; no remote-tracking ref fallback.
    from . import fetch_orchestration, repo_scan

    working = task.execution.get("working_repository")
    if not isinstance(working, str) or not working.strip():
        raise legacy.StateError("current baseline working repository missing")
    repo = Path(working).expanduser().resolve()
    ids = [
        r.id
        for r in registry.resources.values()
        if r.type == "git-repository" and r.path and Path(r.path).expanduser().resolve() == repo
    ]
    if len(ids) != 1:
        raise legacy.StateError("current baseline repository binding is not singular")
    plan = fetch_orchestration.repo_fetch_plan(
        registry.root,
        registry,
        ids[0],
        task_id=task.id,
        state_db=store.path,
        discovery_registry_path=repo_scan.DEFAULT_DISCOVERY_REGISTRY,
        runtime_identity=runtime_identity,
    )
    if not plan["allowed"] or not plan["source"]["commit_sha"]:
        raise legacy.StateError("current baseline remote unavailable")
    return plan


def _current_followup_identity(repo: Path) -> str:
    from . import fetch_orchestration, repo_scan

    remote = repo_scan._git_read(repo, "remote", "get-url", "origin")
    if remote.returncode or not remote.stdout.strip():
        raise legacy.StateError("current baseline remote identity unavailable")
    return legacy.sha256_json(
        {
            "common_dir": str(fetch_orchestration._git_common_dir(repo)),
            "remote_url": remote.stdout.strip(),
        }
    )


def _materialize_current_followup_baseline(
    registry: Registry,
    store: StateStore,
    task: legacy.Task,
    intent: dict[str, Any],
    lease_binding: dict[str, Any] | None,
    resource_db: Path,
    *,
    runtime_identity: dict[str, Any] | None,
) -> str:
    from . import fetch_orchestration

    workspace = intent.get("workspace")
    if not isinstance(workspace, dict):
        raise legacy.StateError("current baseline workspace missing")
    expected = workspace["baseline_commit"]
    identity = intent["operator_approval"].get("current_baseline_identity_sha256")
    if identity != _current_followup_identity(Path(workspace["repository"])):
        raise legacy.StateError("current baseline repository identity changed after intent")
    plan = _current_followup_baseline_plan(
        registry, store, task, runtime_identity=runtime_identity
    )
    if (
        plan["source"]["commit_sha"] != expected
        or plan["repo"]["path"] != workspace["repository"]
        or identity != _current_followup_identity(Path(workspace["repository"]))
    ):
        raise legacy.StateError("current baseline changed after intent")
    # Only the existing task-bound live lease authorizes preclaim object import.
    if not intent["required_resource_keys"]:
        raise legacy.StateError("current baseline object import requires a lease")
    try:
        runtime_refresh.validate_live_lease_binding(
            intent,
            lease_binding,
            resource_db=resource_db,
            min_remaining_seconds=COORDINATED_CLAIM_MIN_LEASE_SECONDS,
            required_metadata={
                "task_id": task.id,
                "run_id": intent["run_id"],
                "claim_intent_sha256": intent["intent_sha256"],
            },
        )
    except runtime_refresh.RuntimeRefreshError as exc:
        raise legacy.StateError(f"current baseline lease validation failed: {exc.code}") from exc
    repo = Path(workspace["repository"])
    if _git(repo, "cat-file", "-e", f"{expected}^{{commit}}", check=False).returncode:
        # Import only Git objects, never change branch, FETCH_HEAD, or tracking refs.
        result = fetch_orchestration._run_git_write(
            repo,
            [
                "fetch",
                "--no-tags",
                "--no-write-fetch-head",
                "--no-recurse-submodules",
                "--refmap=",
                plan["source"]["remote"],
                plan["source"]["ref"],
            ],
        )
        if result.returncode:
            raise legacy.StateError("current baseline object import failed")
        after = _current_followup_baseline_plan(
            registry, store, task, runtime_identity=runtime_identity
        )
        if after["source"] != plan["source"] or after["repo"] != plan["repo"]:
            raise legacy.StateError("current baseline changed during object import")
    if _git(repo, "cat-file", "-t", expected, check=False).stdout.strip() != "commit":
        raise legacy.StateError("current baseline exact commit unavailable")
    return expected


def _workspace_baseline_for_task(registry: Registry, task: legacy.Task) -> str | None:
    baseline = task.execution.get("baseline_commit")
    initiative = registry.initiatives[task.initiative]
    if baseline is None and initiative.current_plan:
        working = task.execution.get("working_repository")
        plan_repository = initiative.current_plan.get("repository")
        if working and Path(working).name == plan_repository:
            baseline = initiative.current_plan.get("commit")
    return baseline


def _task_uses_worktree_workspace(task: legacy.Task) -> bool:
    return any(claim.isolation == "worktree" for claim in task.claims) or (
        task.execution.get("workspace_isolation") == "worktree"
    )


def _planned_workspace(
    registry: Registry,
    task: legacy.Task,
    run_id: str,
    base_dir: Path | None,
    baseline: str | None,
) -> dict[str, Any] | None:
    if not _task_uses_worktree_workspace(task):
        return None
    repository = task.execution.get("working_repository")
    if not isinstance(repository, str) or not repository.strip():
        raise legacy.StateError(f"task {task.id} has no working_repository")
    repo = Path(repository).expanduser().resolve()
    source_head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    if baseline is None:
        origin_main = _git(
            repo, "rev-parse", "--verify", "origin/main", check=False
        )
        baseline = (
            origin_main.stdout.strip()
            if origin_main.returncode == 0 and origin_main.stdout.strip()
            else source_head
        )
    root = base_dir.resolve() if base_dir else repo.parent / ".bureau-worktrees"
    destination = (root / run_id).resolve()
    branch_task = re.sub(r"[^A-Za-z0-9._-]+", "-", task.id).lower()
    branch = f"bureau/{branch_task}/{run_id.rsplit('-', 1)[-1].lower()}"
    return {
        "repository": str(repo),
        "workspace_path": str(destination),
        "workspace_branch": branch,
        "baseline_commit": baseline,
        "source_head_at_intent": source_head,
    }


class OpenPullRequestObservationError(RuntimeError):
    """Raised when claim-time open pull-request observation is inconclusive."""


def github_repository_from_remote_url(remote_url: str) -> str | None:
    """Return owner/repo for GitHub remotes in common SSH/HTTPS forms."""
    value = remote_url.strip()
    if not value:
        return None
    if value.endswith(".git"):
        value = value[:-4]
    marker = "github.com/"
    if value.startswith("git@github.com:"):
        path = value.removeprefix("git@github.com:")
    elif ":" in value and value.split(":", 1)[0].endswith("@github.com"):
        path = value.split(":", 1)[1]
    elif marker in value:
        path = value.split(marker, 1)[1]
    else:
        return None
    path = path.strip("/")
    parts = path.split("/")
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    return f"{parts[0]}/{parts[1]}"


def _github_repository_for_path(path: Path) -> str | None:
    try:
        repository = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--git-dir"],
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OpenPullRequestObservationError(
            f"cannot inspect git repository for {path}: {exc}"
        ) from exc
    if repository.returncode != 0:
        detail = repository.stderr.strip() or repository.stdout.strip() or "no diagnostic"
        raise OpenPullRequestObservationError(
            f"cannot inspect git repository for {path}: {detail}"
        )

    try:
        remotes = subprocess.run(
            ["git", "-C", str(path), "remote"],
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OpenPullRequestObservationError(
            f"cannot list git remotes for {path}: {exc}"
        ) from exc
    if remotes.returncode != 0:
        detail = remotes.stderr.strip() or remotes.stdout.strip() or "no diagnostic"
        raise OpenPullRequestObservationError(
            f"cannot list git remotes for {path}: {detail}"
        )
    if "origin" not in {line.strip() for line in remotes.stdout.splitlines()}:
        # A valid local-only repository without an origin cannot have GitHub PRs.
        # Missing paths and non-repositories already failed closed above.
        return None

    try:
        result = subprocess.run(
            ["git", "-C", str(path), "remote", "get-url", "origin"],
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OpenPullRequestObservationError(
            f"cannot resolve git remote for {path}: {exc}"
        ) from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "no diagnostic"
        raise OpenPullRequestObservationError(
            f"cannot resolve git remote for {path}: {detail}"
        )
    return github_repository_from_remote_url(result.stdout.strip())


DEFAULT_OPEN_PR_CLAIM_GUARD_LIMIT = 500


def _open_pr_claim_guard_limit() -> int:
    configured = os.environ.get("BUREAU_OPEN_PR_CLAIM_GUARD_LIMIT")
    if configured is None:
        return DEFAULT_OPEN_PR_CLAIM_GUARD_LIMIT
    try:
        value = int(configured)
    except ValueError:
        return DEFAULT_OPEN_PR_CLAIM_GUARD_LIMIT
    if value < 1:
        return DEFAULT_OPEN_PR_CLAIM_GUARD_LIMIT
    return value


DEFAULT_OPEN_PR_CLAIM_GUARD_WORKERS = 16
MAX_OPEN_PR_CLAIM_GUARD_WORKERS = 32

DEFAULT_OPEN_PR_FILE_LIMIT = 3000
MAX_OPEN_PR_FILE_LIMIT = 3000
OPEN_PR_SCOPE_SCHEMA_VERSION = 1
_GIT_OID_RE = re.compile(r"^[0-9a-f]{40}$")
_OPEN_PR_FILE_STATUSES = frozenset(
    {"added", "removed", "modified", "renamed", "copied", "changed", "unchanged"}
)


def _open_pr_file_limit() -> int:
    configured = os.environ.get("BUREAU_OPEN_PR_CLAIM_GUARD_FILE_LIMIT")
    if configured is None:
        return DEFAULT_OPEN_PR_FILE_LIMIT
    try:
        value = int(configured)
    except ValueError:
        return DEFAULT_OPEN_PR_FILE_LIMIT
    if value < 1:
        return DEFAULT_OPEN_PR_FILE_LIMIT
    return min(value, MAX_OPEN_PR_FILE_LIMIT)


def _native_oversize_file_scope_eligible(changed_files: int) -> bool:
    # Preserve an explicitly lowered observation budget. The native fallback
    # solves GitHub's fixed API ceiling, not a local operator's stricter limit.
    return (
        _open_pr_file_limit() == MAX_OPEN_PR_FILE_LIMIT
        and changed_files >= MAX_OPEN_PR_FILE_LIMIT
    )


def _native_oversize_pr_raw_files(
    path: Path, repository: str, base_oid: str, head_oid: str, changed_files: int,
) -> list[dict[str, str]]:
    """Read the complete immutable PR tree delta without GitHub's file API cap."""
    if not _native_oversize_file_scope_eligible(changed_files) or changed_files > 20_000:
        raise OpenPullRequestObservationError("native PR file scope exceeds observation budget")
    try:
        if not path.is_absolute():
            raise ValueError("repository path is not absolute")
        path = path.resolve(strict=True)

        def git(*args: str) -> bytes:
            return _own_pr_convergence_git(path, *args)

        if (
            git("rev-parse", "--show-toplevel").decode("utf-8").removesuffix("\n") != str(path)
            or github_repository_from_remote_url(
                git("remote", "get-url", "origin").decode("utf-8").strip()
            ) != repository.casefold()
            or git("rev-parse", "--is-shallow-repository").strip() != b"false"
        ):
            raise ValueError("repository identity or history is incomplete")
        for oid in (base_oid, head_oid):
            if not _GIT_OID_RE.fullmatch(oid) or git("cat-file", "-t", oid).strip() != b"commit":
                raise ValueError("PR object is not an exact commit")
        bases = git("merge-base", "--all", base_oid, head_oid).decode("ascii").splitlines()
        if len(bases) != 1 or not _GIT_OID_RE.fullmatch(bases[0]):
            raise ValueError("PR merge-base is ambiguous")
        # No rename detection: both the removed and added path stay in the
        # conflict set. If GitHub counts differently, retain the blocker.
        raw = git("diff", "--name-status", "-z", "--no-renames", "--no-ext-diff",
                  "--no-textconv", "--no-color", "--no-relative",
                  "--ignore-submodules=none", bases[0], head_oid, "--")
        if len(raw) > 8 * 1024 * 1024 or not raw.endswith(b"\0"):
            raise ValueError("native PR file output is incomplete or over budget")
        fields = raw[:-1].split(b"\0")
        if len(fields) != 2 * changed_files:
            raise ValueError("native PR changedFiles count mismatch")
        statuses = {b"A": "added", b"D": "removed", b"M": "modified", b"T": "changed"}
        files = []
        seen = set()
        for index in range(0, len(fields), 2):
            status = statuses.get(fields[index])
            name = _canonical_repo_relative_path(
                fields[index + 1].decode("utf-8"), label="native PR file path"
            )
            if status is None or name in seen:
                raise ValueError("native PR file status or path is ambiguous")
            seen.add(name)
            files.append({"filename": name, "status": status})
        return files
    except (OSError, UnicodeError, ValueError, legacy.StateError) as exc:
        raise OpenPullRequestObservationError(
            f"native PR file scope unavailable for {repository}: {exc}"
        ) from exc


def _canonical_repo_relative_path(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value or "\\" in value:
        raise OpenPullRequestObservationError(f"{label} is not canonical repository-relative text")
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or value in {".", ".."}
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise OpenPullRequestObservationError(f"{label} is not a safe repository-relative path")
    canonical = path.as_posix()
    if canonical != value:
        raise OpenPullRequestObservationError(f"{label} is not canonically normalized")
    return canonical


def _github_pull_request_rest_raw_files(repository: str, number: int) -> list[Any]:
    binary = os.environ.get("BUREAU_GH_BIN", "gh")
    try:
        result = subprocess.run(
            [
                binary,
                "api",
                "--paginate",
                "--slurp",
                f"repos/{repository}/pulls/{number}/files?per_page=100",
            ],
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OpenPullRequestObservationError(
            f"cannot observe pull request files for {repository}#{number}: {exc}"
        ) from exc
    if result.returncode != 0:
        detail = "\n".join(part for part in (result.stdout.strip(), result.stderr.strip()) if part)
        raise OpenPullRequestObservationError(
            f"gh api pull request files failed for {repository}#{number}: "
            f"{detail or 'no diagnostic'}"
        )
    try:
        pages = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise OpenPullRequestObservationError(
            f"gh api pull request files returned invalid JSON for {repository}#{number}: {exc}"
        ) from exc
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        raise OpenPullRequestObservationError(
            f"gh api pull request files returned invalid pagination for {repository}#{number}"
        )
    raw_files = [item for page in pages for item in page]
    return raw_files


def _github_pull_request_file_scope(
    repository: str,
    number: int,
    *,
    base_oid: str,
    head_oid: str,
    expected_changed_files: int,
    graphql_files: Any = None,
    local_repository: Path | None = None,
) -> dict[str, Any]:
    if (
        not isinstance(expected_changed_files, int)
        or isinstance(expected_changed_files, bool)
        or expected_changed_files < 0
    ):
        raise OpenPullRequestObservationError(
            f"open PR {repository}#{number} has invalid changedFiles count"
        )
    native = (
        local_repository is not None
        and _native_oversize_file_scope_eligible(expected_changed_files)
    )
    # gh pr list can include the complete changed-file list in its single
    # GraphQL observation. Only reuse it when coverage and change types are
    # provable; renames need REST's previous_filename and use the old route.
    graphql_statuses = {
        "ADDED": "added",
        "DELETED": "removed",
        "MODIFIED": "modified",
        "COPIED": "copied",
        "CHANGED": "changed",
        "UNCHANGED": "unchanged",
    }
    if native:
        assert local_repository is not None
        raw_files = _native_oversize_pr_raw_files(
            local_repository, repository, base_oid, head_oid, expected_changed_files
        )
    elif (
        isinstance(graphql_files, list)
        and len(graphql_files) == expected_changed_files
        and all(
            isinstance(item, dict) and item.get("changeType") in graphql_statuses
            for item in graphql_files
        )
    ):
        raw_files = [
            {"filename": item.get("path"), "status": graphql_statuses[item["changeType"]]}
            for item in graphql_files
        ]
    else:
        raw_files = _github_pull_request_rest_raw_files(repository, number)
    if len(raw_files) != expected_changed_files:
        raise OpenPullRequestObservationError(
            f"open PR {repository}#{number} changedFiles mismatch: "
            f"expected {expected_changed_files}, observed {len(raw_files)}"
        )
    if len(raw_files) >= _open_pr_file_limit() and not native:
        raise OpenPullRequestObservationError(
            "open PR file observation reached BUREAU_OPEN_PR_CLAIM_GUARD_FILE_LIMIT "
            f"({_open_pr_file_limit()}) for {repository}#{number}; "
            "coverage is bounded and fails closed"
        )
    files: list[dict[str, str]] = []
    changed_paths: set[str] = set()
    for index, item in enumerate(raw_files):
        if not isinstance(item, dict):
            raise OpenPullRequestObservationError(
                f"pull request file {index} for {repository}#{number} is not an object"
            )
        status = item.get("status")
        if status not in _OPEN_PR_FILE_STATUSES:
            raise OpenPullRequestObservationError(
                f"pull request file {index} for {repository}#{number} has unsupported status"
            )
        filename = _canonical_repo_relative_path(
            item.get("filename"), label=f"pull request file {index} filename"
        )
        record = {"path": filename, "status": status}
        changed_paths.add(filename)
        previous = item.get("previous_filename")
        if status == "renamed":
            previous_path = _canonical_repo_relative_path(
                previous, label=f"pull request file {index} previous_filename"
            )
            record["previous_path"] = previous_path
            changed_paths.add(previous_path)
        elif previous is not None:
            raise OpenPullRequestObservationError(
                f"pull request file {index} for {repository}#{number} has unexpected "
                "previous_filename"
            )
        files.append(record)
    normalized_files = sorted(
        files, key=lambda item: (item["path"], item["status"], item.get("previous_path", ""))
    )
    normalized_paths = sorted(changed_paths)
    paths_sha256 = legacy.sha256_json(
        {"schema_version": OPEN_PR_SCOPE_SCHEMA_VERSION, "changed_paths": normalized_paths}
    )
    material = {
        "schema_version": OPEN_PR_SCOPE_SCHEMA_VERSION,
        "repository": repository,
        "number": number,
        "base_oid": base_oid,
        "head_oid": head_oid,
        "changed_files": expected_changed_files,
        "files": normalized_files,
        "changed_paths": normalized_paths,
        "changed_paths_sha256": paths_sha256,
    }
    return {**material, "file_scope_sha256": legacy.sha256_json(material)}


def _open_pr_head_origin(
    repository: str, head_repository: Any, head_branch: Any, base_branch: Any,
    cross_repository: Any,
) -> dict[str, Any] | None:
    if (
        not isinstance(head_repository, str)
        or not legacy.GITHUB_REPOSITORY_SLUG_RE.fullmatch(head_repository)
        or not isinstance(head_branch, str) or not head_branch
        or not isinstance(base_branch, str) or not base_branch
        or type(cross_repository) is not bool
        or cross_repository != (head_repository.casefold() != repository.casefold())
    ):
        return None
    return {
        "head_repository": head_repository.casefold(),
        "head_branch": head_branch,
        "base_branch": base_branch,
        "cross_repository": cross_repository,
    }


def _graphql_pr_head_origin(repository: str, row: dict[str, Any]) -> dict[str, Any] | None:
    head = row.get("headRepository")
    return _open_pr_head_origin(
        repository, head.get("nameWithOwner") if isinstance(head, dict) else None,
        row.get("headRefName"), row.get("baseRefName"), row.get("isCrossRepository"),
    )


def _rest_pr_head_origin(repository: str, row: dict[str, Any]) -> dict[str, Any] | None:
    head, base = row.get("head"), row.get("base")
    if not isinstance(head, dict) or not isinstance(base, dict):
        return None
    head_repo = head.get("repo")
    base_repo = base.get("repo")
    slug = head_repo.get("full_name") if isinstance(head_repo, dict) else None
    base_slug = base_repo.get("full_name") if isinstance(base_repo, dict) else None
    if not isinstance(slug, str) or not isinstance(base_slug, str):
        return None
    if base_slug.casefold() != repository.casefold():
        return None
    return _open_pr_head_origin(
        repository, slug, head.get("ref"), base.get("ref"),
        slug.casefold() != repository.casefold(),
    )


def _github_pull_request_identity(repository: str, number: int) -> dict[str, Any]:
    binary = os.environ.get("BUREAU_GH_BIN", "gh")
    try:
        result = subprocess.run(
            [binary, "api", f"repos/{repository}/pulls/{number}"],
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OpenPullRequestObservationError(
            f"cannot revalidate pull request identity for {repository}#{number}: {exc}"
        ) from exc
    if result.returncode != 0:
        detail = "\n".join(
            part for part in (result.stdout.strip(), result.stderr.strip()) if part
        )
        raise OpenPullRequestObservationError(
            f"gh api pull request identity failed for {repository}#{number}: "
            f"{detail or 'no diagnostic'}"
        )
    try:
        value = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise OpenPullRequestObservationError(
            f"gh api pull request identity returned invalid JSON for "
            f"{repository}#{number}: {exc}"
        ) from exc
    if not isinstance(value, dict) or value.get("state") != "open":
        raise OpenPullRequestObservationError(
            f"open PR {repository}#{number} is no longer open during file observation"
        )
    base = value.get("base")
    head = value.get("head")
    base_oid = base.get("sha") if isinstance(base, dict) else None
    head_oid = head.get("sha") if isinstance(head, dict) else None
    changed_files = value.get("changed_files")
    if (
        not isinstance(base_oid, str)
        or _GIT_OID_RE.fullmatch(base_oid) is None
        or not isinstance(head_oid, str)
        or _GIT_OID_RE.fullmatch(head_oid) is None
        or not isinstance(changed_files, int)
        or isinstance(changed_files, bool)
        or changed_files < 0
    ):
        raise OpenPullRequestObservationError(
            f"open PR {repository}#{number} identity readback is invalid"
        )
    return {
        "base_oid": base_oid,
        "head_oid": head_oid,
        "changed_files": changed_files,
        "head_origin": _rest_pr_head_origin(repository, value),
    }


def _open_pr_claim_guard_workers(repository_count: int) -> int:
    if repository_count <= 1:
        return max(repository_count, 1)
    configured = os.environ.get("BUREAU_OPEN_PR_CLAIM_GUARD_WORKERS")
    if configured is None:
        value = DEFAULT_OPEN_PR_CLAIM_GUARD_WORKERS
    else:
        try:
            value = int(configured)
        except ValueError:
            value = DEFAULT_OPEN_PR_CLAIM_GUARD_WORKERS
    if value < 1:
        value = DEFAULT_OPEN_PR_CLAIM_GUARD_WORKERS
    return min(value, MAX_OPEN_PR_CLAIM_GUARD_WORKERS, repository_count)


def _github_open_pull_requests_rest(repository: str) -> list[dict[str, Any]]:
    """Observe open PR metadata when the GraphQL quota is unavailable."""
    binary = os.environ.get("BUREAU_GH_BIN", "gh")
    try:
        result = subprocess.run(
            [binary, "api", "--paginate", "--slurp",
             f"repos/{repository}/pulls?state=open&per_page=100"],
            text=True, capture_output=True, check=False, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OpenPullRequestObservationError(
            f"cannot observe REST open pull requests for {repository}: {exc}"
        ) from exc
    if result.returncode != 0:
        detail = "\n".join(part for part in (result.stdout.strip(), result.stderr.strip()) if part)
        raise OpenPullRequestObservationError(
            f"gh api open pull requests failed for {repository}: {detail or 'no diagnostic'}"
        )
    try:
        pages = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise OpenPullRequestObservationError(
            f"REST open PR observation returned invalid JSON for {repository}"
        ) from exc
    if (
        not isinstance(pages, list) or not pages
        or any(not isinstance(page, list) or len(page) > 100 for page in pages)
        or any(len(page) != 100 for page in pages[:-1])
    ):
        raise OpenPullRequestObservationError(
            f"REST open PR observation returned invalid pagination for {repository}"
        )
    rows = [item for page in pages for item in page]
    if len(rows) >= _open_pr_claim_guard_limit():
        raise OpenPullRequestObservationError(
            "open PR observation reached BUREAU_OPEN_PR_CLAIM_GUARD_LIMIT "
            f"({_open_pr_claim_guard_limit()}); coverage is bounded and fails closed"
        )
    seen: set[int] = set()
    normalized = []
    for item in rows:
        if not isinstance(item, dict):
            raise OpenPullRequestObservationError(f"invalid REST open PR row for {repository}")
        number = item.get("number")
        base, head = item.get("base"), item.get("head")
        labels, body = item.get("labels"), item.get("body")
        if (
            item.get("state") != "open" or type(number) is not int or number < 1
            or number in seen
            or not all(isinstance(ref, dict) and isinstance(ref.get("ref"), str)
                       and ref["ref"] and isinstance(ref.get("sha"), str)
                       and _GIT_OID_RE.fullmatch(ref["sha"]) for ref in (base, head))
            or not isinstance(item.get("title"), str)
            or not isinstance(item.get("html_url"), str) or not item["html_url"]
            or "body" not in item or (body is not None and not isinstance(body, str))
            or not isinstance(labels, list)
            or any(not isinstance(label, dict) or not isinstance(label.get("name"), str)
                   for label in labels)
        ):
            raise OpenPullRequestObservationError(
                f"invalid or duplicate REST open PR metadata for {repository}#{number}"
            )
        seen.add(number)
        normalized.append({
            "number": number, "title": item["title"], "url": item["html_url"],
            "headRefName": head["ref"], "headRefOid": head["sha"],
            "baseRefName": base["ref"], "baseRefOid": base["sha"],
            "body": body or "", "labels": labels,
            "headOrigin": _rest_pr_head_origin(repository, item),
        })
    return normalized


def _github_secondary_throttle(detail: str) -> bool:
    diagnostic = detail.lower()
    return any(
        marker in diagnostic
        for marker in ("secondary rate limit", "secondary rate-limit",
                       "secondary_rate_limit", "http 429", "retry-after")
    )


def _github_graphql_primary_exhausted(detail: str) -> bool:
    """Recognize primary exhaustion, not ambiguous provider or secondary errors."""
    diagnostic = detail.lower()
    return not _github_secondary_throttle(detail) and (
        "graphql_rate_limit" in diagnostic
        or ("graphql" in diagnostic and (
            "api rate limit exceeded" in diagnostic
            or "api rate limit already exceeded" in diagnostic
        ))
    )


def _revalidate_open_pull_request_batch(
    repository: str, observed: list[dict[str, Any]], *,
    graphql_primary_exhausted: Event | None = None,
) -> bool:
    """Re-read exact identities together after file observation.

    A failed optional batch can use the original per-PR REST readback.
    A contradictory successful response is evidence of drift, not a fallback
    opportunity. Secondary throttling must not trigger a burst of REST reads.
    """
    if graphql_primary_exhausted is not None and graphql_primary_exhausted.is_set():
        return False
    binary = os.environ.get("BUREAU_GH_BIN", "gh")
    try:
        result = subprocess.run(
            [
                binary, "pr", "list", "--repo", repository, "--state", "open",
                "--limit", str(_open_pr_claim_guard_limit()), "--json",
                "number,baseRefOid,headRefOid,changedFiles,headRefName,baseRefName,"
                "headRepository,isCrossRepository",
            ],
            text=True, capture_output=True, check=False, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        detail = "\n".join(
            part for part in (result.stdout.strip(), result.stderr.strip()) if part
        )
        if _github_secondary_throttle(detail):
            raise OpenPullRequestObservationError(
                f"open PR identity batch throttled for {repository}: {detail}"
            )
        if graphql_primary_exhausted is not None and _github_graphql_primary_exhausted(detail):
            graphql_primary_exhausted.set()
        return False
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise OpenPullRequestObservationError(
            f"open PR identity batch returned invalid JSON for {repository}"
        ) from exc
    expected = {
        item["number"]: (item["baseRefOid"], item["headRefOid"], item["changedFiles"])
        for item in observed
    }
    if (
        len(expected) != len(observed)
        or not isinstance(rows, list)
        or len(rows) >= _open_pr_claim_guard_limit()
    ):
        raise OpenPullRequestObservationError(
            f"open PR identity batch has invalid or incomplete coverage for {repository}"
        )
    identities = {}
    observed_by_number = {item["number"]: item for item in observed}
    for row in rows:
        if not isinstance(row, dict):
            raise OpenPullRequestObservationError(f"invalid PR identity batch row for {repository}")
        number = row.get("number")
        base, head, count = row.get("baseRefOid"), row.get("headRefOid"), row.get("changedFiles")
        if (
            type(number) is not int or number < 1 or number in identities
            or not isinstance(base, str) or _GIT_OID_RE.fullmatch(base) is None
            or not isinstance(head, str) or _GIT_OID_RE.fullmatch(head) is None
            or type(count) is not int or count < 0
        ):
            raise OpenPullRequestObservationError(
                f"invalid or duplicate PR identity batch row for {repository}"
            )
        identities[number] = (base, head, count)
        original = observed_by_number.get(number)
        if original is not None:
            current_origin = _graphql_pr_head_origin(repository, row)
            if original.get("headOrigin") != current_origin:
                if original.get("headOrigin") is not None and current_origin is not None:
                    raise OpenPullRequestObservationError(
                        "open PR head origin changed during file observation for "
                        f"{repository}#{number}"
                    )
                original["headOrigin"] = None
    if identities != expected:
        raise OpenPullRequestObservationError(
            f"open PR inventory or identity changed during file observation for {repository}"
        )
    return True


def _revalidate_open_pull_request_identity(
    repository: str, item: dict[str, Any]
) -> None:
    number = item["number"]
    identity = _github_pull_request_identity(repository, number)
    expected_identity = {
        "base_oid": item["baseRefOid"],
        "head_oid": item["headRefOid"],
        "changed_files": item["changedFiles"],
    }
    current_origin = identity.get("head_origin")
    if {key: identity.get(key) for key in expected_identity} != expected_identity:
        raise OpenPullRequestObservationError(
            f"open PR {repository}#{number} identity changed during file observation"
        )
    if item.get("headOrigin") != current_origin:
        if item.get("headOrigin") is not None and current_origin is not None:
            raise OpenPullRequestObservationError(
                f"open PR {repository}#{number} head origin changed during file observation"
            )
        item["headOrigin"] = None


def _github_open_pull_requests(
    repository: str, *, graphql_primary_exhausted: Event | None = None,
    defer_large_file_scopes: bool = False,
) -> list[dict[str, Any]]:
    rest_inventory = (
        graphql_primary_exhausted is not None and graphql_primary_exhausted.is_set()
    )
    if rest_inventory:
        value = _github_open_pull_requests_rest(repository)
    else:
        binary = os.environ.get("BUREAU_GH_BIN", "gh")
        limit = str(_open_pr_claim_guard_limit())
        try:
            result = subprocess.run(
                [
                    binary,
                    "pr",
                    "list",
                    "--repo",
                    repository,
                    "--state",
                    "open",
                    "--limit",
                    limit,
                    "--json",
                    "number,title,headRefName,headRefOid,baseRefName,baseRefOid,"
                    "changedFiles,url,body,labels,files,headRepository,isCrossRepository",
                ],
                text=True,
                capture_output=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise OpenPullRequestObservationError(
                f"cannot observe open pull requests for {repository}: {exc}"
            ) from exc
        if result.returncode != 0:
            detail = "\n".join(
                part for part in (result.stdout.strip(), result.stderr.strip()) if part
            )
            diagnostic = detail.lower()
            if _github_secondary_throttle(detail):
                raise OpenPullRequestObservationError(
                    f"open PR inventory throttled for {repository}: {detail}"
                )
            if "graphql_rate_limit" not in diagnostic and not (
                "graphql" in diagnostic and "rate limit" in diagnostic
            ):
                raise OpenPullRequestObservationError(
                    f"gh pr list failed for {repository}: {detail or 'no diagnostic'}"
                )
            if graphql_primary_exhausted is not None and _github_graphql_primary_exhausted(detail):
                graphql_primary_exhausted.set()
            value = _github_open_pull_requests_rest(repository)
            rest_inventory = True
        else:
            try:
                value = json.loads(result.stdout or "[]")
            except json.JSONDecodeError as exc:
                raise OpenPullRequestObservationError(
                    f"gh pr list returned invalid JSON for {repository}: {exc}"
                ) from exc
    if not isinstance(value, list):
        raise OpenPullRequestObservationError(f"gh pr list returned non-list JSON for {repository}")
    if len(value) >= _open_pr_claim_guard_limit():
        raise OpenPullRequestObservationError(
            "open PR observation reached BUREAU_OPEN_PR_CLAIM_GUARD_LIMIT "
            f"({_open_pr_claim_guard_limit()}); coverage is bounded and fails closed"
        )
    # For ordinary inventory and explicitly reduced limits, fail closed before
    # costly file requests. Targeted admission may resolve the API ceiling
    # from complete local Git objects after repository attribution.
    for item in value:
        if isinstance(item, dict):
            count = item.get("changedFiles")
            if (
                isinstance(count, int)
                and not isinstance(count, bool)
                and count >= _open_pr_file_limit()
                and not (defer_large_file_scopes and _native_oversize_file_scope_eligible(count))
            ):
                raise OpenPullRequestObservationError(
                    "open PR file observation reached BUREAU_OPEN_PR_CLAIM_GUARD_FILE_LIMIT "
                    f"({_open_pr_file_limit()}) for {repository}#{item.get('number')}; "
                    "coverage is bounded and fails closed"
                )

    batch_readback = not rest_inventory and len(value) > 1

    def observe_one(indexed: tuple[int, Any]) -> dict[str, Any]:
        index, item = indexed
        if not isinstance(item, dict):
            raise OpenPullRequestObservationError(
                f"open PR observation item {index} for {repository} is not an object"
            )
        number = item.get("number")
        base_oid = item.get("baseRefOid")
        head_oid = item.get("headRefOid")
        changed_files = item.get("changedFiles")
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            raise OpenPullRequestObservationError(
                f"open PR observation item {index} for {repository} has invalid number"
            )
        if not isinstance(base_oid, str) or _GIT_OID_RE.fullmatch(base_oid) is None:
            raise OpenPullRequestObservationError(
                f"open PR {repository}#{number} has invalid base OID"
            )
        if not isinstance(head_oid, str) or _GIT_OID_RE.fullmatch(head_oid) is None:
            raise OpenPullRequestObservationError(
                f"open PR {repository}#{number} has invalid head OID"
            )
        if rest_inventory:
            # The list endpoint does not provide changed_files. Bind the detail
            # response to the enumerated revision before reading its file pages.
            initial = _github_pull_request_identity(repository, number)
            if initial["base_oid"] != base_oid or initial["head_oid"] != head_oid:
                raise OpenPullRequestObservationError(
                    f"open PR {repository}#{number} identity changed before file observation"
                )
            changed_files = initial["changed_files"]
            if changed_files >= _open_pr_file_limit() and not (
                defer_large_file_scopes and _native_oversize_file_scope_eligible(changed_files)
            ):
                raise OpenPullRequestObservationError(
                    "open PR file observation reached BUREAU_OPEN_PR_CLAIM_GUARD_FILE_LIMIT "
                    f"({_open_pr_file_limit()}) for {repository}#{number}; "
                    "coverage is bounded and fails closed"
                )
            item = {**item, "changedFiles": changed_files}
        if (
            not isinstance(changed_files, int)
            or isinstance(changed_files, bool)
            or changed_files < 0
        ):
            raise OpenPullRequestObservationError(
                f"open PR {repository}#{number} has invalid changedFiles count"
            )
        # Targeted admission can defer the API ceiling to the registered
        # local repository, as well as ordinary truncated GraphQL inventories.
        # All PR identities are still revalidated in this observation pass.
        files = item.get("files")
        deferred = defer_large_file_scopes and (
            _native_oversize_file_scope_eligible(changed_files)
            or (not rest_inventory and changed_files > 100
                and isinstance(files, list) and len(files) < changed_files)
        )
        file_scope = None if deferred else _github_pull_request_file_scope(
            repository,
            number,
            base_oid=base_oid,
            head_oid=head_oid,
            expected_changed_files=changed_files,
            graphql_files=files,
        )
        observed = {
            **item, "fileScope": file_scope,
            "headOrigin": (
                item.get("headOrigin") if rest_inventory
                else _graphql_pr_head_origin(repository, item)
            ),
        }
        # Never accept a deferred marker supplied by an observation payload.
        observed.pop("fileScopeDeferred", None)
        if deferred:
            observed["fileScopeDeferred"] = True
        if not batch_readback:
            revalidate_one(observed)
        return observed

    def revalidate_one(item: dict[str, Any]) -> None:
        _revalidate_open_pull_request_identity(repository, item)

    if len(value) < 2:
        return [observe_one(pair) for pair in enumerate(value)]
    # Preserve independent file-read concurrency and input ordering. For a
    # successful GraphQL inventory, batch the final identity readback once.
    # A REST inventory already indicates unavailable GraphQL quota.
    with ThreadPoolExecutor(
        max_workers=min(4, len(value)), thread_name_prefix="bureau-pr-detail"
    ) as pool:
        observed = list(pool.map(observe_one, enumerate(value)))
        if batch_readback and not _revalidate_open_pull_request_batch(
            repository, observed, graphql_primary_exhausted=graphql_primary_exhausted
        ):
            list(pool.map(revalidate_one, observed))
        return observed


def _batch_empty_open_pr_observation(
    repositories: tuple[str, ...],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str], bool]:
    """Observe empty repositories and exact scoped absence without a second request."""
    aliases = {f"r{i}": repo for i, repo in enumerate(repositories)}
    fields = []
    for alias, repo in aliases.items():
        if not legacy.GITHUB_REPOSITORY_SLUG_RE.fullmatch(repo):
            return {}, {}, False
        owner, name = repo.split("/", 1)
        fields.append(
            f"{alias}:repository(owner:{json.dumps(owner)},name:{json.dumps(name)})"
            "{nameWithOwner pullRequests(states:OPEN,first:1){totalCount}}"
        )
    binary = os.environ.get("BUREAU_GH_BIN", "gh")
    try:
        response = subprocess.run(
            [binary, "api", "graphql", "-f", "query=query { " + " ".join(fields) + " }"],
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return {}, {}, False

    def global_failure(detail: str):
        if response.returncode and _github_graphql_primary_exhausted("GraphQL: " + detail):
            return {}, {}, True
        if response.returncode and _github_secondary_throttle(detail):
            return (
                {},
                {repo: f"open PR inventory throttled for {repo}" for repo in repositories},
                False,
            )
        return {}, {}, False

    # The CLI reports rc=1 for partial GraphQL errors. Structured per-alias
    # data is authoritative for those aliases, not transport debug headers.
    try:
        payload = json.loads(response.stdout)
    except (ValueError, TypeError):
        # Never mistake verbose HTTP header inventories for an actual Retry-After.
        diagnostic = "\n".join(
            line
            for line in response.stderr.splitlines()
            if line.lstrip().startswith(("gh:", "GraphQL:"))
        )
        return global_failure(diagnostic)
    if not isinstance(payload, dict):
        return {}, {}, False
    data = payload.get("data")
    errors = payload.get("errors", [])
    if not isinstance(errors, list) or any(not isinstance(err, dict) for err in errors):
        return {}, {}, False
    if response.returncode and not errors:
        diagnostic = "\n".join(
            line
            for line in response.stderr.splitlines()
            if line.lstrip().startswith(("gh:", "GraphQL:"))
        )
        return global_failure(diagnostic)

    def error_detail(err: dict[str, Any]) -> str:
        return " ".join(str(err.get(field) or "") for field in ("type", "message"))

    if not isinstance(data, dict):
        return global_failure("\n".join(error_detail(err) for err in errors))

    by_alias: dict[str, list[dict[str, Any]]] = {}
    for err in errors:
        path = err.get("path")
        if (
            not isinstance(path, list)
            or not path
            or not isinstance(path[0], str)
            or path[0] not in aliases
        ):
            return global_failure("\n".join(error_detail(err) for err in errors))
        by_alias.setdefault(path[0], []).append(err)

    empty: dict[str, list[dict[str, Any]]] = {}
    failed: dict[str, str] = {}
    primary = False
    for alias, repo in aliases.items():
        row = data.get(alias)
        problems = by_alias.get(alias, [])
        if problems:
            if (
                alias in data
                and row is None
                and len(problems) == 1
                and problems[0].get("type") == "NOT_FOUND"
                and problems[0].get("path") == [alias]
                and problems[0].get("message")
                == f"Could not resolve to a Repository with the name '{repo}'."
            ):
                failed[repo] = (
                    f"gh pr list failed for {repo}: GraphQL: {problems[0]['message']} (repository)"
                )
            else:
                detail = "\n".join(error_detail(err) for err in problems)
                if _github_secondary_throttle(detail):
                    failed[repo] = f"open PR inventory throttled for {repo}: {detail}"
                elif _github_graphql_primary_exhausted("GraphQL: " + detail):
                    primary = True
            continue
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("nameWithOwner"), str)
            or row["nameWithOwner"].casefold() != repo.casefold()
        ):
            continue
        pull = row.get("pullRequests")
        if (
            isinstance(pull, dict)
            and type(pull.get("totalCount")) is int
            and pull["totalCount"] == 0
        ):
            empty[repo] = []
    return empty, failed, primary


def _observe_open_pull_requests(
    repositories: Iterable[str], *, defer_large_file_scopes: bool = False,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    ordered = tuple(dict.fromkeys(repositories))
    observed: dict[str, list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}
    if not ordered:
        return observed, errors

    # Share only a confirmed primary-quota observation within this pass.
    # Workers already in flight may finish; a new pass starts without the latch.
    graphql_primary_exhausted = Event()
    if len(ordered) >= 12:
        for offset in range(0, len(ordered), 24):
            empty, failed, primary = _batch_empty_open_pr_observation(
                ordered[offset:offset + 24]
            )
            observed.update(empty)
            errors.update(failed)
            if primary:
                graphql_primary_exhausted.set()
                break
        ordered = tuple(r for r in ordered if r not in observed and r not in errors)
        if not ordered:
            return observed, errors

    def observe(repository: str) -> list[dict[str, Any]]:
        if defer_large_file_scopes:
            return _github_open_pull_requests(
                repository, graphql_primary_exhausted=graphql_primary_exhausted,
                defer_large_file_scopes=True,
            )
        return _github_open_pull_requests(
            repository, graphql_primary_exhausted=graphql_primary_exhausted
        )

    workers = _open_pr_claim_guard_workers(len(ordered))
    if workers == 1:
        for repository in ordered:
            try:
                observed[repository] = observe(repository)
            except OpenPullRequestObservationError as exc:
                errors[repository] = str(exc)
        return observed, errors

    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="bureau-open-pr"
    ) as executor:
        futures = {
            executor.submit(observe, repository): repository
            for repository in ordered
        }
        for future in as_completed(futures):
            repository = futures[future]
            try:
                observed[repository] = future.result()
            except OpenPullRequestObservationError as exc:
                errors[repository] = str(exc)
    return observed, errors


@dataclass(frozen=True)
class OpenPullRequestReservation(legacy.Reservation):
    repository: str = ""
    number: int | None = None
    task_ids: tuple[str, ...] = ()
    branch: str = ""
    title: str = ""
    url: str = ""
    diagnostic: str = "open PR"
    observation_failed: bool = False
    task_binding_status: str = "unknown"
    task_binding_reason: str = ""
    scope_resources: tuple[str, ...] = ()
    base_oid: str = ""
    head_oid: str = ""
    changed_paths: tuple[str, ...] = ()
    changed_paths_sha256: str = ""
    changed_file_count: int = 0
    file_scope_sha256: str = ""
    file_scope_complete: bool = False
    file_scope_diagnostic: str = "file scope unavailable"
    head_repository: str = ""
    base_branch: str = ""
    same_repository_head: bool = False


OPEN_PR_ADOPTION_SCHEMA_VERSION = 1
OPEN_PR_ADOPTION_FIELDS = frozenset(
    {
        "schema_version",
        "repository",
        "pull_request",
        "base_sha",
        "head_sha",
        "implementation_task",
        "merge_task",
    }
)

OPEN_PR_IMPLEMENTATION_SCHEMA_VERSION = 1
OPEN_PR_IMPLEMENTATION_FIELDS = frozenset(
    {
        "schema_version",
        "repository",
        "pull_request",
        "base_sha",
        "head_sha",
    }
)


def _verified_open_pr_implementation_matches(
    predecessor: legacy.Task,
    reservation: OpenPullRequestReservation,
    registry: Registry,
) -> bool:
    """Return whether a verified predecessor binds the observed PR revision.

    The revision contract deliberately lives outside ``metadata.verification`` so
    ``task_revision_sha256`` covers it. Updating the PR identity therefore changes
    the task revision and invalidates an older verification instead of allowing the
    verification block to be rewritten alongside a drifting PR.
    """
    metadata = predecessor.raw.get("metadata")
    if not isinstance(metadata, dict):
        return False
    revision = metadata.get("open_pr_implementation")
    if not isinstance(revision, dict) or set(revision) != OPEN_PR_IMPLEMENTATION_FIELDS:
        return False
    if revision.get("schema_version") != OPEN_PR_IMPLEMENTATION_SCHEMA_VERSION:
        return False

    repository = revision.get("repository")
    pull_request = revision.get("pull_request")
    base_sha = revision.get("base_sha")
    head_sha = revision.get("head_sha")
    if not all(
        isinstance(value, str) and value
        for value in (repository, base_sha, head_sha)
    ):
        return False
    if type(pull_request) is not int or pull_request <= 0:
        return False
    if _GIT_OID_RE.fullmatch(base_sha) is None:
        return False
    if _GIT_OID_RE.fullmatch(head_sha) is None:
        return False
    if (
        repository != reservation.repository
        or pull_request != reservation.number
        or base_sha != reservation.base_oid
        or head_sha != reservation.head_oid
    ):
        return False

    verification = metadata.get("verification")
    if not isinstance(verification, dict):
        return False
    return (
        verification.get("task_sha256") == task_revision_sha256(predecessor.raw)
        and verification.get("plan_sha256")
        == plan_sha256(registry, predecessor.initiative)
    )


def _open_pr_merge_adoption_allows(
    task: legacy.Task,
    reservation: OpenPullRequestReservation,
    registry: Registry,
    overlays: dict[str, str],
) -> bool:
    """Return whether one exact open PR may be adopted by a merge task.

    This is deliberately a narrow classification exception. It does not establish
    review, CI, merge, deployment, or lease authority and fails closed on every
    malformed, incomplete, or drifting field.
    """
    if reservation.observation_failed or not reservation.file_scope_complete:
        return False
    if _open_pr_reservation_scopes(reservation) != (reservation.resource,):
        return False
    metadata = task.raw.get("metadata")
    if not isinstance(metadata, dict):
        return False
    contract = metadata.get("open_pr_adoption")
    if not isinstance(contract, dict) or set(contract) != OPEN_PR_ADOPTION_FIELDS:
        return False
    if contract.get("schema_version") != OPEN_PR_ADOPTION_SCHEMA_VERSION:
        return False

    repository = contract.get("repository")
    pull_request = contract.get("pull_request")
    base_sha = contract.get("base_sha")
    head_sha = contract.get("head_sha")
    implementation_task = contract.get("implementation_task")
    merge_task = contract.get("merge_task")
    if not all(
        isinstance(value, str) and value
        for value in (
            repository,
            base_sha,
            head_sha,
            implementation_task,
            merge_task,
        )
    ):
        return False
    if type(pull_request) is not int or pull_request <= 0:
        return False
    if _GIT_OID_RE.fullmatch(base_sha) is None:
        return False
    if _GIT_OID_RE.fullmatch(head_sha) is None:
        return False
    if merge_task != task.id or implementation_task == task.id:
        return False
    if repository != reservation.repository or pull_request != reservation.number:
        return False
    if base_sha != reservation.base_oid or head_sha != reservation.head_oid:
        return False
    # A real PR bound to a verified implementation task is classified as
    # terminal by _pull_request_task_binding. Only that terminal case can pass:
    # predecessor_state below still requires the exact predecessor to be verified.
    if reservation.task_binding_status not in {"valid", "terminal"}:
        return False
    if reservation.task_ids != (implementation_task,):
        return False

    predecessor = registry.tasks.get(implementation_task)
    if predecessor is None:
        return False
    predecessor_state = overlays.get(implementation_task, predecessor.state)
    if predecessor_state != "verified":
        return False
    if not _verified_open_pr_implementation_matches(predecessor, reservation, registry):
        return False
    if implementation_task not in task.depends_on:
        return False
    if task_approval_contract(task.raw).get("action_class") != "repository_mutation":
        return False

    conflict_claims = [
        claim for claim in task.claims if claim.mode in {"write", "exclusive"}
    ]
    if len(conflict_claims) != 1:
        return False
    claim = conflict_claims[0]
    return (
        claim.mode == "exclusive"
        and claim.amount == 1
        and claim.isolation == "worktree"
        and claim.resource == reservation.resource
    )


def _task_id_search_values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        result: list[str] = []
        for item in value.values():
            result.extend(_task_id_search_values(item))
        return result
    if isinstance(value, list | tuple | set):
        result: list[str] = []
        for item in value:
            result.extend(_task_id_search_values(item))
        return result
    return []


def _normalize_task_id_text(value: str) -> str:
    return value.lower().replace("_", "-")


def _pr_task_text(value: str) -> str:
    return value.replace("_", "-")


def _case_flexible_literal(value: str) -> str:
    parts: list[str] = []
    for char in value:
        if char.isascii() and char.isalpha():
            parts.append(f"[{char.lower()}{char.upper()}]")
        else:
            parts.append(re.escape(char))
    return "".join(parts)


@lru_cache(maxsize=32)
def _task_id_matcher(
    task_ids: tuple[str, ...], *, allow_branch_suffix: bool
) -> tuple[re.Pattern[str] | None, dict[str, str]]:
    normalized_to_task: dict[str, str] = {}
    normalized_ids: list[str] = []
    for task_id in task_ids:
        normalized = _normalize_task_id_text(task_id)
        if normalized in normalized_to_task:
            continue
        normalized_to_task[normalized] = task_id
        normalized_ids.append(normalized)
    if not normalized_ids:
        return None, {}
    alternatives = "|".join(
        _case_flexible_literal(task_id)
        for task_id in sorted(normalized_ids, key=len, reverse=True)
    )
    suffix = (
        r"(?=$|[^A-Za-z0-9-]|-[a-z][a-z0-9-]*(?=$|[^A-Za-z0-9-]))"
        if allow_branch_suffix
        else r"(?=$|[^A-Za-z0-9-])"
    )
    return re.compile(rf"(?<![A-Za-z0-9])(?P<task>{alternatives}){suffix}"), normalized_to_task


def _match_task_ids(
    values: list[str], task_ids: tuple[str, ...], *, allow_branch_suffix: bool
) -> set[str]:
    matcher, normalized_to_task = _task_id_matcher(
        task_ids, allow_branch_suffix=allow_branch_suffix
    )
    if matcher is None:
        return set()
    result: set[str] = set()
    for value in values:
        haystack = _pr_task_text(value)
        for match in matcher.finditer(haystack):
            task_id = normalized_to_task.get(_normalize_task_id_text(match.group("task")))
            if task_id is not None:
                result.add(task_id)
    return result


STRUCTURED_PR_TASK_KEYS = (
    "bureau_task",
    "bureauTask",
    "bureau_tasks",
    "bureauTasks",
    "task_id",
    "taskId",
    "task_ids",
    "taskIds",
)
STRUCTURED_PR_TASK_LINE_RE = re.compile(
    r"(?im)^\s*Bureau-Tasks?\s*:\s*(?P<value>[^\n#]+)\s*$"
)
STRUCTURED_PR_LABEL_RE = re.compile(
    r"(?i)^\s*Bureau[-_ ]Task(?:s)?\s*(?::|/|=)\s*(?P<value>.+?)\s*$"
)
STRUCTURED_PR_BINDING_EXCEPTION_KEYS = (
    "bureau_task_binding_exception",
    "bureauTaskBindingException",
    "bureau_task_exception",
    "bureauTaskException",
)
STRUCTURED_PR_BINDING_EXCEPTION_LINE_RE = re.compile(
    r"(?im)^\s*Bureau[-_ ]Task[-_ ]Binding[-_ ]Exception\s*:\s*(?P<value>[^\n#]+)\s*$"
)
STRUCTURED_PR_BINDING_EXCEPTION_LABEL_RE = re.compile(
    r"(?i)^\s*Bureau[-_ ]Task[-_ ]Binding[-_ ]Exception\s*(?::|/|=)\s*(?P<value>.+?)\s*$"
)


def _structured_value_items(value: Any) -> list[str]:
    if isinstance(value, str):
        return [item.strip() for item in re.split(r"[,\s]+", value) if item.strip()]
    if isinstance(value, dict):
        result: list[str] = []
        for key in STRUCTURED_PR_TASK_KEYS:
            result.extend(_structured_value_items(value.get(key)))
        return result
    if isinstance(value, list | tuple | set):
        result: list[str] = []
        for item in value:
            result.extend(_structured_value_items(item))
        return result
    return []


def _structured_label_items(labels: Any) -> list[str]:
    result: list[str] = []
    for label in labels if isinstance(labels, list | tuple | set) else []:
        names = _task_id_search_values(label.get("name") if isinstance(label, dict) else label)
        for name in names:
            match = STRUCTURED_PR_LABEL_RE.match(name)
            if match:
                result.extend(_structured_value_items(match.group("value")))
    return result


def _structured_body_items(body: Any) -> list[str]:
    result: list[str] = []
    if isinstance(body, str):
        for match in STRUCTURED_PR_TASK_LINE_RE.finditer(body):
            result.extend(_structured_value_items(match.group("value")))
    return result


def _structured_pull_request_task_ids(
    pull_request: dict[str, Any], registry: legacy.Registry
) -> set[str]:
    task_ids = tuple(registry.tasks)
    values: list[str] = []
    for key in STRUCTURED_PR_TASK_KEYS:
        values.extend(_structured_value_items(pull_request.get(key)))
    values.extend(_structured_value_items(pull_request.get("metadata")))
    values.extend(_structured_label_items(pull_request.get("labels")))
    values.extend(_structured_body_items(pull_request.get("body")))
    return _match_task_ids(values, task_ids, allow_branch_suffix=False)


def _heuristic_pull_request_task_ids(
    pull_request: dict[str, Any], registry: legacy.Registry
) -> set[str]:
    task_ids = tuple(registry.tasks)
    exact_values: list[str] = []
    for key in ("body", "title"):
        exact_values.extend(_task_id_search_values(pull_request.get(key)))
    branch_values: list[str] = []
    for key in ("headRefName", "branch"):
        branch_values.extend(_task_id_search_values(pull_request.get(key)))
    matches = _match_task_ids(exact_values, task_ids, allow_branch_suffix=False)
    matches.update(_match_task_ids(branch_values, task_ids, allow_branch_suffix=True))
    return matches


def _pull_request_task_ids(
    pull_request: dict[str, Any], registry: legacy.Registry
) -> tuple[str, ...]:
    structured = _structured_pull_request_task_ids(pull_request, registry)
    matches = structured or _heuristic_pull_request_task_ids(pull_request, registry)
    return tuple(task_id for task_id in registry.tasks if task_id in matches)


def _pull_request_binding_exception(pull_request: dict[str, Any]) -> str | None:
    values: list[str] = []
    for key in STRUCTURED_PR_BINDING_EXCEPTION_KEYS:
        for value in _task_id_search_values(pull_request.get(key)):
            if value.strip():
                values.append(value.strip())
    metadata = pull_request.get("metadata")
    if isinstance(metadata, dict):
        for key in STRUCTURED_PR_BINDING_EXCEPTION_KEYS:
            for value in _task_id_search_values(metadata.get(key)):
                if value.strip():
                    values.append(value.strip())
    body = pull_request.get("body")
    if isinstance(body, str):
        for match in STRUCTURED_PR_BINDING_EXCEPTION_LINE_RE.finditer(body):
            if match.group("value").strip():
                values.append(match.group("value").strip())
    labels = pull_request.get("labels")
    for label in labels if isinstance(labels, list | tuple | set) else []:
        names = _task_id_search_values(label.get("name") if isinstance(label, dict) else label)
        for name in names:
            match = STRUCTURED_PR_BINDING_EXCEPTION_LABEL_RE.match(name)
            if match and match.group("value").strip():
                values.append(match.group("value").strip())
    return values[0] if values else None

def _pull_request_task_binding(
    pull_request: dict[str, Any], registry: legacy.Registry
) -> tuple[tuple[str, ...], str, str]:
    task_ids = _pull_request_task_ids(pull_request, registry)
    exception = _pull_request_binding_exception(pull_request)
    if exception is not None:
        return task_ids, "exception", f"open PR declares task binding exception: {exception}"
    if len(task_ids) == 0:
        return (), "missing", "open PR has no valid Bureau task binding"
    if len(task_ids) > 1:
        return task_ids, "multiple", "open PR binds multiple Bureau tasks"
    task = registry.tasks[task_ids[0]]
    if task.state in {"verified", "cancelled", "superseded"}:
        return task_ids, "terminal", "open PR binds a terminal Bureau task"
    return task_ids, "valid", "open PR binds exactly one open Bureau task"

def _open_pr_label(reservation: legacy.Reservation) -> str:
    if isinstance(reservation, OpenPullRequestReservation):
        if reservation.observation_failed:
            return f"open PR guard failed for {reservation.resource}: {reservation.diagnostic}"
        if reservation.repository and reservation.number is not None:
            return f"open-pr:{reservation.repository}#{reservation.number}"
    return reservation.run_id


def _open_pr_scope_resources_for_binding(
    registry: legacy.Registry,
    source_resource: str,
    task_ids: tuple[str, ...],
    binding_status: str,
) -> tuple[str, ...]:
    scopes = [source_resource]
    if binding_status == "valid" and len(task_ids) == 1:
        task = registry.tasks[task_ids[0]]
        for claim in task.claims:
            resource = registry.resources.get(claim.resource)
            if resource is None or resource.type != "git-repository":
                continue
            if not legacy.modes_conflict(claim.mode, "write-blocker"):
                continue
            if claim.resource not in scopes:
                scopes.append(claim.resource)
    return tuple(scopes)


def _open_pr_reservation_scopes(
    reservation: OpenPullRequestReservation,
) -> tuple[str, ...]:
    scopes = [reservation.resource]
    for scope in reservation.scope_resources:
        if scope not in scopes:
            scopes.append(scope)
    return tuple(scopes)

def _file_scope_from_pull_request(
    pull_request: dict[str, Any], repository: str, number: int
) -> tuple[bool, dict[str, Any], str]:
    scope = pull_request.get("fileScope")
    if not isinstance(scope, dict):
        return False, {}, "open PR file scope is unavailable"
    required = {
        "schema_version",
        "repository",
        "number",
        "base_oid",
        "head_oid",
        "changed_files",
        "files",
        "changed_paths",
        "changed_paths_sha256",
        "file_scope_sha256",
    }
    if set(scope) != required:
        return False, {}, "open PR file scope fields are not exact"
    if scope.get("schema_version") != OPEN_PR_SCOPE_SCHEMA_VERSION:
        return False, {}, "open PR file scope schema is unsupported"
    if scope.get("repository") != repository or scope.get("number") != number:
        return False, {}, "open PR file scope identity is mismatched"
    base_oid = scope.get("base_oid")
    head_oid = scope.get("head_oid")
    if (
        not isinstance(base_oid, str)
        or _GIT_OID_RE.fullmatch(base_oid) is None
        or not isinstance(head_oid, str)
        or _GIT_OID_RE.fullmatch(head_oid) is None
    ):
        return False, {}, "open PR file scope commit identity is invalid"
    changed_files = scope.get("changed_files")
    if not isinstance(changed_files, int) or isinstance(changed_files, bool) or changed_files < 0:
        return False, {}, "open PR changed file count is invalid"
    files = scope.get("files")
    if not isinstance(files, list):
        return False, {}, "open PR files are not a list"
    normalized_files: list[dict[str, str]] = []
    derived_paths: set[str] = set()
    try:
        for index, item in enumerate(files):
            if not isinstance(item, dict):
                return False, {}, f"open PR file {index} is not an object"
            status = item.get("status")
            expected_keys = (
                {"path", "status", "previous_path"} if status == "renamed" else {"path", "status"}
            )
            if status not in _OPEN_PR_FILE_STATUSES or set(item) != expected_keys:
                return False, {}, f"open PR file {index} fields are invalid"
            current = _canonical_repo_relative_path(
                item.get("path"), label=f"open PR file {index} path"
            )
            normalized = {"path": current, "status": status}
            derived_paths.add(current)
            if status == "renamed":
                previous = _canonical_repo_relative_path(
                    item.get("previous_path"),
                    label=f"open PR file {index} previous path",
                )
                normalized["previous_path"] = previous
                derived_paths.add(previous)
            normalized_files.append(normalized)
    except OpenPullRequestObservationError as exc:
        return False, {}, str(exc)
    normalized_files.sort(
        key=lambda item: (item["path"], item["status"], item.get("previous_path", ""))
    )
    if files != normalized_files:
        return False, {}, "open PR files are not canonically ordered"
    if len(files) != changed_files:
        return False, {}, "open PR changed file count disagrees with files"
    changed_paths = scope.get("changed_paths")
    if not isinstance(changed_paths, list) or changed_paths != sorted(set(changed_paths)):
        return False, {}, "open PR changed paths are not canonical"
    try:
        normalized_paths = [
            _canonical_repo_relative_path(path, label="open PR changed path")
            for path in changed_paths
        ]
    except OpenPullRequestObservationError as exc:
        return False, {}, str(exc)
    if normalized_paths != sorted(derived_paths):
        return False, {}, "open PR files and changed paths disagree"
    expected_paths_sha = legacy.sha256_json(
        {
            "schema_version": OPEN_PR_SCOPE_SCHEMA_VERSION,
            "changed_paths": normalized_paths,
        }
    )
    if scope.get("changed_paths_sha256") != expected_paths_sha:
        return False, {}, "open PR changed path digest mismatch"
    material = {key: scope[key] for key in required if key != "file_scope_sha256"}
    if scope.get("file_scope_sha256") != legacy.sha256_json(material):
        return False, {}, "open PR file scope digest mismatch"
    return True, scope, "complete"

DECLARED_REPO_SCOPE_PROJECTION = "explicit-multi-repository-paths-v1"


def _declared_repo_write_resources(
    task: legacy.Task, resources: dict[str, legacy.Resource],
) -> dict[str, legacy.Resource]:
    if task.mode != "interactive-agent":
        return {}
    writers = {
        claim.resource: resources[claim.resource]
        for claim in task.claims
        if claim.mode in {"write", "exclusive"}
        and claim.resource in resources
        and resources[claim.resource].type == "git-repository"
    }
    return writers if len(writers) > 1 else {}


def _declared_repo_roots(
    resources: dict[str, legacy.Resource],
) -> tuple[Path, ...]:
    roots: list[Path] = []
    for resource in resources.values():
        if not isinstance(resource.path, str):
            return ()
        root = Path(resource.path)
        try:
            if (
                not root.is_absolute() or str(root) != resource.path
                or root.resolve(strict=True) != root or not root.is_dir()
                or any(root.is_relative_to(other) or other.is_relative_to(root) for other in roots)
            ):
                return ()
        except (OSError, RuntimeError):
            return ()
        roots.append(root)
    return tuple(roots)


def _uses_declared_repo_scope_projection(approval: dict[str, Any]) -> bool:
    proof = approval.get("open_pr_nonconflict")
    return (
        isinstance(proof, dict)
        and proof.get("scope_projection") == DECLARED_REPO_SCOPE_PROJECTION
    )


def _task_write_scope_for_repository(
    task: legacy.Task, resource: legacy.Resource | None,
    *, repository_roots: tuple[Path, ...] | None = None,
) -> dict[str, Any]:
    base = {
        "schema_version": OPEN_PR_SCOPE_SCHEMA_VERSION,
        "task_id": task.id,
        "task_sha256": task.sha256,
        "classification": "scope-required",
        "repository_resource": resource.id if resource is not None else None,
        "repository": resource.path if resource is not None else None,
        "paths": [],
        "scope_sha256": None,
    }
    if resource is None or resource.type != "git-repository" or not resource.path:
        return {**base, "diagnostic": "repository resource is unavailable"}
    execution = task.execution if isinstance(task.execution, dict) else {}
    working = execution.get("working_repository")
    if not isinstance(working, str) or not working.strip():
        return {**base, "diagnostic": "working_repository is missing"}
    repository_root = Path(resource.path).expanduser().resolve()
    working_root = Path(working).expanduser().resolve()
    if repository_roots is None:
        if working_root != repository_root:
            return {**base, "diagnostic": "working_repository does not match repository resource"}
    elif (
        Path(working).expanduser() != working_root
        or working_root not in repository_roots or repository_root not in repository_roots
    ):
        return {**base, "diagnostic": "declared repository roots are missing or ambiguous"}
    resources = execution.get("grabowski_resources")
    if not isinstance(resources, list) or not resources:
        return {**base, "diagnostic": "execution.grabowski_resources is missing"}
    paths: set[str] = set()
    for index, value in enumerate(resources):
        if not isinstance(value, str) or not value.strip():
            return {**base, "diagnostic": f"grabowski resource {index} is invalid"}
        if value.startswith("repo:"):
            raw_repository = value.removeprefix("repo:")
            repository_candidate = Path(raw_repository).expanduser()
            if not repository_candidate.is_absolute():
                return {**base, "diagnostic": f"grabowski repository {index} is not absolute"}
            if repository_candidate.resolve() == repository_root:
                return {
                    **base,
                    "diagnostic": "broad repository resource forbids narrow scope proof",
                }
            continue
        if not value.startswith("path:"):
            continue
        raw = value.removeprefix("path:")
        candidate = Path(raw)
        if not candidate.is_absolute():
            return {**base, "diagnostic": f"grabowski path {index} is not absolute"}
        if os.path.normpath(raw) != raw or any(part in {".", ".."} for part in candidate.parts):
            return {**base, "diagnostic": f"grabowski path {index} is not lexically canonical"}
        try:
            relative = candidate.relative_to(repository_root)
        except ValueError:
            if repository_roots is not None and any(
                candidate.is_relative_to(root) for root in repository_roots
                if root != repository_root
            ):
                continue
            return {
                **base,
                "diagnostic": f"grabowski path {index} is outside working repository",
            }
        relative_text = relative.as_posix()
        if relative_text in {"", "."}:
            return {**base, "diagnostic": "repository-root write scope is forbidden"}
        try:
            canonical_relative = _canonical_repo_relative_path(
                relative_text, label=f"grabowski path {index}"
            )
        except OpenPullRequestObservationError as exc:
            return {**base, "diagnostic": str(exc)}
        cursor = repository_root
        leaf_stat: os.stat_result | None = None
        for part in relative.parts:
            cursor = cursor / part
            try:
                leaf_stat = cursor.lstat()
            except FileNotFoundError:
                leaf_stat = None
                break
            except OSError as exc:
                return {
                    **base,
                    "diagnostic": f"grabowski path {index} cannot be inspected: {exc}",
                }
            if stat.S_ISLNK(leaf_stat.st_mode):
                return {
                    **base,
                    "diagnostic": f"grabowski path {index} contains a symlink component",
                }
        if (
            leaf_stat is not None
            and stat.S_ISREG(leaf_stat.st_mode)
            and leaf_stat.st_nlink > 1
        ):
            return {
                **base,
                "diagnostic": f"grabowski path {index} has hardlink ambiguity",
            }
        if (
            repository_roots is not None and leaf_stat is not None
            and not stat.S_ISREG(leaf_stat.st_mode)
        ):
            return {**base, "diagnostic": f"grabowski path {index} is not an exact file"}
        paths.add(canonical_relative)
    normalized_paths = sorted(paths)
    if not normalized_paths:
        return {**base, "diagnostic": "no exact path resources bind the working repository"}
    material = {
        "schema_version": OPEN_PR_SCOPE_SCHEMA_VERSION,
        "task_id": task.id,
        "task_sha256": task.sha256,
        "repository_resource": resource.id,
        "repository": str(repository_root),
        "paths": normalized_paths,
    }
    return {
        **material,
        "classification": "scope-ready",
        "scope_sha256": legacy.sha256_json(material),
        "diagnostic": "complete exact task write scope",
    }

def _repo_paths_overlap(left: str, right: str) -> bool:
    left_parts = PurePosixPath(left).parts
    right_parts = PurePosixPath(right).parts
    shared = min(len(left_parts), len(right_parts))
    return left_parts[:shared] == right_parts[:shared]

def _own_pr_retained_patch(
    task: legacy.Task,
    repo: Path,
    path: Path,
    scope: dict[str, Any],
    old_intent: dict[str, Any],
    *,
    previous_run_id: str,
    head_oid: str,
    same_run_recovery: bool = False,
) -> dict[str, Any] | None:
    """Bind a tracked-only retained patch; transfers always require exact approval.

    Same-run recovery is internal to orphan-resume: no owner or workspace is
    transferred, and the original live claim leases must be validated before
    the resume effect.

    The TaskSpec revision is already bound to the operator-approved claim. Its
    optional exact patch binding does not grant authority: the original claim
    scope, current scope and existing transfer/lease checks still apply.
    """
    def read_git(*args: str) -> bytes:
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith("GIT_")}
        environment.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1",
                            "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
        try:
            result = subprocess.run(
                ["git", "--no-replace-objects", "-C", str(path),
                 "-c", "core.fsmonitor=false", *args],
                env=environment, capture_output=True, check=True, timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise legacy.StateError("retained patch Git observation unavailable") from exc
        return result.stdout

    status_args = ("status", "--porcelain=v1", "-z", "--untracked-files=all",
                   "--ignore-submodules=none")
    status = read_git(*status_args)
    metadata = task.raw.get("metadata") or {}
    approved = metadata.get("own_pr_retained_patch")
    if same_run_recovery and old_intent.get("run_id") != previous_run_id:
        raise legacy.StateError("retained patch recovery must preserve run identity")
    if not status:
        if (not same_run_recovery and isinstance(approved, dict)
                and approved.get("previous_run_id") == previous_run_id
                and approved.get("head_oid") == head_oid):
            raise legacy.StateError("approved retained patch missing")
        return None
    if not same_run_recovery and not isinstance(approved, dict):
        raise legacy.StateError("unapproved dirty own PR continuation")
    if not same_run_recovery and (approved.get("schema_version") != 1
            or approved.get("previous_run_id") != previous_run_id
            or approved.get("head_oid") != head_oid
            or not isinstance(approved.get("patch_sha256"), str)
            or re.fullmatch(r"[a-f0-9]{64}", approved["patch_sha256"]) is None):
        raise legacy.StateError("retained patch approval not bound to prior run and head")
    entries = status.split(b"\0")
    if entries.pop() != b"" or any(not entry.startswith(b" M ") for entry in entries):
        raise legacy.StateError("retained patch contains staged, untracked or unsupported changes")
    try:
        paths = sorted(entry[3:].decode("utf-8") for entry in entries)
    except UnicodeError as exc:
        raise legacy.StateError("retained patch path is not UTF-8") from exc
    if (not paths or len(set(paths)) != len(paths)
            or (not same_run_recovery and approved.get("paths") != paths)):
        raise legacy.StateError("retained patch path set differs from approval")
    prior_keys = old_intent.get("required_resource_keys")
    if not isinstance(prior_keys, list):
        raise legacy.StateError("retained patch prior scope unavailable")
    for relative in paths:
        parsed = PurePosixPath(relative)
        target = path / relative
        if (parsed.is_absolute() or ".." in parsed.parts
                or parsed.as_posix() != relative or relative not in scope["paths"]
                or "path:" + str(repo / relative) not in prior_keys
                or target.resolve() != target
                or not stat.S_ISREG(target.lstat().st_mode)
                or target.lstat().st_nlink != 1):
            raise legacy.StateError("retained patch outside exact original and current file scope")
    patch = read_git("diff", "--binary", "--no-ext-diff", "--no-textconv",
                     "--no-renames", "--no-color", "HEAD", "--")
    observed = {
        "schema_version": 1,
        "previous_run_id": previous_run_id,
        "head_oid": head_oid,
        "paths": paths,
        "patch_sha256": hashlib.sha256(patch).hexdigest(),
    }
    if (not patch or len(patch) > 8 * 1024 * 1024
            or (not same_run_recovery and observed != approved)
            or read_git(*status_args) != status
            or read_git("diff", "--binary", "--no-ext-diff", "--no-textconv",
                        "--no-renames", "--no-color", "HEAD", "--") != patch
            or read_git("rev-parse", "HEAD").decode("ascii").strip() != head_oid):
        raise legacy.StateError("retained patch preimage differs from approval")
    return observed


def _own_pr_convergence_git(path: Path, *args: str) -> bytes:
    """Read-only Git observation for retained-worktree continuation."""
    from .repo_scan import _git_env

    env = {
        **_git_env(), "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0",
        # Grafts alter ancestry even with --no-replace-objects. Use the
        # committed parent graph for every immutable Git observation here.
        "GIT_GRAFT_FILE": os.devnull,
    }
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(path),
             "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
             "-c", "merge.autostash=false", "-c", "submodule.recurse=false",
             "-c", "maintenance.auto=false", "-c", "gc.auto=0", *args],
            env=env, capture_output=True, check=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise legacy.StateError("own PR convergence Git observation failed") from exc
    return result.stdout


def _own_pr_convergence_observation(
    path: Path, branch: str, *, allow_scoped_dirty: bool = False,
    require_full_history: bool = True,
) -> dict[str, Any]:
    """Prove physical checkout identity and index integrity.

    Same-run recovery and explicitly approved orphan transfers may defer the
    clean check to exact patch observation. Only active published PR retirement
    needs no ancestry proof; all recovery/convergence paths require full history.
    """
    def read(*args: str) -> bytes:
        return _own_pr_convergence_git(path, *args)

    try:
        if (
            Path(os.fsdecode(read("rev-parse", "--show-toplevel").strip())) != path
            or read("symbolic-ref", "--short", "HEAD").decode("utf-8").strip() != branch
            or read("rev-parse", "--is-shallow-repository").strip() not in (
                {b"false"} if require_full_history else {b"false", b"true"}
            )
            or (not allow_scoped_dirty and read(
                "status", "--porcelain=v1", "-z", "--untracked-files=all",
                "--ignore-submodules=none"))
        ):
            raise legacy.StateError("own PR convergence requires a clean attached full checkout")
        git_dir = Path(os.fsdecode(read("rev-parse", "--absolute-git-dir").strip()))
        common_raw = Path(os.fsdecode(read("rev-parse", "--git-common-dir").strip()))
        common = (path / common_raw).resolve() if not common_raw.is_absolute() else common_raw
        if any((git_dir / marker).exists() or (git_dir / marker).is_symlink() for marker in (
            "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD", "MERGE_AUTOSTASH",
            "rebase-merge", "rebase-apply", "sequencer", "index.lock",
        )):
            raise legacy.StateError("own PR convergence has an in-flight Git operation")
        index = (git_dir / "index").lstat()
        if not stat.S_ISREG(index.st_mode) or index.st_nlink != 1:
            raise legacy.StateError("own PR convergence index identity unavailable")
        flags = read("ls-files", "-v", "-z").split(b"\0")
        stages = read("ls-files", "--stage", "-z")
        if any(not entry.startswith(b"H ") for entry in flags if entry) or any(
            entry.startswith(b"160000 ") or entry.split(b"\t", 1)[0].split(b" ")[-1] != b"0"
            for entry in stages.split(b"\0") if entry
        ):
            raise legacy.StateError("own PR convergence has hidden index flags or submodules")
        identities = []
        for directory in (path, git_dir, common):
            observed = directory.lstat()
            if directory.resolve() != directory or not stat.S_ISDIR(observed.st_mode):
                raise legacy.StateError("own PR convergence physical identity unavailable")
            identities.append([str(directory), observed.st_dev, observed.st_ino])
        head = read("rev-parse", "HEAD").decode("ascii").strip()
        if not _GIT_OID_RE.fullmatch(head):
            raise legacy.StateError("own PR convergence HEAD invalid")
        return {"head": head, "physical_identity": identities,
                "index_sha256": hashlib.sha256(stages).hexdigest()}
    except legacy.StateError:
        raise
    except (OSError, ValueError) as exc:
        raise legacy.StateError("own PR convergence checkout observation failed") from exc


def _own_pr_fast_forward_proof(path: Path, branch: str, target: str) -> dict[str, Any]:
    preimage = _own_pr_convergence_observation(path, branch)
    if preimage["head"] == target or not _GIT_OID_RE.fullmatch(target):
        raise legacy.StateError("own PR convergence requires a strict descendant")
    if _own_pr_convergence_git(path, "cat-file", "-t", target).strip() != b"commit":
        raise legacy.StateError("own PR convergence exact commit unavailable")
    _own_pr_convergence_git(path, "merge-base", "--is-ancestor", preimage["head"], target)
    if any(entry.startswith(b"160000 ") for entry in
           _own_pr_convergence_git(path, "ls-tree", "-r", "-z", target).split(b"\0")):
        raise legacy.StateError("own PR convergence target has submodules")
    # Ignored local files are not included in porcelain status. Reject both
    # exact and ancestor/descendant collisions with the target tracked tree.
    target_paths = set(
        _own_pr_convergence_git(path, "ls-tree", "-r", "--name-only", "-z", target).split(b"\0")
    ) - {b""}
    target_ancestors = set()
    for entry in target_paths:
        parts = entry.split(b"/")
        target_ancestors.update(b"/".join(parts[:i]) for i in range(1, len(parts)))
    ignored = _own_pr_convergence_git(
        path, "ls-files", "--others", "--ignored", "--exclude-standard", "-z"
    ).split(b"\0")
    for entry in ignored:
        entry = entry.rstrip(b"/")
        if not entry:
            continue
        parts = entry.split(b"/")
        if (entry in target_paths or entry in target_ancestors
                or any(b"/".join(parts[:i]) in target_paths for i in range(1, len(parts)))):
            raise legacy.StateError("own PR convergence target collides with ignored local data")
    if _own_pr_convergence_observation(path, branch) != preimage:
        raise legacy.StateError("own PR convergence preimage changed")
    return {"schema_version": 1, "materialization": "operator-branch-cas-v1",
            "target": target, "preimage": preimage}


def _own_pr_continuation_commit_matches(
    expected: dict[str, Any], observed: dict[str, Any] | None,
) -> bool:
    """Accept only the exact already-materialized operator target.

    The issued intent records the clean strict-descendant proof. The pickup
    operator owns the Git effect under the acquired path/branch leases. Bureau
    neither runs a checkout mutation nor holds a global resource-store lock
    during Git; it independently verifies the same retained physical checkout
    and complete existing continuation contract before transferring ownership.
    """
    proof = expected.get("fast_forward")
    if proof is None:
        return expected == observed
    if (
        not isinstance(proof, dict)
        or proof.get("schema_version") != 1
        or proof.get("materialization") != "operator-branch-cas-v1"
        or proof.get("target") != expected.get("head_oid")
        or observed is None
        or "retained_patch" in observed
        or {key: value for key, value in expected.items() if key != "fast_forward"} != observed
    ):
        return False
    try:
        workspace = expected["workspace"]
        path = Path(workspace["workspace_path"])
        preimage = proof["preimage"]
        target = proof["target"]
        old_head = preimage["head"]
        if old_head == target or not _GIT_OID_RE.fullmatch(old_head):
            return False
        actual = _own_pr_convergence_observation(path, workspace["workspace_branch"])
        if (
            actual["head"] != target
            or actual["physical_identity"] != preimage["physical_identity"]
        ):
            return False
        _own_pr_convergence_git(path, "merge-base", "--is-ancestor", old_head, target)
        return _own_pr_convergence_observation(path, workspace["workspace_branch"]) == actual
    except (KeyError, TypeError, ValueError, OSError, legacy.StateError):
        return False


_OwnPrContinuationState = tuple[
    OpenPullRequestReservation, dict[str, Any], dict[str, Any], dict[str, Any]
]


def _own_pr_continuation_state(
    connection: sqlite3.Connection,
    task: legacy.Task,
    reservations: list[legacy.Reservation],
    registry: Registry,
    *,
    same_run_recovery: bool = False,
) -> _OwnPrContinuationState | None:
    """Check persisted prior-run/workspace lineage and scope, without Git or provider I/O."""
    if (
        task.mode != "interactive-agent"
        or not _task_uses_worktree_workspace(task)
        or task.execution.get("baseline_commit") is not None
    ):
        return None
    matches = [
        item
        for item in reservations
        if isinstance(item, OpenPullRequestReservation) and task.id in item.task_ids
    ]
    if len(matches) != 1:
        return None
    pr = matches[0]
    if (
        pr.task_binding_status != "valid"
        or pr.task_ids != (task.id,)
        or pr.observation_failed
        or not pr.file_scope_complete
        or not pr.changed_paths
        or not pr.same_repository_head
        or pr.head_repository != pr.repository.casefold()
        or pr.base_branch != "main"
        or set(_open_pr_reservation_scopes(pr)) != {pr.resource}
        or not pr.branch
        or not all(_GIT_OID_RE.fullmatch(oid) for oid in (pr.base_oid, pr.head_oid))
    ):
        return None
    resource = registry.resources.get(pr.resource)
    scope = _task_write_scope_for_repository(task, resource)
    if scope["classification"] != "scope-ready" or not all(
        any(
            PurePosixPath(changed).is_relative_to(PurePosixPath(allowed))
            for allowed in scope["paths"]
        )
        for changed in pr.changed_paths
    ):
        return None
    row = connection.execute(
        """
        SELECT r.*,w.state AS workspace_state,w.repository_path,
               w.workspace_path AS stored_path,w.branch AS stored_branch,
               w.baseline_commit AS stored_baseline
        FROM runs r LEFT JOIN workspaces w ON w.run_id=r.run_id
        WHERE r.task_id=? ORDER BY r.attempt DESC LIMIT 1
        """,
        (task.id,),
    ).fetchone()
    if (
        row is None
        or row["state"] not in {"failed", "orphaned"}
        or row["workspace_state"] not in {"active", "preserved"}
        or row["repository_path"] != scope["repository"]
        or row["workspace_branch"] != pr.branch
        or row["stored_branch"] != pr.branch
        or not row["workspace_path"]
        or row["workspace_path"] != row["stored_path"]
    ):
        return None
    orphaned = row["state"] == "orphaned"
    # Reuse the native stale-orphan lifecycle predicate, without closing or
    # rewriting the historical run. A missing heartbeat alone is insufficient.
    if orphaned and _historical_orphaned_closeout_precondition_reason(
        connection, row, allow_resumed_lifecycle=same_run_recovery,
    ) is not None:
        return None
    if (
        connection.execute(
            """
        SELECT 1 FROM runs WHERE state IN ('assigned','running','verifying')
        AND (workspace_path=? OR (workspace_branch=? AND task_id=?)) LIMIT 1
        """,
            (row["workspace_path"], pr.branch, task.id),
        ).fetchone()
        is not None
    ):
        return None
    try:
        envelope = json.loads(row["envelope_json"])
        old_intent = envelope["claim_intent"]
        old_workspace = old_intent["workspace"]
        if (
            legacy.sha256_json(envelope) != row["envelope_sha256"]
            or coordinated_claim_intent_sha256(old_intent) != old_intent["intent_sha256"]
            or envelope["run_id"] != row["run_id"]
            or envelope["task_id"] != task.id
            or old_intent["run_id"] != row["run_id"]
            or old_intent["task_id"] != task.id
            or old_workspace["repository"] != scope["repository"]
            or old_workspace["workspace_path"] != row["workspace_path"]
            or old_workspace["workspace_branch"] != pr.branch
            or old_workspace["baseline_commit"] != row["stored_baseline"]
        ):
            return None
    except (KeyError, TypeError, ValueError, legacy.StateError):
        return None
    return pr, scope, dict(row), old_intent


def _own_pr_continuation_observation(
    task: legacy.Task, state: _OwnPrContinuationState | None,
) -> dict[str, Any] | None:
    """Perform full read-only checkout observation from one captured lineage."""
    if state is None:
        return None
    pr, scope, row, old_intent = state
    orphaned = row["state"] == "orphaned"
    try:
        repo = Path(scope["repository"])
        path = Path(row["workspace_path"])
        if (
            path.resolve() != path
            or path == repo
            or path not in _worktree_paths(repo)
            or (_github_repository_for_path(repo) or "").casefold() != pr.repository.casefold()
            or _current_followup_identity(repo) != _current_followup_identity(path)
            or _git(path, "branch", "--show-current").stdout.strip() != pr.branch
        ):
            return None
        fast_forward = None
        retained_patch = None
        orphaned_checkout = None
        if orphaned:
            # A canonical stale orphan may transfer an exact published checkout.
            # Dirty content additionally needs an explicit current TaskSpec patch
            # approval bound to this prior run, exact HEAD and original file scope.
            # No fast-forward or other Git mutation is authorized by this branch.
            approved_patch = (task.raw.get("metadata") or {}).get("own_pr_retained_patch")
            checkout = _own_pr_convergence_observation(
                path, pr.branch, allow_scoped_dirty=approved_patch is not None,
            )
            if checkout["head"] != pr.head_oid:
                return None
            if approved_patch is not None:
                retained_patch = _own_pr_retained_patch(
                    task, repo, path, scope, old_intent,
                    previous_run_id=row["run_id"], head_oid=pr.head_oid,
                )
                if retained_patch is None or _own_pr_convergence_observation(
                    path, pr.branch, allow_scoped_dirty=True,
                ) != checkout:
                    return None
                orphaned_checkout = checkout
        elif _git(path, "rev-parse", "HEAD").stdout.strip() == pr.head_oid:
            retained_patch = _own_pr_retained_patch(
                task, repo, path, scope, old_intent,
                previous_run_id=row["run_id"], head_oid=pr.head_oid,
            )
        else:
            # Never rebase or transport an approved dirty retained patch across heads.
            if (task.raw.get("metadata") or {}).get("own_pr_retained_patch") is not None:
                return None
            fast_forward = _own_pr_fast_forward_proof(path, pr.branch, pr.head_oid)
        identity = _current_followup_identity(repo)
        source_head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        legacy.StateError,
        OpenPullRequestObservationError,
    ):
        return None
    return {
        "reservation_id": pr.run_id,
        "repository": pr.repository,
        "pull_request": pr.number,
        "base_oid": pr.base_oid,
        "head_oid": pr.head_oid,
        "file_scope_sha256": pr.file_scope_sha256,
        "scope_sha256": scope["scope_sha256"],
        "previous_run_id": row["run_id"],
        "previous_envelope_sha256": row["envelope_sha256"],
        "previous_workspace_state": row["workspace_state"],
        **({"previous_run_state": "orphaned"} if orphaned else {}),
        **({"retained_patch": retained_patch} if retained_patch is not None else {}),
        **({"orphaned_checkout": orphaned_checkout} if orphaned_checkout is not None else {}),
        **({"fast_forward": fast_forward} if fast_forward is not None else {}),
        "repository_identity_sha256": identity,
        "workspace": {
            "repository": str(repo),
            "workspace_path": str(path),
            "workspace_branch": pr.branch,
            "baseline_commit": pr.head_oid,
            "source_head_at_intent": source_head,
        },
    }


_SameRunOwnPrRecoveryState = tuple[dict[str, Any], _OwnPrContinuationState]


def _same_run_own_pr_recovery_state(
    connection: sqlite3.Connection,
    task: legacy.Task,
    reservations: list[legacy.Reservation],
    registry: Registry,
    intent: dict[str, Any],
    *,
    bind_publication: bool = False,
) -> _SameRunOwnPrRecoveryState | None:
    """Validate persisted same-run authority, without Git or provider I/O."""
    approval = intent.get("operator_approval")
    expected = approval.get("own_pr_continuation") if isinstance(approval, dict) else None
    published = expected is None and bind_publication
    if published:
        if not any(
            isinstance(item, OpenPullRequestReservation) and task.id in item.task_ids
            for item in reservations
        ):
            return None
    elif expected is None:
        return None
    elif not isinstance(expected, dict):
        raise legacy.StateError("orphan resume own PR continuation is invalid")
    state = _own_pr_continuation_state(
        connection, task, reservations, registry, same_run_recovery=True,
    )
    if state is None:
        raise legacy.StateError("orphan resume own PR lineage changed")
    pr, scope, row, old_intent = state
    workspace = intent["workspace"]
    identity = {
        "reservation_id": pr.run_id,
        "repository": pr.repository,
        "pull_request": pr.number,
        "base_oid": pr.base_oid,
        "head_oid": pr.head_oid,
        "file_scope_sha256": pr.file_scope_sha256,
        "scope_sha256": scope["scope_sha256"],
    }
    if published:
        # A PR published after admission cannot be in the original approval.
        # Bind the original workspace, never substitute the PR tip as its baseline.
        if not approval.get("current_baseline_identity_sha256") or not pr.file_scope_sha256:
            raise legacy.StateError("orphan resume published PR lacks original identity")
        expected = {
            **identity, "workspace": workspace,
            "repository_identity_sha256": approval["current_baseline_identity_sha256"],
        }
    if (
        old_intent != intent
        or row["run_id"] != intent["run_id"]
        or row["state"] != "orphaned"
        or expected.get("workspace") != workspace
        or intent.get("lease_owner_id") != f"bureau-run:{row['run_id']}"
        or any(expected.get(key) != value for key, value in identity.items())
        or (not published and workspace["baseline_commit"] != pr.head_oid)
    ):
        raise legacy.StateError("orphan resume exact own PR binding changed")
    return expected, state


def _same_run_own_pr_recovery_observation(
    task: legacy.Task, recovery_state: _SameRunOwnPrRecoveryState | None,
) -> dict[str, Any] | None:
    """Read the retained checkout outside the StateStore write transaction."""
    if recovery_state is None:
        return None
    expected, (pr, scope, row, intent) = recovery_state
    workspace = intent["workspace"]
    repo = Path(scope["repository"])
    path = Path(workspace["workspace_path"])
    try:
        if (
            path.resolve() != path or path == repo
            or path not in _worktree_paths(repo)
            or (_github_repository_for_path(repo) or "").casefold() != pr.repository.casefold()
            or _current_followup_identity(repo) != expected["repository_identity_sha256"]
            or _current_followup_identity(path) != expected["repository_identity_sha256"]
        ):
            raise legacy.StateError("orphan resume own PR repository identity changed")
        checkout = _own_pr_convergence_observation(path, pr.branch, allow_scoped_dirty=True)
        if checkout["head"] != pr.head_oid:
            raise legacy.StateError("orphan resume own PR checkout head changed")
        if workspace["baseline_commit"] != pr.head_oid:
            _own_pr_convergence_git(
                path, "merge-base", "--is-ancestor", workspace["baseline_commit"], pr.head_oid,
            )
        patch = _own_pr_retained_patch(
            task, repo, path, scope, intent,
            previous_run_id=row["run_id"], head_oid=pr.head_oid, same_run_recovery=True,
        )
        if _own_pr_convergence_observation(path, pr.branch, allow_scoped_dirty=True) != checkout:
            raise legacy.StateError("orphan resume checkout identity changed during observation")
    except (OSError, KeyError, TypeError, ValueError, OpenPullRequestObservationError) as exc:
        raise legacy.StateError("orphan resume own PR checkout observation unavailable") from exc
    return {"continuation": expected, "checkout": checkout, "retained_patch": patch}


def _own_pr_continuation(
    connection: sqlite3.Connection,
    task: legacy.Task,
    reservations: list[legacy.Reservation],
    registry: Registry,
) -> dict[str, Any] | None:
    return _own_pr_continuation_observation(
        task, _own_pr_continuation_state(connection, task, reservations, registry),
    )


def _task_open_pr_scope_assessment(
    task: legacy.Task,
    reservations: list[legacy.Reservation],
    registry: legacy.Registry,
    overlays: dict[str, str] | None = None,
    *,
    continuation: dict[str, Any] | None = None,
    declared_repo_scopes: bool = False,
) -> dict[str, Any]:
    effective_overlays = overlays or {}
    declared = (
        _declared_repo_write_resources(task, registry.resources) if declared_repo_scopes else {}
    )
    roots = _declared_repo_roots(declared) if declared else None
    scope_cache: dict[str, dict[str, Any]] = {
        resource_id: _task_write_scope_for_repository(task, resource, repository_roots=roots)
        for resource_id, resource in declared.items()
    }
    items: list[dict[str, Any]] = []
    for reservation in reservations:
        if not isinstance(reservation, OpenPullRequestReservation):
            continue
        reservation_scopes = _open_pr_reservation_scopes(reservation)
        conflicting_scopes = sorted(
            scope
            for scope in reservation_scopes
            if any(
                legacy.overlaps(claim.resource, scope, registry.resources)
                and legacy.modes_conflict(claim.mode, reservation.mode)
                for claim in task.claims
            )
        )
        if not conflicting_scopes:
            continue
        source_conflicts = reservation.resource in conflicting_scopes
        additional_conflicts = [
            scope for scope in conflicting_scopes if scope != reservation.resource
        ]
        task_scope = (
            scope_cache.setdefault(
                reservation.resource,
                _task_write_scope_for_repository(
                    task, registry.resources.get(reservation.resource), repository_roots=roots
                ),
            )
            if source_conflicts
            else None
        )
        classification = "repository-blocked"
        diagnostic = "open PR remains a repository-wide blocker"
        overlaps: list[dict[str, str]] = []
        if _open_pr_merge_adoption_allows(
            task, reservation, registry, effective_overlays
        ):
            classification = "merge-adopted"
            diagnostic = "exact open PR merge adoption contract satisfied"
        elif continuation is not None and reservation.run_id == continuation["reservation_id"]:
            classification = "same-task-continuation"
            diagnostic = "exact prior run and same-repository PR workspace bound"
        elif reservation.task_binding_status == "valid" and task.id in reservation.task_ids:
            diagnostic = "task is already represented by this open PR"
        elif additional_conflicts:
            diagnostic = (
                "open PR bound task claims additional repository resources "
                "without revision-bound file scope"
            )
        elif reservation.observation_failed or not reservation.file_scope_complete:
            diagnostic = reservation.file_scope_diagnostic or reservation.diagnostic
        elif task_scope is None or task_scope["classification"] != "scope-ready":
            classification = "scope-required"
            diagnostic = (
                "source repository does not conflict"
                if task_scope is None
                else str(task_scope["diagnostic"])
            )
        else:
            for task_path in task_scope["paths"]:
                for pr_path in reservation.changed_paths:
                    if _repo_paths_overlap(task_path, pr_path):
                        overlaps.append({"task_path": task_path, "pr_path": pr_path})
            if overlaps:
                classification = "scope-conflict"
                diagnostic = "task and open PR path scopes overlap"
            else:
                classification = "scope-proven-disjoint"
                diagnostic = "complete task and PR path scopes are disjoint"
        items.append(
            {
                "reservation_id": reservation.run_id,
                "resource": reservation.resource,
                "repository": reservation.repository,
                "number": reservation.number,
                "base_oid": reservation.base_oid or None,
                "head_oid": reservation.head_oid or None,
                "changed_paths_sha256": reservation.changed_paths_sha256 or None,
                "changed_file_count": reservation.changed_file_count,
                "file_scope_sha256": reservation.file_scope_sha256 or None,
                "task_binding_status": reservation.task_binding_status,
                "task_ids": list(reservation.task_ids),
                "task_binding_reason": reservation.task_binding_reason,
                "scope_resources": list(reservation_scopes),
                "conflicting_scope_resources": conflicting_scopes,
                "classification": classification,
                "diagnostic": diagnostic,
                "overlap_count": len(overlaps),
                "overlaps": overlaps[:20],
            }
        )
    ordered = sorted(
        items,
        key=lambda item: (
            str(item.get("repository") or ""),
            int(item.get("number") or 0),
            str(item["reservation_id"]),
        ),
    )
    counts = {
        name: sum(1 for item in ordered if item["classification"] == name)
        for name in (
            "repository-blocked",
            "scope-required",
            "scope-conflict",
            "scope-proven-disjoint",
            "merge-adopted",
        )
    }
    if continuation is not None:
        counts["same-task-continuation"] = sum(
            item["classification"] == "same-task-continuation" for item in ordered
        )
    scopes = {key: scope_cache[key] for key in sorted(scope_cache)}
    material = {
        "schema_version": OPEN_PR_SCOPE_SCHEMA_VERSION,
        "task_id": task.id,
        "task_sha256": task.sha256,
        "requested_scopes": scopes,
        "reservations": ordered,
        "classification_counts": counts,
        **({"scope_projection": DECLARED_REPO_SCOPE_PROJECTION} if declared else {}),
        "requires_evidence": (
            counts["scope-proven-disjoint"] > 0 or counts.get("same-task-continuation", 0) > 0
            or any(
                scope["classification"] == "scope-ready"
                for key, scope in scopes.items() if key in declared
            )
        ),
        "does_not_establish": [
            "merge readiness",
            "valid PR task binding",
            "permission to write outside declared paths",
            "future PR scope stability",
            "merge authority",
        ],
    }
    return {**material, "assessment_sha256": legacy.sha256_json(material)}



def _open_pr_scope_commit_compatible(
    issued: dict[str, Any], fresh: dict[str, Any],
) -> bool:
    """Allow freshly proven disjoint revision progress, not authority drift."""
    if issued == fresh:
        return True
    # The requested task scope and reservation/authority classifications are
    # part of the immutable intent. Only observation fields of the same
    # disjoint PR may advance; exact merge adoption is not a nonconflict proof.
    metadata = {"assessment_sha256", "reservations"}
    if ({k: v for k, v in issued.items() if k not in metadata}
            != {k: v for k, v in fresh.items() if k not in metadata}):
        return False
    old_items = issued.get("reservations")
    new_items = fresh.get("reservations")
    if (not isinstance(old_items, list) or not isinstance(new_items, list)
            or len(old_items) != len(new_items)):
        return False
    revision_fields = {
        "base_oid", "head_oid", "changed_paths_sha256",
        "changed_file_count", "file_scope_sha256",
    }
    for old, new in zip(old_items, new_items, strict=True):
        if old == new:
            continue
        if (old.get("classification") != "scope-proven-disjoint"
                or new.get("classification") != "scope-proven-disjoint"):
            return False
        if ({k: v for k, v in old.items() if k not in revision_fields}
                != {k: v for k, v in new.items() if k not in revision_fields}):
            return False
        if (old.get("base_oid"), old.get("head_oid")) == (
            new.get("base_oid"), new.get("head_oid")
        ):
            # Changed file evidence for identical Git revisions is inconsistent.
            return False
    return True


def _repo_write_guard_failure_reservation(
    resource: legacy.Resource, diagnostic: str
) -> legacy.Reservation:
    return OpenPullRequestReservation(
        f"open-pr-guard-failed:{resource.id}",
        resource.id,
        "write-blocker",
        1,
        diagnostic=diagnostic,
        observation_failed=True,
    )


def _repo_write_guard_failure_reservations(
    registry: legacy.Registry, diagnostic: str
) -> list[legacy.Reservation]:
    return [
        _repo_write_guard_failure_reservation(resource, diagnostic)
        for resource in registry.resources.values()
        if resource.type == "git-repository"
    ]


def open_pull_request_reservations(
    registry: legacy.Registry, *, target_task: legacy.Task | None = None,
) -> list[legacy.Reservation]:
    """Represent open GitHub PRs as conservative repo write blockers.

    Explicit ``github_slug`` bindings are authoritative for GitHub observation;
    resources without one fall back to their local origin remote. Distinct GitHub
    repositories are observed concurrently with the same fresh ``gh pr list``
    contract used for claim-time safety. Failures remain scoped to every affected
    resource, while an intentional local-only repository without origin is skipped.
    """
    if os.environ.get("BUREAU_OPEN_PR_CLAIM_GUARD", "1") in {"0", "false", "False"}:
        return []

    Entry = legacy.Reservation | tuple[legacy.Resource, str, tuple[str, ...], dict[str, Any]]
    entries: list[Entry] = []
    resources = [
        resource for resource in registry.resources.values() if resource.type == "git-repository"
    ]
    repositories_by_resource: dict[str, str] = {}
    resource_errors: dict[str, str] = {}

    for resource in resources:
        if resource.github_slug:
            repositories_by_resource[resource.id] = resource.github_slug
            continue
        if not resource.path:
            resource_errors[resource.id] = (
                f"cannot observe configured repository {resource.id}: missing path"
            )
            continue
        try:
            repository = _github_repository_for_path(Path(resource.path).expanduser())
        except OpenPullRequestObservationError as exc:
            resource_errors[resource.id] = str(exc)
            continue
        if repository is not None:
            repositories_by_resource[resource.id] = repository

    observed, observation_errors = (
        _observe_open_pull_requests(
            repositories_by_resource.values(), defer_large_file_scopes=True,
        )
        if target_task is not None
        else _observe_open_pull_requests(repositories_by_resource.values())
    )

    classification = github_repository.classify_repository_identities(
        repositories_by_resource, observed
    )
    resource_errors.update(classification.blocked_by_resource)
    repositories_by_resource = dict(classification.canonical_by_resource)
    for resource in resources:
        resource_error = resource_errors.get(resource.id)
        if resource_error is not None:
            entries.append(_repo_write_guard_failure_reservation(resource, resource_error))
            continue
        if resource.id in classification.alias_by_resource:
            continue
        repository = repositories_by_resource.get(resource.id)
        if repository is None:
            continue
        observation_error = observation_errors.get(repository)
        if observation_error is not None:
            entries.append(_repo_write_guard_failure_reservation(resource, observation_error))
            continue
        pull_requests = observed.get(repository, [])
        absorbed_scope_resources = tuple(
            sorted(
                alias_resource_id
                for alias_resource_id, alias in classification.alias_by_resource.items()
                if alias.get("canonical_resource_id") == resource.id
            )
        )
        contradictions = github_repository.contradictory_canonical_identities(
            repository,
            (str(pull_request.get("url") or "") for pull_request in pull_requests),
        )
        if contradictions:
            entries.append(
                _repo_write_guard_failure_reservation(
                    resource,
                    f"observed pull requests for {repository} resolve to conflicting "
                    f"repository identities: {', '.join(contradictions)}",
                )
            )
            continue
        entries.extend(
            (resource, repository, absorbed_scope_resources, pull_request)
            for pull_request in pull_requests
        )

    def reserve(
        entry: Entry,
    ) -> list[legacy.Reservation]:
        if not isinstance(entry, tuple):
            return [entry]
        resource, repository, absorbed_scope_resources, pull_request = entry
        result: list[legacy.Reservation] = []
        number = pull_request.get("number")
        if not isinstance(number, int):
            return result
        branch = str(pull_request.get("headRefName") or "")
        title = str(pull_request.get("title") or "")
        url = str(pull_request.get("url") or "")
        task_ids, binding_status, binding_reason = _pull_request_task_binding(
            pull_request, registry
        )
        bound_scopes = _open_pr_scope_resources_for_binding(
            registry, resource.id, task_ids, binding_status
        )
        deferred = pull_request.get("fileScopeDeferred") is True
        if deferred:
            # Decide only after global alias classification. Use the
            # conservative scope BEFORE complete-file evidence can remove
            # cross-repository bindings. Unknown binding or origin must
            # take the unchanged full observation path.
            conservative_scopes = tuple(
                dict.fromkeys((*bound_scopes, *absorbed_scope_resources))
            )
            origin = pull_request.get("headOrigin")
            disjoint = (
                target_task is not None
                and binding_status == "valid"
                and target_task.id not in task_ids
                and isinstance(origin, dict)
                and origin.get("head_repository") == repository.casefold()
                and origin.get("cross_repository") is False
                and origin.get("head_branch") == branch
                and not any(
                    legacy.overlaps(claim.resource, scope, registry.resources)
                    and legacy.modes_conflict(claim.mode, "write-blocker")
                    for claim in target_task.claims
                    for scope in conservative_scopes
                )
            )
            if not disjoint:
                try:
                    native_kwargs = {}
                    if _native_oversize_file_scope_eligible(pull_request["changedFiles"]):
                        if (
                            not resource.path or not isinstance(origin, dict)
                            or origin.get("head_repository") != repository.casefold()
                            or origin.get("cross_repository") is not False
                            or origin.get("head_branch") != branch
                        ):
                            raise OpenPullRequestObservationError(
                                "native PR file scope requires a registered same-repository head"
                            )
                        native_kwargs["local_repository"] = Path(resource.path).expanduser()
                    pull_request = {
                        **pull_request,
                        "fileScope": _github_pull_request_file_scope(
                            repository, number,
                            base_oid=pull_request["baseRefOid"],
                            head_oid=pull_request["headRefOid"],
                            expected_changed_files=pull_request["changedFiles"],
                            graphql_files=pull_request.get("files"),
                            **native_kwargs,
                        ),
                    }
                    _revalidate_open_pull_request_identity(repository, pull_request)
                    if native_kwargs and pull_request.get("headOrigin") != origin:
                        raise OpenPullRequestObservationError(
                            "native PR file scope head origin changed during observation"
                        )
                except OpenPullRequestObservationError as exc:
                    # No exact-file evidence, no adoption/continuation
                    # exemption. Preserve conservative blockers for all
                    # potentially affected scopes, including aliases.
                    for scope in conservative_scopes:
                        result.append(_repo_write_guard_failure_reservation(
                            registry.resources[scope], str(exc)
                        ))
                    return result
                deferred = False
        file_scope_complete, file_scope, file_scope_diagnostic = _file_scope_from_pull_request(
            pull_request, repository, number
        )
        if deferred:
            # Incomplete by construction, never a disjoint file proof.
            file_scope_diagnostic = "large PR file scope deferred outside target task conflicts"
            file_scope = {
                "base_oid": pull_request["baseRefOid"],
                "head_oid": pull_request["headRefOid"],
                "changed_files": pull_request["changedFiles"],
            }
        if file_scope_complete:
            # Distinct, successfully observed repositories have their own
            # PR reservations. Active run reservations remain independent.
            bound_scopes = tuple(
                scope
                for scope in bound_scopes
                if (
                    scope == resource.id
                    or scope in absorbed_scope_resources
                    or not repositories_by_resource.get(scope)
                    or repositories_by_resource.get(scope) == repository
                    or scope in resource_errors
                    or repositories_by_resource.get(scope) in observation_errors
                    or repositories_by_resource.get(scope) not in observed
                )
            )
        scope_resources = tuple(
            dict.fromkeys((*bound_scopes, *absorbed_scope_resources))
        )
        origin = pull_request.get("headOrigin")
        if not isinstance(origin, dict) or origin.get("head_branch") != branch:
            origin = {}
        result.append(
            OpenPullRequestReservation(
                f"open-pr:{repository}#{number}",
                resource.id,
                "write-blocker",
                1,
                repository=repository,
                number=number,
                task_ids=task_ids,
                branch=branch,
                title=title,
                url=url,
                task_binding_status=binding_status,
                task_binding_reason=binding_reason,
                scope_resources=scope_resources,
                base_oid=str(file_scope.get("base_oid") or ""),
                head_oid=str(file_scope.get("head_oid") or ""),
                changed_paths=tuple(file_scope.get("changed_paths") or ()),
                changed_paths_sha256=str(file_scope.get("changed_paths_sha256") or ""),
                changed_file_count=int(file_scope.get("changed_files") or 0),
                file_scope_sha256=str(file_scope.get("file_scope_sha256") or ""),
                file_scope_complete=file_scope_complete,
                file_scope_diagnostic=file_scope_diagnostic,
                head_repository=str(origin.get("head_repository") or ""),
                base_branch=str(origin.get("base_branch") or ""),
                same_repository_head=(
                    origin.get("cross_repository") is False
                    and origin.get("head_repository") == repository.casefold()
                ),
            )
        )
        return result

    # Alias classification is complete before any deferred file scope is
    # resolved. Preserve bounded parallel network reads, and original output
    # ordering, without spawning another pool for the ordinary inventory.
    deferred_count = sum(
        isinstance(entry, tuple) and entry[3].get("fileScopeDeferred") is True
        for entry in entries
    )
    workers = _open_pr_claim_guard_workers(deferred_count)
    if workers == 1:
        return [reservation for entry in entries for reservation in reserve(entry)]
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="bureau-pr-deferred") as pool:
        return [reservation for batch in pool.map(reserve, entries) for reservation in batch]


def _grabowski_worker_policy() -> dict[str, Any]:
    configured = os.environ.get("BUREAU_WORKER_ROUTING_CONFIG")
    path = (
        Path(configured).expanduser()
        if configured
        else Path.home() / ".config/grabowski/worker-routing.json"
    )
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _external_agent_profile(task: legacy.Task, worker_id: str, kind: str) -> str | None:
    explicit = task.execution.get("worker_profile") or task.execution.get(
        "preferred_worker_profile"
    )
    if isinstance(explicit, str) and explicit:
        return explicit
    haystack = " ".join((worker_id, kind, task.mode, task.policy)).lower()
    if worker_id.lower().startswith("grabowski") or kind.lower().startswith("grabowski"):
        return None
    for marker in EXTERNAL_AGENT_MARKERS:
        if marker in haystack:
            return marker
    return None


def _agent_brief_path(task: legacy.Task) -> Path | None:
    raw = (
        task.execution.get("agent_brief_path")
        or task.execution.get("grabowski_agent_brief")
        or task.raw.get("metadata", {}).get("agent_brief_path")
    )
    if not isinstance(raw, str) or not raw.strip():
        return None
    return Path(raw).expanduser()


def validate_agent_brief(task: legacy.Task, worker_id: str, kind: str) -> dict[str, Any]:
    path = _agent_brief_path(task)
    if path is None:
        raise legacy.StateError(
            f"task {task.id} requires a Grabowski agent brief before external dispatch"
        )
    try:
        brief = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise legacy.StateError(f"invalid agent brief for task {task.id}: {exc}") from exc
    if not isinstance(brief, dict):
        raise legacy.StateError(f"agent brief for task {task.id} must be a JSON object")
    missing = [field for field in AGENT_BRIEF_REQUIRED_FIELDS if field not in brief]
    if missing:
        raise legacy.StateError(
            f"agent brief for task {task.id} misses fields: {', '.join(missing)}"
        )
    empty = [field for field in AGENT_BRIEF_REQUIRED_FIELDS if brief[field] in (None, "", [], {})]
    if empty:
        raise legacy.StateError(
            f"agent brief for task {task.id} has empty fields: {', '.join(empty)}"
        )
    return {
        "path": str(path),
        "sha256": legacy.sha256_json(brief),
        "profile": _external_agent_profile(task, worker_id, kind),
    }


def _requires_agent_brief(task: legacy.Task, worker_id: str, kind: str, *, dispatch: bool) -> bool:
    policy = _grabowski_worker_policy().get("policy", {})
    if not policy.get("agent_brief_required", False):
        return False
    profile = _external_agent_profile(task, worker_id, kind)
    if not profile:
        return False
    if task.mode in {"grabowski-task", "grabowski-operation"} and profile is None:
        return False
    return dispatch or profile in set(policy.get("first_external_worker", "").split()) or True


def _decoded_task_revision_sha256(raw: dict[str, Any]) -> str:
    """Hash a JSON-decoded object without copying untouched nested material."""
    payload = dict(raw)
    payload.pop("state", None)
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        metadata = dict(metadata)
        metadata.pop("verification", None)
        if metadata:
            payload["metadata"] = metadata
        else:
            payload.pop("metadata", None)
    return legacy.sha256_json(payload)


def task_revision_sha256(raw: dict[str, Any]) -> str:
    return _decoded_task_revision_sha256(json.loads(json.dumps(raw)))


def plan_sha256(registry: legacy.Registry, initiative_id: str) -> str:
    plan = registry.initiatives[initiative_id].current_plan or {}
    return legacy.sha256_json(plan)


def _verify_active_scope_journal(resource_db, run_id, successor, snapshots):
    root = runtime_refresh._validate_resource_database_path(resource_db).parent
    journal = root / "bureau-pickup" / "runs" / run_id
    intent = successor["intent"]
    link = intent["operator_approval"]["active_scope_amendment"]

    def digest(value):
        return hashlib.sha256(json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()

    def receipt(name):
        record = _read_pickup_evidence(journal, name, None)
        if record.pop("receipt_sha256", None) != digest(record) or any(
            record.get(key) != value for key, value in {
                "run_id": run_id,
                "previous_envelope_sha256": link["previous_envelope_sha256"],
                "previous_intent_sha256": link["previous_intent_sha256"],
            }.items()
        ):
            raise legacy.StateError("active scope journal identity mismatch")
        return record

    try:
        pending = receipt(f"active-scope-{link['previous_envelope_sha256']}.json")
        acquired = receipt(f"active-scope-acquired-{digest(snapshots)}.json")
        acquisition = acquired["acquisition"]
        proposal = pending["proposal"]
        if (
            proposal["active_preimage"] != successor["active_preimage"]
            or proposal["intent"] != intent
            or proposal["preview_sha256"] != link["preview_sha256"]
            or acquired["amendment_sha256"] != link["preview_sha256"]
            or acquisition.pop("acquisition_sha256") != digest(acquisition)
            or acquisition["run_id"] != run_id
            or acquisition["task_id"] != intent["task_id"]
            or acquisition["owner_id"] != intent["lease_owner_id"]
            or acquisition["claim_intent_sha256"] != intent["intent_sha256"]
            or acquisition["resource_keys"] != intent["required_resource_keys"]
            or [{key: item[key] for key in snapshots[0]} for item in acquisition["leases"]]
            != snapshots
        ):
            raise legacy.StateError("active scope journal mismatch")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        raise legacy.StateError("active scope journal unavailable or invalid") from exc


def _active_scope_proposal(row, task, original, proof, request):
    parent = proof["active_preimage"]
    preview_sha256 = proof["preview_sha256"]
    approval, decision = _coordinated_claim_approval(
        task, worker_id=row["worker_id"], run_id=row["run_id"], approved=True,
        break_glass=False, source=request["approval_source"],
    )
    operator = {
        **approval.as_dict(),
        "active_scope_amendment": {
            "previous_intent_sha256": original["intent_sha256"],
            "previous_envelope_sha256": row["envelope_sha256"],
            "preview_sha256": preview_sha256,
            "added_resource_key": parent["added_resource_key"],
        },
    }
    prior = original["operator_approval"]
    if "current_baseline_identity_sha256" in prior:
        operator["current_baseline_identity_sha256"] = prior["current_baseline_identity_sha256"]
    if parent["open_pr_nonconflict"]["requires_evidence"]:
        operator["open_pr_nonconflict"] = parent["open_pr_nonconflict"]
    candidate = {
        **original, "operator_approval": operator, "task_sha256": task.sha256,
        "required_resource_keys": parent["required_resource_keys"],
    }
    candidate["intent_sha256"] = coordinated_claim_intent_sha256(candidate)
    _validate_coordinated_claim_intent(candidate)
    proposal = {
        **proof, "status": "active-scope-prepared",
        "intent": candidate, "approval_decision": decision,
    }
    return proposal

def _active_scope_preimage(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    envelope: dict[str, Any],
    task: legacy.Task,
    resource_db: Path,
    prior_snapshots: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Bind the existing assignment before an additive transition. Grants no leases."""
    run_id = row["run_id"]
    if (
        row["state"] != "assigned" or row["error"] is not None
        or any(row[key] is not None for key in (
            "external_system", "external_id", "external_state", "external_observed_at",
        ))
        or not row["workspace_path"] or not row["workspace_branch"]
        or task.id != row["task_id"]
        or legacy.sha256_json(envelope) != row["envelope_sha256"]
        or any(envelope.get(key) != row[key] for key in (
            "run_id", "worker_id", "task_id", "task_sha256", "plan_sha256",
        ))
    ):
        raise legacy.StateError("active scope requires the exact unbound assignment")
    intent = envelope["claim_intent"]
    _validate_coordinated_claim_intent(intent)
    old = envelope["task"]["execution"].get("grabowski_resources")
    new = task.execution.get("grabowski_resources")
    if (
        not isinstance(old, list) or not old or not isinstance(new, list)
        or len(new) != len(old) + 1 or new[:-1] != old
        or any(not isinstance(key, str) or not key.startswith("path:") for key in new)
        or len(set(new)) != len(new)
        or sorted(old) != intent["required_resource_keys"]
        or intent["lease_owner_id"] != f"bureau-run:{run_id}"
        or any(intent.get(key) != row[key] for key in (
            "run_id", "worker_id", "task_id", "task_sha256", "plan_sha256",
        ))
    ):
        raise legacy.StateError("active scope requires one appended file")
    claims = connection.execute(
        "SELECT resource_id,mode,amount,created_at FROM reservations "
        "WHERE run_id=? ORDER BY resource_id", (run_id,),
    ).fetchall()
    if not claims or [tuple(c)[:3] for c in claims] != sorted(
        (claim.resource, claim.mode, claim.amount) for claim in task.claims
    ):
        raise legacy.StateError("active scope reservation drift")
    binding = envelope["lease_binding"]
    material = {k: v for k, v in binding.items() if k != "lease_binding_sha256"}
    if (
        binding.get("resource_db") != str(resource_db.resolve())
        or binding.get("owner_id") != intent["lease_owner_id"]
        or binding.get("task_id") != task.id
        or binding.get("resource_keys") != sorted(old)
        or binding.get("lease_binding_sha256") != runtime_refresh.sha256_bytes(
            runtime_refresh.canonical_bytes(material)
        )
    ):
        raise legacy.StateError("active scope original binding drift")
    if prior_snapshots is None:
        try:
            live = runtime_refresh.validate_live_lease_binding(
                intent, {"owner_id": intent["lease_owner_id"], "task_id": task.id},
                resource_db=resource_db, min_remaining_seconds=COORDINATED_CLAIM_MIN_LEASE_SECONDS,
                required_metadata={
                    "task_id": task.id, "run_id": run_id,
                    "claim_intent_sha256": intent["intent_sha256"],
                },
            )
        except runtime_refresh.RuntimeRefreshError as exc:
            raise legacy.StateError(f"active scope lease validation failed: {exc.code}") from exc
        current = live["lease_snapshots"]
    else:
        # The successor digest covers the old snapshots, including renewals.
        # The caller validates that digest on every live lease before committing.
        current = prior_snapshots
        if not all(isinstance(item, dict) and set(item) == set(binding["lease_snapshots"][0])
                   for item in current):
            raise legacy.StateError("invalid active scope snapshot")
    original = binding["lease_snapshots"]
    if len(original) != len(current) or any(
        any(before[k] != after[k] for k in (
            "resource_key", "owner_id", "acquired_at_unix", "metadata_sha256",
        ))
        or after["expires_at_unix"] < before["expires_at_unix"]
        or after["updated_at_unix"] < before["updated_at_unix"]
        for before, after in zip(original, current, strict=True)
    ):
        raise legacy.StateError("active scope lease generation changed")
    return {
        "previous_envelope_sha256": row["envelope_sha256"],
        "previous_updated_at": row["updated_at"],
        "previous_lease_binding_sha256": binding["lease_binding_sha256"],
        "lease_snapshots": current,
        "reservations": [dict(c) for c in claims],
        "added_resource_key": new[-1],
    }


def _scope_amendment(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    envelope: dict[str, Any],
    task: legacy.Task,
    required_keys: list[str],
    open_pr_scope: dict[str, Any],
    request: dict[str, Any],
    resource_db: Path,
    resources: dict[str, legacy.Resource],
    prior_snapshots: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Derive a bound successor for a proven orphan or one active file addition."""
    active = row["state"] == "assigned"
    live = _active_scope_preimage(
        connection, row, envelope, task, resource_db, prior_snapshots,
    ) if active else None
    original = envelope["claim_intent"]
    _validate_coordinated_claim_intent(original)
    current = task_specs.get_current(connection, task.id)
    if (
        current is None
        or current["spec_sha256"] != request["expected_task_spec_sha256"]
        or task_specs.task_spec_digest(task.raw) != current["spec_sha256"]
    ):
        raise legacy.StateError("scope amendment current TaskSpec revision differs")
    before = envelope["task"]
    if task_revision_sha256(before) != row["task_sha256"]:
        raise legacy.StateError("scope amendment original TaskSpec differs")
    same_scope = task.sha256 == row["task_sha256"]
    if same_scope:
        # A proven expired run may need a new generation even when its
        # reviewed scope has not changed. No TaskSpec publication is needed.
        parent = current
        publication_idempotency_key = None
    else:
        if current["parent_revision"] is None:
            raise legacy.StateError("scope amendment requires the exact parent TaskSpec")
        parent = task_specs.get_revision(connection, task.id, current["parent_revision"])
        if task_revision_sha256(parent["spec"]) != row["task_sha256"]:
            raise legacy.StateError("scope amendment requires the exact parent TaskSpec")
        # A source label alone is not approval; require the native reviewed revision.
        mutations = connection.execute(
            "SELECT idempotency_key,expected_revision,requested_sha256 "
            "FROM task_spec_mutations WHERE task_id=? AND resulting_revision=?",
            (task.id, current["revision"]),
        ).fetchall()
        if (
            current["source"] not in {
                "operator-intake-authorized-proposal", "operator-intake-reviewed-proposal",
            }
            or len(mutations) != 1
            or mutations[0]["expected_revision"] != parent["revision"]
            or mutations[0]["requested_sha256"] != current["spec_sha256"]
            or not re.fullmatch(r"operator-intake:[0-9a-f]{64}", mutations[0]["idempotency_key"])
        ):
            raise legacy.StateError("scope amendment requires a reviewed TaskSpec publication")
        publication_idempotency_key = mutations[0]["idempotency_key"]
    old_keys = before["execution"].get("grabowski_resources")
    new_keys = task.execution.get("grabowski_resources")
    # The registry may supply the only repository guard. An omitted file
    # list is never an additive grant or authority to retain local edits.
    implicit = (same_scope and not active
                and "grabowski_resources" not in before["execution"]
                and "grabowski_resources" not in task.execution
                and task.mode == "interactive-agent" and task.policy == "review-before-effect"
                and len(task.claims) == 1 and task.claims[0].mode == "write"
                and task.claims[0].isolation == "worktree"
                and required_keys == [f"repo:{task.execution.get('working_repository')}"]
                and original.get("required_resource_keys") == required_keys)
    if implicit:
        old_keys, new_keys = [], []
    elif any(
        not isinstance(keys, list) or not keys
        or any(not isinstance(key, str) for key in keys)
        or len(set(keys)) != len(keys)
        for keys in (old_keys, new_keys)
    ):
        raise legacy.StateError("scope amendment requires exact path lists")
    added = sorted(set(new_keys) - set(old_keys))
    # A disjoint PR can disappear between issuance and an additive resume.
    # Only the historical, proven file-only projection may survive that
    # change. Never drop an original, explicit, foreign or custom guard.
    if not same_scope and sorted(new_keys) != required_keys:
        prior = original["operator_approval"].get("open_pr_nonconflict") or {}
        repository = task.execution.get("working_repository")
        guard = f"repo:{repository}"
        claims = [claim for claim in task.claims if claim.mode in {"write", "exclusive"}]
        resource = resources.get(claims[0].resource) if len(claims) == 1 else None
        if (
            len(added) == 1
            and not open_pr_scope["requires_evidence"]
            and not open_pr_scope.get("reservations")
            and resource is not None and resource.path == repository
            and resource.grabowski_key == guard
            and guard not in new_keys
            and sorted([*new_keys, guard]) == required_keys
            and sorted(old_keys) == original["required_resource_keys"]
            and prior.get("requires_evidence") is True
            and prior.get("task_sha256") == row["task_sha256"]
            and prior.get("classification_counts", {}).get("scope-proven-disjoint", 0)
            and _task_write_scope_for_repository(task, resource)["classification"] == "scope-ready"
        ):
            scope = prior.get("requested_scopes", {}).get(resource.id, {})
            if (
                scope.get("classification") == "scope-ready"
                and scope.get("repository") == repository
                and sorted(f"path:{repository}/{path}" for path in scope["paths"])
                == sorted(old_keys)
            ):
                required_keys = sorted(new_keys)
    if same_scope:
        # A later disjoint PR can project away the implicit primary guard
        # for a *new* claim. Retain it only if both the original issuance
        # and today's unprojected claims require that exact extra key.
        guard = f"repo:{task.execution.get('working_repository')}"
        if (
            open_pr_scope.get("classification_counts", {}).get("scope-proven-disjoint", 0)
            and guard not in new_keys
            and guard not in required_keys
            and sorted([*required_keys, guard]) == original["required_resource_keys"]
            and sorted(grabowski_resource_keys_for_task(resources, task))
            == original["required_resource_keys"]
        ):
            required_keys = sorted([*required_keys, guard])
        if (
            old_keys != new_keys
            or required_keys != original["required_resource_keys"]
            or not set(new_keys).issubset(required_keys)
        ):
            raise legacy.StateError("scope amendment unchanged scope differs from original")
    elif (
        not added or not set(old_keys) < set(new_keys)
        or sorted(old_keys) != original["required_resource_keys"]
        or sorted(new_keys) != required_keys
    ):
        raise legacy.StateError("scope amendment must be strictly additive exact file scope")
    # Native publication may replace only its own provenance metadata.
    # All other operational semantics, including acceptance, stay unchanged.
    revised = json.loads(legacy.canonical_json(task.raw))
    if not implicit:
        revised["execution"]["grabowski_resources"] = old_keys
    baseline = json.loads(legacy.canonical_json(before))
    for spec in (baseline, revised):
        if isinstance(spec.get("metadata"), dict):
            spec["metadata"].pop("operator_intake", None)
    if task_revision_sha256(revised) != task_revision_sha256(baseline):
        raise legacy.StateError("scope amendment changes non-scope task semantics")
    workspace = original.get("workspace")
    if not isinstance(workspace, dict) or not row["workspace_path"]:
        raise legacy.StateError("scope amendment requires the retained workspace")
    repository = Path(workspace["repository"])
    path = Path(row["workspace_path"])
    if (
        str(repository) != task.execution.get("working_repository")
        or repository.resolve() != repository or path.resolve() != path
        or _git(path, "rev-parse", "HEAD").stdout.strip() != request["expected_workspace_head"]
        or (not same_scope and not active
            and _git(path, "status", "--porcelain", "--untracked-files=all").stdout)
    ):
        raise legacy.StateError("scope amendment retained workspace changed")
    # A same-scope successor may preserve the original, freshly revalidated
    # multi-repository projection. Additive amendments retain their original
    # single-repository, clean-workspace and exact-file restrictions.
    roots = (repository,)
    allowed_derived = {f"repo:{repository}"}
    allowed_hosts: set[str] = set()
    if same_scope and _uses_declared_repo_scope_projection(original["operator_approval"]):
        declared = _declared_repo_write_resources(task, resources)
        roots = _declared_repo_roots(declared)
        scopes = open_pr_scope.get("requested_scopes", {})
        original_scopes = original["operator_approval"]["open_pr_nonconflict"].get(
            "requested_scopes"
        )
        if (
            repository not in roots
            or open_pr_scope.get("scope_projection") != DECLARED_REPO_SCOPE_PROJECTION
            or not isinstance(scopes, dict)
            or not isinstance(original_scopes, dict)
        ):
            raise legacy.StateError("scope amendment declared repository scope is unavailable")
        projected_paths: set[str] = set()
        for resource_id, resource in declared.items():
            scope = scopes.get(resource_id)
            if (not isinstance(scope, dict) or scope.get("classification") != "scope-ready"
                    or scope.get("repository") != resource.path):
                raise legacy.StateError("scope amendment declared repository scope is not ready")
            prior_scope = original_scopes.get(resource_id)
            if (
                not isinstance(prior_scope, dict)
                or prior_scope.get("classification") != "scope-ready"
                or prior_scope.get("repository") != scope["repository"]
                or prior_scope.get("paths") != scope["paths"]
                or not scope.get("scope_sha256")
                or prior_scope.get("scope_sha256") != scope["scope_sha256"]
            ):
                raise legacy.StateError("scope amendment original repository scope differs")
            projected_paths.update(f"path:{Path(resource.path) / relative}"
                                   for relative in scope["paths"])
        if projected_paths != {key for key in new_keys if key.startswith("path:")}:
            raise legacy.StateError("scope amendment declared file scope differs")
        # No new guard is introduced: required_keys already equals the
        # original intent and is independently recomputed from current claims.
        for claim in task.claims:
            resource = resources.get(claim.resource)
            if resource is None:
                continue
            if resource.grabowski_key:
                allowed_derived.add(resource.grabowski_key)
            if (claim.mode in {"write", "exclusive"}
                    and resource.type == "capacity" and resource.id.startswith("host.")):
                allowed_hosts.add("host:" + resource.id.removeprefix("host."))
    if same_scope and set(required_keys) - set(new_keys) - allowed_derived:
        raise legacy.StateError("scope amendment unchanged derived scope is unsupported")
    primary_paths: list[str] = []
    for key in new_keys:
        if key in allowed_hosts:
            continue
        if not key.startswith("path:"):
            raise legacy.StateError("scope amendment forbids broad resource keys")
        absolute = Path(key.removeprefix("path:"))
        if str(absolute) != key.removeprefix("path:") or not absolute.is_absolute():
            raise legacy.StateError("scope amendment path is not canonical")
        matches = [root for root in roots if absolute.is_relative_to(root)]
        if len(matches) != 1:
            raise legacy.StateError("scope amendment path is outside repository")
        root = matches[0]
        relative = absolute.relative_to(root)
        if not relative.parts or any(part in {".", "..", ".git"} for part in relative.parts):
            raise legacy.StateError("scope amendment path is not an exact repository file")
        if root == repository and (not active or key not in added):
            primary_paths.append(relative.as_posix())
        if key in added:
            target = path / relative
            if target.resolve() != target or not target.is_file() or target.is_symlink():
                raise legacy.StateError("scope amendment new path is not a regular file")
            tracked = _git(
                path, "--literal-pathspecs", "ls-files", "-z", "--error-unmatch",
                "--", relative.as_posix(), check=False,
            )
            if tracked.returncode or tracked.stdout != relative.as_posix() + "\0":
                raise legacy.StateError("scope amendment new path is not an exact tracked file")
    if same_scope or active:
        # Keep the original worktree and dirty bytes. The existing tracked-only
        # patch observer rejects staged, untracked, out-of-scope or unsafe files.
        # Bind the complete observation to the preview/apply digest.
        from . import fetch_orchestration

        baseline_identity = original["operator_approval"].get("current_baseline_identity_sha256")

        def observe_original_workspace() -> dict[str, Any]:
            if (
                workspace["workspace_path"] != str(path)
                or workspace["workspace_branch"] != row["workspace_branch"]
                or path not in _worktree_paths(repository)
            ):
                raise legacy.StateError("scope amendment original workspace is not registered")
            observation = _own_pr_convergence_observation(
                path, row["workspace_branch"], allow_scoped_dirty=True,
            )
            common = fetch_orchestration._git_common_dir(repository)
            try:
                info = common.lstat()
            except OSError as exc:
                raise legacy.StateError("scope amendment original repository unavailable") from exc
            if observation["physical_identity"][2] != [
                str(common), info.st_dev, info.st_ino,
            ]:
                raise legacy.StateError(
                    "scope amendment retained workspace repository identity changed"
                )
            if baseline_identity is not None and (
                _current_followup_identity(repository) != baseline_identity
                or _current_followup_identity(path) != baseline_identity
            ):
                raise legacy.StateError("scope amendment original baseline identity changed")
            return observation

        workspace_preimage = observe_original_workspace()
        # Before execution only the original commit plus observed scoped
        # working changes are eligible. A caller cannot rebase the grant.
        if active and workspace_preimage["head"] != envelope["baseline_commit"]:
            raise legacy.StateError("active scope requires original baseline commit")
        if workspace_preimage["head"] != request["expected_workspace_head"]:
            raise legacy.StateError("scope amendment retained workspace head changed")
        retained_patch = _own_pr_retained_patch(
            task, repository, path, {"paths": sorted(primary_paths)}, original,
            previous_run_id=row["run_id"], head_oid=workspace_preimage["head"],
            same_run_recovery=True,
        )
        if implicit and (workspace_preimage["head"] != envelope["baseline_commit"]
                         or retained_patch is not None):
            raise legacy.StateError("implicit guard requires clean original baseline")
        if observe_original_workspace() != workspace_preimage:
            raise legacy.StateError("scope amendment retained workspace preimage changed")
    if active:
        # Reconstruct the approved parent without treating it as current authority.
        preimage = {
            **live,
            "approval_source": request["approval_source"],
            "run_id": row["run_id"],
            "worker_id": row["worker_id"],
            "previous_intent_sha256": original["intent_sha256"],
            "task_spec_sha256": current["spec_sha256"],
            "task_sha256": task.sha256,
            "plan_sha256": row["plan_sha256"],
            "publication_idempotency_key": publication_idempotency_key,
            "workspace_preimage": workspace_preimage,
            "retained_patch": retained_patch,
            "open_pr_nonconflict": open_pr_scope,
            "required_resource_keys": required_keys,
        }
        proof = {"active_preimage": preimage, "preview_sha256": legacy.sha256_json(preimage)}
        if prior_snapshots is None:
            return proof
        if request["expected_amendment_sha256"] != proof["preview_sha256"]:
            raise legacy.StateError("active scope preview changed before apply")
        proposal = _active_scope_proposal(row, task, original, proof, request)
        return {**proposal, "amendment": {**preimage, "preview_sha256": proof["preview_sha256"]}}
    # Require the existing production expiry proof, not a generic failed run.
    binding = envelope.get("lease_binding")
    orphan = connection.execute(
        "SELECT event_id,payload_json FROM events WHERE run_id=? "
        "AND event_type='run-orphaned' ORDER BY event_id DESC LIMIT 1",
        (row["run_id"],),
    ).fetchone()
    evidence = json.loads(orphan["payload_json"]) if orphan is not None else {}
    if (
        not isinstance(binding, dict)
        or binding.get("resource_db") != str(resource_db.resolve())
        or binding.get("owner_id") != original["lease_owner_id"]
        or binding.get("resource_keys") != original["required_resource_keys"]
        or evidence.get("source") != "periodic-coordinated-reconciliation"
        or evidence.get("lease_binding_sha256") != binding.get("lease_binding_sha256")
    ):
        raise legacy.StateError("scope amendment requires proven original lease expiry")
    if same_scope:
        # The periodic reconciliation event already proved expiry under the
        # resource writer barrier. Verify that exact historical binding, not
        # a reconstructed current lease row, before authorizing a successor.
        material = {key: value for key, value in binding.items()
                    if key != "lease_binding_sha256"}
        snapshots = binding.get("lease_snapshots")
        observed_at = evidence.get("observed_at")
        try:
            orphan_observed_at_unix = int(legacy.parse_time(observed_at).timestamp())
        except (TypeError, ValueError, AttributeError) as exc:
            raise legacy.StateError("scope amendment orphan observation is invalid") from exc
        if (
            binding.get("task_id") != task.id
            or binding.get("lease_binding_sha256") != runtime_refresh.sha256_bytes(
                runtime_refresh.canonical_bytes(material)
            )
            or not isinstance(snapshots, list)
            or not all(isinstance(item, dict) for item in snapshots)
            or [item.get("resource_key") for item in snapshots] != required_keys
            or any(
                item.get("owner_id") != original["lease_owner_id"]
                or type(item.get("expires_at_unix")) is not int
                or item["expires_at_unix"] > orphan_observed_at_unix
                for item in snapshots
            )
        ):
            raise legacy.StateError("scope amendment original expiry binding is invalid")
    approval, decision = _coordinated_claim_approval(
        task, worker_id=row["worker_id"], run_id=row["run_id"], approved=True,
        break_glass=False, source=request["approval_source"],
    )
    transition = {
        "schema_version": 1,
        "run_id": row["run_id"],
        "previous_updated_at": row["updated_at"],
        "previous_envelope_sha256": row["envelope_sha256"],
        "previous_intent_sha256": original["intent_sha256"],
        "previous_task_sha256": row["task_sha256"],
        "plan_sha256": row["plan_sha256"],
        "previous_spec_sha256": parent["spec_sha256"],
        "task_spec_sha256": current["spec_sha256"],
        "task_revision": current["revision"],
        "task_sha256": task.sha256,
        "publication_idempotency_key": publication_idempotency_key,
        "orphan_event_id": orphan["event_id"],
        "workspace_head": request["expected_workspace_head"],
        "added_resource_keys": added,
        "required_resource_keys": required_keys,
        "open_pr_nonconflict": open_pr_scope,
    }
    if same_scope:
        transition.update({
            "same_scope": True,
            "previous_lease_binding_sha256": binding["lease_binding_sha256"],
            "orphan_observed_at_unix": orphan_observed_at_unix,
            "workspace_preimage": workspace_preimage,
            "retained_patch": retained_patch,
        })
    successor_approval = {
        **approval.as_dict(),
        "orphan_scope_amendment": transition,
    }
    if open_pr_scope["requires_evidence"]:
        successor_approval["open_pr_nonconflict"] = open_pr_scope
    if same_scope and baseline_identity is not None:
        successor_approval["current_baseline_identity_sha256"] = baseline_identity
    successor = {
        **original,
        "task_sha256": task.sha256,
        "required_resource_keys": required_keys,
        "operator_approval": successor_approval,
    }
    successor["intent_sha256"] = coordinated_claim_intent_sha256(successor)
    _validate_coordinated_claim_intent(successor)
    material = {**transition, "intent_sha256": successor["intent_sha256"]}
    return {
        "amendment": {**material, "amendment_sha256": legacy.sha256_json(material)},
        "intent": successor,
        "approval_decision": decision,
    }


def grabowski_resource_keys_for_task(
    resources: dict[str, legacy.Resource],
    task: legacy.Task,
    *,
    omit_implicit_read_repo_keys: bool = False,
) -> set[str]:
    keys: set[str] = set()
    configured = task.execution.get("grabowski_resources", [])
    if isinstance(configured, list):
        keys.update(item for item in configured if isinstance(item, str) and item.strip())
    for claim in task.claims:
        resource = resources.get(claim.resource)
        if resource is None or not resource.grabowski_key:
            continue
        if (
            omit_implicit_read_repo_keys
            and claim.mode == "read"
            and resource.type == "git-repository"
            and resource.path
            and resource.grabowski_key == f"repo:{resource.path}"
        ):
            continue
        keys.add(resource.grabowski_key)
    return keys


def _own_pr_continuation_resource_keys(
    continuation: dict[str, Any] | None,
) -> set[str]:
    if continuation is None:
        return set()
    workspace = continuation["workspace"]
    # Work-acquire reserves the canonical repo branch; guarded local Git
    # attempts reserve the physical checkout branch. A path lease does not
    # conflict with either scoped repo key.
    branch = workspace["workspace_branch"]
    return {
        f"path:{workspace['workspace_path']}",
        f"repo:{workspace['repository']}:branch:{branch}",
        f"repo:{workspace['workspace_path']}:branch:{branch}",
    }


def _coordinated_grabowski_resource_keys(
    resources: dict[str, legacy.Resource],
    task: legacy.Task,
    open_pr_scope: dict[str, Any],
) -> set[str]:
    # A pure interactive observation does not write or create a checkout.
    # Bureau still reserves its logical read claims. A caller needing a
    # stable mutable checkout must explicitly declare the concrete lease;
    # an implicit repository read must not become a broad writer lease.
    read_observation = (
        task.mode == "interactive-agent"
        and all(claim.mode == "read" and claim.isolation == "none" for claim in task.claims)
        and not _task_uses_worktree_workspace(task)
        and task_approval_contract(task.raw).get("action_class") == "read_only_observation"
    )
    keys = grabowski_resource_keys_for_task(
        resources, task, omit_implicit_read_repo_keys=read_observation
    )
    if open_pr_scope.get("requires_evidence") is not True:
        return keys
    requested_scopes = open_pr_scope.get("requested_scopes")
    if not isinstance(requested_scopes, dict) or not requested_scopes:
        raise legacy.StateError("open PR nonconflict evidence has no requested scopes")
    declared = open_pr_scope.get("scope_projection") == DECLARED_REPO_SCOPE_PROJECTION
    configured = task.execution.get("grabowski_resources", [])
    explicit = (
        {value for value in configured if isinstance(value, str)}
        if isinstance(configured, list) else set()
    )
    for resource_id in sorted(requested_scopes):
        scope = requested_scopes[resource_id]
        if declared and isinstance(scope, dict) and scope.get("classification") == "scope-required":
            continue
        resource = resources.get(resource_id)
        if resource is None or resource.type != "git-repository":
            raise legacy.StateError(
                f"open PR nonconflict scope references invalid repository {resource_id}"
            )
        if not isinstance(scope, dict) or scope.get("classification") != "scope-ready":
            raise legacy.StateError(
                f"open PR nonconflict scope is not ready for {resource_id}"
            )
        repository = scope.get("repository")
        paths = scope.get("paths")
        if not isinstance(repository, str) or not isinstance(paths, list) or not paths:
            raise legacy.StateError(
                f"open PR nonconflict scope is incomplete for {resource_id}"
            )
        expected_paths = {
            f"path:{Path(repository) / PurePosixPath(relative)}"
            for relative in paths
            if isinstance(relative, str)
        }
        if len(expected_paths) != len(paths) or not expected_paths.issubset(keys):
            raise legacy.StateError(
                f"open PR nonconflict scope differs from exact Grabowski paths for {resource_id}"
            )
        expected_broad_key = f"repo:{repository}"
        broad_key = resource.grabowski_key
        if declared and broad_key != expected_broad_key:
            # Custom registered guards remain required; only the implicit
            # canonical repository key is eligible for file projection.
            continue
        if broad_key is not None and broad_key != expected_broad_key:
            raise legacy.StateError(
                f"open PR nonconflict repository lease differs for {resource_id}"
            )
        if declared and (
            expected_broad_key in explicit or broad_key != expected_broad_key
            or not any(
                c.resource == resource_id and c.mode in {"write", "exclusive"}
                for c in task.claims
            )
            or any(
                c.resource != resource_id and resources.get(c.resource) is not None
                and resources[c.resource].grabowski_key == expected_broad_key
                for c in task.claims
            )
        ):
            continue
        keys.discard(expected_broad_key)
    return keys


CANONICAL_BUREAU_TASK_RE = legacy.ID_RE
MAX_CLOSURE_BRIDGE_LANES = 4


def _closure_plan_path() -> Path:
    configured = os.environ.get("BUREAU_CLOSURE_PLAN")
    if configured:
        return Path(configured).expanduser()
    state_root = os.environ.get("BUREAU_CLOSURE_STATE_ROOT")
    if state_root:
        return Path(state_root).expanduser() / "plan.json"
    return Path.home() / ".local/state/bureau-closure/plan.json"


def _valid_closure_brief_by_lane(plan: dict[str, Any]) -> dict[str, dict[str, Any]]:
    briefs = plan.get("briefs")
    if not isinstance(briefs, list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for brief in briefs:
        if not isinstance(brief, dict) or brief.get("valid") is not True:
            continue
        lane_id = brief.get("lane_id")
        if isinstance(lane_id, str) and lane_id:
            result[lane_id] = brief
    return result


def closure_bridge_task_ids(plan_path: Path | None = None) -> set[str]:
    path = plan_path or _closure_plan_path()
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return set()
    if not isinstance(plan, dict) or plan.get("degraded") is True:
        return set()
    selected_count = plan.get("selected_lane_count")
    bound_count = plan.get("canonical_task_bound_count")
    rejected_count = plan.get("unbound_selected_rejected_count")
    if not isinstance(selected_count, int) or selected_count < 1:
        return set()
    if selected_count > MAX_CLOSURE_BRIDGE_LANES or selected_count != bound_count:
        return set()
    if not isinstance(rejected_count, int):
        return set()
    lanes = plan.get("selected_lanes")
    if not isinstance(lanes, list) or len(lanes) != selected_count:
        return set()
    valid_brief_by_lane = _valid_closure_brief_by_lane(plan)
    result: set[str] = set()
    for lane in lanes:
        if not isinstance(lane, dict):
            continue
        lane_id = lane.get("lane_id")
        task_id = lane.get("task_id")
        brief_path = lane.get("grabowski_brief")
        metadata = lane.get("metadata")
        if not isinstance(lane_id, str) or lane_id not in valid_brief_by_lane:
            continue
        if not isinstance(task_id, str) or not CANONICAL_BUREAU_TASK_RE.fullmatch(task_id):
            continue
        if not isinstance(brief_path, str) or not brief_path:
            continue
        if valid_brief_by_lane[lane_id].get("path") != brief_path:
            continue
        if not isinstance(metadata, dict) or not metadata.get("canonical_task_binding"):
            continue
        result.add(task_id)
    return result


def _closure_bridge_contract_applies(
    task: legacy.Task,
    state: str,
    initiative: legacy.Initiative,
    *,
    task_ids: set[str] | None = None,
) -> bool:
    # Reject impossible candidates before reading and decoding the closure plan.
    if not (
        state == "planned"
        and initiative.state in {"completion-ready", "completed"}
        and initiative.commitment == "completed"
        and task.mode == "interactive-agent"
        and task.policy == "review-before-effect"
    ):
        return False
    selected_task_ids = closure_bridge_task_ids() if task_ids is None else task_ids
    return task.id in selected_task_ids


TERMINAL_TASK_STATES = legacy.TERMINAL_TASK_STATES
OPEN_TASK_STATES = frozenset({"inbox", "planned", "ready", "blocked", "stale"})


def lifecycle_repair_recommendations(lifecycle: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in lifecycle:
        if item.get("consistent") is True:
            continue
        states = item.get("task_states") if isinstance(item.get("task_states"), dict) else {}
        open_tasks = sorted(
            task_id for task_id, state in states.items() if state in OPEN_TASK_STATES
        )
        result.append(
            {
                "initiative_id": item.get("initiative_id"),
                "declared_state": item.get("declared_state"),
                "recommended_state": item.get("recommended_state"),
                "open_task_count": len(open_tasks),
                "open_tasks": open_tasks,
            }
        )
    return result


def lifecycle_repair_task_candidates(
    repair_recommendations: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return read-only pseudo tasks for lifecycle repair work.

    These are not registry tasks and cannot be dispatched. They make the required
    repair visible when lifecycle health blocks normal next-task selection.
    """
    candidates: list[dict[str, Any]] = []
    for recommendation in repair_recommendations:
        initiative_id = recommendation.get("initiative_id") or "unknown"
        open_tasks = recommendation.get("open_tasks")
        if not isinstance(open_tasks, list):
            open_tasks = []
        candidates.append(
            {
                "kind": "bureau_lifecycle_repair_candidate",
                "id": f"lifecycle-repair:{initiative_id}",
                "initiative_id": initiative_id,
                "title": f"Repair lifecycle mismatch for {initiative_id}",
                "reason": (
                    "Initiative state conflicts with open task states; reconcile "
                    "initiative lifecycle before claiming normal work."
                ),
                "declared_state": recommendation.get("declared_state"),
                "recommended_state": recommendation.get("recommended_state"),
                "open_task_count": recommendation.get("open_task_count", 0),
                "open_tasks": open_tasks,
                "dispatch_allowed": False,
                "queue_mutation_allowed": False,
                "task_creation_allowed": False,
                "suggested_action": "reconcile_initiative_lifecycle",
            }
        )
    return candidates


def frontier_runtime_truth(
    frontier: list[dict[str, Any]], lifecycle: list[dict[str, Any]]
) -> dict[str, Any]:
    selected = next((item for item in frontier if item.get("eligible") is True), None)
    eligible = [item for item in frontier if item.get("eligible") is True]
    normal_eligible = [item for item in eligible if item.get("closure_bridge") is not True]
    bridge_eligible = [item for item in eligible if item.get("closure_bridge") is True]
    repair_recommendations = lifecycle_repair_recommendations(lifecycle)
    repair_candidates = lifecycle_repair_task_candidates(repair_recommendations)
    lifecycle_mismatch = bool(repair_recommendations)
    selected_via = None
    if selected is not None:
        selected_via = "closure_bridge" if selected.get("closure_bridge") else "normal"
    return {
        "next_task_available": selected is not None,
        "selected_task_id": selected.get("task_id") if selected is not None else None,
        "selected_via": selected_via,
        "eligible_task_count": len(eligible),
        "normal_task_available": bool(normal_eligible),
        "normal_eligible_task_count": len(normal_eligible),
        "closure_bridge_task_available": bool(bridge_eligible),
        "closure_bridge_eligible_task_count": len(bridge_eligible),
        "lifecycle_mismatch": lifecycle_mismatch,
        "health_blocks_normal_claim": lifecycle_mismatch and not normal_eligible,
        "repair_task_required": lifecycle_mismatch and selected is None,
        "repair_recommendations": repair_recommendations,
        "repair_task_candidate_count": len(repair_candidates),
        "repair_task_candidates": repair_candidates,
    }


def doctor_runtime_truth(*, healthy: bool, lifecycle: list[dict[str, Any]]) -> dict[str, Any]:
    repair_recommendations = lifecycle_repair_recommendations(lifecycle)
    repair_candidates = lifecycle_repair_task_candidates(repair_recommendations)
    lifecycle_mismatch = bool(repair_recommendations)
    return {
        "healthy": healthy,
        "next_task_available": None,
        "selected_task_id": None,
        "selected_via": None,
        "capability_context": "not-evaluated",
        "lifecycle_mismatch": lifecycle_mismatch,
        "health_blocks_normal_claim": lifecycle_mismatch,
        "repair_task_required": lifecycle_mismatch,
        "repair_recommendations": repair_recommendations,
        "repair_task_candidate_count": len(repair_candidates),
        "repair_task_candidates": repair_candidates,
    }


class Registry(legacy.Registry):
    """Git-backed registry with executable JSON Schema contracts."""

    def __init__(self, root: Path):
        super().__init__(root)
        try:
            self.schemas = SchemaSet(self.root / "schemas")
        except DocumentSchemaError as exc:
            raise legacy.ValidationError(str(exc)) from exc

    def _read_registry_document(self, kind: str, path: Path) -> dict[str, Any]:
        raw = legacy.read_json(path)
        try:
            self.schemas.validate(kind, raw, path)
        except DocumentSchemaError as exc:
            raise legacy.ValidationError(str(exc)) from exc
        if kind == "source":
            from .commonthing_source import validate_source_document

            validate_source_document(raw)
        return raw

    def _task_digest(self, raw: dict[str, Any]) -> str:
        return _decoded_task_revision_sha256(raw)

    def _load(self) -> None:
        # Keep the original all-schema-first error precedence, but construct
        # objects from the same parsed documents rather than reopening files.
        documents = {}
        for kind in ("resource", "initiative", "task", "source", "queue"):
            documents[kind] = [
                (path, self._read_registry_document(kind, path))
                for path in self._registry_document_paths(kind)
            ]
        super()._load(documents)

    def validate(self) -> None:
        super().validate()
        errors: list[str] = []
        for initiative in self.initiatives.values():
            if initiative.state == "completed" and initiative.commitment != "completed":
                errors.append(f"completed initiative {initiative.id} must use commitment completed")
            if initiative.state != "completed" and initiative.commitment == "completed":
                errors.append(
                    f"initiative {initiative.id} cannot use commitment completed before closure"
                )
            plan = initiative.current_plan
            if plan:
                commit = plan.get("commit")
                document_sha = plan.get("document_sha256")
                if bool(commit) != bool(document_sha):
                    errors.append(
                        f"initiative {initiative.id} plan commit and "
                        "document_sha256 must appear together"
                    )
        for task in self.tasks.values():
            if task.mode == "grabowski-task" and not task.execution.get("argv"):
                errors.append(f"grabowski-task {task.id} requires execution.argv")
            if task.mode == "grabowski-task" and not grabowski_resource_keys_for_task(
                self.resources,
                task,
            ):
                errors.append(
                    f"grabowski-task {task.id} requires at least one Grabowski resource key"
                )
            if task.mode == "grabowski-operation" and not task.execution.get("operation"):
                errors.append(f"grabowski-operation {task.id} requires execution.operation")
            errors.extend(validate_coordination_scope(task, self.resources))
            errors.extend(validate_generation_closeout(task.raw))
            if task.state == "verified":
                verification = task.raw.get("metadata", {}).get("verification", {})
                expected_plan = plan_sha256(self, task.initiative)
                if verification.get("task_sha256") != task.sha256:
                    errors.append(f"verified task {task.id} has stale or missing task verification")
                if verification.get("plan_sha256") != expected_plan:
                    errors.append(f"verified task {task.id} has stale or missing plan verification")
        if errors:
            raise legacy.ValidationError("\n".join(errors))


def _state_root_entry_type(entry: Path) -> str:
    if entry.is_symlink():
        return "symlink"
    if entry.is_dir():
        return "directory"
    if entry.is_file():
        return "file"
    return "other"


STATE_ROOT_ARCHIVE_CANDIDATE_CLASSES = {
    "legacy-agent-handoff-artifact",
    "legacy-archive-directory",
    "legacy-coding-delegator-artifact",
    "legacy-evidence-artifact",
    "legacy-manual-maintenance-directory",
    "legacy-merge-gatekeeper-artifact",
    "legacy-merge-gatekeeper-runs",
    "legacy-operator-artifact",
    "legacy-pr-merge-artifact",
    "legacy-pre-foundation-directory",
    "legacy-recovery-directory",
    "legacy-review-steward-artifact",
    "legacy-sqlite-backup",
    "legacy-weltgewebe-artifact",
    "legacy-wg-artifact",
}

_STATE_ROOT_TIMESTAMP_RE = r"\d{8}T\d{6}Z"
_STATE_ROOT_SHORT_TIMESTAMP_RE = r"\d{8}T\d{4}"
_DEPLOYMENT_RELEASE_RE = re.compile(r"[0-9a-f]{40}")
_DEPLOYMENT_RELEASE_MAX_COUNT = 64
_DEPLOYMENT_RECEIPT_MAX_BYTES = 64 * 1024
_DEPLOYMENT_AUX_FILE_MAX_BYTES = 2 * 1024 * 1024
_DEPLOYMENT_WRAPPER_MAX_BYTES = 64 * 1024
_DEPLOYMENT_WRAPPER_MAX_COUNT = 256
_DEPLOYMENT_ALLOWED_FILES = {
    "receipt.json",
    "check.pre-switch.json",
    "check.post-switch.json",
    "help.pre-switch.txt",
    "help.post-switch.txt",
    "pip-install.log",
}
_DEPLOYMENT_WRAPPER_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_RECOVERY_BUNDLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.bundle")
_RECOVERY_BUNDLE_MAX_COUNT = 64
_RECOVERY_BUNDLE_MAX_BYTES = 512 * 1024 * 1024
_RECOVERY_CHECKSUM_MAX_BYTES = 4096
_RUNTIME_REFRESH_JSON_MAX_BYTES = runtime_refresh.MAX_JSON_BYTES
_RUNTIME_REFRESH_MAX_RECORDS = 1024
_RUNTIME_REFRESH_MAX_ATTEMPTS = 256
_RUNTIME_REFRESH_MAX_WORKSPACES = 64
_RUNTIME_REFRESH_HASH_RE = re.compile(r"[0-9a-f]{64}")
_RUNTIME_REFRESH_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_RUNTIME_REFRESH_OBSERVATION_RE = re.compile(
    r"(?P<stamp>[0-9]{8}T[0-9]{6}\.[0-9]{6}Z)-"
    r"(?P<commit>[0-9a-f]{12})-(?P<digest>[0-9a-f]{12})\.json"
)
_RUNTIME_REFRESH_ALLOWED_CHILDREN = {
    "attempts",
    "intents",
    "latest-observation.json",
    "observations",
    "workspaces",
}


def _runtime_refresh_json(
    path: Path, *, expected_kind: str, digest_field: str
) -> dict[str, Any] | None:
    try:
        info = path.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_size > _RUNTIME_REFRESH_JSON_MAX_BYTES
        ):
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != runtime_refresh.SCHEMA_VERSION
            or payload.get("kind") != expected_kind
        ):
            return None
        runtime_refresh.verify_digest(payload, digest_field)
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        runtime_refresh.RuntimeRefreshError,
    ):
        return None
    return payload


def _runtime_refresh_record_directory(
    path: Path,
    *,
    expected_kind: str,
    digest_field: str,
    maximum_count: int,
) -> bool:
    try:
        info = path.lstat()
        children = sorted(path.iterdir(), key=lambda item: item.name)
    except OSError:
        return False
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or len(children) > maximum_count
    ):
        return False
    for child in children:
        payload = _runtime_refresh_json(
            child, expected_kind=expected_kind, digest_field=digest_field
        )
        digest = None if payload is None else payload.get(digest_field)
        if (
            not isinstance(digest, str)
            or _RUNTIME_REFRESH_HASH_RE.fullmatch(digest) is None
            or child.name != f"{digest}.json"
        ):
            return False
    return True


def _runtime_refresh_attempts_directory(path: Path) -> bool:
    try:
        info = path.lstat()
        attempts = sorted(path.iterdir(), key=lambda item: item.name)
    except OSError:
        return False
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or len(attempts) > _RUNTIME_REFRESH_MAX_ATTEMPTS
    ):
        return False
    for attempt in attempts:
        try:
            attempt_info = attempt.lstat()
            children = {child.name: child for child in attempt.iterdir()}
        except OSError:
            return False
        if (
            _RUNTIME_REFRESH_HASH_RE.fullmatch(attempt.name) is None
            or stat.S_ISLNK(attempt_info.st_mode)
            or not stat.S_ISDIR(attempt_info.st_mode)
            or set(children) not in ({"started.json"}, {"started.json", "result.json"})
        ):
            return False
        started = _runtime_refresh_json(
            children["started.json"],
            expected_kind="bureau_runtime_refresh_attempt_start",
            digest_field="start_sha256",
        )
        if (
            started is None
            or started.get("target_sha256") != attempt.name
            or _RUNTIME_REFRESH_HASH_RE.fullmatch(
                str(started.get("intent_sha256", ""))
            )
            is None
            or _RUNTIME_REFRESH_COMMIT_RE.fullmatch(
                str(started.get("main_commit", ""))
            )
            is None
        ):
            return False
        result_path = children.get("result.json")
        if result_path is None:
            continue
        result = _runtime_refresh_json(
            result_path,
            expected_kind="bureau_runtime_refresh_result",
            digest_field="result_sha256",
        )
        if (
            result is None
            or result.get("target_sha256") != attempt.name
            or result.get("intent_sha256") != started.get("intent_sha256")
            or result.get("main_commit") != started.get("main_commit")
        ):
            return False
    return True


def _runtime_refresh_observations_directory(path: Path) -> set[str] | None:
    try:
        info = path.lstat()
        observations = sorted(path.iterdir(), key=lambda item: item.name)
    except OSError:
        return None
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or not observations
        or len(observations) > _RUNTIME_REFRESH_MAX_RECORDS
    ):
        return None
    digests: set[str] = set()
    for observation in observations:
        match = _RUNTIME_REFRESH_OBSERVATION_RE.fullmatch(observation.name)
        payload = _runtime_refresh_json(
            observation,
            expected_kind="bureau_runtime_refresh_observation",
            digest_field="observation_sha256",
        )
        if match is None or payload is None:
            return None
        digest = payload.get("observation_sha256")
        main_commit = payload.get("main_commit")
        if (
            not isinstance(digest, str)
            or _RUNTIME_REFRESH_HASH_RE.fullmatch(digest) is None
            or not isinstance(main_commit, str)
            or _RUNTIME_REFRESH_COMMIT_RE.fullmatch(main_commit) is None
            or match.group("commit") != main_commit[:12]
            or match.group("digest") != digest[:12]
        ):
            return None
        digests.add(digest)
    return digests


def _runtime_refresh_workspaces_directory(path: Path) -> bool:
    try:
        info = path.lstat()
        workspaces = sorted(path.iterdir(), key=lambda item: item.name)
    except OSError:
        return False
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or len(workspaces) > _RUNTIME_REFRESH_MAX_WORKSPACES
    ):
        return False
    for workspace in workspaces:
        try:
            workspace_info = workspace.lstat()
            git_info = (workspace / ".git").lstat()
        except OSError:
            return False
        if (
            _RUNTIME_REFRESH_COMMIT_RE.fullmatch(workspace.name) is None
            or stat.S_ISLNK(workspace_info.st_mode)
            or not stat.S_ISDIR(workspace_info.st_mode)
            or stat.S_ISLNK(git_info.st_mode)
            or not stat.S_ISDIR(git_info.st_mode)
        ):
            return False
    return True


def _is_runtime_refresh_directory(entry: Path) -> bool:
    try:
        info = entry.lstat()
        children = {child.name: child for child in entry.iterdir()}
    except OSError:
        return False
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or set(children) != _RUNTIME_REFRESH_ALLOWED_CHILDREN
    ):
        return False
    observations = _runtime_refresh_observations_directory(children["observations"])
    latest = _runtime_refresh_json(
        children["latest-observation.json"],
        expected_kind="bureau_runtime_refresh_observation",
        digest_field="observation_sha256",
    )
    return bool(
        observations is not None
        and latest is not None
        and latest.get("observation_sha256") in observations
        and _runtime_refresh_attempts_directory(children["attempts"])
        and _runtime_refresh_record_directory(
            children["intents"],
            expected_kind="bureau_runtime_refresh_intent",
            digest_field="intent_sha256",
            maximum_count=_RUNTIME_REFRESH_MAX_RECORDS,
        )
        and _runtime_refresh_workspaces_directory(children["workspaces"])
    )


def _is_deployment_evidence_directory(entry: Path) -> bool:
    try:
        releases = sorted(entry.iterdir(), key=lambda item: item.name)
    except OSError:
        return False
    if not releases or len(releases) > _DEPLOYMENT_RELEASE_MAX_COUNT:
        return False
    for release in releases:
        if (
            release.is_symlink()
            or not release.is_dir()
            or _DEPLOYMENT_RELEASE_RE.fullmatch(release.name) is None
        ):
            return False
        try:
            release_children = sorted(release.iterdir(), key=lambda item: item.name)
        except OSError:
            return False
        wrapper_count = 0
        for child in release_children:
            if child.name == "retired-wrappers":
                if child.is_symlink() or not child.is_dir():
                    return False
                try:
                    wrappers = sorted(child.iterdir(), key=lambda item: item.name)
                except OSError:
                    return False
                if len(wrappers) > _DEPLOYMENT_WRAPPER_MAX_COUNT:
                    return False
                for wrapper in wrappers:
                    try:
                        if (
                            wrapper.is_symlink()
                            or not wrapper.is_file()
                            or _DEPLOYMENT_WRAPPER_NAME_RE.fullmatch(wrapper.name) is None
                            or wrapper.stat().st_size > _DEPLOYMENT_WRAPPER_MAX_BYTES
                        ):
                            return False
                    except OSError:
                        return False
                wrapper_count = len(wrappers)
                continue
            try:
                if (
                    child.name not in _DEPLOYMENT_ALLOWED_FILES
                    or child.is_symlink()
                    or not child.is_file()
                    or child.stat().st_size > _DEPLOYMENT_AUX_FILE_MAX_BYTES
                ):
                    return False
            except OSError:
                return False
        receipt = release / "receipt.json"
        try:
            if (
                receipt.is_symlink()
                or not receipt.is_file()
                or receipt.stat().st_size > _DEPLOYMENT_RECEIPT_MAX_BYTES
            ):
                return False
            payload = json.loads(receipt.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return False
        if not isinstance(payload, dict):
            return False
        status = payload.get("status")
        if (
            payload.get("schema_version") != 1
            or payload.get("release") != release.name
            or not isinstance(status, str)
            or not status.strip()
        ):
            return False
        retired_count = payload.get("retired_wrappers_removed")
        if retired_count is not None and retired_count != wrapper_count:
            return False
    return True


def _is_recovery_bundle_directory(entry: Path) -> bool:
    try:
        children = sorted(entry.iterdir(), key=lambda item: item.name)
    except OSError:
        return False
    if not children or len(children) > _RECOVERY_BUNDLE_MAX_COUNT * 2:
        return False
    child_names = {child.name for child in children}
    expected_names: set[str] = set()
    for bundle in children:
        if not bundle.name.endswith(".bundle"):
            continue
        try:
            if (
                bundle.is_symlink()
                or not bundle.is_file()
                or _RECOVERY_BUNDLE_RE.fullmatch(bundle.name) is None
                or bundle.stat().st_size > _RECOVERY_BUNDLE_MAX_BYTES
            ):
                return False
        except OSError:
            return False
        checksum = bundle.with_name(f"{bundle.name}.sha256")
        try:
            if (
                checksum.is_symlink()
                or not checksum.is_file()
                or checksum.stat().st_size > _RECOVERY_CHECKSUM_MAX_BYTES
            ):
                return False
            lines = [
                line.strip()
                for line in checksum.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        except (OSError, UnicodeDecodeError):
            return False
        if len(lines) != 1:
            return False
        digest, separator, target = lines[0].partition("  ")
        if (
            separator != "  "
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or target not in {bundle.name, str(bundle)}
        ):
            return False
        hasher = hashlib.sha256()
        try:
            with bundle.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    hasher.update(chunk)
        except OSError:
            return False
        if hasher.hexdigest() != digest:
            return False
        expected_names.update({bundle.name, checksum.name})
    return bool(expected_names) and child_names == expected_names


def _legacy_state_root_class(name: str, entry_type: str) -> str | None:
    if entry_type == "directory":
        if name == "archived-untracked":
            return "legacy-archive-directory"
        if name == "merge-gatekeeper-runs":
            return "legacy-merge-gatekeeper-runs"
        directory_patterns = (
            ("manual-maintenance", "legacy-manual-maintenance-directory"),
            ("pre-foundation", "legacy-pre-foundation-directory"),
            ("recovery", "legacy-recovery-directory"),
        )
        for prefix, class_name in directory_patterns:
            if re.fullmatch(rf"{prefix}-{_STATE_ROOT_TIMESTAMP_RE}", name):
                return class_name
        return None
    if entry_type != "file":
        return None
    file_patterns = (
        (
            rf"bureau\.before-[A-Za-z0-9_.-]+-{_STATE_ROOT_TIMESTAMP_RE}\.sqlite3",
            "legacy-sqlite-backup",
        ),
        (
            rf"evidence-BUR-RUN-{_STATE_ROOT_TIMESTAMP_RE}-[0-9a-f]{{10}}\.json",
            "legacy-evidence-artifact",
        ),
        (
            rf"coding-delegator-{_STATE_ROOT_SHORT_TIMESTAMP_RE}\.json",
            "legacy-coding-delegator-artifact",
        ),
        (
            rf"lenskit-codex-handoff-{_STATE_ROOT_SHORT_TIMESTAMP_RE}\.json",
            "legacy-agent-handoff-artifact",
        ),
        (
            rf"review-steward-{_STATE_ROOT_SHORT_TIMESTAMP_RE}\.json",
            "legacy-review-steward-artifact",
        ),
        (r"pr\d+-merged\.json", "legacy-pr-merge-artifact"),
        (r"ollama-wg-.+\.(json|py|txt)", "legacy-operator-artifact"),
        (r"weltgewebe-.+\.txt", "legacy-weltgewebe-artifact"),
        (r"wg-coordinator\.\d+", "legacy-wg-artifact"),
        (r"wg-source\.b64\.\d+", "legacy-wg-artifact"),
    )
    exact_file_classes = {
        "merge-gatekeeper-latest.json": "legacy-merge-gatekeeper-artifact",
        "run-goose-weltgewebe.sh": "legacy-operator-artifact",
        "run-qwen-weltgewebe.sh": "legacy-operator-artifact",
    }
    if name in exact_file_classes:
        return exact_file_classes[name]
    for pattern, class_name in file_patterns:
        if re.fullmatch(pattern, name):
            return class_name
    return None


def _classify_state_root_entry(entry: Path, database_name: str) -> dict[str, str]:
    entry_type = _state_root_entry_type(entry)
    name = entry.name
    sqlite_sidecars = {
        f"{database_name}-wal",
        f"{database_name}-shm",
        f"{database_name}-journal",
    }
    if name == database_name and entry_type == "file":
        return {"name": name, "type": entry_type, "class": "sqlite-database"}
    if name in sqlite_sidecars and entry_type == "file":
        return {"name": name, "type": entry_type, "class": "sqlite-sidecar"}
    if name == "envelopes" and entry_type == "directory":
        return {"name": name, "type": entry_type, "class": "envelope-directory"}
    if name == "receipts" and entry_type == "directory":
        return {"name": name, "type": entry_type, "class": "receipt-directory"}
    if name == "reviews" and entry_type == "directory":
        return {"name": name, "type": entry_type, "class": "review-directory"}
    if (
        name == "acceptance-evidence"
        and entry_type == "directory"
        and acceptance_evidence_directory_valid(entry)
    ):
        return {
            "name": name,
            "type": entry_type,
            "class": "acceptance-evidence-directory",
        }
    if (
        name == "evidence"
        and entry_type == "directory"
        and completion_evidence_directory_valid(entry)
    ):
        return {
            "name": name,
            "type": entry_type,
            "class": "completion-evidence-directory",
        }
    if (
        name == "plans"
        and entry_type == "directory"
        and reviewed_plan_directory_valid(entry)
    ):
        return {
            "name": name,
            "type": entry_type,
            "class": "reviewed-plan-directory",
        }
    if (
        name == "runtime-refresh"
        and entry_type == "directory"
        and _is_runtime_refresh_directory(entry)
    ):
        return {
            "name": name,
            "type": entry_type,
            "class": "runtime-refresh-directory",
        }
    if (
        name == "deployments"
        and entry_type == "directory"
        and _is_deployment_evidence_directory(entry)
    ):
        return {
            "name": name,
            "type": entry_type,
            "class": "deployment-evidence-directory",
        }
    if (
        name == "recovery"
        and entry_type == "directory"
        and _is_recovery_bundle_directory(entry)
    ):
        return {
            "name": name,
            "type": entry_type,
            "class": "recovery-bundle-directory",
        }
    legacy_class = _legacy_state_root_class(name, entry_type)
    if legacy_class is not None:
        return {"name": name, "type": entry_type, "class": legacy_class}
    return {"name": name, "type": entry_type, "class": "unknown"}


def _empty_state_root_hygiene_report(
    state_root: Path,
    *,
    available: bool,
    healthy: bool,
    error: str,
) -> dict[str, Any]:
    return {
        "available": available,
        "path": str(state_root),
        "known_entries": [],
        "archive_candidate_entries": [],
        "unknown_entries": [],
        "known_count": 0,
        "archive_candidate_count": 0,
        "unknown_count": 0,
        "healthy": healthy,
        "error": error,
    }


def state_root_hygiene(state_root: Path, state_db_path: Path) -> dict[str, Any]:
    if not state_root.exists():
        return _empty_state_root_hygiene_report(
            state_root,
            available=False,
            healthy=False,
            error="missing",
        )
    if not state_root.is_dir():
        return _empty_state_root_hygiene_report(
            state_root,
            available=False,
            healthy=False,
            error="not-directory",
        )
    known_entries: list[dict[str, str]] = []
    archive_candidate_entries: list[dict[str, str]] = []
    unknown_entries: list[dict[str, str]] = []
    for entry in sorted(state_root.iterdir(), key=lambda item: item.name):
        classified = _classify_state_root_entry(entry, state_db_path.name)
        if classified["class"] == "unknown":
            unknown_entries.append(classified)
        elif classified["class"] in STATE_ROOT_ARCHIVE_CANDIDATE_CLASSES:
            archive_candidate_entries.append(classified)
        else:
            known_entries.append(classified)
    return {
        "available": True,
        "path": str(state_root),
        "known_entries": known_entries,
        "archive_candidate_entries": archive_candidate_entries,
        "unknown_entries": unknown_entries,
        "known_count": len(known_entries),
        "archive_candidate_count": len(archive_candidate_entries),
        "unknown_count": len(unknown_entries),
        "healthy": not unknown_entries,
    }


class StateStore:
    """Migrating operational store and canonical source for run-time state."""

    def __init__(self, path: Path | None = None, state_root: Path | None = None):
        resolved_path = path.expanduser().resolve() if path is not None else None
        if state_root is not None:
            root = state_root.expanduser().resolve()
            if resolved_path is not None and resolved_path.parent != root:
                raise legacy.StateError("state database must be inside state_root")
        elif resolved_path is not None:
            root = resolved_path.parent
        else:
            root = legacy.default_state_dir()
        self.state_root = root
        self.path = resolved_path if resolved_path is not None else root / "bureau.sqlite3"
        self.envelopes_dir = root / "envelopes"
        self.receipts_dir = root / "receipts"
        self.state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.envelopes_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.receipts_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.state_root, 0o700)
        self._initialize()

    def envelope_path(self, run_id: str) -> Path:
        return self.envelopes_dir / f"{run_id}.json"

    def receipt_path(self, run_id: str) -> Path:
        return self.receipts_dir / f"{run_id}.json"

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        with suppress(FileNotFoundError):
            os.chmod(self.path, 0o600)
        return connection

    @staticmethod
    def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
        return {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}

    @classmethod
    def _add_column(cls, connection: sqlite3.Connection, table: str, definition: str) -> None:
        name = definition.split()[0]
        if name not in cls._columns(connection, table):
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")

    def _initialize(self) -> None:
        connection = self.connect()
        try:
            current_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if current_version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"unsupported Bureau state schema {current_version}; "
                    f"maximum is {SCHEMA_VERSION}"
                )
            connection.execute("BEGIN IMMEDIATE")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS workers(
                    worker_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    capabilities_json TEXT NOT NULL,
                    heartbeat_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs(
                    run_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    worker_id TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    task_sha256 TEXT NOT NULL,
                    plan_sha256 TEXT NOT NULL DEFAULT '',
                    envelope_json TEXT NOT NULL,
                    envelope_sha256 TEXT NOT NULL,
                    dispatch_request_id TEXT,
                    external_system TEXT,
                    external_id TEXT,
                    external_state TEXT,
                    external_observed_at TEXT,
                    workspace_path TEXT,
                    workspace_branch TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    heartbeat_at TEXT NOT NULL,
                    FOREIGN KEY(worker_id) REFERENCES workers(worker_id)
                );
                CREATE TABLE IF NOT EXISTS reservations(
                    run_id TEXT NOT NULL,
                    resource_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(run_id, resource_id),
                    FOREIGN KEY(run_id) REFERENCES runs(run_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS task_status(
                    task_id TEXT PRIMARY KEY,
                    task_sha256 TEXT NOT NULL DEFAULT '',
                    plan_sha256 TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,
                    receipt_sha256 TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS initiative_status(
                    initiative_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS receipts(
                    run_id TEXT PRIMARY KEY,
                    receipt_json TEXT NOT NULL,
                    receipt_sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES runs(run_id)
                );
                CREATE TABLE IF NOT EXISTS workspaces(
                    run_id TEXT PRIMARY KEY,
                    repository_path TEXT NOT NULL,
                    workspace_path TEXT NOT NULL,
                    branch TEXT NOT NULL,
                    baseline_commit TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    detail TEXT,
                    FOREIGN KEY(run_id) REFERENCES runs(run_id)
                );
                CREATE TABLE IF NOT EXISTS events(
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT,
                    event_type TEXT NOT NULL,
                    event_schema_version INTEGER NOT NULL DEFAULT 0,
                    activity_id TEXT,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_by_run_type
                    ON events(run_id,event_type,event_id);
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_run_per_task
                    ON runs(task_id) WHERE state IN ('assigned','running','verifying');
                """
            )
            # executescript ends its preceding transaction. Serialize the
            # index replacement and remaining migrations together.
            connection.execute("BEGIN IMMEDIATE")
            current_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if current_version > SCHEMA_VERSION:
                raise RuntimeError(f"unsupported Bureau state schema {current_version}")
            index = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' "
                "AND name='one_active_run_per_worker'"
            ).fetchone()
            expected_index = (
                "CREATE UNIQUE INDEX one_active_run_per_worker ON runs(worker_id) WHERE "
                + _WORKER_ACTIVE_SQL
            )
            if index is None or index["sql"] != expected_index:
                connection.execute("DROP INDEX IF EXISTS one_active_run_per_worker")
                connection.execute(expected_index)
            self._add_column(connection, "runs", "plan_sha256 TEXT NOT NULL DEFAULT ''")
            self._add_column(connection, "runs", "dispatch_request_id TEXT")
            self._add_column(connection, "runs", "external_state TEXT")
            self._add_column(connection, "runs", "external_observed_at TEXT")
            self._add_column(connection, "task_status", "task_sha256 TEXT NOT NULL DEFAULT ''")
            self._add_column(connection, "task_status", "plan_sha256 TEXT NOT NULL DEFAULT ''")
            self._add_column(
                connection,
                "events",
                "event_schema_version INTEGER NOT NULL DEFAULT 0",
            )
            self._add_column(connection, "events", "activity_id TEXT")
            task_specs.ensure_schema(connection)
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS unique_dispatch_request "
                "ON runs(dispatch_request_id) WHERE dispatch_request_id IS NOT NULL"
            )
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS unique_bound_activity_id "
                "ON events(activity_id) WHERE activity_id IS NOT NULL"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS events_by_run_activity "
                "ON events(run_id,activity_id,event_id) WHERE activity_id IS NOT NULL"
            )
            self._ensure_projection_baseline(
                connection, allow_create=current_version < 4
            )
            if current_version == SCHEMA_VERSION:
                _require_pr_verification_state_fence(connection)
            elif _unfenced_pr_verification_exists(connection):
                raise RuntimeError("PR verification run exists without its schema fence")
            connection.execute(
                f"PRAGMA user_version={max(BASE_SCHEMA_VERSION, current_version)}"
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def immediate(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _insert_event(
        connection: sqlite3.Connection,
        event_type: str,
        payload: dict[str, Any],
        run_id: str | None = None,
        *,
        activity_id: str | None = None,
    ) -> None:
        try:
            state_events.validate_event(event_type, payload, run_id)
        except state_events.StateEventError as exc:
            raise legacy.StateError(str(exc)) from exc
        connection.execute(
            "INSERT INTO events("
            "run_id,event_type,event_schema_version,activity_id,payload_json,created_at"
            ") VALUES(?,?,?,?,?,?)",
            (
                run_id,
                event_type,
                state_events.EVENT_SCHEMA_VERSION,
                activity_id,
                legacy.canonical_json(payload),
                legacy.utc_now(),
            ),
        )

    def _ensure_projection_baseline(
        self, connection: sqlite3.Connection, *, allow_create: bool
    ) -> None:
        count = connection.execute(
            "SELECT COUNT(*) FROM events "
            "WHERE event_schema_version=? AND event_type=?",
            (state_events.EVENT_SCHEMA_VERSION, state_events.PROJECTION_EVENT_TYPE),
        ).fetchone()[0]
        if count > 0:
            row = connection.execute(
                "SELECT payload_json FROM events "
                "WHERE event_schema_version=? AND event_type=? ORDER BY event_id LIMIT 1",
                (state_events.EVENT_SCHEMA_VERSION, state_events.PROJECTION_EVENT_TYPE),
            ).fetchone()
            try:
                payload = json.loads(row["payload_json"])
                state_events.validate_projection_event_payload(payload)
            except (json.JSONDecodeError, state_events.StateEventError) as exc:
                raise legacy.StateError(f"state projection baseline is invalid: {exc}") from exc
            if payload.get("mode") != "baseline":
                raise legacy.StateError("state projection baseline is missing before deltas")
            return
        if not allow_create:
            raise legacy.StateError(
                "state projection baseline is missing from schema version 4"
            )
        occupied = connection.execute(
            "SELECT event_type,event_schema_version FROM events WHERE event_id=0"
        ).fetchone()
        if occupied is not None:
            raise legacy.StateError("event id 0 is reserved for the state projection baseline")
        try:
            payload = state_events.baseline_payload(connection, trigger="schema-v4-migration")
            state_events.validate_event(state_events.PROJECTION_EVENT_TYPE, payload, None)
        except state_events.StateEventError as exc:
            raise legacy.StateError(str(exc)) from exc
        connection.execute(
            "INSERT INTO events("
            "event_id,run_id,event_type,event_schema_version,payload_json,created_at"
            ") VALUES(0,NULL,?,?,?,?)",
            (
                state_events.PROJECTION_EVENT_TYPE,
                state_events.EVENT_SCHEMA_VERSION,
                legacy.canonical_json(payload),
                legacy.utc_now(),
            ),
        )

    def _append_projection_snapshot(
        self,
        connection: sqlite3.Connection,
        *,
        trigger: str,
        run_id: str | None = None,
        task_id: str | None = None,
        initiative_id: str | None = None,
    ) -> None:
        try:
            payload = state_events.delta_payload(
                connection,
                trigger=trigger,
                run_id=run_id,
                task_id=task_id,
                initiative_id=initiative_id,
            )
        except state_events.StateEventError as exc:
            raise legacy.StateError(str(exc)) from exc
        if payload is not None:
            self._insert_event(
                connection, state_events.PROJECTION_EVENT_TYPE, payload, run_id
            )

    def append_task_projection_delta(
        self,
        connection: sqlite3.Connection,
        *,
        trigger: str,
        task_id: str,
    ) -> None:
        if not task_id:
            raise legacy.StateError("task projection delta task_id must be non-empty")
        self._append_projection_snapshot(
            connection, trigger=trigger, task_id=task_id
        )

    def event(
        self,
        connection: sqlite3.Connection,
        event_type: str,
        payload: dict[str, Any],
        run_id: str | None = None,
        *,
        initiative_id: str | None = None,
        activity_id: str | None = None,
    ) -> None:
        self._insert_event(
            connection,
            event_type,
            payload,
            run_id,
            activity_id=activity_id,
        )
        if event_type != state_events.PROJECTION_EVENT_TYPE and (
            run_id is not None or initiative_id is not None
        ):
            self._append_projection_snapshot(
                connection,
                trigger=event_type,
                run_id=run_id,
                initiative_id=initiative_id,
            )

    def set_initiative_state(
        self,
        initiative_id: str,
        state: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        if not initiative_id or not state:
            raise legacy.StateError("initiative_id and state must be non-empty")
        if connection is None:
            with self.immediate() as write_connection:
                return self.set_initiative_state(
                    initiative_id, state, connection=write_connection
                )
        existing = connection.execute(
            "SELECT initiative_id,state FROM initiative_status WHERE initiative_id=?",
            (initiative_id,),
        ).fetchone()
        if existing is not None and existing["state"] == state:
            return dict(existing)
        now = legacy.utc_now()
        connection.execute(
            "INSERT INTO initiative_status(initiative_id,state,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(initiative_id) DO UPDATE SET "
            "state=excluded.state,updated_at=excluded.updated_at",
            (initiative_id, state, now),
        )
        self.event(
            connection,
            "initiative-state-set",
            {"initiative_id": initiative_id, "state": state},
            initiative_id=initiative_id,
        )
        row = connection.execute(
            "SELECT initiative_id,state FROM initiative_status WHERE initiative_id=?",
            (initiative_id,),
        ).fetchone()
        return dict(row)

    def replay_projection(self) -> dict[str, Any]:
        with self.connect() as connection:
            # Keep the journal and materialized projections on the same WAL snapshot.
            connection.execute("BEGIN")
            rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT event_id,run_id,event_type,event_schema_version,payload_json "
                    "FROM events ORDER BY event_id"
                )
            ]
            base_rows, task_spec_rows = task_specs.split_event_rows(rows)
            try:
                current = state_events.current_projection(connection)
                replayed = state_events.replay(base_rows)
                current_root = state_events.projection_root(current)
                task_spec_replay = task_specs.verify_replay(connection, task_spec_rows)
            except (state_events.StateEventError, task_specs.TaskSpecError) as exc:
                raise legacy.StateError(str(exc)) from exc
        if replayed["root_sha256"] != current_root:
            raise legacy.StateError(
                "replayed state projection does not match the current StateStore projection"
            )
        authoritative_projection = {
            "schema_version": 1,
            "operational": replayed["projection"],
            "task_specs": task_spec_replay["projection"],
        }
        authoritative_root = legacy.sha256_json(authoritative_projection)
        current_authoritative = {
            "schema_version": 1,
            "operational": current,
            "task_specs": task_spec_replay["projection"],
        }
        current_authoritative_root = legacy.sha256_json(current_authoritative)
        if authoritative_root != current_authoritative_root:
            raise legacy.StateError(
                "replayed authoritative projection does not match current StateStore projection"
            )
        return {
            **replayed,
            "current_root_sha256": current_root,
            "task_specs": task_spec_replay,
            "authoritative_root_sha256": authoritative_root,
            "current_authoritative_root_sha256": current_authoritative_root,
            "matches_current": True,
        }

    def projection_repair_candidate(self) -> dict[str, Any]:
        with self.connect() as connection:
            # Keep the journal and materialized projections on the same WAL snapshot.
            connection.execute("BEGIN")
            rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT event_id,run_id,event_type,event_schema_version,payload_json "
                    "FROM events ORDER BY event_id"
                )
            ]
            base_rows, task_spec_rows = task_specs.split_event_rows(rows)
            try:
                current = state_events.current_projection(connection)
                task_spec_replay = task_specs.verify_replay(connection, task_spec_rows)
                assessment = state_events.projection_repair_candidate(base_rows, current)
            except (state_events.StateEventError, task_specs.TaskSpecError) as exc:
                raise legacy.StateError(str(exc)) from exc
        authoritative_projection = {
            "schema_version": 1,
            "operational": current,
            "task_specs": task_spec_replay["projection"],
        }
        return {
            **assessment,
            "task_spec_root_sha256": task_spec_replay["root_sha256"],
            "current_authoritative_root_sha256": legacy.sha256_json(
                authoritative_projection
            ),
        }

    def apply_projection_repair(
        self,
        *,
        expected_candidate_sha256: str,
        reviewer: str,
        reference: str,
        reason: str,
    ) -> dict[str, Any]:
        if (
            not isinstance(expected_candidate_sha256, str)
            or len(expected_candidate_sha256) != 64
            or any(char not in "0123456789abcdef" for char in expected_candidate_sha256)
        ):
            raise legacy.StateError("projection repair candidate digest is invalid")
        for field, value in (
            ("reviewer", reviewer),
            ("reference", reference),
            ("reason", reason),
        ):
            if not isinstance(value, str) or not value.strip() or len(value) > 1000:
                raise legacy.StateError(f"projection repair {field} is invalid")

        with self.immediate() as connection:
            rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT event_id,run_id,event_type,event_schema_version,payload_json "
                    "FROM events ORDER BY event_id"
                )
            ]
            base_rows, task_spec_rows = task_specs.split_event_rows(rows)
            try:
                current = state_events.current_projection(connection)
                task_spec_replay = task_specs.verify_replay(connection, task_spec_rows)
            except (state_events.StateEventError, task_specs.TaskSpecError) as exc:
                raise legacy.StateError(str(exc)) from exc

            for row in base_rows:
                if row["event_type"] != state_events.PROJECTION_REPAIR_EVENT_TYPE:
                    continue
                try:
                    payload = json.loads(row["payload_json"])
                    state_events.validate_event(
                        state_events.PROJECTION_REPAIR_EVENT_TYPE, payload, row.get("run_id")
                    )
                except (json.JSONDecodeError, state_events.StateEventError) as exc:
                    raise legacy.StateError(str(exc)) from exc
                if payload["candidate_sha256"] != expected_candidate_sha256:
                    continue
                try:
                    replayed = state_events.replay(base_rows)
                except state_events.StateEventError as exc:
                    raise legacy.StateError(str(exc)) from exc
                current_root = state_events.projection_root(current)
                if replayed["root_sha256"] != current_root:
                    raise legacy.StateError(
                        "replayed state projection does not match the current StateStore projection"
                    )
                return {
                    "schema_version": 1,
                    "kind": "bureau.state_projection_repair_result",
                    "status": "already-applied",
                    "event_id": row["event_id"],
                    "candidate_sha256": expected_candidate_sha256,
                    "current_root_sha256": current_root,
                    "task_spec_root_sha256": task_spec_replay["root_sha256"],
                    "idempotent": True,
                    "effect_started": False,
                }

            try:
                assessment = state_events.projection_repair_candidate(base_rows, current)
            except state_events.StateEventError as exc:
                raise legacy.StateError(str(exc)) from exc
            if assessment["candidate_sha256"] != expected_candidate_sha256:
                raise legacy.StateError("projection repair candidate changed before apply")

            authority = {
                "schema_version": state_events.EVENT_SCHEMA_VERSION,
                "kind": "operator",
                "reviewer": reviewer.strip(),
                "reference": reference.strip(),
                "reason": reason.strip(),
            }
            payload = {
                "schema_version": state_events.EVENT_SCHEMA_VERSION,
                "kind": state_events.PROJECTION_REPAIR_KIND,
                "candidate": assessment["candidate"],
                "candidate_sha256": expected_candidate_sha256,
                "authority": authority,
            }
            self._insert_event(
                connection, state_events.PROJECTION_REPAIR_EVENT_TYPE, payload, None
            )
            event_id = int(
                connection.execute("SELECT last_insert_rowid()").fetchone()[0]
            )

            rows_after = [
                dict(row)
                for row in connection.execute(
                    "SELECT event_id,run_id,event_type,event_schema_version,payload_json "
                    "FROM events ORDER BY event_id"
                )
            ]
            base_rows_after, task_spec_rows_after = task_specs.split_event_rows(rows_after)
            try:
                replayed = state_events.replay(base_rows_after)
                current_after = state_events.current_projection(connection)
                task_spec_after = task_specs.verify_replay(connection, task_spec_rows_after)
            except (state_events.StateEventError, task_specs.TaskSpecError) as exc:
                raise legacy.StateError(str(exc)) from exc
            current_root = state_events.projection_root(current_after)
            if replayed["root_sha256"] != current_root:
                raise legacy.StateError(
                    "projection repair did not restore the current StateStore projection"
                )
            authoritative_projection = {
                "schema_version": 1,
                "operational": replayed["projection"],
                "task_specs": task_spec_after["projection"],
            }
            current_authoritative = {
                "schema_version": 1,
                "operational": current_after,
                "task_specs": task_spec_after["projection"],
            }
            if legacy.sha256_json(authoritative_projection) != legacy.sha256_json(
                current_authoritative
            ):
                raise legacy.StateError(
                    "projection repair authoritative projection does not match "
                    "current StateStore projection"
                )
            return {
                "schema_version": 1,
                "kind": "bureau.state_projection_repair_result",
                "status": "applied",
                "event_id": event_id,
                "candidate_sha256": expected_candidate_sha256,
                "candidate": assessment["candidate"],
                "authority": authority,
                "current_root_sha256": current_root,
                "task_spec_root_sha256": task_spec_after["root_sha256"],
                "repair_checkpoint_count": replayed["repair_checkpoint_count"],
                "idempotent": False,
                "effect_started": True,
            }

    def task_spec(self, task_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            try:
                return task_specs.get_current(connection, task_id)
            except task_specs.TaskSpecError as exc:
                raise legacy.StateError(str(exc)) from exc

    def task_spec_mutation_receipt(
        self, idempotency_key: str
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            try:
                return task_specs.get_mutation_receipt(connection, idempotency_key)
            except task_specs.TaskSpecError as exc:
                raise legacy.StateError(str(exc)) from exc

    def put_runtime_refresh_no_run_closeout_task_spec(
        self,
        spec: dict[str, Any],
        *,
        idempotency_key: str,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        with self.immediate() as connection:
            try:
                return task_specs.put_runtime_refresh_no_run_closeout(
                    connection,
                    spec,
                    idempotency_key=idempotency_key,
                    expected_revision=expected_revision,
                )
            except task_specs.TaskSpecError as exc:
                raise legacy.StateError(str(exc)) from exc

    def put_runtime_refresh_unused_authority_closeout_task_spec(
        self,
        spec: dict[str, Any],
        *,
        idempotency_key: str,
        expected_revision: int | None,
        runtime_state_root: Path | None,
        closeout_guard: Any | None = None,
        closeout_execution_capability: Any | None = None,
    ) -> dict[str, Any]:
        metadata = spec.get("metadata") if isinstance(spec, dict) else None
        closeout_value = (
            metadata.get("runtime_unused_authority_closeout")
            if isinstance(metadata, dict)
            else None
        )
        if not isinstance(runtime_state_root, Path) or not isinstance(closeout_value, dict):
            raise legacy.StateError(
                "runtime-refresh unused-authority closeout protected CAS contract is invalid"
            )
        try:
            if not runtime_refresh._unused_authority_closeout_execution_capability_is_active(
                closeout_execution_capability
            ):
                raise runtime_refresh.RuntimeRefreshError(
                    "authority-unused-closeout-direct-state-store-forbidden",
                    "unused-authority closeout StateStore mutation requires the outer "
                    "closeout boundary",
                )
            closeout = runtime_refresh._validated_unused_runtime_authority_closeout(
                closeout_value
            )
            validated_closeout_guard = (
                runtime_refresh._validate_unused_authority_closeout_cas_guard(
                    closeout_guard,
                    state_root=runtime_state_root,
                )
            )
        except runtime_refresh.RuntimeRefreshError as exc:
            raise legacy.StateError(
                "runtime-refresh unused-authority closeout protected CAS contract is invalid"
            ) from exc
        with self.immediate() as connection:
            try:
                current = task_specs.get_current(connection, closeout["task_id"])
                cas_contract = runtime_refresh._validate_unused_authority_closeout_cas_contract(
                    state_root=runtime_state_root,
                    store=self,
                    current=current,
                    candidate=spec,
                    closeout=closeout,
                )
                validated_closeout_guard = (
                    runtime_refresh._validate_unused_authority_closeout_cas_guard(
                        closeout_guard,
                        state_root=runtime_state_root,
                        required_resource_keys=cas_contract["history"]["required_resource_keys"],
                    )
                )
                if (
                    validated_closeout_guard.get("resource_db")
                    != cas_contract["equivalent"]["resource_db"]
                ):
                    raise runtime_refresh.RuntimeRefreshError(
                        "authority-unused-closeout-lease-store-mismatch",
                        "unused-authority closeout guard is not bound to the fulfilled "
                        "result lease store",
                    )
                conflicting_resources = set(
                    runtime_refresh._authenticated_runtime_conflicting_resource_ids(
                        state_root=runtime_state_root,
                        closeout=closeout,
                    )
                )
                active_runtime = [
                    reservation
                    for reservation in self.reservations(connection)
                    if reservation.resource in conflicting_resources
                    and legacy.modes_conflict("write", reservation.mode)
                ]
                if active_runtime:
                    raise legacy.StateError(
                        "runtime-refresh unused-authority closeout requires an unreserved runtime"
                    )
                runtime_refresh._validate_unused_authority_closeout_cas_guard(
                    closeout_guard,
                    state_root=runtime_state_root,
                    required_resource_keys=cas_contract["history"]["required_resource_keys"],
                )
                return task_specs.put_runtime_refresh_unused_authority_closeout(
                    connection,
                    spec,
                    idempotency_key=idempotency_key,
                    expected_revision=expected_revision,
                )
            except (
                task_specs.TaskSpecError,
                runtime_refresh.RuntimeRefreshError,
            ) as exc:
                raise legacy.StateError(str(exc)) from exc

    def put_runtime_refresh_protected_publication_activation_task_spec(
        self,
        spec: dict[str, Any],
        *,
        idempotency_key: str,
        expected_revision: int | None,
        activation_observation: dict[str, Any] | None,
        activation_evidence: dict[str, Any] | None,
    ) -> dict[str, Any]:
        with self.immediate() as connection:
            try:
                if (
                    not isinstance(activation_evidence, dict)
                    or set(activation_evidence)
                    != runtime_refresh.RUNTIME_AUTHORITY_ACTIVATION_EVIDENCE_REQUIRED_FIELDS
                    or not runtime_refresh._activation_manifest_digest_binding_is_valid(
                        activation_evidence.get("observation"),
                        activation_evidence.get("installed_runtime_validation"),
                    )
                ):
                    raise runtime_refresh.RuntimeRefreshError(
                        "authority-activation-state-store-contract-invalid",
                        "activation evidence contract is invalid",
                    )
                validated_observation = (
                    runtime_refresh._validated_protected_publication_activation_observation_contract(
                        activation_observation
                    )
                )
                if activation_evidence.get("observation") != validated_observation:
                    raise runtime_refresh.RuntimeRefreshError(
                        "authority-activation-state-store-contract-invalid",
                        "activation observation differs from activation evidence",
                    )

                task_id = spec.get("id") if isinstance(spec, dict) else None
                baseline = None
                if (
                    isinstance(task_id, str)
                    and task_id
                    and isinstance(expected_revision, int)
                    and not isinstance(expected_revision, bool)
                    and expected_revision >= 1
                ):
                    try:
                        baseline = task_specs.get_revision(
                            connection, task_id, expected_revision
                        )
                    except task_specs.TaskSpecError:
                        baseline = None
                if isinstance(baseline, dict):
                    historical_spec = baseline.get("spec")
                    publication_pr = activation_evidence.get("publication_pr")
                    publication_merge_commit = activation_evidence.get(
                        "publication_merge_commit"
                    )
                    if (
                        not isinstance(historical_spec, dict)
                        or not isinstance(publication_pr, int)
                        or isinstance(publication_pr, bool)
                        or publication_pr < 1
                        or not isinstance(publication_merge_commit, str)
                        or len(publication_merge_commit) != 40
                        or any(
                            character not in "0123456789abcdef"
                            for character in publication_merge_commit
                        )
                    ):
                        raise runtime_refresh.RuntimeRefreshError(
                            "authority-activation-state-store-contract-invalid",
                            "activation baseline or publication binding is invalid",
                        )
                    historical_metadata = historical_spec.get("metadata")
                    activation = (
                        runtime_refresh._validated_post_publication_activation_contract(
                            historical_metadata
                            if isinstance(historical_metadata, dict)
                            else {}
                        )
                    )
                    if activation is None or (
                        activation.get("publication_pr") is not None
                        and activation.get("publication_pr") != publication_pr
                    ):
                        raise runtime_refresh.RuntimeRefreshError(
                            "authority-activation-state-store-contract-invalid",
                            "activation publication differs from the planned baseline",
                        )
                    publication = {
                        "schema_version": runtime_refresh.RUNTIME_AUTHORITY_SCHEMA_VERSION,
                        "repository": runtime_refresh.DEFAULT_REPOSITORY,
                        "publication_pr": publication_pr,
                        "publication_merge_commit": publication_merge_commit,
                        "required_checks": list(
                            runtime_refresh.DEFAULT_AUTHORITY_ADOPTION_REQUIRED_CHECKS
                        ),
                    }
                    expected_spec = runtime_refresh._expected_protected_publication_activation_spec(
                        historical_spec=historical_spec,
                        publication=publication,
                        approval_task_id=task_id,
                    )
                    if (
                        spec != expected_spec
                        or activation_evidence.get("adoption_spec_sha256")
                        != baseline.get("spec_sha256")
                        or activation_evidence.get("activation_spec_sha256")
                        != task_specs.task_spec_digest(expected_spec)
                    ):
                        raise runtime_refresh.RuntimeRefreshError(
                            "authority-activation-state-store-contract-invalid",
                            "activation candidate is not the exact planned-to-ready delta",
                        )
            except runtime_refresh.RuntimeRefreshError as exc:
                raise legacy.StateError(
                    "runtime-refresh protected-publication activation mutation "
                    "contract is invalid"
                ) from exc
            try:
                return task_specs.put_runtime_refresh_protected_publication_activation(
                    connection,
                    spec,
                    idempotency_key=idempotency_key,
                    expected_revision=expected_revision,
                    activation_observation=activation_observation,
                    activation_evidence=activation_evidence,
                )
            except task_specs.TaskSpecError as exc:
                raise legacy.StateError(str(exc)) from exc

    def task_spec_by_digest(
        self, task_id: str, spec_sha256: str
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            try:
                return task_specs.get_by_digest(connection, task_id, spec_sha256)
            except task_specs.TaskSpecError as exc:
                raise legacy.StateError(str(exc)) from exc

    def put_task_spec(
        self,
        spec: dict[str, Any],
        *,
        idempotency_key: str,
        expected_revision: int | None,
        source: str,
    ) -> dict[str, Any]:
        with self.immediate() as connection:
            try:
                return task_specs.put(
                    connection,
                    spec,
                    idempotency_key=idempotency_key,
                    expected_revision=expected_revision,
                    source=source,
                )
            except task_specs.TaskSpecError as exc:
                raise legacy.StateError(str(exc)) from exc

    def import_registry_task_specs(self, registry: Registry) -> dict[str, Any]:
        with self.immediate() as connection:
            try:
                result = task_specs.import_registry(connection, registry)
            except task_specs.TaskSpecError as exc:
                raise legacy.StateError(str(exc)) from exc
        replay = self.replay_projection()
        return {
            **result,
            "task_spec_root_sha256": replay["task_specs"]["root_sha256"],
            "authoritative_root_sha256": replay["authoritative_root_sha256"],
        }

    def seed_missing_registry_task_spec(
        self,
        registry: Registry,
        task_id: str,
    ) -> dict[str, Any]:
        """Atomically import exactly one missing Registry TaskSpec."""
        with self.immediate() as connection:
            try:
                result = task_specs.seed_missing_registry_task(connection, registry, task_id)
            except task_specs.TaskSpecError as exc:
                raise legacy.StateError(str(exc)) from exc
        replay = self.replay_projection()
        return {
            **result,
            "task_spec_root_sha256": replay["task_specs"]["root_sha256"],
            "authoritative_root_sha256": replay["authoritative_root_sha256"],
        }

    def register_task_spec_with_legacy_import(
        self,
        registry: Registry,
        spec: dict[str, Any],
        *,
        idempotency_key: str,
        expected_revision: int | None,
        source: str,
    ) -> dict[str, Any]:
        """Atomically seed missing legacy specs and register one reviewed TaskSpec revision."""
        with self.immediate() as connection:
            try:
                legacy_import = task_specs.seed_missing_registry(connection, registry)
                revision = task_specs.put(
                    connection,
                    spec,
                    idempotency_key=idempotency_key,
                    expected_revision=expected_revision,
                    source=source,
                )
            except task_specs.TaskSpecError as exc:
                raise legacy.StateError(str(exc)) from exc
        return {
            "legacy_task_spec_import": legacy_import,
            "task_spec_revision": revision,
        }

    def issue_claim_intent(
        self,
        intent: dict[str, Any],
        action_class: str,
        mutation_contract: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        issuance = _coordinated_claim_issuance(
            intent, action_class, mutation_contract
        )
        with self.immediate() as connection:
            if mutation_contract is not None:
                idempotency_key = mutation_contract["idempotency_key"]
                matches: list[dict[str, Any]] = []
                for row in connection.execute(
                    "SELECT payload_json FROM events "
                    "WHERE event_type=? ORDER BY event_id",
                    (COORDINATED_CLAIM_ISSUED_EVENT,),
                ):
                    existing = _validated_coordinated_claim_issuance(
                        json.loads(row["payload_json"])
                    )
                    if (
                        existing.get("schema_version")
                        == COORDINATED_CLAIM_ISSUANCE_SCHEMA_VERSION
                        and existing["mutation_contract"]["idempotency_key"]
                        == idempotency_key
                    ):
                        matches.append(existing)
                if len(matches) > 1:
                    raise legacy.StateError(
                        "coordinated claim idempotency key has multiple issuance records"
                    )
                if matches:
                    existing = matches[0]
                    if (
                        existing["mutation_contract"]["request_sha256"]
                        != mutation_contract["request_sha256"]
                    ):
                        raise legacy.StateError(
                            "coordinated claim idempotency key is bound to another mutation"
                        )
                    return {"issuance": existing, "idempotent_replay": True}
            rows = connection.execute(
                "SELECT payload_json FROM events "
                "WHERE run_id=? AND event_type=? ORDER BY event_id",
                (intent["run_id"], COORDINATED_CLAIM_ISSUED_EVENT),
            ).fetchall()
            if len(rows) > 1:
                raise legacy.StateError(
                    "coordinated claim intent has multiple issuance records"
                )
            if rows:
                existing = _validated_coordinated_claim_issuance(
                    json.loads(rows[0]["payload_json"])
                )
                if existing != issuance:
                    raise legacy.StateError(
                        "coordinated claim run id already has another issuance"
                    )
                return {"issuance": existing, "idempotent_replay": True}
            self.event(
                connection,
                COORDINATED_CLAIM_ISSUED_EVENT,
                issuance,
                intent["run_id"],
            )
        return {"issuance": issuance, "idempotent_replay": False}

    def claim_intent_issuance(self, run_id: str) -> dict[str, Any]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT payload_json FROM events "
                "WHERE run_id=? AND event_type=? ORDER BY event_id",
                (run_id, COORDINATED_CLAIM_ISSUED_EVENT),
            ).fetchall()
        if len(rows) != 1:
            raise legacy.StateError(
                "coordinated claim intent has no unique issuance record"
            )
        return _validated_coordinated_claim_issuance(
            json.loads(rows[0]["payload_json"])
        )

    def claim_intent_issuance_by_idempotency_key(
        self, idempotency_key: str
    ) -> dict[str, Any] | None:
        if (
            not isinstance(idempotency_key, str)
            or not idempotency_key
            or len(idempotency_key) > COORDINATED_CLAIM_IDEMPOTENCY_MAX_LENGTH
        ):
            raise legacy.StateError("coordinated claim idempotency key is invalid")
        matches: list[dict[str, Any]] = []
        with self.connect() as connection:
            for row in connection.execute(
                "SELECT payload_json FROM events "
                "WHERE event_type=? ORDER BY event_id",
                (COORDINATED_CLAIM_ISSUED_EVENT,),
            ):
                issuance = _validated_coordinated_claim_issuance(
                    json.loads(row["payload_json"])
                )
                if (
                    issuance.get("schema_version")
                    == COORDINATED_CLAIM_ISSUANCE_SCHEMA_VERSION
                    and issuance["mutation_contract"]["idempotency_key"]
                    == idempotency_key
                ):
                    matches.append(issuance)
        if len(matches) > 1:
            raise legacy.StateError(
                "coordinated claim idempotency key has multiple issuance records"
            )
        return matches[0] if matches else None

    def register_worker(self, worker_id: str, kind: str, capabilities: tuple[str, ...]) -> None:
        if not worker_id or len(worker_id) > 200:
            raise legacy.StateError("worker_id must contain 1-200 characters")
        now = legacy.utc_now()
        with self.immediate() as connection:
            connection.execute(
                """
                INSERT INTO workers(worker_id,kind,capabilities_json,heartbeat_at)
                VALUES(?,?,?,?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    kind=excluded.kind,
                    capabilities_json=excluded.capabilities_json,
                    heartbeat_at=excluded.heartbeat_at
                """,
                (worker_id, kind, legacy.canonical_json(list(capabilities)), now),
            )

    def active_runs(self, connection: sqlite3.Connection) -> list[sqlite3.Row]:
        return connection.execute(
            "SELECT * FROM runs WHERE state IN ('assigned','running','verifying')"
        ).fetchall()

    def reservations(
        self, connection: sqlite3.Connection, exclude: str | None = None
    ) -> list[legacy.Reservation]:
        sql = (
            "SELECT r.run_id,r.resource_id,r.mode,r.amount FROM reservations r "
            "JOIN runs u ON u.run_id=r.run_id "
            "WHERE u.state IN ('assigned','running','verifying')"
        )
        params: tuple[Any, ...] = ()
        if exclude:
            sql += " AND r.run_id<>?"
            params = (exclude,)
        return [
            legacy.Reservation(row["run_id"], row["resource_id"], row["mode"], row["amount"])
            for row in connection.execute(sql, params)
        ]

    def overlays(
        self, connection: sqlite3.Connection, registry: Registry,
        *, initiative_registry: Registry | None = None,
    ) -> dict[str, str]:
        result: dict[str, str] = {}
        plan_registry = initiative_registry or registry
        columns = self._columns(connection, "task_status")
        has_revision_bindings = {"task_sha256", "plan_sha256"} <= columns
        rows = {row["task_id"]: row for row in connection.execute("SELECT * FROM task_status")}
        for task in registry.tasks.values():
            if task.state in TERMINAL_TASK_STATES:
                result[task.id] = task.state
                continue
            current_plan = plan_sha256(plan_registry, task.initiative)
            row = rows.get(task.id)
            if row is None:
                continue
            state = row["state"]
            if state not in TERMINAL_TASK_STATES:
                result[task.id] = state
                continue
            if (
                has_revision_bindings
                and row["task_sha256"] == task.sha256
                and row["plan_sha256"] == current_plan
                and (
                    state != "verified"
                    or _task_status_receipt_binds_current_revision(
                        registry, task, current_plan, row, connection
                    )
                )
            ):
                result[task.id] = state
            elif has_revision_bindings and _historical_task_status_verification(
                plan_registry, task, dict(row), connection,
            ) is not None:
                result[task.id] = task.state
            else:
                result[task.id] = "stale"
        return result

    @staticmethod
    def public_run(row: sqlite3.Row) -> dict[str, Any]:
        return {key: row[key] for key in row.keys() if key != "envelope_json"}  # noqa: SIM118

    def run(self, run_id: str) -> dict[str, Any]:
        with self.connect() as connection:
            return self._run_on(connection, run_id)

    def _run_on(self, connection: sqlite3.Connection, run_id: str) -> dict[str, Any]:
        row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise legacy.StateError(f"unknown run {run_id}")
        result = self.public_run(row)
        result["reservations"] = [
            dict(item)
            for item in connection.execute(
                "SELECT resource_id,mode,amount,created_at FROM reservations WHERE run_id=?",
                (run_id,),
            )
        ]
        return result

    def list_runs(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            return [
                self.public_run(row)
                for row in connection.execute("SELECT * FROM runs ORDER BY created_at DESC")
            ]

    def bind(
        self, run_id: str, system: str, external_id: str, *, request_id: str | None = None
    ) -> dict[str, Any]:
        if system == PR_VERIFICATION_SYSTEM:
            raise legacy.StateError("PR publication binding requires native writer handoff")
        now = legacy.utc_now()
        with self.immediate() as connection:
            row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None or row["state"] not in legacy.ACTIVE_STATES:
                raise legacy.StateError(f"run {run_id} is not active")
            if row["external_system"] and row["external_system"] != system:
                raise legacy.StateError("run already targets another external system")
            if row["external_id"]:
                if row["external_id"] != external_id:
                    raise legacy.StateError("run already has another external binding")
                # A concurrent recovery may already have reached verification.
                return self.public_run(row)
            if row["external_state"] in {"dispatching", "dispatch-uncertain"} and (
                not request_id or row["dispatch_request_id"] != request_id
            ):
                raise legacy.StateError("dispatch requires original request; reconcile only")
            connection.execute(
                """
                UPDATE runs SET external_system=?,external_id=?,external_state='running',
                    state='running',updated_at=?,heartbeat_at=?,external_observed_at=?
                WHERE run_id=?
                """,
                (system, external_id, now, now, now, run_id),
            )
            self.event(
                connection,
                "external-bound",
                {"system": system, "external_id": external_id},
                run_id,
            )
            row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return self.public_run(row)

    @staticmethod
    def _dispatch_binding(snapshot: dict[str, Any]) -> tuple:
        # A concurrent heartbeat advances timestamps without transferring
        # authority. Compare all assignment and dispatch fields and treat
        # reservations as an unordered collection, retaining multiplicity.
        return (
            {k: v for k, v in snapshot.items()
             if k not in {"heartbeat_at", "updated_at", "reservations"}},
            sorted(tuple(sorted(r.items())) for r in snapshot["reservations"]),
        )

    def prepare_dispatch(
        self, run_id: str, system: str, *, handoff: dict[str, Any] | None = None,
        validate_prepared: Callable[[], None] | None = None,
        expected_assignment: dict[str, Any] | None = None,
        registration_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Install the unique intent, optionally bound to a native pre-launch snapshot."""
        if system == PR_VERIFICATION_SYSTEM:
            raise legacy.StateError("PR publication binding requires native writer handoff")
        now = legacy.utc_now()
        with self.immediate() as connection:
            row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None or row["state"] not in legacy.ACTIVE_STATES:
                raise legacy.StateError(f"run {run_id} is not active")
            # BEGIN IMMEDIATE serializes this check with bind, recovery and other senders.
            # A missing executor ID is not proof of non-delivery, even after restart.
            fields = ("external_id", "external_system", "external_state")
            if any(row[k] is not None for k in fields):
                raise legacy.StateError("dispatch already prepared or bound; reconcile only")
            if expected_assignment is not None:
                # The direct guarded API and checkout share the same CAS.
                # A caller's policy callback cannot replace this comparison.
                current = self._run_on(connection, run_id)
                if (current.get("error") is not None
                        or self._dispatch_binding(current)
                        != self._dispatch_binding(expected_assignment)):
                    raise legacy.StateError("dispatch assignment changed before preparation")
            if handoff is not None and (
                not row["dispatch_request_id"]
                or handoff.get("request_id") != row["dispatch_request_id"]
                or any(handoff.get(k) != row[k] for k in (
                    "run_id", "task_id", "task_sha256", "plan_sha256", "envelope_sha256"
                ))
            ):
                raise legacy.StateError("dispatch handoff changed; reconcile only")
            connection.execute(
                """
                UPDATE runs SET external_system=?,external_state='dispatching',
                    external_observed_at=?,updated_at=? WHERE run_id=?
                """,
                (system, now, now, run_id),
            )
            self.event(
                connection,
                "dispatch-prepared",
                {"system": system, "request_id": row["dispatch_request_id"],
                 **({"registration_sha256": registration_sha256} if registration_sha256 else {})},
                run_id,
            )
            # The winning transaction alone can prove that no send took place.
            # A local validation exception rolls back both event and intent.
            if validate_prepared is not None:
                validate_prepared()
            # Even a failed readback must roll back before the send right
            # becomes durable. No new database connection after commit.
            return self._run_on(connection, run_id)

    def require_unsent_dispatch(self, run: dict[str, Any], digest: str) -> None:
        """Compare the durable intent. The executor must also guard registration."""
        with self.connect() as connection:
            current = self._run_on(connection, run["run_id"])
            events = connection.execute(
                "SELECT payload_json FROM events WHERE run_id=? AND event_type='dispatch-prepared'",
                (run["run_id"],),
            ).fetchall()
        expected = {"system": "grabowski-task", "request_id": run["dispatch_request_id"],
                    "registration_sha256": digest}

        if (len(events) != 1 or json.loads(events[0][0]) != expected
                or self._dispatch_binding(current) != self._dispatch_binding(run)
                or current["external_state"] != "dispatching"
                or current["external_id"] is not None or current.get("error") is not None):
            raise legacy.StateError("no proof of unchanged registration; reconcile only")

    def mark_dispatch_uncertain(self, run_id: str, error: str) -> dict[str, Any]:
        now = legacy.utc_now()
        with self.immediate() as connection:
            row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None or row["state"] not in legacy.ACTIVE_STATES:
                raise legacy.StateError(f"run {run_id} is not active")
            if row["external_id"]:
                return self.public_run(row)
            if row["external_state"] != "dispatching":
                raise legacy.StateError("no pending dispatch; reconcile only")
            connection.execute(
                """
                UPDATE runs SET external_state='dispatch-uncertain',error=?,
                    external_observed_at=?,updated_at=? WHERE run_id=?
                """,
                (error, now, now, run_id),
            )
            self.event(connection, "dispatch-uncertain", {"error": error}, run_id)
        return self.run(run_id)

    def reconcile_periodic_runs(
        self,
        stale_after: int = 900,
        *,
        resource_db: Path = runtime_refresh.DEFAULT_GRABOWSKI_RESOURCE_DB,
    ) -> dict[str, Any]:
        """Retire only provably expired, unbound coordinated assignments.

        This maintenance path does not dispatch, observe external executors,
        repair workspaces, publish TaskSpecs, or release Grabowski leases.
        The resource writer barrier precedes the StateStore CAS, so renewal
        and heartbeat cannot race the terminal reservation release.
        """
        if type(stale_after) is not int or stale_after < 1:
            raise legacy.StateError("periodic reconciliation requires a positive stale interval")
        now = datetime.now(timezone.utc)
        result: dict[str, Any] = {"orphaned": [], "preserved": []}
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM runs WHERE state='assigned' ORDER BY heartbeat_at,run_id"
            ).fetchall()

        def eligible(row: sqlite3.Row) -> bool:
            return (
                row["state"] == "assigned"
                and bool(row["worker_id"])
                and all(row[name] is None for name in (
                    "external_system", "external_id", "external_state",
                    "external_observed_at", "error",
                ))
                and (now - legacy.parse_time(row["heartbeat_at"])).total_seconds()
                > stale_after
            )
        from .bound_activity import _heartbeat_projection_from_row

        for previous in rows:
            run_id = previous["run_id"]
            try:
                if not eligible(previous):
                    continue
                with _runtime_closeout_resource_write_barrier(
                    resource_db, run_id=run_id
                ) as resource_connection:
                    with self.immediate() as connection:
                        row = connection.execute(
                            "SELECT * FROM runs WHERE run_id=?", (run_id,)
                        ).fetchone()
                        if row is None or dict(row) != dict(previous) or not eligible(row):
                            result["preserved"].append(
                                {"run_id": run_id, "reason": "run-changed"}
                            )
                            continue
                        heartbeat = _heartbeat_projection_from_row(connection, row)
                        # A verified, explicitly unbound activity is a heartbeat,
                        # not perpetual execution authority. The row is already
                        # stale and has no external executor; the exact original
                        # lease expiry proof below remains mandatory under the
                        # existing resource writer barrier.
                        stale_unbound_activity = (
                            heartbeat.get("status") == "valid-bound-activity"
                            and heartbeat.get("evidence_source") == "exact-run-binding"
                            and heartbeat.get("heartbeat_at") == row["heartbeat_at"]
                            and heartbeat.get("rebind_required") is False
                            and heartbeat.get("fail_closed") is False
                            and heartbeat.get("observed_state") is None
                            and heartbeat.get("observed_at") is None
                        )
                        if heartbeat.get("status") != "normal" and not stale_unbound_activity:
                            result["preserved"].append(
                                {"run_id": run_id, "reason": "bound-or-unclear-activity"}
                            )
                            continue
                        envelope = json.loads(row["envelope_json"])
                        if (not isinstance(envelope, dict)
                                or legacy.sha256_json(envelope) != row["envelope_sha256"]):
                            raise legacy.StateError(
                                "periodic reconciliation envelope digest mismatch"
                            )
                        intent = envelope.get("claim_intent")
                        binding = envelope.get("lease_binding")
                        if not isinstance(intent, dict) or not isinstance(binding, dict):
                            result["preserved"].append(
                                {"run_id": run_id, "reason": "no-coordinated-lease-binding"}
                            )
                            continue
                        _validate_coordinated_claim_intent(intent)
                        if (
                            any(intent.get(key) != row[key] for key in (
                                "run_id", "task_id", "worker_id", "task_sha256", "plan_sha256",
                            ))
                            or intent["lease_owner_id"] != f"bureau-run:{run_id}"
                        ):
                            raise legacy.StateError(
                                "periodic reconciliation claim identity mismatch"
                            )
                        if not _periodic_pickup_expiry_proven(
                            intent, binding, resource_connection,
                            resource_db=resource_db, now=now,
                            activity=(heartbeat.get("activity_id")
                                      if stale_unbound_activity else None),
                            run=row,
                        ):
                            result["preserved"].append(
                                {"run_id": run_id, "reason": "lease-expiry-not-proven"}
                            )
                            continue
                        updated = connection.execute(
                            """UPDATE runs SET state='orphaned',error=?,updated_at=?
                               WHERE run_id=? AND state='assigned' AND heartbeat_at=?""",
                            (ORPHANED_STALE_WORKER_ERROR, legacy.utc_now(), run_id,
                             row["heartbeat_at"]),
                        )
                        if updated.rowcount != 1:
                            raise legacy.StateError("periodic reconciliation run CAS failed")
                        connection.execute("DELETE FROM reservations WHERE run_id=?", (run_id,))
                        self.event(connection, "run-orphaned", {
                            "source": "periodic-coordinated-reconciliation",
                            "lease_binding_sha256": binding["lease_binding_sha256"],
                            "observed_at": now.isoformat(),
                        }, run_id)
                    result["orphaned"].append(run_id)
            except (legacy.StateError, runtime_refresh.RuntimeRefreshError,
                    sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                result["preserved"].append(
                    {"run_id": run_id, "reason": "observation-unavailable",
                     "error": type(exc).__name__}
                )
        return result

    def heartbeat(self, run_id: str, worker_id: str | None = None) -> dict[str, Any]:
        now = legacy.utc_now()
        active_placeholders = ",".join("?" for _ in legacy.ACTIVE_STATES)
        owner_clause = " AND worker_id=?" if worker_id is not None else ""
        parameters: list[Any] = [now, now, run_id, *legacy.ACTIVE_STATES]
        if worker_id is not None:
            parameters.append(worker_id)
        with self.immediate() as connection:
            updated = connection.execute(
                f"""
                UPDATE runs SET heartbeat_at=?,updated_at=?
                WHERE run_id=? AND state IN ({active_placeholders}){owner_clause}
                AND NOT (state='verifying' AND external_system IS 'github-pr')
                """,
                parameters,
            )
            if updated.rowcount != 1:
                row = connection.execute(
                    "SELECT state,worker_id FROM runs WHERE run_id=?", (run_id,)
                ).fetchone()
                if row is None or row["state"] not in legacy.ACTIVE_STATES:
                    raise legacy.StateError(f"run {run_id} is not active")
                if worker_id is not None and row["worker_id"] != worker_id:
                    raise legacy.StateError("worker does not own this run")
                raise legacy.StateError(f"run {run_id} heartbeat precondition failed")
            connection.execute(
                """
                UPDATE workers SET heartbeat_at=?
                WHERE worker_id=(SELECT worker_id FROM runs WHERE run_id=?)
                """,
                (now, run_id),
            )
            self.event(connection, "run-heartbeat", {}, run_id)
        return self.run(run_id)

    def receipt(self, run_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT receipt_json FROM receipts WHERE run_id=?", (run_id,)
            ).fetchone()
        return json.loads(row["receipt_json"]) if row else None

    def integrity(self) -> dict[str, Any]:
        with self.connect() as connection:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            foreign = [dict(row) for row in connection.execute("PRAGMA foreign_key_check")]
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        return {"integrity": integrity, "foreign_key_errors": foreign, "schema_version": version}


def _compact_what_now_task_card(
    card: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if card is None:
        return None
    keys = (
        "task_id",
        "title",
        "rank_key",
        "priority",
        "queue_lane",
        "effective_state",
        "initiative",
        "execution",
        "missing_capabilities",
        "claim_resources",
        "blocking_child_task_ids",
        "eligible",
        "claim_eligible",
        "claim_eligible_with_approval",
        "advisory_only",
        "advisory_uncertainty",
        "resource_eligible",
        "soft_reasons",
        "blocker_reasons",
        "cross_repository_reasons",
    )
    return {key: card[key] for key in keys if key in card}


def _compact_what_now_runtime_truth(
    runtime_truth: dict[str, Any],
) -> dict[str, Any]:
    keys = (
        "next_task_available",
        "selected_task_id",
        "selected_via",
        "eligible_task_count",
        "normal_task_available",
        "normal_eligible_task_count",
        "closure_bridge_task_available",
        "closure_bridge_eligible_task_count",
        "lifecycle_mismatch",
        "health_blocks_normal_claim",
        "repair_task_required",
        "repair_task_candidate_count",
    )
    compact = {key: runtime_truth.get(key) for key in keys}
    compact["repair_details_omitted"] = bool(
        runtime_truth.get("repair_recommendations")
        or runtime_truth.get("repair_task_candidates")
        or runtime_truth.get("lifecycle_observed") is False
    )
    if runtime_truth.get("lifecycle_observed") is False:
        compact["lifecycle_observed"] = False
    return compact


def _compact_what_now_result(
    result: dict[str, Any], *, blocked_limit: int
) -> dict[str, Any]:
    compact = dict(result)
    compact["projection"] = "compact"
    compact["runtime_truth"] = _compact_what_now_runtime_truth(
        result["runtime_truth"]
    )
    compact["selected"] = _compact_what_now_task_card(result.get("selected"))
    compact["ranked_eligible"] = [
        _compact_what_now_task_card(card)
        for card in result["ranked_eligible"]
    ]
    compact["selected_advisory"] = _compact_what_now_task_card(
        result.get("selected_advisory")
    )
    compact["advisory_candidates"] = [
        _compact_what_now_task_card(card)
        for card in result.get("advisory_candidates", [])
    ]
    blocked = result["blocked"]
    compact["blocked"] = [
        _compact_what_now_task_card(card) for card in blocked[:blocked_limit]
    ]

    reason_counts = result["blocker_summary"]["reason_counts"]
    ranked_reasons = sorted(
        reason_counts.items(), key=lambda item: (-item[1], item[0])
    )
    blocked_returned = min(len(blocked), blocked_limit)
    total_blocked = result["blocker_summary"]["total_blocked"]
    compact["blocker_summary"] = {
        "scope": "operational",
        "total_blocked": total_blocked,
        "blocked_returned": blocked_returned,
        "blocked_truncated": total_blocked > blocked_returned,
        "unique_reason_count": len(ranked_reasons),
        "reason_counts": dict(ranked_reasons[:20]),
        "reasons_truncated": len(ranked_reasons) > 20,
    }

    lifecycle = result["lifecycle"]
    if lifecycle is None:
        compact["lifecycle"] = {
            "status": "unobserved",
            "total": None,
            "inconsistent_count": None,
            "inconsistent": [],
            "does_not_establish": ["current lifecycle consistency"],
        }
    else:
        inconsistent = [
            {
                "initiative_id": item["initiative_id"],
                "declared_state": item["declared_state"],
                "recommended_state": item["recommended_state"],
            }
            for item in lifecycle
            if not item["consistent"]
        ]
        compact["lifecycle"] = {
            "total": len(lifecycle),
            "inconsistent_count": len(inconsistent),
            "inconsistent": inconsistent,
        }

    live_context = result["live_register"]
    live_summary = live_context.get("summary", {})
    summary_keys = (
        "active_thread_focus_count",
        "active_focus_override_count",
        "candidate_history_count",
        "history_total_records",
        "history_loaded_records",
        "history_truncated",
        "coverage_complete",
    )
    compact["live_register"] = {
        "schema_version": live_context.get("schema_version"),
        "repo": live_context.get("repo"),
        "source": live_context.get("source"),
        "coverage_complete": live_context.get("coverage_complete"),
        "summary": {key: live_summary.get(key) for key in summary_keys},
    }
    return compact


class Dispatcher(legacy.Dispatcher):
    def __init__(
        self,
        registry: Registry,
        store: StateStore,
        adapters: AdapterRegistry | None = None,
        open_pr_reservations_provider: Callable[[Registry], list[legacy.Reservation]] | None = None,
        enforce_runtime_gate: bool = False,
        runtime_identity: dict[str, Any] | None = None,
    ):
        operational_registry, task_authority, task_revisions = authoritative_task_registry(
            registry, store
        )
        super().__init__(operational_registry, store)
        self.source_registry = registry
        self.registry = operational_registry
        self.task_authority = task_authority
        self.task_revisions = task_revisions
        self.store = store
        self.adapters = adapters or AdapterRegistry()
        self.open_pr_reservations_provider = (
            open_pr_reservations_provider or open_pull_request_reservations
        )
        self.enforce_runtime_gate = enforce_runtime_gate
        self.runtime_identity = runtime_identity

    def _runtime_execution_truth(self) -> dict[str, Any]:
        report = runtime_drift_check(
            self.registry.root,
            state_db=self.store.path,
            state_root=self.store.state_root,
            runtime_identity=self.runtime_identity,
        )
        return _runtime_execution_truth(report)

    def _runtime_execution_stop(
        self, *, command: str, runtime_truth: dict[str, Any]
    ) -> dict[str, Any] | None:
        if self.enforce_runtime_gate and runtime_truth.get("execution_blocked") is True:
            return {
                "status": "runtime-drift-blocked",
                "command": command,
                "detail": "Bureau checkout drift blocks Steuerboard execution.",
                "runtime_truth": runtime_truth,
            }
        return None

    def _task_reverification_candidate(
        self,
        task: legacy.Task,
        effective_state: str,
        *,
        initiative_registry: Registry | None = None,
    ) -> bool:
        """Allow only a current ready TaskSpec to supersede its own stale verified overlay."""
        if (
            effective_state != "stale"
            or task.state != "ready"
            or self.task_authority.get("kind") != "bureau-state-store-task-specs"
        ):
            return False
        revision = self.task_revisions.get(task.id)
        if (
            not isinstance(revision, dict)
            or revision.get("spec_sha256") != task_specs.task_spec_digest(task.raw)
        ):
            return False
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT state,receipt_sha256,task_sha256,plan_sha256 "
                "FROM task_status WHERE task_id=?",
                (task.id,),
            ).fetchone()
        if (
            row is None
            or row["state"] != "verified"
            or not isinstance(row["receipt_sha256"], str)
            or not row["receipt_sha256"]
            or not isinstance(row["task_sha256"], str)
            or not row["task_sha256"]
            or not isinstance(row["plan_sha256"], str)
            or not row["plan_sha256"]
        ):
            return False
        plan_registry = initiative_registry or self.registry
        current_plan = plan_sha256(plan_registry, task.initiative)
        return (
            row["task_sha256"] != task.sha256
            and row["plan_sha256"] == current_plan
        )

    def _advisory_open_pr_unknown(self) -> bool:
        # Advice must never wait for all GitHub repositories. Unknown PR scope
        # blocks repository writes, while claim-time observations remain live.
        return (
            self.open_pr_reservations_provider is open_pull_request_reservations
            and os.environ.get("BUREAU_OPEN_PR_CLAIM_GUARD", "1")
            not in {"0", "false", "False"}
        )

    def _open_pr_reservations(
        self, *, strict: bool, advisory: bool = False,
        target_task: legacy.Task | None = None,
    ) -> list[legacy.Reservation]:
        if advisory and self._advisory_open_pr_unknown():
            return _repo_write_guard_failure_reservations(
                self.registry, "open PR state unobserved in bounded advisory; "
                "live PR guard required before claiming repository writes",
            )
        # Claim/commit paths still require fresh PR observation; test-injected
        # providers remain authoritative for their own explicit observations.
        _ = strict
        try:
            if (
                target_task is not None
                and self.open_pr_reservations_provider is open_pull_request_reservations
            ):
                return open_pull_request_reservations(self.registry, target_task=target_task)
            return list(self.open_pr_reservations_provider(self.registry))
        except OpenPullRequestObservationError as exc:
            return _repo_write_guard_failure_reservations(self.registry, str(exc))

    def _claim_requires_open_pr_observation(self, task: legacy.Task) -> bool:
        """Native PR reservations can only block overlapping repository writes."""
        if self.open_pr_reservations_provider is not open_pull_request_reservations:
            # An explicitly supplied provider retains its existing contract.
            return True
        return any(
            legacy.modes_conflict(claim.mode, "write-blocker")
            and legacy.overlaps(claim.resource, resource.id, self.registry.resources)
            for claim in task.claims
            for resource in self.registry.resources.values()
            if resource.type == "git-repository"
        )

    def _closure_bridge_applies(
        self, task: legacy.Task, state: str, initiative: legacy.Initiative
    ) -> bool:
        return _closure_bridge_contract_applies(task, state, initiative)

    def _validate_resource_filter(self, resource: str | None) -> None:
        if resource is not None and resource not in self.registry.resources:
            raise legacy.StateError(f"unknown resource filter: {resource}")

    def _task_matches_resource(self, task: legacy.Task, resource: str | None) -> bool:
        if resource is None:
            return True
        self._validate_resource_filter(resource)
        return any(
            legacy.overlaps(claim.resource, resource, self.registry.resources)
            for claim in task.claims
        )

    def _run_matches_resource(self, row: sqlite3.Row, resource: str | None) -> bool:
        task = self.registry.tasks.get(row["task_id"])
        return task is not None and self._task_matches_resource(task, resource)

    def _queue_lane(self, task_id: str) -> str | None:
        position = self.registry.positions.get(task_id)
        if position is None:
            return None
        for lane, lane_index in legacy.LANE_ORDER.items():
            if lane_index == position[0]:
                return lane
        return None

    def _ordered_tasks(self) -> list[legacy.Task]:
        """Order dispatch candidates by task priority, never by the compatibility queue."""
        return sorted(
            self.registry.tasks.values(),
            key=lambda task: (
                legacy.LANE_ORDER.get(task.lane, len(legacy.LANE_ORDER)),
                task.rank,
                task.id,
            ),
        )

    def _task_frontier_item(
        self,
        task: legacy.Task,
        *,
        effective_state: str,
        eligible: bool,
        closure_bridge: bool,
        reasons: list[str],
        blocking_child_task_ids: tuple[str, ...],
    ) -> dict[str, Any]:
        return {
            "task_id": task.id,
            "title": task.title,
            "effective_state": effective_state,
            "eligible": eligible,
            "closure_bridge": closure_bridge,
            "queue_lane": self._queue_lane(task.id),
            "claim_resources": [claim.resource for claim in task.claims],
            "blocking_child_task_ids": list(blocking_child_task_ids),
            "approval_contract": task_approval_contract(task.raw),
            "reasons": reasons,
        }

    def _repository_resources(self) -> list[legacy.Resource]:
        repositories = [
            resource
            for resource in self.registry.resources.values()
            if resource.id.startswith("repo.")
        ]
        if repositories:
            return sorted(repositories, key=lambda item: item.id)
        return sorted(
            (
                resource
                for resource in self.registry.resources.values()
                if resource.type == "git-repository" and resource.id != "repo"
            ),
            key=lambda item: item.id,
        )

    def reasons(
        self,
        task: legacy.Task,
        capabilities: set[str],
        runs: list[sqlite3.Row],
        reservations: list[legacy.Reservation],
        overlays: dict[str, str],
        *,
        projection_resource: str | None = None,
        initiative_registry: Registry | None = None,
        declared_repo_scopes: bool = False,
    ) -> list[str]:
        result: list[str] = []
        initiative_source = initiative_registry or self.registry
        initiative = initiative_source.initiatives[task.initiative]
        state = overlays.get(task.id, task.state)
        # registry/queue.json is a compatibility projection only. Claim
        # admission is derived from task state, priority and the live gates below.
        closure_bridge = self._closure_bridge_applies(task, state, initiative)
        reverification_candidate = self._task_reverification_candidate(
            task, state, initiative_registry=initiative_source
        )
        if state not in TERMINAL_TASK_STATES:
            try:
                validate_acceptance_contract(task.raw)
            except AcceptanceContractError as exc:
                first_diagnostic = str(exc).partition("\n")[0]
                result.append(
                    f"invalid acceptance contract: {first_diagnostic}; "
                    "repair the TaskSpec acceptance contract before claim"
                )
        if state != "ready" and not closure_bridge and not reverification_candidate:
            result.append(f"state is {state}")
        parent_child = self.registry.parent_child_projection(task, overlays)
        if parent_child.blocker_reason is not None:
            result.append(parent_child.blocker_reason)
        if initiative.state != "active" and not closure_bridge:
            result.append(f"initiative state is {initiative.state}")
        if initiative.commitment not in {"now", "next"} and not closure_bridge:
            result.append(f"initiative commitment is {initiative.commitment}")
        if (task.policy != "autonomous" or task.mode == "manual") and not closure_bridge:
            result.append(f"execution is {task.mode}/{task.policy}")
        missing = sorted(set(task.capabilities) - capabilities)
        if missing:
            result.append("missing capabilities: " + ", ".join(missing))
        for dependency in task.depends_on:
            dependency_state = overlays.get(dependency, self.registry.tasks[dependency].state)
            if dependency_state != "verified":
                result.append(f"dependency {dependency} is {dependency_state}")
        for row in runs:
            if row["task_id"] == task.id:
                result.append(f"active run for task {task.id}: {row['run_id']}")
                break
        active_for_initiative = sum(
            1
            for row in runs
            if self.registry.tasks.get(row["task_id"])
            and self.registry.tasks[row["task_id"]].initiative == task.initiative
            and not (
                row["state"] == "verifying"
                and row["external_system"] == PR_VERIFICATION_SYSTEM
            )
        )
        if active_for_initiative >= initiative.max_active_tasks:
            result.append(f"initiative parallel limit {initiative.max_active_tasks} reached")
        open_pr_reservations = [
            item for item in reservations if isinstance(item, OpenPullRequestReservation)
        ]
        regular_reservations = [
            item for item in reservations if not isinstance(item, OpenPullRequestReservation)
        ]
        open_pr_scope = _task_open_pr_scope_assessment(
            task, open_pr_reservations, self.registry, overlays,
            declared_repo_scopes=declared_repo_scopes,
        )
        assessment_by_reservation = {
            item["reservation_id"]: item for item in open_pr_scope["reservations"]
        }
        for reservation in open_pr_reservations:
            reservation_scopes = _open_pr_reservation_scopes(reservation)
            repository_conflicts = any(
                legacy.overlaps(claim.resource, scope, self.registry.resources)
                and legacy.modes_conflict(claim.mode, reservation.mode)
                for claim in task.claims
                for scope in reservation_scopes
            )
            if not repository_conflicts:
                continue
            if projection_resource is not None and not any(
                legacy.overlaps(scope, projection_resource, self.registry.resources)
                for scope in reservation_scopes
            ):
                continue
            label = _open_pr_label(reservation)
            binding_status = reservation.task_binding_status or "unknown"
            assessment = assessment_by_reservation.get(reservation.run_id, {})
            classification = str(assessment.get("classification") or "repository-blocked")
            diagnostic = str(assessment.get("diagnostic") or reservation.diagnostic)
            if classification == "merge-adopted":
                continue
            if binding_status == "valid" and task.id in reservation.task_ids:
                result.append(f"task already implemented by open PR: {label}")
                continue
            if classification == "scope-proven-disjoint":
                continue
            if reservation.observation_failed:
                result.append(
                    "repo write blocked by open PR guard failure: "
                    f"{label} classification=repository-blocked reason={diagnostic}"
                )
                continue
            classification_note = f" classification={classification} scope_reason={diagnostic}"
            if binding_status == "exception":
                task_note = (
                    f" task_ids={','.join(reservation.task_ids)}"
                    if reservation.task_ids
                    else " task_id=exception"
                )
                result.append(
                    "repo write blocked by open PR: "
                    f"{label} binding=exception{task_note} "
                    f"reason={reservation.task_binding_reason}{classification_note}"
                )
            elif binding_status != "valid":
                task_note = (
                    f" task_ids={','.join(reservation.task_ids)}"
                    if reservation.task_ids
                    else " task_id=missing"
                )
                result.append(
                    "repo write blocked by open PR task binding violation: "
                    f"{label} binding={binding_status}{task_note} "
                    f"reason={reservation.task_binding_reason}{classification_note}"
                )
            else:
                overlap_note = ""
                if assessment.get("overlap_count"):
                    overlap_note = f" overlap_count={assessment['overlap_count']}"
                result.append(
                    "repo write blocked by open PR: "
                    f"{label} task_ids={','.join(reservation.task_ids)}"
                    f"{classification_note}{overlap_note}"
                )
        rlens_block = rlens_policy_block_reason(task.raw)
        if rlens_block:
            result.append(f"rlens policy blocked: {rlens_block}")
        for claim in task.claims:
            result.extend(
                legacy.claim_conflicts(claim, regular_reservations, self.registry.resources)
            )
        return result

    def _frontier_from_state(
        self,
        capabilities: set[str],
        *,
        resource: str | None,
        runs: list[sqlite3.Row],
        reservations: list[legacy.Reservation],
        overlays: dict[str, str],
        claim_reasons_by_task: dict[str, list[str]] | None = None,
        advisory: bool = False,
        operational_only: bool = False,
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        active_task_ids = {row["task_id"] for row in runs} if operational_only else set()
        for task in self._ordered_tasks():
            if not self._task_matches_resource(task, resource):
                continue
            state = overlays.get(task.id, task.state)
            # Compact advice is about current work. Keep inconsistent terminal
            # tasks with active runs visible, and do not suppress stale tasks.
            if (
                operational_only
                and state in TERMINAL_TASK_STATES
                and task.id not in active_task_ids
            ):
                continue
            initiative = self.registry.initiatives[task.initiative]
            closure_bridge = self._closure_bridge_applies(task, state, initiative)
            claim_reasons = (
                claim_reasons_by_task.get(task.id) if claim_reasons_by_task is not None else None
            )
            if claim_reasons is None:
                claim_reasons = self.reasons(
                    task, capabilities, runs, reservations, overlays, declared_repo_scopes=True,
                )
            parent_child = self.registry.parent_child_projection(task, overlays)
            reasons = (
                claim_reasons
                if resource is None
                else self.reasons(
                    task,
                    capabilities,
                    runs,
                    reservations,
                    overlays,
                    projection_resource=resource,
                    declared_repo_scopes=True,
                )
            )
            item = self._task_frontier_item(
                task,
                effective_state=state,
                eligible=not claim_reasons,
                closure_bridge=closure_bridge,
                reasons=reasons,
                blocking_child_task_ids=parent_child.blocking_child_task_ids,
            )
            item["claim_reasons"] = claim_reasons
            # Advisory cannot claim; don't recompute the second PR-scope proof.
            item["open_pr_scope"] = (
                None
                if advisory
                else _task_open_pr_scope_assessment(
                    task,
                    [
                        reservation
                        for reservation in reservations
                        if isinstance(reservation, OpenPullRequestReservation)
                    ],
                    self.registry,
                    overlays,
                    declared_repo_scopes=True,
                )
            )
            projected_reasons = set(reasons)
            item["cross_repository_reasons"] = [
                reason for reason in claim_reasons if reason not in projected_reasons
            ]
            item["resource_eligible"] = not reasons
            result.append(item)
        return result

    def frontier(
        self, capabilities: set[str], resource: str | None = None,
        *, advisory: bool = False, operational_only: bool = False,
    ) -> list[dict[str, Any]]:
        self._validate_resource_filter(resource)
        open_pr_reservations = self._open_pr_reservations(
            strict=False, advisory=advisory,
        )
        with self.store.connect() as connection:
            runs = self.store.active_runs(connection)
            reservations = self.store.reservations(connection) + open_pr_reservations
            overlays = self.store.overlays(connection, self.registry)
            return self._frontier_from_state(
                capabilities,
                resource=resource,
                runs=runs,
                reservations=reservations,
                overlays=overlays,
                advisory=advisory,
                operational_only=operational_only,
            )

    def _coordinated_claim_approval_extensions(
        self, task: legacy.Task
    ) -> dict[str, Any]:
        _ = task
        return {}

    def _coordinated_claim_result_from_issuance(
        self,
        issuance: dict[str, Any],
        *,
        idempotent_replay: bool,
        open_pr_scope: dict[str, Any] | None = None,
        runtime_truth: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        issuance = _validated_coordinated_claim_issuance(issuance)
        if issuance["schema_version"] != COORDINATED_CLAIM_ISSUANCE_SCHEMA_VERSION:
            raise legacy.StateError(
                "coordinated claim idempotency replay requires issuance schema v2"
            )
        intent = issuance["intent"]
        mutation_contract = issuance["mutation_contract"]
        if open_pr_scope is None:
            supplied = intent["operator_approval"].get("open_pr_nonconflict")
            open_pr_scope = (
                supplied
                if isinstance(supplied, dict)
                else {"requires_evidence": False, "reservations": []}
            )
        return {
            "status": "claim-intent",
            "intent": intent,
            "mutation_contract": mutation_contract,
            "idempotent_replay": idempotent_replay,
            "ready_supply": {
                "task_eligible": True,
                "approval_bound": True,
                "lease_required": bool(intent["required_resource_keys"]),
                "required_resource_keys": list(intent["required_resource_keys"]),
                "workspace_planned": intent["workspace"] is not None,
                "workspace": intent["workspace"],
                "attempt": mutation_contract["attempt"],
                "expected_task_revision": mutation_contract["expected_task_revision"],
                "expected_task_state": mutation_contract["expected_task_state"],
                "open_pr_scope": open_pr_scope,
                "open_pr_scope_resource_mode": (
                    "exact-paths"
                    if open_pr_scope.get("requires_evidence") is True
                    else "task-default"
                ),
            },
            "claim_commit_handoff": coordinated_claim_commit_handoff(
                intent, mutation_contract
            ),
            "runtime_truth": (
                runtime_truth
                if runtime_truth is not None
                else {
                    "status": "issuance-replay",
                    "runtime_truth_sha256": intent["runtime_truth_sha256"],
                }
            ),
        }

    def claim_intent(
        self,
        worker_id: str,
        capabilities: tuple[str, ...],
        kind: str = "interactive-agent",
        *,
        task_id: str | None = None,
        resource: str | None = None,
        base_dir: Path | None = None,
        approved: bool = False,
        break_glass: bool = False,
        approval_source: str = "coordinated claim intent",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Issue one idempotent, revision-bound claim plan without run effects."""
        self._validate_resource_filter(resource)
        request_sha256 = _coordinated_claim_request_sha256(
            worker_id=worker_id,
            capabilities=capabilities,
            kind=kind,
            task_id=task_id,
            resource=resource,
            base_dir=base_dir,
            approved=approved,
            break_glass=break_glass,
            approval_source=approval_source,
        )
        explicit_idempotency_key = idempotency_key is not None
        if idempotency_key is not None and (
            not isinstance(idempotency_key, str)
            or not idempotency_key
            or len(idempotency_key) > COORDINATED_CLAIM_IDEMPOTENCY_MAX_LENGTH
        ):
            raise legacy.StateError("coordinated claim idempotency key is invalid")
        renewal = 0
        effective_idempotency_key = (
            idempotency_key
            if idempotency_key is not None
            else _coordinated_claim_auto_idempotency_key(request_sha256)
        )
        while True:
            existing_issuance = self.store.claim_intent_issuance_by_idempotency_key(
                effective_idempotency_key
            )
            if existing_issuance is None:
                break
            contract = existing_issuance["mutation_contract"]
            if contract["request_sha256"] != request_sha256:
                raise legacy.StateError(
                    "coordinated claim idempotency key is bound to another mutation"
                )
            with self.store.connect() as connection:
                existing_run = connection.execute(
                    "SELECT * FROM runs WHERE run_id=?",
                    (existing_issuance["run_id"],),
                ).fetchone()
            if existing_run is not None:
                terminal = existing_run["state"] in TERMINAL_STATES
                return {
                    "status": "existing-terminal" if terminal else "existing-assignment",
                    "run": self.store.public_run(existing_run),
                    "envelope": json.loads(existing_run["envelope_json"]),
                    "mutation_contract": contract,
                    "idempotent_replay": True,
                }
            if (
                explicit_idempotency_key
                or existing_issuance["expires_at_unix"]
                > int(datetime.now(timezone.utc).timestamp())
            ):
                return self._coordinated_claim_result_from_issuance(
                    existing_issuance, idempotent_replay=True
                )
            renewal += 1
            effective_idempotency_key = _coordinated_claim_auto_idempotency_key(
                request_sha256, renewal
            )

        runtime_truth = self._runtime_execution_truth()
        runtime_stop = self._runtime_execution_stop(
            command="claim-intent", runtime_truth=runtime_truth
        )
        if runtime_stop is not None:
            return runtime_stop
        run_id = (
            "BUR-RUN-"
            + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
            + uuid.uuid4().hex[:10]
        )
        capabilities_set = set(capabilities)
        open_pr_reservations = None
        continuation = None
        with self.store.connect() as connection:
            current_rows = connection.execute(
                "SELECT * FROM runs WHERE worker_id=? AND " + _WORKER_ACTIVE_SQL
                + " ORDER BY created_at",
                (worker_id,),
            ).fetchall()
            if current_rows:
                current = current_rows[0]
                return {
                    "status": "existing-assignment",
                    "run": self.store.public_run(current),
                    "envelope": json.loads(current["envelope_json"]),
                }
            runs = self.store.active_runs(connection)
            reservations = self.store.reservations(connection)
            fresh_source_registry = Registry.load(self.source_registry.root)
            fresh_initiative_registry, _ = _state_store_initiative_registry(
                fresh_source_registry, self.store, connection=connection
            )
            overlays = self.store.overlays(
                connection, self.registry, initiative_registry=fresh_initiative_registry,
            )
            rejected: list[dict[str, Any]] = []
            selected: legacy.Task | None = None
            approval_evidence: dict[str, Any] | None = None
            selected_effective_state: str | None = None
            for task in self._ordered_tasks():
                candidate_approval_evidence: dict[str, Any] | None = None
                if task_id is not None and task.id != task_id:
                    continue
                if not self._task_matches_resource(task, resource):
                    continue
                reasons = self.reasons(
                    task,
                    capabilities_set,
                    runs,
                    reservations,
                    overlays,
                    initiative_registry=fresh_initiative_registry,
                    declared_repo_scopes=True,
                )
                review_reason = f"execution is {task.mode}/{task.policy}"
                # Observe live PRs only for a locally eligible candidate that
                # can actually conflict with native repository write blockers.
                if (
                    open_pr_reservations is None
                    and (
                        not reasons
                        or (
                            reasons == [review_reason]
                            and task.mode == "interactive-agent"
                            and task.policy == "review-before-effect"
                            and (approved or break_glass)
                        )
                    )
                    and self._claim_requires_open_pr_observation(task)
                ):
                    open_pr_reservations = self._open_pr_reservations(
                        strict=True, target_task=task if task_id is not None else None,
                    )
                    reservations += open_pr_reservations
                    if task_id == task.id and (approved or break_glass):
                        continuation = _own_pr_continuation(
                            connection, task, open_pr_reservations, self.registry
                        )
                    reasons = self.reasons(
                        task,
                        capabilities_set,
                        runs,
                        [
                            item for item in reservations
                            if continuation is None
                            or not isinstance(item, OpenPullRequestReservation)
                            or item.run_id != continuation["reservation_id"]
                        ],
                        overlays,
                        initiative_registry=fresh_initiative_registry,
                        declared_repo_scopes=True,
                    )
                if (
                    review_reason in reasons
                    and task.mode == "interactive-agent"
                    and task.policy == "review-before-effect"
                    and (approved or break_glass)
                ):
                    remaining_reasons = [
                        reason for reason in reasons if reason != review_reason
                    ]
                    if not remaining_reasons:
                        approval, _approval_decision = _coordinated_claim_approval(
                            task,
                            worker_id=worker_id,
                            run_id=run_id,
                            approved=approved,
                            break_glass=break_glass,
                            source=approval_source,
                        )
                        candidate_approval_evidence = approval.as_dict()
                    reasons = remaining_reasons
                if not reasons:
                    selected = task
                    approval_evidence = candidate_approval_evidence
                    selected_effective_state = overlays.get(task.id, task.state)
                    break
                rejected.append({"task_id": task.id, "reasons": reasons})
                if task_id is not None:
                    break
                if self.registry.queue_policy == "strict" and task.state == "ready":
                    break
            if selected is None:
                raise legacy.NoEligibleTask(legacy.canonical_json({"rejected": rejected}))
            attempt = (
                connection.execute(
                    "SELECT COUNT(*) AS n FROM runs WHERE task_id=?", (selected.id,)
                ).fetchone()["n"]
                + 1
            )
        assert selected_effective_state is not None
        if open_pr_reservations is None:
            assert not self._claim_requires_open_pr_observation(selected)
            open_pr_reservations = []
        if approval_evidence is None:
            approval, _approval_decision = _coordinated_claim_approval(
                selected,
                worker_id=worker_id,
                run_id=run_id,
                approved=approved,
                break_glass=break_glass,
                source=approval_source,
            )
            approval_evidence = approval.as_dict()
        open_pr_scope = _task_open_pr_scope_assessment(
            selected, open_pr_reservations, self.registry, overlays,
            continuation=continuation, declared_repo_scopes=True,
        )
        if open_pr_scope["requires_evidence"]:
            approval_evidence = {
                **approval_evidence,
                "open_pr_nonconflict": open_pr_scope,
            }
        approval_extensions = self._coordinated_claim_approval_extensions(selected)
        overlap = sorted(set(approval_evidence).intersection(approval_extensions))
        if overlap:
            raise legacy.StateError(
                "coordinated claim approval extension fields collide: "
                + ", ".join(overlap)
            )
        approval_evidence = {**approval_evidence, **approval_extensions}
        current_plan_sha = plan_sha256(fresh_initiative_registry, selected.initiative)
        with self.store.connect() as connection:
            initial_source = _initial_task_source(connection, selected.id)
        if continuation is not None:
            approval_evidence["own_pr_continuation"] = continuation
            baseline = continuation["head_oid"]
        elif _uses_current_followup_baseline(selected, initial_source):
            repo = Path(selected.execution["working_repository"]).expanduser().resolve()
            identity = _current_followup_identity(repo)
            baseline = _current_followup_baseline_plan(
                fresh_initiative_registry, self.store, selected,
                runtime_identity=self.runtime_identity,
            )["source"]["commit_sha"]
            if _current_followup_identity(repo) != identity:
                raise legacy.StateError("current baseline repository changed during observation")
            approval_evidence = {
                **approval_evidence,
                "current_baseline_identity_sha256": identity,
            }
        else:
            baseline = _workspace_baseline_for_task(fresh_initiative_registry, selected)
        if continuation is not None:
            workspace = continuation["workspace"]
            if (
                base_dir is not None
                and base_dir.resolve() != Path(workspace["workspace_path"]).parent
            ):
                raise legacy.StateError(
                    "own PR continuation cannot relocate the existing workspace"
                )
        else:
            workspace = _planned_workspace(
                fresh_initiative_registry, selected, run_id, base_dir, baseline
            )
        required_keys = sorted(
            _coordinated_grabowski_resource_keys(self.registry.resources, selected, open_pr_scope)
            | _own_pr_continuation_resource_keys(continuation)
        )
        revision = self.task_revisions.get(selected.id)
        if not isinstance(revision, dict):
            raise legacy.StateError(
                f"coordinated claim TaskSpec revision is missing for {selected.id}"
            )
        expected_revision = revision.get("revision")
        expected_spec_sha256 = task_specs.task_spec_digest(selected.raw)
        mutation_contract = {
            "schema_version": COORDINATED_CLAIM_MUTATION_SCHEMA_VERSION,
            "idempotency_key": effective_idempotency_key,
            "request_sha256": request_sha256,
            "expected_task_revision": expected_revision,
            "expected_task_spec_sha256": expected_spec_sha256,
            "expected_task_state": selected_effective_state,
            "attempt": attempt,
        }
        _validate_coordinated_claim_mutation_contract(mutation_contract)
        now = datetime.now(timezone.utc)
        intent: dict[str, Any] = {
            "schema_version": COORDINATED_CLAIM_INTENT_SCHEMA_VERSION,
            "run_id": run_id,
            "task_id": selected.id,
            "worker_id": worker_id,
            "kind": kind,
            "capabilities": sorted(capabilities_set),
            "resource": resource,
            "task_sha256": selected.sha256,
            "plan_sha256": current_plan_sha,
            "required_resource_keys": required_keys,
            "lease_owner_id": f"bureau-run:{run_id}",
            "created_at": now.isoformat().replace("+00:00", "Z"),
            "expires_at_unix": int(now.timestamp()) + COORDINATED_CLAIM_INTENT_TTL_SECONDS,
            "workspace": workspace,
            "operator_approval": approval_evidence,
            "runtime_truth_sha256": legacy.sha256_json(runtime_truth),
            "does_not_establish": [
                "Bureau claim",
                "Grabowski lease acquisition",
                "workspace creation",
                "dispatch authority",
                "merge readiness",
            ],
        }
        intent["intent_sha256"] = coordinated_claim_intent_sha256(intent)
        issued = self.store.issue_claim_intent(
            intent,
            _coordinated_task_action_class(selected),
            mutation_contract,
        )
        return self._coordinated_claim_result_from_issuance(
            issued["issuance"],
            idempotent_replay=issued["idempotent_replay"],
            open_pr_scope=(None if issued["idempotent_replay"] else open_pr_scope),
            runtime_truth=(None if issued["idempotent_replay"] else runtime_truth),
        )

    def commit_claim_intent(
        self,
        intent: dict[str, Any],
        lease_binding: dict[str, Any] | None,
        *,
        resource_db: Path = runtime_refresh.DEFAULT_GRABOWSKI_RESOURCE_DB,
    ) -> dict[str, Any]:
        """Commit one exact intent after live Grabowski lease validation."""
        _validate_coordinated_claim_intent(intent)
        with self.store.connect() as recovery_connection:
            existing = recovery_connection.execute(
                "SELECT * FROM runs WHERE run_id=?", (intent["run_id"],)
            ).fetchone()
        if existing is not None:
            return _existing_coordinated_claim_result(existing, intent, resource_db=resource_db)
        if intent["expires_at_unix"] <= int(datetime.now(timezone.utc).timestamp()):
            raise legacy.StateError("coordinated claim intent expired")
        issuance = self.store.claim_intent_issuance(intent["run_id"])
        mutation_contract = (
            issuance["mutation_contract"]
            if issuance["schema_version"] == COORDINATED_CLAIM_ISSUANCE_SCHEMA_VERSION
            else None
        )
        expected_issuance = _coordinated_claim_issuance(
            intent, issuance["action_class"], mutation_contract
        )
        if issuance != expected_issuance:
            raise legacy.StateError(
                "coordinated claim intent differs from issued identity"
            )
        runtime_truth = self._runtime_execution_truth()
        runtime_stop = self._runtime_execution_stop(
            command="claim-commit", runtime_truth=runtime_truth
        )
        if runtime_stop is not None:
            return runtime_stop
        if legacy.sha256_json(runtime_truth) != intent["runtime_truth_sha256"]:
            raise legacy.StateError("runtime truth changed after claim intent")
        task = self.registry.tasks.get(intent["task_id"])
        if task is None:
            raise legacy.StateError("coordinated claim task no longer exists")
        approval_data = intent["operator_approval"]
        approval = _coordinated_approval_from_dict(approval_data)
        approval_action_class = _coordinated_task_action_class(task)
        if issuance["action_class"] != approval_action_class:
            raise legacy.StateError(
                "coordinated claim issued action class differs from task"
            )
        if approval.reviewer != intent["worker_id"]:
            raise legacy.StateError(
                "coordinated claim approval reviewer differs from worker"
            )
        if tuple(approval.scope) != (approval_action_class,):
            raise legacy.StateError(
                "coordinated claim approval scope differs from task action class"
            )
        approval_decision = require_approval(
            approval_action_class,
            approval,
            expected_reference=intent["run_id"],
            task_id=task.id,
            required_level_override=_coordinated_task_declared_required_level(task),
        )
        fresh_open_pr_reservations = (
            self._open_pr_reservations(strict=True, target_task=task)
            if self._claim_requires_open_pr_observation(task)
            else []
        )
        continuation = approval_data.get("own_pr_continuation")
        convergence = continuation is not None and (
            "fast_forward" in continuation or continuation.get("previous_run_state") == "orphaned"
        )
        with self.store.connect() as state_connection:
            fresh_overlays = self.store.overlays(state_connection, self.registry)
            if (
                continuation is not None and not convergence
                and not _own_pr_continuation_commit_matches(
                    continuation, _own_pr_continuation(
                        state_connection, task, fresh_open_pr_reservations, self.registry
                    ),
                )
            ):
                raise legacy.StateError(
                    "own PR continuation changed or not materialized after intent"
                )
        declared_repo_scopes = _uses_declared_repo_scope_projection(approval_data)
        fresh_open_pr_scope = _task_open_pr_scope_assessment(
            task, fresh_open_pr_reservations, self.registry, fresh_overlays,
            continuation=continuation, declared_repo_scopes=declared_repo_scopes,
        )
        required_keys = sorted(
            _coordinated_grabowski_resource_keys(self.registry.resources, task, fresh_open_pr_scope)
            | _own_pr_continuation_resource_keys(continuation)
        )
        if required_keys != intent["required_resource_keys"]:
            raise legacy.StateError("coordinated claim resources changed after intent")
        supplied_open_pr_scope = approval_data.get("open_pr_nonconflict")
        if supplied_open_pr_scope is not None:
            if not fresh_open_pr_scope["requires_evidence"]:
                raise legacy.StateError(
                    "coordinated claim has unexpected open PR nonconflict evidence"
                )
            if not _open_pr_scope_commit_compatible(
                supplied_open_pr_scope, fresh_open_pr_scope
            ):
                raise legacy.StateError(
                    "coordinated claim open PR nonconflict evidence changed after intent"
                )
            if supplied_open_pr_scope != fresh_open_pr_scope:
                # Keep the issued intent immutable; the existing envelope
                # records the actual complete observation at commit.
                approval_decision = {
                    **approval_decision,
                    "open_pr_nonconflict_at_commit": fresh_open_pr_scope,
                }
        elif fresh_open_pr_scope["requires_evidence"]:
            raise legacy.StateError("coordinated claim open PR nonconflict evidence is missing")
        if task.sha256 != intent["task_sha256"]:
            raise legacy.StateError("coordinated claim task changed after intent")
        normalized_lease: dict[str, Any] | None = None
        if required_keys:
            if not isinstance(lease_binding, dict):
                raise legacy.StateError("coordinated claim lease binding is required")
            if lease_binding.get("owner_id") != intent["lease_owner_id"]:
                raise legacy.StateError("coordinated claim lease owner differs from intent")
            if lease_binding.get("task_id") != task.id:
                raise legacy.StateError("coordinated claim lease task differs from intent")
        elif lease_binding is not None:
            raise legacy.StateError("coordinated claim has unexpected lease binding")
        if not intent["worker_id"] or len(intent["worker_id"]) > 200:
            raise legacy.StateError("worker_id must contain 1-200 characters")
        with self.store.connect() as connection:
            initial_source = _initial_task_source(connection, task.id)
        current_baseline = None
        if continuation is None and _uses_current_followup_baseline(task, initial_source):
            current_baseline = _materialize_current_followup_baseline(
                self.registry, self.store, task, intent, lease_binding, resource_db,
                runtime_identity=self.runtime_identity,
            )
        # For the new convergence paths, verify live exclusive checkout leases
        # before the full provider/Git observation. Only persisted lineage,
        # scope and live lease checks are repeated under the StateStore lock.
        convergence_state = None
        if convergence:
            if not isinstance(lease_binding, dict):
                raise legacy.StateError("own PR convergence lease binding unavailable")
            try:
                runtime_refresh.validate_live_lease_binding(
                    intent, lease_binding, resource_db=resource_db,
                    min_remaining_seconds=COORDINATED_CLAIM_MIN_LEASE_SECONDS,
                    required_metadata={
                        "task_id": task.id, "run_id": intent["run_id"],
                        "claim_intent_sha256": intent["intent_sha256"],
                    },
                )
            except runtime_refresh.RuntimeRefreshError as exc:
                raise legacy.StateError(
                    f"own PR convergence lease validation failed: {exc.code}"
                ) from exc
            fresh_effect_prs = self._open_pr_reservations(strict=True, target_task=task)
            with self.store.connect() as state_connection:
                effect_overlays = self.store.overlays(state_connection, self.registry)
                convergence_state = _own_pr_continuation_state(
                    state_connection, task, fresh_effect_prs, self.registry
                )
                if not _own_pr_continuation_commit_matches(
                    continuation, _own_pr_continuation_observation(task, convergence_state),
                ):
                    raise legacy.StateError(
                        "own PR continuation changed or not materialized after intent"
                    )
            if _task_open_pr_scope_assessment(
                task, fresh_effect_prs, self.registry, effect_overlays, continuation=continuation,
                declared_repo_scopes=declared_repo_scopes,
            ) != fresh_open_pr_scope:
                raise legacy.StateError("open PR scope changed at convergence transfer")
            fresh_open_pr_reservations = fresh_effect_prs
        envelope: dict[str, Any]
        run: dict[str, Any]
        with self.store.immediate() as connection:
            duplicate = connection.execute(
                "SELECT * FROM runs WHERE run_id=?", (intent["run_id"],)
            ).fetchone()
            if duplicate is not None:
                return _existing_coordinated_claim_result(
                    duplicate, intent, resource_db=resource_db
                )
            current_rows = connection.execute(
                "SELECT * FROM runs WHERE worker_id=? AND " + _WORKER_ACTIVE_SQL,
                (intent["worker_id"],),
            ).fetchall()
            if current_rows:
                raise legacy.StateError("worker acquired another assignment after intent")
            runs = self.store.active_runs(connection)
            reservations = self.store.reservations(connection) + fresh_open_pr_reservations
            fresh_source_registry = Registry.load(self.source_registry.root)
            fresh_initiative_registry, _ = _state_store_initiative_registry(
                fresh_source_registry, self.store, connection=connection
            )
            overlays = self.store.overlays(
                connection, self.registry, initiative_registry=fresh_initiative_registry,
            )
            current_plan_sha = plan_sha256(fresh_initiative_registry, task.initiative)
            if current_plan_sha != intent["plan_sha256"]:
                raise legacy.StateError("coordinated claim plan changed after intent")
            if continuation is not None:
                if convergence:
                    if convergence_state is None or convergence_state != _own_pr_continuation_state(
                        connection, task, fresh_open_pr_reservations, self.registry,
                    ):
                        raise legacy.StateError("own PR lineage changed before claim CAS")
                elif not _own_pr_continuation_commit_matches(
                    continuation, _own_pr_continuation(
                        connection, task, fresh_open_pr_reservations, self.registry
                    ),
                ):
                    raise legacy.StateError("own PR continuation changed before claim CAS")
                expected_workspace = continuation["workspace"]
            else:
                expected_workspace = _planned_workspace(
                    fresh_initiative_registry,
                    task,
                    intent["run_id"],
                    (
                        Path(intent["workspace"]["workspace_path"]).parent
                        if isinstance(intent.get("workspace"), dict)
                        else None
                    ),
                    current_baseline
                    if current_baseline is not None
                    else _workspace_baseline_for_task(fresh_initiative_registry, task),
                )
            if current_baseline is not None:
                repo = Path(intent["workspace"]["repository"])
                if (
                    _current_followup_identity(repo)
                    != approval_data.get("current_baseline_identity_sha256")
                    or _git(
                        repo, "cat-file", "-t", current_baseline, check=False
                    ).stdout.strip() != "commit"
                ):
                    raise legacy.StateError(
                        "current baseline local identity or object changed before claim CAS"
                    )
            if expected_workspace != intent["workspace"]:
                raise legacy.StateError("coordinated claim workspace changed after intent")
            if isinstance(intent.get("workspace"), dict):
                observed_source_head = _git(
                    Path(intent["workspace"]["repository"]), "rev-parse", "HEAD"
                ).stdout.strip()
                if observed_source_head != intent["workspace"]["source_head_at_intent"]:
                    raise legacy.StateError(
                        "workspace repository head changed after intent"
                    )
            attempt = (
                connection.execute(
                    "SELECT COUNT(*) AS n FROM runs WHERE task_id=?", (task.id,)
                ).fetchone()["n"]
                + 1
            )
            if mutation_contract is not None:
                try:
                    current_spec = task_specs.get_current(connection, task.id)
                except task_specs.TaskSpecError as exc:
                    raise legacy.StateError(str(exc)) from exc
                observed_revision = (
                    None if current_spec is None else int(current_spec["revision"])
                )
                observed_spec_sha256 = (
                    task_specs.task_spec_digest(task.raw)
                    if current_spec is None
                    else str(current_spec["spec_sha256"])
                )
                observed_state = overlays.get(task.id, task.state)
                if observed_revision != mutation_contract["expected_task_revision"]:
                    raise legacy.StateError(
                        "coordinated claim stale TaskSpec revision CAS: "
                        f"expected {mutation_contract['expected_task_revision']!r}, "
                        f"current {observed_revision!r}"
                    )
                if (
                    observed_spec_sha256
                    != mutation_contract["expected_task_spec_sha256"]
                ):
                    raise legacy.StateError(
                        "coordinated claim stale TaskSpec digest CAS"
                    )
                if observed_state != mutation_contract["expected_task_state"]:
                    raise legacy.StateError(
                        "coordinated claim stale prior-state CAS: "
                        f"expected {mutation_contract['expected_task_state']!r}, "
                        f"current {observed_state!r}"
                    )
                if attempt != mutation_contract["attempt"]:
                    raise legacy.StateError(
                        "coordinated claim stale attempt CAS: "
                        f"expected {mutation_contract['attempt']!r}, current {attempt!r}"
                    )
            reasons = self.reasons(
                task,
                set(intent["capabilities"]),
                runs,
                [
                    item for item in reservations
                    if continuation is None
                    or not isinstance(item, OpenPullRequestReservation)
                    or item.run_id != continuation["reservation_id"]
                ],
                overlays,
                initiative_registry=fresh_initiative_registry,
                declared_repo_scopes=declared_repo_scopes,
            )
            review_reason = f"execution is {task.mode}/{task.policy}"
            reasons = [reason for reason in reasons if reason != review_reason]
            if reasons:
                raise legacy.StateError(
                    "coordinated claim eligibility changed: "
                    + legacy.canonical_json({"reasons": reasons})
                )
            if required_keys:
                assert isinstance(lease_binding, dict)
                try:
                    normalized_lease = runtime_refresh.validate_live_lease_binding(
                        intent,
                        lease_binding,
                        resource_db=resource_db,
                        min_remaining_seconds=COORDINATED_CLAIM_MIN_LEASE_SECONDS,
                        required_metadata={
                            "task_id": task.id,
                            "run_id": intent["run_id"],
                            "claim_intent_sha256": intent["intent_sha256"],
                        },
                    )
                except runtime_refresh.RuntimeRefreshError as exc:
                    raise legacy.StateError(
                        f"coordinated claim lease validation failed: {exc.code}"
                    ) from exc
            now = legacy.utc_now()
            connection.execute(
                """
                INSERT INTO workers(worker_id,kind,capabilities_json,heartbeat_at)
                VALUES(?,?,?,?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    kind=excluded.kind,
                    capabilities_json=excluded.capabilities_json,
                    heartbeat_at=excluded.heartbeat_at
                """,
                (
                    intent["worker_id"],
                    intent["kind"],
                    legacy.canonical_json(intent["capabilities"]),
                    now,
                ),
            )
            initiative = fresh_initiative_registry.initiatives[task.initiative]
            envelope = {
                "schema_version": 1,
                "run_id": intent["run_id"],
                "task_id": task.id,
                "worker_id": intent["worker_id"],
                "task_sha256": task.sha256,
                "plan_sha256": current_plan_sha,
                "created_at": now,
                "task": task.raw,
                "claims": [claim.as_dict() for claim in task.claims],
                "plan": initiative.current_plan,
                "baseline_commit": (
                    expected_workspace["baseline_commit"]
                    if isinstance(expected_workspace, dict)
                    else task.execution.get("baseline_commit")
                ),
                "runtime_truth": runtime_truth,
                "claim_intent": intent,
                "lease_binding": normalized_lease,
                "operator_approval": approval_decision,
            }
            coordination_scope = coordination_scope_for_task(task)
            if coordination_scope is not None:
                envelope["coordination_scope"] = coordination_scope
            envelope["rlens_context_policy"] = evaluate_task_rlens_policy(task.raw)
            rlens_context_ref = task_rlens_context_ref(task.raw)
            if isinstance(rlens_context_ref, dict):
                envelope["rlens_context_ref"] = rlens_context_ref
            self.registry.schemas.validate(
                "execution-envelope", envelope, f"run:{intent['run_id']}"
            )
            envelope_json = legacy.canonical_json(envelope)
            envelope_sha = legacy.sha256_json(envelope)
            request_id = f"{intent['run_id']}:dispatch-1"
            if convergence:
                # Full checkout proof was obtained under the owner-bound
                # leases before the write transaction; verify scope and lease
                # lineage again before transferring the persisted ownership.
                if normalized_lease is None or not isinstance(lease_binding, dict):
                    raise legacy.StateError("own PR convergence lease binding unavailable")
                if _task_open_pr_scope_assessment(
                    task, fresh_open_pr_reservations, self.registry, overlays,
                    continuation=continuation, declared_repo_scopes=declared_repo_scopes,
                ) != fresh_open_pr_scope:
                    raise legacy.StateError("open PR scope changed at convergence transfer")
                try:
                    runtime_refresh.validate_live_lease_binding(
                        intent, lease_binding, resource_db=resource_db,
                        min_remaining_seconds=COORDINATED_CLAIM_MIN_LEASE_SECONDS,
                        required_metadata={
                            "task_id": task.id, "run_id": intent["run_id"],
                            "claim_intent_sha256": intent["intent_sha256"],
                        },
                    )
                except runtime_refresh.RuntimeRefreshError as exc:
                    raise legacy.StateError(
                        f"own PR convergence lease validation failed: {exc.code}"
                    ) from exc
            connection.execute(
                """
                INSERT INTO runs(run_id,task_id,worker_id,attempt,state,task_sha256,
                    plan_sha256,envelope_json,envelope_sha256,dispatch_request_id,
                    created_at,updated_at,heartbeat_at)
                VALUES(?,?,?,?,'assigned',?,?,?,?,?,?,?,?)
                """,
                (
                    intent["run_id"],
                    task.id,
                    intent["worker_id"],
                    attempt,
                    task.sha256,
                    current_plan_sha,
                    envelope_json,
                    envelope_sha,
                    request_id,
                    now,
                    now,
                    now,
                ),
            )
            if continuation is not None:
                # The physical worktree is unchanged. Transfer its only live owner in
                # the same transaction as the new run/reservations; retain history.
                prior = continuation["previous_run_id"]
                cursor = connection.execute(
                    "UPDATE workspaces SET state='transferred', detail=?, updated_at=? "
                    "WHERE run_id=? AND state=?",
                    (intent["run_id"], now, prior, continuation["previous_workspace_state"]),
                )
                if cursor.rowcount != 1:
                    raise legacy.StateError("own PR previous workspace ownership changed")
                connection.execute(
                    "UPDATE runs SET workspace_path=?,workspace_branch=? WHERE run_id=?",
                    (expected_workspace["workspace_path"],
                     expected_workspace["workspace_branch"], intent["run_id"]),
                )
                connection.execute(
                    "INSERT INTO workspaces(run_id,repository_path,workspace_path,branch,"
                    "baseline_commit,state,created_at,updated_at) VALUES(?,?,?,?,?,'active',?,?)",
                    (intent["run_id"], expected_workspace["repository"],
                     expected_workspace["workspace_path"], expected_workspace["workspace_branch"],
                     expected_workspace["baseline_commit"], now, now),
                )
            for claim in task.claims:
                connection.execute(
                    "INSERT INTO reservations(run_id,resource_id,mode,amount,created_at) "
                    "VALUES(?,?,?,?,?)",
                    (
                        intent["run_id"],
                        claim.resource,
                        claim.mode,
                        claim.amount,
                        now,
                    ),
                )
            self.store.event(
                connection,
                "run-claimed-coordinated",
                {
                    "task_id": task.id,
                    "intent_sha256": intent["intent_sha256"],
                    "lease_binding_sha256": (
                        normalized_lease.get("lease_binding_sha256") if normalized_lease else None
                    ),
                },
                intent["run_id"],
            )
            row = connection.execute(
                "SELECT * FROM runs WHERE run_id=?", (intent["run_id"],)
            ).fetchone()
            run = self.store.public_run(row)
        try:
            legacy.atomic_write(
                self.store.envelope_path(run["run_id"]),
                json.dumps(envelope, indent=2, ensure_ascii=False) + "\n",
            )
        except Exception as exc:
            fail_run(
                self.store,
                run["run_id"],
                f"coordinated claim envelope materialization failed: {exc}",
                require_unbound=True,
            )
            raise
        return {
            "status": "claimed",
            "run": run,
            "envelope": envelope,
            "envelope_path": str(self.store.envelope_path(run["run_id"])),
            "lease_release": coordinated_lease_release_projection(envelope),
        }

    def checkout_claim_intent(
        self,
        intent: dict[str, Any],
        lease_binding: dict[str, Any] | None,
        *,
        resource_db: Path = runtime_refresh.DEFAULT_GRABOWSKI_RESOURCE_DB,
    ) -> dict[str, Any]:
        claimed = self.commit_claim_intent(intent, lease_binding, resource_db=resource_db)
        if claimed.get("status") != "claimed":
            return claimed
        run_id = claimed["run"]["run_id"]
        expected = intent.get("workspace")
        base_dir = Path(expected["workspace_path"]).parent if isinstance(expected, dict) else None
        try:
            run = create_workspace(self.registry, self.store, run_id, base_dir)
        except Exception as exc:
            with suppress(legacy.StateError):
                fail_run(
                    self.store,
                    run_id,
                    f"coordinated workspace creation failed: {exc}",
                    require_unbound=True,
                )
            raise
        if isinstance(expected, dict) and (
            run.get("workspace_path") != expected.get("workspace_path")
            or run.get("workspace_branch") != expected.get("workspace_branch")
        ):
            fail_run(
                self.store, run_id, "coordinated workspace identity mismatch", require_unbound=True
            )
            raise legacy.StateError("coordinated workspace identity mismatch")
        return {
            **claimed,
            "run": run,
            "handoff": grabowski_handoff(self.registry, self.store, run_id),
        }

    def claim_next(
        self,
        worker_id: str,
        capabilities: tuple[str, ...],
        kind: str = "interactive-agent",
        *,
        reconcile_first: bool = True,
        resource: str | None = None,
    ) -> dict[str, Any]:
        self._validate_resource_filter(resource)
        runtime_truth = self._runtime_execution_truth()
        runtime_stop = self._runtime_execution_stop(
            command="claim-next", runtime_truth=runtime_truth
        )
        if runtime_stop is not None:
            return runtime_stop
        if reconcile_first:
            self.reconcile()
        self.store.register_worker(worker_id, kind, capabilities)
        envelope: dict[str, Any] | None = None
        run: dict[str, Any] | None = None
        with self.store.immediate() as connection:
            current_rows = connection.execute(
                (
                    "SELECT * FROM runs WHERE worker_id=? AND " + _WORKER_ACTIVE_SQL
                    + " ORDER BY created_at"
                ),
                (worker_id,),
            ).fetchall()
            for current in current_rows:
                if resource is None or self._run_matches_resource(current, resource):
                    return {
                        "status": "existing-assignment",
                        "resource": resource,
                        "runtime_truth": runtime_truth,
                        "run": self.store.public_run(current),
                        "envelope": json.loads(current["envelope_json"]),
                    }
            if current_rows and resource is not None:
                raise legacy.StateError(
                    "worker already has an active assignment outside resource filter; "
                    "use a resource-scoped worker id"
                )
            open_pr_reservations = None
            worker = connection.execute(
                "SELECT * FROM workers WHERE worker_id=?", (worker_id,)
            ).fetchone()
            worker_capabilities = set(json.loads(worker["capabilities_json"]))
            runs = self.store.active_runs(connection)
            reservations = self.store.reservations(connection)
            fresh_source_registry = Registry.load(self.source_registry.root)
            fresh_initiative_registry, _ = _state_store_initiative_registry(
                fresh_source_registry, self.store, connection=connection
            )
            overlays = self.store.overlays(
                connection, self.registry, initiative_registry=fresh_initiative_registry,
            )
            rejected: list[dict[str, Any]] = []
            selected: legacy.Task | None = None
            for task in self._ordered_tasks():
                if not self._task_matches_resource(task, resource):
                    continue
                reasons = self.reasons(
                    task,
                    worker_capabilities,
                    runs,
                    reservations,
                    overlays,
                    initiative_registry=fresh_initiative_registry,
                )
                if not reasons and _uses_current_followup_baseline(
                    task, _initial_task_source(connection, task.id)
                ):
                    reasons.append(
                        "current follow-up baseline requires coordinated pickup "
                        "(claim-intent / claim-commit)"
                    )
                if (
                    not reasons
                    and open_pr_reservations is None
                    and self._claim_requires_open_pr_observation(task)
                ):
                    open_pr_reservations = self._open_pr_reservations(strict=True)
                    reservations += open_pr_reservations
                    reasons = self.reasons(
                        task,
                        worker_capabilities,
                        runs,
                        reservations,
                        overlays,
                        initiative_registry=fresh_initiative_registry,
                    )
                if not reasons:
                    selected = task
                    break
                rejected.append({"task_id": task.id, "reasons": reasons})
                if self.registry.queue_policy == "strict" and task.state == "ready":
                    break
            if selected is None:
                raise legacy.NoEligibleTask(legacy.canonical_json({"rejected": rejected}))
            attempt = (
                connection.execute(
                    "SELECT COUNT(*) AS n FROM runs WHERE task_id=?", (selected.id,)
                ).fetchone()["n"]
                + 1
            )
            run_id = (
                "BUR-RUN-"
                + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
                + uuid.uuid4().hex[:10]
            )
            now = legacy.utc_now()
            initiative = fresh_initiative_registry.initiatives[selected.initiative]
            current_plan_sha = plan_sha256(fresh_initiative_registry, selected.initiative)
            baseline = _workspace_baseline_for_task(fresh_initiative_registry, selected)
            envelope = {
                "schema_version": 1,
                "run_id": run_id,
                "task_id": selected.id,
                "worker_id": worker_id,
                "task_sha256": selected.sha256,
                "plan_sha256": current_plan_sha,
                "created_at": now,
                "task": selected.raw,
                "claims": [claim.as_dict() for claim in selected.claims],
                "plan": initiative.current_plan,
                "baseline_commit": baseline,
                "runtime_truth": runtime_truth,
            }
            coordination_scope = coordination_scope_for_task(selected)
            if coordination_scope is not None:
                envelope["coordination_scope"] = coordination_scope
            rlens_context_policy = evaluate_task_rlens_policy(selected.raw)
            envelope["rlens_context_policy"] = rlens_context_policy
            rlens_context_ref = task_rlens_context_ref(selected.raw)
            if isinstance(rlens_context_ref, dict):
                envelope["rlens_context_ref"] = rlens_context_ref
            self.registry.schemas.validate("execution-envelope", envelope, f"run:{run_id}")
            envelope_json = legacy.canonical_json(envelope)
            envelope_sha = legacy.sha256_json(envelope)
            request_id = f"{run_id}:dispatch-1"
            connection.execute(
                """
                INSERT INTO runs(run_id,task_id,worker_id,attempt,state,task_sha256,
                    plan_sha256,envelope_json,envelope_sha256,dispatch_request_id,
                    created_at,updated_at,heartbeat_at)
                VALUES(?,?,?,?,'assigned',?,?,?,?,?,?,?,?)
                """,
                (
                    run_id,
                    selected.id,
                    worker_id,
                    attempt,
                    selected.sha256,
                    current_plan_sha,
                    envelope_json,
                    envelope_sha,
                    request_id,
                    now,
                    now,
                    now,
                ),
            )
            for claim in selected.claims:
                connection.execute(
                    (
                        "INSERT INTO reservations("
                        "run_id,resource_id,mode,amount,created_at"
                        ") VALUES(?,?,?,?,?)"
                    ),
                    (run_id, claim.resource, claim.mode, claim.amount, now),
                )
            self.store.event(connection, "run-claimed", {"task_id": selected.id}, run_id)
            row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            run = self.store.public_run(row)
        assert envelope is not None and run is not None
        legacy.atomic_write(
            self.store.envelope_path(run["run_id"]),
            json.dumps(envelope, indent=2, ensure_ascii=False) + "\n",
        )
        return {
            "status": "claimed",
            "resource": resource,
            "runtime_truth": runtime_truth,
            "run": run,
            "envelope": envelope,
            "envelope_path": str(self.store.envelope_path(run["run_id"])),
        }

    def checkout_next(
        self,
        worker_id: str,
        capabilities: tuple[str, ...],
        kind: str = "interactive-agent",
        base_dir: Path | None = None,
        dispatch: bool = False,
        resource: str | None = None,
        *, resume_dispatch: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        if resume_dispatch is not None:
            if not dispatch or base_dir or resource or capabilities or kind != "interactive-agent":
                raise legacy.StateError("exact dispatch resume cannot select new work")
            rid, expected = resume_dispatch
            run = self.store.run(rid)
            if (not worker_id or run["worker_id"] != worker_id
                    or run["envelope_sha256"] != expected
                    or run["external_system"] != "grabowski-task"):
                raise legacy.StateError("no matching prepared dispatch")
            return self._dispatch_checkout(run, worker_id)
        self._validate_resource_filter(resource)
        runtime_truth = self._runtime_execution_truth()
        runtime_stop = self._runtime_execution_stop(
            command="checkout-next", runtime_truth=runtime_truth
        )
        if runtime_stop is not None:
            return runtime_stop
        reconciliation = self.reconcile()
        claimed = self.claim_next(
            worker_id,
            capabilities,
            kind,
            reconcile_first=False,
            resource=resource,
        )
        if claimed.get("status") == "runtime-drift-blocked":
            return claimed
        run = claimed["run"]
        task = self.registry.tasks[run["task_id"]]
        brief_gate: dict[str, Any] | None = None
        if _requires_agent_brief(task, worker_id, kind, dispatch=dispatch):
            try:
                brief_gate = validate_agent_brief(task, worker_id, kind)
            except legacy.StateError as exc:
                fail_run(
                    self.store, run["run_id"], f"agent brief preflight failed: {exc}",
                    require_unbound=True,
                )
                raise
        repository_approval: dict[str, Any] | None = None
        if any(claim.isolation == "worktree" for claim in task.claims):
            repository_approval = require_approval(
                "repository_mutation",
                explicit_operator_approval(
                    source="checkout-next workspace",
                    approved=True,
                    reviewer=worker_id,
                    reference=run["run_id"],
                    task_id=run["task_id"],
                    scope="repository_mutation",
                ),
                expected_reference=run["run_id"],
                task_id=run["task_id"],
            )
            run = create_workspace(self.registry, self.store, run["run_id"], base_dir)
        handoff = grabowski_handoff(self.registry, self.store, run["run_id"])
        result = {**claimed, "run": run, "handoff": handoff, "reconciliation": reconciliation}
        if repository_approval is not None:
            result["approval"] = {"repository_mutation": repository_approval}
        if brief_gate is not None:
            result["agent_brief"] = {**brief_gate, "status": "valid"}
        if dispatch:
            if task.mode != "grabowski-task":
                dispatch_evidence = explicit_operator_approval(
                    source="cli --dispatch", approved=True, reviewer=worker_id,
                    reference=run["run_id"], task_id=run["task_id"], scope="agent_dispatch",
                )
                result["dispatch"] = {
                    "status": "not-applicable",
                    "mode": task.mode,
                    "approval": require_approval(
                        "agent_dispatch", dispatch_evidence,
                        expected_reference=run["run_id"], task_id=run["task_id"],
                    ),
                }
            else:
                result.update(self._dispatch_checkout(run, worker_id))
        return result

    def _dispatch_checkout(self, run: dict[str, Any], worker_id: str) -> dict[str, Any]:
        from .grabowski_adapter import GrabowskiTaskAdapter

        rid = run["run_id"]
        handoff = grabowski_handoff(self.registry, self.store, rid)
        adapter = self.adapters.get("grabowski-task")
        guarded = type(adapter) is GrabowskiTaskAdapter and adapter.registration_supported(handoff)

        if guarded:
            # claim_next may return a public row without reservations. Freeze
            # the full assignment before the adapter takes its first snapshot.
            original = self.store.run(rid)
            supplied = {"reservations": original["reservations"], **run}
            if self.store._dispatch_binding(supplied) != self.store._dispatch_binding(original):
                raise legacy.StateError("checkout assignment changed")

        def validate() -> None:
            # Read the committed pre-state on a separate connection. No Git,
            # external adapter or write is allowed inside the preparation.
            from .read_only_state import ReadOnlyStateStore

            current = ReadOnlyStateStore(self.store.path).run(rid)
            if (current["worker_id"] != worker_id or current["external_id"] is not None
                    or current["error"] is not None
                    or self.store._dispatch_binding(current)
                    != self.store._dispatch_binding(original)):
                raise legacy.StateError("checkout assignment changed")

        def verify(external_id: str, actual: dict[str, Any]) -> None:
            if actual != handoff or adapter.recover(handoff["request_id"]) != external_id:
                raise legacy.StateError("checkout receipt changed")

        return self.dispatch_run(
            rid, worker_id=worker_id, expected_envelope_sha256=run["envelope_sha256"],
            approval=explicit_operator_approval(
                source="cli --dispatch", approved=True, reviewer=worker_id,
                reference=rid, task_id=run["task_id"], scope="agent_dispatch",
            ),
            validate_prepared=validate if guarded else None,
            verify_receipt=verify if guarded else None,
            recover_unstarted=guarded, _checkout=True,
        )

    def dispatch_run(
        self, run_id: str, *, worker_id: str, expected_envelope_sha256: str,
        approval: ApprovalEvidence, validate_prepared: Callable[[], None] | None = None,
        verify_receipt: Callable[[str, dict[str, Any]], None] | None = None,
        recover_unstarted: bool = False, _checkout: bool = False,
    ) -> dict[str, Any]:
        """Deliver this assignment only. Never select or claim another task.

        validate_prepared must be local and read-only. Initial preparation calls
        it after UPDATE inside BEGIN IMMEDIATE. External WAL readers see the
        committed pre-state. Recovery calls it against committed dispatching.
        A failure rolls back the intent. Recovery normally reads receipts only.
        Opt-in local recovery additionally requires an identical task-store revision
        and frozen handoff under Grabowski's native registration lock.
        """
        run = self.store.run(run_id)
        if (run["state"] not in legacy.ACTIVE_STATES or not worker_id
                or run["worker_id"] != worker_id
                or run["envelope_sha256"] != expected_envelope_sha256):
            raise legacy.StateError("dispatch assignment changed")
        approved = require_approval(
            "agent_dispatch", approval, expected_reference=run_id, task_id=run["task_id"],
        )
        handoff = grabowski_handoff(self.registry, self.store, run_id)
        system = "grabowski-task"
        if (handoff["mode"] != system or handoff["envelope_sha256"] != expected_envelope_sha256
                or run["external_system"] not in (None, system)):
            raise legacy.StateError("dispatch handoff changed")
        adapter = self.adapters.get(system)
        if adapter is None:
            reason = self.adapters.unavailable_reason(system)
            suffix = f": {reason}" if reason else ""
            raise legacy.StateError(f"grabowski-task adapter is unavailable{suffix}")
        request = handoff["request_id"]
        if run.get("external_id"):
            external_id = run["external_id"]
            status = "existing"
        else:
            pending = run["external_system"] == system
            external_id = None
            if pending:
                if run["external_state"] not in {"dispatching", "dispatch-uncertain"}:
                    raise legacy.StateError("unexpected external state; reconcile only")
                try:
                    found = adapter.recover(request)
                    if found is not None:
                        external_id = _dispatch_id(found)
                except _DISPATCH_ERRORS as exc:
                    raise legacy.StateError("dispatch binding missing; reconcile only") from exc
                if external_id is None and (
                    recover_unstarted is not True or run["external_state"] != "dispatching"
                ):
                    raise legacy.StateError("dispatch binding missing; reconcile only")
            status = "recovered"
            if external_id is None:
                if (self.enforce_runtime_gate
                        and self._runtime_execution_truth()["execution_blocked"]):
                    raise legacy.StateError("runtime drift blocks dispatch")
                # Receipt recovery must still work after loss of the checkout.
                # Only a new send needs the frozen task's actual worktree.
                envelope = _claim_bound_envelope(self.store, run_id, expected_envelope_sha256)
                task = _task_from_authoritative_spec(envelope["task"], run["task_sha256"])
                if _task_uses_worktree_workspace(task):
                    path = run["workspace_path"]
                    if not path or handoff["cwd"] != path or not run["workspace_branch"]:
                        raise legacy.StateError("isolated workspace not prepared")
                    workspace = Path(path)
                    repo = Path(task.execution["working_repository"]).expanduser().resolve()
                    if (workspace.name != run_id or workspace.resolve() != workspace
                            or not workspace.is_dir() or workspace == repo
                            or workspace not in _worktree_paths(repo)
                            or _git(workspace, "branch", "--show-current").stdout.strip()
                            != run["workspace_branch"]):
                        raise legacy.StateError("isolated workspace binding changed")
                from .grabowski_adapter import ExistingRegistration, GrabowskiTaskAdapter

                window = nullcontext()
                if recover_unstarted is True:
                    if (type(adapter) is not GrabowskiTaskAdapter or validate_prepared is None
                            or verify_receipt is None):
                        raise legacy.StateError("guarded native registration required")
                    window = adapter.registration_window(handoff)
                with window as registration:
                    if isinstance(registration, ExistingRegistration):
                        # Another sender registered while we waited. Verify and
                        # bind outside the task lock without preparing or sending.
                        external_id = _dispatch_id(registration.task_id)
                    else:
                        digest = None
                        if registration:
                            # An ordinary checkout must never inherit the right to
                            # replay a caller with different validation (e.g. Penny).
                            digest = hashlib.sha256(json.dumps([
                                "checkout-next" if _checkout else "guarded-caller",
                                worker_id, run["attempt"], registration,
                            ], separators=(",", ":")).encode()).hexdigest()
                        if pending:
                            if not digest or validate_prepared is None:
                                raise legacy.StateError("registration proof missing")
                            self.store.require_unsent_dispatch(run, digest)
                            validate_prepared()
                        else:
                            self.store.prepare_dispatch(
                                run_id, system, handoff=handoff,
                                validate_prepared=validate_prepared,
                                expected_assignment=run,
                                registration_sha256=digest,
                            )
                        external_id = self._send_prepared(
                            adapter, run_id, handoff, registration=registration,
                        )
                        status = "started"
        if verify_receipt is not None:
            verify_receipt(external_id, handoff)
        if status != "existing":
            run = self.store.bind(run_id, system, external_id, request_id=request)
        return {
            "run": run,
            "dispatch": {"status": status, "system": system, "external_id": external_id,
                         "approval": approved},
        }

    def _send_prepared(
        self, adapter: Any, run_id: str, handoff: dict[str, Any], *, registration: str | None,
    ) -> str:
        request = handoff["request_id"]
        try:
            if registration:
                external_id = _dispatch_id(adapter.dispatch(handoff, registration=registration))
            else:
                external_id = _dispatch_id(adapter.dispatch(handoff))
        except _DISPATCH_ERRORS as exc:
            try:
                external_id = _dispatch_id(adapter.recover(request))
            except _DISPATCH_ERRORS as recovery:
                reason = f"dispatch: {type(exc).__name__}, recovery: {type(recovery).__name__}"
                current = self.store.mark_dispatch_uncertain(run_id, reason)
                external_id = current["external_id"]
                if not external_id:
                    raise legacy.StateError(
                        f"external dispatch is uncertain ({reason}); reconcile only"
                    ) from recovery
        return external_id

    def apply_active_scope(
        self, run_id: str, *, prior_snapshots: list[dict[str, Any]], **kwargs: Any,
    ) -> dict[str, Any]:
        """Accept only a live successor whose intent commits to the original preview."""
        if not isinstance(prior_snapshots, list) or not prior_snapshots:
            raise legacy.StateError("active scope requires the recorded parent snapshots")
        return self._resume_or_preview_scope(
            run_id, active_scope=True, prior_snapshots=prior_snapshots, **kwargs,
        )

    def prepare_active_scope(
        self, run_id: str, *, preview_sha256: str, **kwargs: Any,
    ) -> dict[str, Any]:
        """Derive the proposal for the Grabowski journal. No lease or StateStore write."""
        with _runtime_closeout_resource_write_barrier(kwargs["resource_db"], run_id=run_id):
            proof = self.preview_active_scope(run_id, **kwargs)
            if proof.get("preview_sha256") != preview_sha256:
                raise legacy.StateError("active scope preview changed")
            parent = proof["active_preimage"]
            with self.store.connect() as connection:
                row = connection.execute(
                    "SELECT * FROM runs WHERE run_id=?", (run_id,),
                ).fetchone()
                if (
                    row is None or row["updated_at"] != parent["previous_updated_at"]
                    or row["envelope_sha256"] != parent["previous_envelope_sha256"]
                ):
                    raise legacy.StateError("active scope assignment changed")
                registry, _, _ = _authoritative_task_registry_from_connection(
                    self.source_registry, connection,
                )
                task = registry.tasks[row["task_id"]]
                envelope = json.loads(row["envelope_json"])
                original = envelope["claim_intent"]
                live = _active_scope_preimage(
                    connection, row, envelope, task, kwargs["resource_db"],
                )
                if task.sha256 != parent["task_sha256"] or any(
                    parent.get(k) != value for k, value in live.items()
                ):
                    raise legacy.StateError("active scope proposal changed")
                return _active_scope_proposal(row, task, original, proof, kwargs["scope_amendment"])

    def preview_active_scope(self, run_id: str, **kwargs: Any) -> dict[str, Any]:
        """Validate a reviewed one-file addition without changing any authority."""
        return self._resume_or_preview_scope(run_id, active_scope=True, **kwargs)

    def resume_orphaned_run(self, run_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._resume_or_preview_scope(run_id, active_scope=False, **kwargs)

    def _resume_or_preview_scope(
        self,
        run_id: str,
        *,
        active_scope: bool,
        prior_snapshots: list[dict[str, Any]] | None = None,
        worker_id: str,
        expected_updated_at: str,
        expected_task_sha256: str,
        expected_plan_sha256: str,
        expected_envelope_sha256: str,
        resource_db: Path = runtime_refresh.DEFAULT_GRABOWSKI_RESOURCE_DB,
        scope_amendment: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resume an orphan, optionally with an explicitly approved scope successor."""
        preview_scope = False
        if scope_amendment is not None:
            if (
                not isinstance(scope_amendment, dict)
                or set(scope_amendment) != {
                    "expected_task_spec_sha256", "expected_workspace_head",
                    "approved", "approval_source", "expected_amendment_sha256",
                }
                or scope_amendment["approved"] is not True
                or not isinstance(scope_amendment["approval_source"], str)
                or not scope_amendment["approval_source"].strip()
            ):
                raise legacy.StateError("scope amendment requires explicit operator approval")
            for key, width in (
                ("expected_task_spec_sha256", 64), ("expected_workspace_head", 40),
                ("expected_amendment_sha256", 64),
            ):
                value = scope_amendment[key]
                if key == "expected_amendment_sha256" and value is None:
                    preview_scope = True
                    continue
                if not isinstance(value, str) or not re.fullmatch(f"[0-9a-f]{{{width}}}", value):
                    raise legacy.StateError(f"scope amendment {key} is invalid")
        if active_scope and (scope_amendment is None or preview_scope != (prior_snapshots is None)):
            raise legacy.StateError("active scope requires a preview request")
        if not run_id or not worker_id:
            raise legacy.StateError("orphan resume requires run and worker identity")
        expected_digests = {
            "task_sha256": expected_task_sha256,
            "plan_sha256": expected_plan_sha256,
            "envelope_sha256": expected_envelope_sha256,
        }
        for label, digest in expected_digests.items():
            if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
                raise legacy.StateError(f"orphan resume {label} is invalid")
        if not expected_updated_at:
            raise legacy.StateError("orphan resume expected_updated_at is required")
        runtime_truth = self._runtime_execution_truth()
        runtime_stop = self._runtime_execution_stop(
            command="orphan-resume", runtime_truth=runtime_truth
        )
        if runtime_stop is not None:
            return runtime_stop

        fresh_open_pr_reservations = self._open_pr_reservations(strict=True)
        def prepare(
            connection: sqlite3.Connection, *, preflight: bool,
            observed: dict[str, Any] | None = None,
        ) -> dict[str, Any] | None:
            row = connection.execute(
                "SELECT * FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if row is None:
                raise legacy.StateError(f"unknown run {run_id}")
            exact_fields = {
                "worker_id": worker_id,
                "updated_at": expected_updated_at,
                **expected_digests,
            }
            drift = {
                field: {"expected": expected, "observed": row[field]}
                for field, expected in exact_fields.items()
                if row[field] != expected
            }
            if drift:
                raise legacy.StateError(
                    "orphan resume run snapshot drift: " + legacy.canonical_json(drift)
                )
            if active_scope:
                if row["state"] != "assigned" or row["error"] is not None:
                    raise legacy.StateError("active scope requires an assigned run")
            elif row["state"] != "orphaned" or row["error"] != ORPHANED_STALE_WORKER_ERROR:
                raise legacy.StateError(
                    "orphan resume is limited to automatically orphaned stale workers"
                )
            if any(
                row[field] is not None
                for field in (
                    "external_system",
                    "external_id",
                    "external_state",
                    "external_observed_at",
                )
            ):
                raise legacy.StateError("orphan resume rejects externally bound runs")
            if not active_scope and connection.execute(
                "SELECT 1 FROM reservations WHERE run_id=? LIMIT 1", (run_id,)
            ).fetchone() is not None:
                raise legacy.StateError("orphan resume requires released run reservations")
            if connection.execute(
                "SELECT 1 FROM runs WHERE worker_id=? AND run_id!=? AND "
                    + _WORKER_ACTIVE_SQL + " LIMIT 1",
                (worker_id, run_id),
            ).fetchone() is not None:
                raise legacy.StateError("orphan resume worker already owns an active run")

            try:
                envelope = json.loads(row["envelope_json"])
            except (TypeError, json.JSONDecodeError) as exc:
                raise legacy.StateError("orphan resume envelope is invalid") from exc
            if not isinstance(envelope, dict):
                raise legacy.StateError("orphan resume envelope must be an object")
            if legacy.sha256_json(envelope) != row["envelope_sha256"]:
                raise legacy.StateError("orphan resume envelope digest mismatch")
            self.registry.schemas.validate("execution-envelope", envelope, f"run:{run_id}:resume")
            for field in ("run_id", "task_id", "worker_id", "task_sha256", "plan_sha256"):
                if envelope.get(field) != row[field]:
                    raise legacy.StateError(f"orphan resume envelope {field} mismatch")
            intent = envelope.get("claim_intent")
            if not isinstance(intent, dict):
                raise legacy.StateError("orphan resume requires a coordinated claim intent")
            if (
                intent.get("run_id") != run_id
                or intent.get("worker_id") != worker_id
                or intent.get("task_id") != row["task_id"]
                or intent.get("task_sha256") != row["task_sha256"]
                or intent.get("plan_sha256") != row["plan_sha256"]
            ):
                raise legacy.StateError("orphan resume claim intent identity mismatch")
            approval = intent.get("operator_approval")
            own_pr = isinstance(approval, dict) and approval.get("own_pr_continuation") is not None
            if scope_amendment is not None and own_pr:
                raise legacy.StateError("scope amendment does not alter own-PR recovery")
            if preflight and not own_pr and scope_amendment is None:
                return None
            if own_pr and not preflight and observed is None:
                raise legacy.StateError("orphan resume own PR preflight missing")

            fresh_source_registry = Registry.load(self.source_registry.root)
            fresh_registry, _, _ = _authoritative_task_registry_from_connection(
                fresh_source_registry, connection
            )
            task = fresh_registry.tasks.get(row["task_id"])
            if task is None or (
                scope_amendment is None and task.sha256 != row["task_sha256"]
            ):
                raise legacy.StateError("orphan resume current TaskSpec differs from run")
            fresh_initiative_registry = fresh_registry
            current_plan_sha = plan_sha256(fresh_initiative_registry, task.initiative)
            if current_plan_sha != row["plan_sha256"]:
                raise legacy.StateError("orphan resume current plan differs from run")

            workspace = intent.get("workspace")
            workspace_row = connection.execute(
                "SELECT * FROM workspaces WHERE run_id=?", (run_id,)
            ).fetchone()
            if isinstance(workspace, dict):
                if row["workspace_path"] is not None or row["workspace_branch"] is not None:
                    if workspace_row is None:
                        raise legacy.StateError("orphan resume workspace record is missing")
                    expected_workspace_record = {
                        "repository_path": workspace.get("repository"),
                        "workspace_path": workspace.get("workspace_path"),
                        "branch": workspace.get("workspace_branch"),
                        "baseline_commit": workspace.get("baseline_commit"),
                    }
                    workspace_drift = {
                        field: {"expected": expected, "observed": workspace_row[field]}
                        for field, expected in expected_workspace_record.items()
                        if workspace_row[field] != expected
                    }
                    if workspace_drift:
                        raise legacy.StateError(
                            "orphan resume workspace record drift: "
                            + legacy.canonical_json(workspace_drift)
                        )
                    if workspace_row["state"] != "active":
                        raise legacy.StateError(
                            "orphan resume requires an active workspace record"
                        )
                    if (
                        row["workspace_path"] != workspace.get("workspace_path")
                        or row["workspace_branch"] != workspace.get("workspace_branch")
                    ):
                        raise legacy.StateError("orphan resume workspace binding drift")
                    workspace_path = Path(str(workspace["workspace_path"]))
                    if not workspace_path.is_dir():
                        raise legacy.StateError("orphan resume workspace is missing")
                    # For the own-PR path the preflight proves this exact physical
                    # checkout under its original leases. Do not repeat Git under
                    # the write lock; the final pass compares persisted lineage.
                    if preflight or not own_pr:
                        observed_root = Path(
                            _git(workspace_path, "rev-parse", "--show-toplevel").stdout.strip()
                        ).resolve()
                        if observed_root != workspace_path.resolve():
                            raise legacy.StateError("orphan resume workspace root changed")
                        observed_branch = _git(
                            workspace_path, "branch", "--show-current"
                        ).stdout.strip()
                        if observed_branch != workspace.get("workspace_branch"):
                            raise legacy.StateError("orphan resume workspace branch changed")
                elif workspace_row is not None:
                    raise legacy.StateError("orphan resume has unexpected workspace record")
            elif row["workspace_path"] is not None or row["workspace_branch"] is not None:
                raise legacy.StateError("orphan resume has unexpected workspace state")
            elif workspace_row is not None:
                raise legacy.StateError("orphan resume has unexpected workspace record")

            exclude = run_id if active_scope else None
            runs = [r for r in self.store.active_runs(connection) if r["run_id"] != exclude]
            reservations = self.store.reservations(
                connection, exclude=exclude,
            ) + fresh_open_pr_reservations
            overlays = self.store.overlays(connection, fresh_registry)
            capabilities = intent.get("capabilities")
            if not isinstance(capabilities, list) or not all(
                isinstance(item, str) and item for item in capabilities
            ):
                raise legacy.StateError("orphan resume claim capabilities are invalid")
            recovery_state = _same_run_own_pr_recovery_state(
                connection, task, fresh_open_pr_reservations, fresh_registry, intent,
                bind_publication=scope_amendment is not None and task.sha256 == row["task_sha256"],
            )
            if preflight:
                recovery = _same_run_own_pr_recovery_observation(task, recovery_state)
            elif observed is not None:
                if recovery_state != observed["recovery_state"]:
                    raise legacy.StateError("orphan resume own PR lineage changed before CAS")
                recovery = observed["recovery"]
            else:
                recovery = None
            continuation = recovery["continuation"] if recovery is not None else None
            eligibility_reservations = [
                reservation for reservation in reservations
                if continuation is None or not isinstance(reservation, OpenPullRequestReservation)
                or reservation.run_id != continuation["reservation_id"]
            ]
            declared_repo_scopes = _uses_declared_repo_scope_projection(intent["operator_approval"])
            reasons = self.reasons(
                task,
                set(capabilities),
                runs,
                eligibility_reservations,
                overlays,
                initiative_registry=fresh_initiative_registry,
                declared_repo_scopes=declared_repo_scopes,
            )
            review_reason = f"execution is {task.mode}/{task.policy}"
            reasons = [reason for reason in reasons if reason != review_reason]
            if reasons:
                raise legacy.StateError(
                    "orphan resume eligibility changed: "
                    + legacy.canonical_json({"reasons": reasons})
                )

            open_pr_scope = _task_open_pr_scope_assessment(
                task, fresh_open_pr_reservations, self.registry, overlays,
                continuation=continuation, declared_repo_scopes=declared_repo_scopes,
            )
            required_keys = sorted(
                _coordinated_grabowski_resource_keys(
                    self.registry.resources, task, open_pr_scope
                ) | _own_pr_continuation_resource_keys(continuation if own_pr else None)
            )
            successor = None
            if scope_amendment is not None:
                successor = _scope_amendment(
                    connection, row, envelope, task, required_keys, open_pr_scope,
                    scope_amendment, resource_db, fresh_registry.resources, prior_snapshots,
                )
                if not active_scope and not preview_scope and (
                    successor["amendment"]["amendment_sha256"]
                    != scope_amendment["expected_amendment_sha256"]
                ):
                    raise legacy.StateError("scope amendment preview changed before resume")
                if active_scope and preview_scope:
                    return {"successor": successor}
                intent = successor["intent"]
            elif required_keys != intent.get("required_resource_keys"):
                raise legacy.StateError("orphan resume resource scope changed")
            normalized_lease: dict[str, Any] | None = None
            if required_keys and not preview_scope:
                try:
                    normalized_lease = runtime_refresh.validate_live_lease_binding(
                        intent,
                        {"owner_id": intent.get("lease_owner_id"), "task_id": task.id},
                        resource_db=resource_db,
                        min_remaining_seconds=COORDINATED_CLAIM_MIN_LEASE_SECONDS,
                        required_metadata={
                            "task_id": task.id,
                            "run_id": run_id,
                            "claim_intent_sha256": intent.get("intent_sha256"),
                        },
                    )
                except runtime_refresh.RuntimeRefreshError as exc:
                    raise legacy.StateError(
                        f"orphan resume lease validation failed: {exc.code}"
                    ) from exc

            if (
                successor is not None and not preview_scope
                and successor["amendment"].get("same_scope") is True
                and (
                    normalized_lease is None
                    or any(
                        not successor["amendment"]["orphan_observed_at_unix"]
                        <= item["acquired_at_unix"] <= normalized_lease["observed_at_unix"]
                        for item in normalized_lease["lease_snapshots"]
                    )
                )
            ):
                raise legacy.StateError("scope amendment requires a fresh lease generation")

            if preflight and recovery is not None and _same_run_own_pr_recovery_observation(
                task, recovery_state,
            ) != recovery:
                raise legacy.StateError("orphan resume own PR recovery preimage changed")
            return {
                "row": row, "task": task,
                "recovery_state": recovery_state, "recovery": recovery,
                "normalized_lease": normalized_lease,
                "envelope": envelope,
                "successor": successor,
            }

        # Capture exact persisted lineage and read Git twice without a global
        # StateStore write lock. The initial lease check separates the two
        # observations; the final pass revalidates current lineage, eligibility
        # and lease authority immediately before the short StateStore CAS.
        with self.store.connect() as connection:
            observed = prepare(connection, preflight=True)
        if preview_scope:
            assert observed is not None and observed["successor"] is not None
            if active_scope:
                return {"status": "active-scope-preview", **observed["successor"]}
            return {"status": "scope-amendment-preview", **observed["successor"]}
        barrier = (
            _runtime_closeout_resource_write_barrier(resource_db, run_id=run_id)
            if scope_amendment is not None else nullcontext()
        )
        revised_envelope = None
        with barrier as resource_connection, self.store.immediate() as connection:
            prepared = prepare(connection, preflight=False, observed=observed)
            assert prepared is not None
            row = prepared["row"]
            task = prepared["task"]
            recovery = prepared["recovery"]
            normalized_lease = prepared["normalized_lease"]
            now = legacy.utc_now()
            successor = prepared["successor"]
            current_task_sha = row["task_sha256"]
            current_envelope_sha = row["envelope_sha256"]
            event_amendment = {}
            if successor is not None:
                assert resource_connection is not None and normalized_lease is not None
                # Resuming the same checkout transfers no branch or workspace.
                # Preserve the exact path generation and exclude competing checkout
                # writers under the resource barrier before committing the CAS.
                if recovery is not None:
                    guards = _own_pr_continuation_resource_keys(recovery["continuation"])
                    if any(resource_connection.execute(
                        "SELECT 1 FROM leases WHERE resource_key=? AND expires_at_unix>?",
                        (key, int(datetime.now(timezone.utc).timestamp())),
                    ).fetchone() for key in guards):
                        raise legacy.StateError("orphan resume published PR checkout occupied")
                keys = successor["intent"]["required_resource_keys"]
                live_keys = {
                    item["resource_key"] for item in resource_connection.execute(
                        "SELECT resource_key FROM leases WHERE owner_id=? AND expires_at_unix>?",
                        (
                            successor["intent"]["lease_owner_id"],
                            int(datetime.now(timezone.utc).timestamp()),
                        ),
                    )
                }
                if live_keys != set(keys):
                    raise legacy.StateError("scope amendment live owner scope is not exact")
                revised_envelope = {
                    **prepared["envelope"],
                    "task": task.raw,
                    "task_sha256": task.sha256,
                    "claim_intent": successor["intent"],
                    "lease_binding": normalized_lease,
                    "operator_approval": successor["approval_decision"],
                }
                scope = coordination_scope_for_task(task)
                if scope is not None:
                    revised_envelope["coordination_scope"] = scope
                self.registry.schemas.validate(
                    "execution-envelope", revised_envelope, f"run:{run_id}:scope-amendment"
                )
                current_task_sha = task.sha256
                current_envelope_sha = legacy.sha256_json(revised_envelope)
                event_amendment = {"scope_amendment": {
                    **successor["amendment"],
                    "previous_envelope": prepared["envelope"],
                    "new_envelope_sha256": current_envelope_sha,
                }}
                if active_scope:
                    granted = {
                        item["resource_key"]: item for item in normalized_lease["lease_snapshots"]
                    }
                    if any(
                        granted[item["resource_key"]]["acquired_at_unix"]
                            != item["acquired_at_unix"]
                        or granted[item["resource_key"]]["metadata_sha256"]
                            == item["metadata_sha256"]
                        or granted[item["resource_key"]]["expires_at_unix"]
                            < item["expires_at_unix"]
                        for item in prior_snapshots
                    ):
                        raise legacy.StateError("active scope lease continuity failed")
                    _verify_active_scope_journal(
                        resource_db, run_id, successor, normalized_lease["lease_snapshots"],
                    )
                updated = connection.execute(
                    "UPDATE runs SET state='assigned',error=NULL,heartbeat_at=?,updated_at=?,"
                    "task_sha256=?,envelope_json=?,envelope_sha256=? "
                    "WHERE run_id=? AND state=? AND updated_at=? "
                    "AND envelope_sha256=? AND task_sha256=?",
                    (now, now, current_task_sha, legacy.canonical_json(revised_envelope),
                     current_envelope_sha, run_id, row["state"], expected_updated_at,
                     row["envelope_sha256"], row["task_sha256"]),
                )
            else:
                updated = connection.execute(
                    "UPDATE runs SET state='assigned',error=NULL,heartbeat_at=?,updated_at=? "
                    "WHERE run_id=? AND state='orphaned' AND updated_at=?",
                    (now, now, run_id, expected_updated_at),
                )
            if updated.rowcount != 1:
                raise legacy.StateError("orphan resume CAS failed")
            for claim in (() if active_scope else task.claims):
                connection.execute(
                    "INSERT INTO reservations(run_id,resource_id,mode,amount,created_at) "
                    "VALUES(?,?,?,?,?)",
                    (run_id, claim.resource, claim.mode, claim.amount, now),
                )
            connection.execute(
                "UPDATE workers SET heartbeat_at=? WHERE worker_id=?", (now, worker_id)
            )
            self.store.event(
                connection,
                "run-scope-amended" if active_scope else "run-orphan-resumed",
                {
                    "worker_id": worker_id,
                    "task_sha256": current_task_sha,
                    "plan_sha256": row["plan_sha256"],
                    "envelope_sha256": current_envelope_sha,
                    **event_amendment,
                    "lease_binding_sha256": (
                        normalized_lease.get("lease_binding_sha256")
                        if isinstance(normalized_lease, dict)
                        else None
                    ),
                    **({"own_pr_recovery": recovery} if recovery is not None else {}),
                },
                run_id,
            )
            self.store.event(
                connection,
                "run-heartbeat",
                {"source": "active-scope" if active_scope else "orphan-resume", "observed_at": now},
                run_id,
            )

        resumed = self.store.run(run_id)
        if revised_envelope is not None:
            try:
                legacy.atomic_write(
                    self.store.envelope_path(run_id), json.dumps(revised_envelope, indent=2) + "\n",
                )
            except OSError:
                return {
                    "status": "resumed-projection-pending", "run": resumed,
                    "scope_amendment": event_amendment["scope_amendment"],
                    "required_readback": ["current envelope projection"],
                }
        return {
            "status": "scope-amended" if active_scope else "resumed",
            "run": resumed,
            "lease_binding": normalized_lease,
            "preserved": ["run_id", "worker_id", "attempt", "workspace",
                          "envelope" if revised_envelope is None else "historical envelope"],
            **event_amendment,
            "does_not_establish": ["task completion", "merge readiness", "deployment authority"],
        }

    def reconcile(self, stale_after: int = 900) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        orphaned: list[str] = []
        reconstructed: list[str] = []
        recovered: list[str] = []
        refreshed: list[str] = []
        verifying: list[str] = []
        terminal: list[str] = []
        unobserved: list[dict[str, str]] = []
        inspected_run_ids: set[str] = set()
        # No external I/O under BEGIN IMMEDIATE. In particular a dispatch
        # can already hold the native task lock when it needs Bureau.
        def binding(db: sqlite3.Connection, row: sqlite3.Row) -> tuple:
            # Include the private envelope and all reservation columns. Only
            # timestamps advanced by a heartbeat are outside the assignment.
            held = db.execute(
                "SELECT * FROM reservations WHERE run_id=?", (row["run_id"],)
            )
            return self.store._dispatch_binding({
                **dict(row), "reservations": [dict(item) for item in held],
            })

        def successor(db: sqlite3.Connection, row: sqlite3.Row) -> tuple[str | None, str | None]:
            if row["external_system"] != PR_VERIFICATION_SYSTEM:
                return None, None
            try:
                return _pr_head_successor(db, self.store.public_run(row)), None
            except legacy.StateError as exc:
                return None, str(exc)

        with closing(self.store.connect()) as reader, reader:
            reader.execute("BEGIN")
            candidates = [
                (row, binding(reader, row), successor(reader, row))
                for row in self.store.active_runs(reader)
            ]

        for row, expected, previous in candidates:
            rid = row["run_id"]
            inspected_run_ids.add(rid)
            system = row["external_system"]
            external_id = row["external_id"]
            issue = None
            observation = None
            if system == PR_VERIFICATION_SYSTEM:
                publication = None
                head, issue = previous
                if issue is None:
                    try:
                        publication = _observe_bound_run_pr(
                            self.store.public_run(row), successor_head=head,
                        )
                    except (legacy.StateError, OpenPullRequestObservationError) as exc:
                        issue = str(exc)
            elif system:
                adapter = self.adapters.get(system)
                if adapter is None:
                    issue = self.adapters.unavailable_reason(system) or "adapter unavailable"
                else:
                    if not external_id:
                        try:
                            external_id = adapter.recover(row["dispatch_request_id"])
                            if external_id is not None:
                                _dispatch_id(external_id)
                            else:
                                issue = "dispatch binding missing"
                        except _DISPATCH_ERRORS as exc:
                            external_id = None
                            issue = f"dispatch recovery failed: {type(exc).__name__}"
                    if issue is None:
                        try:
                            observation = adapter.observe(external_id)
                        except Exception as exc:
                            issue = f"external observation failed: {exc}"

            with self.store.immediate() as connection:
                current = connection.execute(
                    "SELECT * FROM runs WHERE run_id=?", (rid,)
                ).fetchone()
                if (current is None or binding(connection, current) != expected
                        or successor(connection, current) != previous):
                    unobserved.append({
                        "run_id": rid, "system": system or "",
                        "reason": "assignment changed during reconciliation",
                    })
                    continue
                # In particular, never orphan a freshly heartbeating worker
                # using the timestamp from the earlier read transaction.
                row = current
                path = self.store.envelope_path(row["run_id"])
                if not path.exists():
                    legacy.atomic_write(
                        path,
                        json.dumps(json.loads(row["envelope_json"]), indent=2) + "\n",
                    )
                    reconstructed.append(row["run_id"])

                age = (now - legacy.parse_time(row["heartbeat_at"])).total_seconds()
                if not row["external_system"]:
                    if age <= stale_after:
                        continue
                    connection.execute(
                        "UPDATE runs SET state='orphaned',error=?,updated_at=? WHERE run_id=?",
                        (ORPHANED_STALE_WORKER_ERROR, legacy.utc_now(), row["run_id"]),
                    )
                    connection.execute("DELETE FROM reservations WHERE run_id=?", (row["run_id"],))
                    self.store.event(connection, "run-orphaned", {}, row["run_id"])
                    orphaned.append(row["run_id"])
                    continue

                if row["external_system"] == PR_VERIFICATION_SYSTEM:
                    # PR observation is not external execution. Keep the same
                    # verification run even on a closed/unmerged PR or outage.
                    if issue is not None:
                        unobserved.append({
                            "run_id": row["run_id"],
                            "system": PR_VERIFICATION_SYSTEM,
                            "reason": f"PR verification observation unavailable: {issue}",
                        })
                        if row["external_state"] != "unknown":
                            connection.execute(
                                "UPDATE runs SET external_state='unknown',updated_at=? "
                                "WHERE run_id=?", (legacy.utc_now(), row["run_id"]),
                            )
                            self.store.event(connection, "run-heartbeat", {
                                "source": "pr-verification-observation",
                                "external_state": "unknown",
                            }, row["run_id"])
                        continue
                    external_state = (
                        "succeeded" if publication["publication_state"] == "merged"
                        else "running"
                    )
                    observed_at = legacy.utc_now()
                    connection.execute(
                        "UPDATE runs SET external_state=?,external_observed_at=?,updated_at=? "
                        "WHERE run_id=?",
                        (external_state, observed_at, observed_at, row["run_id"]),
                    )
                    self.store.event(connection, "run-heartbeat", {
                        "source": "pr-verification-observation",
                        "external_state": external_state,
                        "publication": publication,
                    }, row["run_id"])
                    (verifying if external_state == "succeeded" else refreshed).append(
                        row["run_id"]
                    )
                    continue

                if not row["external_id"] and external_id:
                    observed_at = legacy.utc_now()
                    connection.execute(
                        """
                        UPDATE runs SET external_id=?,external_state='running',state='running',
                            external_observed_at=?,heartbeat_at=?,updated_at=? WHERE run_id=?
                        """,
                        (external_id, observed_at, observed_at, observed_at, row["run_id"]),
                    )
                    self.store.event(
                        connection,
                        "dispatch-recovered",
                        {"external_id": external_id},
                        row["run_id"],
                    )
                    recovered.append(row["run_id"])

                if issue is not None or observation is None:
                    unobserved.append({
                        "run_id": rid,
                        "system": system,
                        "reason": issue or "external observation unavailable",
                    })
                    continue

                observed_at = legacy.utc_now()
                if observation.state == "running":
                    connection.execute(
                        """
                        UPDATE runs SET external_state='running',external_observed_at=?,
                            heartbeat_at=?,updated_at=? WHERE run_id=?
                        """,
                        (observed_at, observed_at, observed_at, row["run_id"]),
                    )
                    self.store.event(
                        connection,
                        "run-heartbeat",
                        {
                            "source": "reconcile-external-observation",
                            "external_state": "running",
                            "observed_at": observed_at,
                        },
                        row["run_id"],
                    )
                    refreshed.append(row["run_id"])
                elif observation.state == "succeeded":
                    connection.execute(
                        """
                        UPDATE runs SET state='verifying',external_state='succeeded',
                            external_observed_at=?,heartbeat_at=?,updated_at=? WHERE run_id=?
                        """,
                        (observed_at, observed_at, observed_at, row["run_id"]),
                    )
                    self.store.event(
                        connection,
                        "external-succeeded",
                        {"state": "succeeded"},
                        row["run_id"],
                    )
                    self.store.event(
                        connection,
                        "run-heartbeat",
                        {
                            "source": "reconcile-external-observation",
                            "external_state": "succeeded",
                            "observed_at": observed_at,
                        },
                        row["run_id"],
                    )
                    verifying.append(row["run_id"])
                elif (
                    row["external_system"] in {"grabowski-task", "grabowski-job"}
                    and observation.state in {"interrupted", "missing"}
                ):
                    unobserved.append({
                        "run_id": row["run_id"],
                        "system": row["external_system"],
                        "reason": f"recover original execution: {observation.state}",
                    })
                elif observation.state in {"failed", "cancelled", "interrupted", "missing"}:
                    final = "cancelled" if observation.state == "cancelled" else "failed"
                    connection.execute(
                        """
                        UPDATE runs SET state=?,external_state=?,external_observed_at=?,
                            error=?,updated_at=? WHERE run_id=?
                        """,
                        (
                            final,
                            observation.state,
                            observed_at,
                            legacy.canonical_json(observation.detail),
                            observed_at,
                            row["run_id"],
                        ),
                    )
                    connection.execute("DELETE FROM reservations WHERE run_id=?", (row["run_id"],))
                    self.store.event(
                        connection,
                        "external-terminal",
                        {"state": observation.state},
                        row["run_id"],
                    )
                    terminal.append(row["run_id"])
                else:
                    unobserved.append(
                        {
                            "run_id": row["run_id"],
                            "system": row["external_system"],
                            "reason": "external state unknown",
                        }
                    )
        result = {
            "orphaned": orphaned,
            "reconstructed_envelopes": reconstructed,
            "recovered": recovered,
            "refreshed": refreshed,
            "verifying": verifying,
            "terminal": terminal,
            "unobserved": unobserved,
        }
        from .bound_activity import run_heartbeat_projections

        result["run_heartbeat_projections"] = run_heartbeat_projections(
            self.store, inspected_run_ids
        )
        return result

    def explain_next(
        self, capabilities: set[str], resource: str | None = None
    ) -> dict[str, Any]:
        self._validate_resource_filter(resource)
        frontier = self.frontier(capabilities, resource=resource)
        lifecycle = lifecycle_diagnostics(self.source_registry, self.store)
        eligible = next((item for item in frontier if item["eligible"]), None)
        return {
            "resource": resource,
            "selected": eligible,
            "frontier": frontier,
            "lifecycle": lifecycle,
            "runtime_truth": frontier_runtime_truth(frontier, lifecycle),
        }

    @staticmethod
    def _what_now_soft_reason(reason: str) -> bool:
        return reason in {
            "state is planned",
            "execution is interactive-agent/review-before-effect",
        }

    def _what_now_task_card(
        self,
        item: dict[str, Any],
        capabilities: set[str],
        *,
        runtime_execution_blocked: bool = False,
    ) -> dict[str, Any]:
        task = self.registry.tasks[item["task_id"]]
        initiative = self.registry.initiatives[task.initiative]
        position = self.registry.positions.get(task.id)
        if position is None:
            lane = None
            queue_index = None
            lane_order = len(legacy.LANE_ORDER)
        else:
            lane_order, queue_index = position
            lane = item.get("queue_lane")
        dependency_states = {
            task_id: self.registry.tasks[task_id].state for task_id in task.depends_on
        }
        missing_capabilities = sorted(set(task.capabilities) - capabilities)
        soft_reasons = [
            reason for reason in item["reasons"] if self._what_now_soft_reason(reason)
        ]
        blocker_reasons = [
            reason
            for reason in item["reasons"]
            if not self._what_now_soft_reason(reason)
        ]
        claim_reasons = item.get("claim_reasons", item["reasons"])
        claim_blocker_reasons = [
            reason
            for reason in claim_reasons
            if not self._what_now_soft_reason(reason)
        ]
        review_reason = f"execution is {task.mode}/{task.policy}"
        claim_eligible_with_approval = (
            item["effective_state"] == "ready"
            and task.mode == "interactive-agent"
            and task.policy == "review-before-effect"
            and set(claim_reasons) == {review_reason}
            and not runtime_execution_blocked
        )
        cross_repository_reasons = item.get("cross_repository_reasons", [])
        if not blocker_reasons and cross_repository_reasons:
            blocker_reasons = ["task has blockers outside selected repository"]
        what_now_eligible = not blocker_reasons
        return {
            "task_id": task.id,
            "title": task.title,
            "rank_key": {
                "lane_order": lane_order,
                "queue_index": queue_index,
                "task_rank": task.rank,
                "task_id": task.id,
            },
            "priority": {"lane": task.lane, "rank": task.rank},
            "queue_lane": lane,
            "effective_state": item["effective_state"],
            "initiative": {
                "id": task.initiative,
                "state": initiative.state,
                "commitment": initiative.commitment,
            },
            "execution": {
                "mode": task.mode,
                "policy": task.policy,
            },
            "dependencies": dependency_states,
            "missing_capabilities": missing_capabilities,
            "claims": [claim.as_dict() for claim in task.claims],
            "claim_resources": item["claim_resources"],
            "blocking_child_task_ids": item["blocking_child_task_ids"],
            "eligible": what_now_eligible,
            "claim_eligible": item["eligible"],
            "claim_eligible_with_approval": claim_eligible_with_approval,
            "resource_eligible": item.get("resource_eligible", what_now_eligible),
            "soft_reasons": soft_reasons,
            "blocker_reasons": blocker_reasons,
            "claim_blocker_reasons": claim_blocker_reasons,
            "cross_repository_reasons": cross_repository_reasons,
            "reasons": item["reasons"],
            "approval_contract": item.get("approval_contract"),
        }

    def what_now(
        self,
        capabilities: set[str],
        *,
        resource: str | None = None,
        limit: int = 5,
        compact: bool = False,
    ) -> dict[str, Any]:
        """Return a compact, read-only answer to what should happen next.

        The result is derived only from registry state, durable Bureau runtime
        state and configured observations. It deliberately does not consult chat
        memory or informal plans.
        """
        self._validate_resource_filter(resource)
        open_pr_unobserved = self._advisory_open_pr_unknown()
        bounded_advisory = compact and open_pr_unobserved
        frontier = self.frontier(
            capabilities, resource=resource, advisory=open_pr_unobserved,
            operational_only=compact,
        )
        # Advisory never authorizes a claim, so expensive live lifecycle and
        # runtime drift checks can remain UNKNOWN. Claim paths still check them.
        lifecycle = (
            None if bounded_advisory
            else lifecycle_diagnostics(self.source_registry, self.store)
        )
        runtime_truth = frontier_runtime_truth(frontier, lifecycle or [])
        if bounded_advisory:
            runtime_truth["lifecycle_mismatch"] = None
            runtime_truth["health_blocks_normal_claim"] = None
            runtime_truth["repair_task_required"] = None
            runtime_truth["repair_task_candidate_count"] = None
            runtime_truth["repair_task_candidates"] = None
            runtime_truth["repair_recommendations"] = None
            runtime_truth["lifecycle_observed"] = False
        runtime_execution_truth = (
            self._runtime_execution_truth()
            if self.enforce_runtime_gate and not bounded_advisory
            else None
        )
        runtime_execution_blocked = bounded_advisory or bool(
            runtime_execution_truth is not None
            and runtime_execution_truth.get("execution_blocked") is True
        )
        cards = [
            self._what_now_task_card(
                item,
                capabilities,
                runtime_execution_blocked=runtime_execution_blocked,
            )
            for item in frontier
        ]
        ranked_eligible = [item for item in cards if item["eligible"]]
        blocked = [item for item in cards if not item["eligible"]]
        # A quick advisory may suggest work, but never verifies PR scope,
        # execution health or claim eligibility. Preserve the hard blockers
        # and all claim flags on these explicitly provisional candidates.
        advisory_candidates: list[dict[str, Any]] = []
        if bounded_advisory:
            for card in blocked:
                if card["effective_state"] not in {"ready", "planned"}:
                    continue
                reasons = card["blocker_reasons"]
                unobserved_pr = [
                    reason for reason in reasons
                    if reason.startswith("repo write blocked by open PR guard failure: ")
                    and "open PR state unobserved in bounded advisory" in reason
                ]
                if not unobserved_pr or any(
                    reason not in unobserved_pr
                    and not reason.startswith("missing capabilities: ")
                    for reason in reasons
                ):
                    continue
                advisory_candidates.append({
                    **card,
                    "advisory_only": True,
                    "advisory_uncertainty": [
                        "open_pr_scope", "lifecycle", "runtime_execution",
                    ],
                    "eligible": False,
                    "claim_eligible": False,
                    "claim_eligible_with_approval": False,
                })
        blocker_counts: dict[str, int] = {}
        for item in blocked:
            for reason in item["blocker_reasons"]:
                blocker_counts[reason] = blocker_counts.get(reason, 0) + 1
        selected = ranked_eligible[0] if ranked_eligible else None
        from .live_register import live_register_context

        live_context = live_register_context(self.store, repo=resource, limit=50)
        result = {
            "schema_version": 1,
            "resource": resource,
            "capabilities": sorted(capabilities),
            "open_pr_observation": {
                "status": "unobserved" if open_pr_unobserved else "provider_consulted",
                "mode": "offline_fail_closed" if open_pr_unobserved else "provider",
                "does_not_establish": ["live PR nonconflict", "claim authority"],
            },
            "selected": selected,
            "selected_advisory": advisory_candidates[0] if advisory_candidates else None,
            "advisory_candidates": advisory_candidates[: max(limit, 0)],
            "advisory_candidate_count": len(advisory_candidates),
            "advisory_contract": {
                "status": "provisional" if bounded_advisory else "not_applicable",
                "does_not_establish": [
                    "PR nonconflict", "claim eligibility", "runtime health",
                ],
            },
            "ranked_eligible": ranked_eligible[: max(limit, 0)],
            "blocked": blocked[: max(limit, 0)],
            "live_register": live_context,
            "blocker_summary": {
                "total_blocked": len(blocked),
                "reason_counts": dict(sorted(blocker_counts.items())),
            },
            "runtime_truth": runtime_truth,
            "lifecycle": lifecycle,
            "ranking_contract": {
                "source": (
                    "registry truth plus Bureau runtime state plus "
                    "live-register operational context"
                ),
                "order": ["queue lane", "queue index", "task priority rank", "task id"],
                "eligibility_inputs": [
                    "registry state",
                    "initiative state and commitment",
                    "execution mode and policy",
                    (
                        "planned review-before-effect tasks are eligible for "
                        "operator attention but not claimable"
                    ),
                    "required capabilities",
                    "dependency states",
                    "explicit parent-child claim gate and effective child states",
                    "active runs and reservations",
                    "resource claim conflicts",
                    "open PR claim guard",
                    "rlens policy",
                ],
                "does_not_use": ["raw chat memory", "informal plans outside live-register"],
            },
            "does_not_establish": [
                "claim authority",
                "workspace creation",
                "dispatch authority",
                "merge readiness",
            ],
        }
        return (
            _compact_what_now_result(result, blocked_limit=max(limit, 1))
            if compact
            else result
        )

    def repo_balls(self, capabilities: set[str]) -> dict[str, Any]:
        open_pr_reservations = self._open_pr_reservations(strict=False)
        lifecycle = lifecycle_diagnostics(self.source_registry, self.store)
        with self.store.connect() as connection:
            run_rows = self.store.active_runs(connection)
            reservations = self.store.reservations(connection) + open_pr_reservations
            overlays = self.store.overlays(connection, self.registry)
        frontier = self._frontier_from_state(
            capabilities,
            resource=None,
            runs=run_rows,
            reservations=reservations,
            overlays=overlays,
        )
        claim_reasons_by_task = {
            item["task_id"]: item["claim_reasons"] for item in frontier
        }
        runs = [dict(row) for row in run_rows]
        repo_balls: dict[str, dict[str, Any]] = {}
        from .live_register import live_register_repo_context

        for repo in self._repository_resources():
            live_context = live_register_repo_context(self.store, repo.id)
            repo_frontier = self._frontier_from_state(
                capabilities,
                resource=repo.id,
                runs=run_rows,
                reservations=reservations,
                overlays=overlays,
                claim_reasons_by_task=claim_reasons_by_task,
            )
            active_runs = []
            for row in runs:
                task = self.registry.tasks.get(row["task_id"])
                if task is None or not self._task_matches_resource(task, repo.id):
                    continue
                active_runs.append(
                    {
                        "run_id": row["run_id"],
                        "task_id": row["task_id"],
                        "worker_id": row["worker_id"],
                        "state": row["state"],
                        "created_at": row["created_at"],
                        "heartbeat_at": row["heartbeat_at"],
                    }
                )
            lanes = {
                lane: [
                    {
                        "task_id": item["task_id"],
                        "title": item["title"],
                        "eligible": item["eligible"],
                        "resource_eligible": item["resource_eligible"],
                        "effective_state": item["effective_state"],
                        "blocking_child_task_ids": item[
                            "blocking_child_task_ids"
                        ],
                        "reasons": item["reasons"],
                        "claim_reasons": item["claim_reasons"],
                        "cross_repository_reasons": item[
                            "cross_repository_reasons"
                        ],
                    }
                    for item in repo_frontier
                    if item["queue_lane"] == lane
                ]
                for lane in legacy.LANE_ORDER
            }
            selected = next((item for item in repo_frontier if item["eligible"]), None)
            repo_findings: list[dict[str, Any]] = []
            if len(active_runs) > 1:
                status = "ambiguous"
                current_ball = {
                    "kind": "ambiguous_active_runs",
                    "run_ids": sorted(row["run_id"] for row in active_runs),
                    "task_ids": sorted(row["task_id"] for row in active_runs),
                }
                repo_findings.append(
                    {
                        "severity": "blocker",
                        "code": "multiple-active-balls-for-repository",
                        "message": "more than one active run overlaps this repository",
                        "run_ids": current_ball["run_ids"],
                        "task_ids": current_ball["task_ids"],
                    }
                )
            elif active_runs:
                status = "active"
                current_ball = {"kind": "active_run", **active_runs[0]}
            elif selected is not None:
                status = "ready"
                current_ball = {
                    "kind": "eligible_task",
                    "task_id": selected["task_id"],
                    "title": selected["title"],
                    "queue_lane": selected["queue_lane"],
                }
            elif lanes["now"]:
                status = "blocked"
                current_ball = {"kind": "queued_now", **lanes["now"][0]}
            elif lanes["next"]:
                status = "planned"
                current_ball = {"kind": "queued_next", **lanes["next"][0]}
            elif lanes["later"]:
                status = "backlog"
                current_ball = {"kind": "queued_later", **lanes["later"][0]}
            else:
                status = "empty"
                current_ball = None
            repo_balls[repo.id] = {
                "resource": repo.id,
                "status": status,
                "current_ball": current_ball,
                "active_runs": active_runs,
                "selected": selected,
                "findings": repo_findings,
                "lanes": lanes,
                "frontier_count": len(repo_frontier),
                "live_register": live_context,
            }
        summary = {
            "repositories": len(repo_balls),
            "active": sum(1 for item in repo_balls.values() if item["status"] == "active"),
            "ambiguous": sum(1 for item in repo_balls.values() if item["status"] == "ambiguous"),
            "ready": sum(1 for item in repo_balls.values() if item["status"] == "ready"),
            "planned": sum(1 for item in repo_balls.values() if item["status"] == "planned"),
            "backlog": sum(1 for item in repo_balls.values() if item["status"] == "backlog"),
            "empty": sum(1 for item in repo_balls.values() if item["status"] == "empty"),
        }
        live_summary = {
            repo_id: ball["live_register"]["counts"]
            for repo_id, ball in repo_balls.items()
            if any(ball["live_register"]["counts"].values())
        }
        return {
            "schema_version": 1,
            "read_only": True,
            "scope": "repository",
            "capabilities": sorted(capabilities),
            "summary": {**summary, "live_register_repositories": len(live_summary)},
            "repo_balls": repo_balls,
            "live_register_summary": live_summary,
            "lifecycle": lifecycle,
            "runtime_truth": frontier_runtime_truth(frontier, lifecycle),
        }

    def live_conflicts(
        self,
        capabilities: set[str],
        *,
        resource: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        self._validate_resource_filter(resource)
        from .live_register import live_register_conflict_report

        return live_register_conflict_report(
            self.registry,
            self.store,
            repo_ball_report=self.repo_balls(capabilities),
            repo=resource,
            limit=limit,
        )

    def doctor(self, repair: bool = False) -> dict[str, Any]:
        from .lease_contract import registry_bureau_lease_findings
        from .registry_truth import registry_truth_diagnostics

        integrity = self.store.integrity()
        missing_envelopes: list[str] = []
        missing_receipts: list[str] = []
        stale_tasks: list[str] = []
        workspace_findings: list[dict[str, Any]] = []
        queue_findings: list[dict[str, str]] = []
        active_run_ids: list[str] = []
        with self.store.connect() as connection:
            for row in self.store.active_runs(connection):
                active_run_ids.append(row["run_id"])
                path = self.store.envelope_path(row["run_id"])
                if not path.exists():
                    missing_envelopes.append(row["run_id"])
                    if repair:
                        legacy.atomic_write(
                            path,
                            json.dumps(json.loads(row["envelope_json"]), indent=2) + "\n",
                        )
            for row in connection.execute("SELECT run_id,receipt_json FROM receipts"):
                path = self.store.receipt_path(row["run_id"])
                if not path.exists():
                    missing_receipts.append(row["run_id"])
                    if repair:
                        receipt = json.loads(row["receipt_json"])
                        _materialize_receipt(self.store, receipt)
            overlays = self.store.overlays(connection, self.registry)
            stale_tasks = sorted(task for task, state in overlays.items() if state == "stale")
            for row in connection.execute(
                "SELECT w.*,r.state AS run_state FROM workspaces w "
                "LEFT JOIN runs r ON r.run_id=w.run_id "
                "WHERE w.state NOT IN ('removed','transferred')"
            ):
                path = Path(row["workspace_path"])
                finding = None
                try:
                    path.lstat()
                except FileNotFoundError:
                    finding = "workspace path missing"
                except OSError:
                    finding = "workspace path unobservable"
                else:
                    if not path.is_dir():
                        finding = "workspace path is not a directory"
                    elif row["run_state"] is None:
                        finding = "workspace run missing"
                    elif row["state"] == "active" and row["run_state"] in {
                        "succeeded", "failed", "cancelled"
                    }:
                        finding = "terminal run workspace active"
                if finding is not None:
                    workspace_findings.append(
                        {
                            "run_id": row["run_id"],
                            "state": row["state"],
                            "run_state": row["run_state"],
                            "finding": finding,
                        }
                    )
            terminal_queue_states = {"verified", "cancelled", "superseded"}
            allowed_backlog_states = {"planned", "ready"}
            for lane, task_ids in self.registry.queue.items():
                for task_id in task_ids:
                    task = self.registry.tasks.get(task_id)
                    if task is None:
                        queue_findings.append(
                            {
                                "task_id": task_id,
                                "lane": lane,
                                "effective_state": "missing",
                                "issue": "queue-task-missing-from-state-store",
                            }
                        )
                        continue
                    effective = overlays.get(task_id, task.state)
                    if effective in terminal_queue_states:
                        queue_findings.append(
                            {
                                "task_id": task_id,
                                "lane": lane,
                                "effective_state": effective,
                                "issue": "terminal-task-in-queue",
                            }
                        )
                    elif lane == "now" and effective != "ready":
                        queue_findings.append(
                            {
                                "task_id": task_id,
                                "lane": lane,
                                "effective_state": effective,
                                "issue": "now-task-not-ready",
                            }
                        )
                    elif lane != "now" and effective not in allowed_backlog_states:
                        queue_findings.append(
                            {
                                "task_id": task_id,
                                "lane": lane,
                                "effective_state": effective,
                                "issue": "backlog-task-not-actionable",
                            }
                        )
        lifecycle = lifecycle_diagnostics(self.source_registry, self.store)
        lifecycle_findings = [item for item in lifecycle if not item["consistent"]]
        state_root_report = state_root_hygiene(self.store.state_root, self.store.path)
        registry_truth = registry_truth_diagnostics(self.registry.root)
        lease_scope_findings = registry_bureau_lease_findings(self.registry)
        lease_scope_blockers = [
            item for item in lease_scope_findings if item["severity"] == "blocker"
        ]
        if repair:
            missing_envelopes = []
            missing_receipts = []
        from .bound_activity import run_heartbeat_projections

        heartbeat_projections = run_heartbeat_projections(self.store, active_run_ids)
        heartbeat_projection_findings = [
            projection for projection in heartbeat_projections if projection.get("fail_closed")
        ]
        healthy = (
            integrity["integrity"] == "ok"
            and not integrity["foreign_key_errors"]
            and not missing_envelopes
            and not missing_receipts
            and not stale_tasks
            and not workspace_findings
            and not queue_findings
            and not lifecycle_findings
            and state_root_report["healthy"]
            and registry_truth["healthy"]
            and not lease_scope_blockers
            and not heartbeat_projection_findings
        )

        return {
            "healthy": healthy,
            "database": integrity,
            "state_root": str(self.store.state_root),
            "state_root_hygiene": state_root_report,
            "missing_envelopes": missing_envelopes,
            "missing_receipts": missing_receipts,
            "stale_tasks": stale_tasks,
            "workspace_findings": workspace_findings,
            "queue_findings": queue_findings,
            "lifecycle": lifecycle,
            "runtime_truth": doctor_runtime_truth(healthy=healthy, lifecycle=lifecycle),
            "registry_truth": registry_truth,
            "lease_scope_findings": lease_scope_findings,
            "lease_scope_blockers": lease_scope_blockers,
            "run_heartbeat_projections": heartbeat_projections,
            "heartbeat_projection_findings": heartbeat_projection_findings,
            "repaired": repair,
        }


def _validate_evidence(criteria: list[dict[str, Any]], evidence: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    for criterion in criteria:
        key = criterion["id"]
        if key not in evidence or evidence[key] is None:
            missing.append(key)
            continue
        expected = criterion.get("evidence_type")
        if expected and not isinstance(evidence[key], EVIDENCE_TYPES[expected]):
            raise legacy.StateError(f"evidence {key} must have type {expected}")
    return missing


def _require_independent_completion_evidence(criteria: list[dict[str, Any]]) -> None:
    """Keep repository identity evidence from becoming task-completion truth."""
    has_reposkop_ref = any(
        criterion.get("id") == "reposkop_checkout_ref" for criterion in criteria
    )
    has_independent_criterion = any(
        criterion.get("id") != "reposkop_checkout_ref" for criterion in criteria
    )
    if has_reposkop_ref and not has_independent_criterion:
        raise legacy.StateError(
            "reposkop checkout evidence requires independent Bureau acceptance evidence "
            "to complete a run"
        )


def _load_validated_stored_receipt(
    registry: Registry,
    run_id: str,
    receipt_row: Any,
) -> dict[str, Any]:
    """Load an idempotent replay receipt without trusting legacy stored bytes."""
    try:
        receipt = json.loads(receipt_row["receipt_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise legacy.StateError(f"stored receipt for run {run_id} is invalid JSON") from exc
    if not isinstance(receipt, dict):
        raise legacy.StateError(f"stored receipt for run {run_id} must be an object")

    registry.schemas.validate("receipt", receipt, f"receipt:{run_id}:stored")
    if receipt.get("run_id") != run_id:
        raise legacy.StateError(f"stored receipt run_id mismatch for run {run_id}")

    unsigned = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
    observed_sha256 = legacy.sha256_json(unsigned)
    if (
        receipt.get("receipt_sha256") != observed_sha256
        or receipt_row["receipt_sha256"] != observed_sha256
    ):
        raise legacy.StateError(f"stored receipt integrity mismatch for run {run_id}")
    return receipt


def _materialize_receipt(store: StateStore, receipt: dict[str, Any]) -> Path:
    path = store.receipt_path(receipt["run_id"])
    legacy.atomic_write(path, json.dumps(receipt, indent=2, ensure_ascii=False) + "\n")
    return path


def _coordinated_live_lease_status(
    run_state: str,
    intent: dict[str, Any],
    *,
    resource_db: Path,
) -> dict[str, Any]:
    """Preserve the public coordinated-claim lease-status contract."""
    if not intent["required_resource_keys"]:
        return {"status": "not-required"}
    try:
        live = runtime_refresh.validate_live_lease_binding(
            intent,
            {
                "owner_id": intent["lease_owner_id"],
                "task_id": intent["task_id"],
            },
            resource_db=resource_db,
            min_remaining_seconds=30,
            required_metadata={
                "task_id": intent["task_id"],
                "run_id": intent["run_id"],
                "claim_intent_sha256": intent["intent_sha256"],
            },
        )
        return {
            "status": (
                "active-bound"
                if run_state in legacy.ACTIVE_STATES
                else "terminal-release-pending"
            ),
            "binding": live,
        }
    except runtime_refresh.RuntimeRefreshError as exc:
        return {
            "status": (
                "active-binding-drift"
                if run_state in legacy.ACTIVE_STATES
                else "terminal-released-or-expired"
            ),
            "error": exc.as_dict(),
        }


def _historical_pickup_lease_status(
    intent: dict[str, Any],
    *,
    resource_db: Path,
) -> dict[str, Any]:
    """Classify every historical pickup key without changing the public status API."""
    required_resource_keys = intent["required_resource_keys"]
    if not required_resource_keys:
        return {"status": "not-required"}
    minimum_remaining_seconds = 30
    observed_at = datetime.now(timezone.utc)
    binding_identity = {
        "owner_id": intent["lease_owner_id"],
        "task_id": intent["task_id"],
    }
    required_metadata = {
        "task_id": intent["task_id"],
        "run_id": intent["run_id"],
        "claim_intent_sha256": intent["intent_sha256"],
    }

    def validate(candidate_intent: dict[str, Any]) -> dict[str, Any]:
        return runtime_refresh.validate_live_lease_binding(
            candidate_intent,
            binding_identity,
            resource_db=resource_db,
            now=observed_at,
            min_remaining_seconds=minimum_remaining_seconds,
            required_metadata=required_metadata,
        )

    try:
        live = validate(intent)
    except runtime_refresh.RuntimeRefreshError as exc:
        if exc.code not in {
            "lease-resources-missing",
            "lease-owner-mismatch",
            "lease-expired",
        }:
            return {"status": "terminal-binding-drift", "error": exc.as_dict()}
    else:
        return {"status": "terminal-release-pending", "binding": live}

    observed_at_unix = int(observed_at.timestamp())
    released_resources: list[dict[str, Any]] = []
    for resource_key in required_resource_keys:
        scoped_intent = dict(intent)
        scoped_intent["required_resource_keys"] = [resource_key]
        try:
            live = validate(scoped_intent)
        except runtime_refresh.RuntimeRefreshError as exc:
            if exc.code in {"lease-resources-missing", "lease-owner-mismatch"}:
                released_resources.append(
                    {
                        "resource_key": resource_key,
                        "status": "released-or-reassigned",
                        "error": exc.as_dict(),
                    }
                )
                continue
            if exc.code == "lease-expired":
                expires_at_unix = exc.details.get("expires_at_unix")
                if type(expires_at_unix) is int and expires_at_unix <= observed_at_unix:
                    released_resources.append(
                        {
                            "resource_key": resource_key,
                            "status": "expired",
                            "error": exc.as_dict(),
                        }
                    )
                    continue
                return {
                    "status": "terminal-release-pending",
                    "resource_key": resource_key,
                    "error": exc.as_dict(),
                }
            return {
                "status": "terminal-binding-drift",
                "resource_key": resource_key,
                "error": exc.as_dict(),
            }
        return {
            "status": "terminal-release-pending",
            "resource_key": resource_key,
            "binding": live,
        }
    return {
        "status": "terminal-released-or-expired",
        "resources": released_resources,
    }


def _expired_rebind_proven(
    resource_db: Path, run: sqlite3.Row, intent: dict[str, Any], digest: str,
    original: dict[str, Any], current: dict[str, Any], expiry: int,
) -> bool:
    """Only an exact, unbound, single-repo repair can supersede the original."""
    keys = intent["required_resource_keys"]
    if (
        len(keys) != 1 or not keys[0].startswith("repo:")
        or not re.fullmatch(r"[a-f0-9]{64}", digest)
        or not re.fullmatch(r"BUR-RUN-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{10}", run["run_id"])
        or any(current[k] != original[k] for k in (
            "resource_key", "owner_id", "acquired_at_unix", "metadata_sha256",
        ))
        or not (original["expires_at_unix"] <= current["updated_at_unix"]
                < current["expires_at_unix"] <= expiry)
        or current["updated_at_unix"] > legacy.parse_time(run["heartbeat_at"]).timestamp()
    ):
        return False

    journal = resource_db.parent / "bureau-pickup" / "runs" / run["run_id"]
    try:
        proof = _read_pickup_evidence(journal, f"lease-repair-obligation-{digest}.json", None)
    except (OSError, legacy.StateError):
        return False
    return (
        proof.pop("receipt_sha256", None) == digest
        and legacy.sha256_json(proof) == digest
        and proof.get("schema_version") == 1
        and proof.get("kind") == "grabowski_bureau_pickup_lease_reacquire"
        and all(proof.get(k) == run[k] for k in (
            "run_id", "task_id", "worker_id", "task_sha256", "plan_sha256", "envelope_sha256",
        ))
        and proof.get("claim_intent_sha256") == intent["intent_sha256"]
        and proof.get("resource_keys") == keys
        and proof.get("groups") == [{
            "group": keys[0], "method": "same-owner-rebind",
            "reacquired_resource_keys": keys, "resource_keys": keys,
        }]
        and proof.get("external_binding") == {
            "external_id": None, "external_observed_at": None, "external_state": None,
            "external_system": None, "external_unbound": True,
        }
        and proof.get("lease_generation") == [current]
        and proof.get("lease_generation_sha256") == legacy.sha256_json([current])
    )


def _periodic_pickup_expiry_proven(
    intent: dict[str, Any],
    binding: dict[str, Any],
    resource_connection: sqlite3.Connection,
    *,
    resource_db: Path,
    now: datetime,
    activity: str | None = None,
    run: sqlite3.Row | None = None,
) -> bool:
    """Require the original snapshot or its exact journaled, expired rebind."""
    keys = intent["required_resource_keys"]
    owner = intent["lease_owner_id"]
    material = {key: value for key, value in binding.items() if key != "lease_binding_sha256"}
    if (
        not keys
        or binding.get("resource_keys") != keys
        or binding.get("resource_db") != str(resource_db.resolve())
        or binding.get("owner_id") != owner
        or binding.get("task_id") != intent["task_id"]
        or binding.get("lease_binding_sha256") != runtime_refresh.sha256_bytes(
            runtime_refresh.canonical_bytes(material)
        )
    ):
        return False
    snapshots = binding.get("lease_snapshots")
    if not isinstance(snapshots, list) or not all(isinstance(item, dict) for item in snapshots):
        return False
    if [item.get("resource_key") for item in snapshots] != keys:
        return False
    expiry = int(now.timestamp())
    for item in snapshots:
        if (
            item.get("owner_id") != owner
            or type(item.get("expires_at_unix")) is not int
            or item["expires_at_unix"] > expiry
        ):
            return False
        row = resource_connection.execute(
            """SELECT resource_key,owner_id,acquired_at_unix,updated_at_unix,
                      expires_at_unix,metadata_sha256,metadata_json
               FROM leases WHERE resource_key=?""",
            (item["resource_key"],),
        ).fetchone()
        repair = activity is not None and activity.startswith("lease-repair:")
        if row is None:
            if repair:
                return False
            continue
        observed = dict(row)
        metadata_json = observed.pop("metadata_json")
        if legacy.sha256_json(json.loads(metadata_json)) != item["metadata_sha256"]:
            return False
        if repair:
            if run is None or not _expired_rebind_proven(
                resource_db, run, intent, activity.removeprefix("lease-repair:"),
                item, observed, expiry,
            ):
                return False
        elif observed != item:
            return False
    # Reuse established contract validation after exact original snapshots
    # have been checked. Missing keys alone are never evidence of expiry.
    status = _historical_pickup_lease_status(intent, resource_db=resource_db)
    if status.get("status") != "terminal-released-or-expired":
        return False
    # A changed coordination scope is not an expired original assignment.
    return not any(
        row["resource_key"] not in keys for row in resource_connection.execute(
            "SELECT resource_key FROM leases WHERE owner_id=?", (owner,)
        ).fetchall()
    )


def _existing_coordinated_claim_result(
    row: sqlite3.Row,
    intent: dict[str, Any],
    *,
    resource_db: Path,
) -> dict[str, Any]:
    envelope = json.loads(row["envelope_json"])
    stored_intent = envelope.get("claim_intent")
    if (
        not isinstance(stored_intent, dict)
        or stored_intent.get("intent_sha256") != intent["intent_sha256"]
    ):
        raise legacy.StateError("coordinated claim run id collision")
    lease_status = _coordinated_live_lease_status(row["state"], intent, resource_db=resource_db)
    return {
        "status": (
            "existing-assignment" if row["state"] in legacy.ACTIVE_STATES else "existing-terminal"
        ),
        "run": StateStore.public_run(row),
        "envelope": envelope,
        "lease": lease_status,
        "lease_release": coordinated_lease_release_projection(envelope),
        "blocking": lease_status["status"] == "active-binding-drift",
    }


def coordinated_lease_release_projection(
    envelope: dict[str, Any],
) -> dict[str, Any]:
    intent = envelope.get("claim_intent")
    if not isinstance(intent, dict):
        return {"required": False, "reason": "run is not a coordinated claim"}
    return {
        "required": bool(intent.get("required_resource_keys")),
        "owner_id": intent.get("lease_owner_id"),
        "resource_keys": intent.get("required_resource_keys", []),
        "claim_intent_sha256": intent.get("intent_sha256"),
        "release_after": "authoritative Bureau terminal readback",
        "does_not_establish": [
            "automatic lease release",
            "foreign lease release authority",
            "workspace cleanup authority",
        ],
    }


def coordinated_claim_status(
    store: StateStore,
    run_id: str,
    *,
    resource_db: Path = runtime_refresh.DEFAULT_GRABOWSKI_RESOURCE_DB,
) -> dict[str, Any]:
    run = store.run(run_id)
    from .bound_activity import run_heartbeat_projection

    run["heartbeat_projection"] = run_heartbeat_projection(store, run_id)
    envelope = _claim_bound_envelope(store, run_id, run["envelope_sha256"])
    intent = envelope.get("claim_intent")
    binding = envelope.get("lease_binding")
    if not isinstance(intent, dict):
        return {"status": "uncoordinated", "run": run}
    _validate_coordinated_claim_intent(intent)
    release = coordinated_lease_release_projection(envelope)
    if run.get("state") == "verifying" and run.get("external_system") == PR_VERIFICATION_SYSTEM:
        with store.connect() as connection:
            publication = _pr_handoff_publication(connection, run)
            confirmed = _pr_handoff_release_confirmed(connection, run)
        release.update(
            writer_retired=True,
            publication=publication,
            release_after="authoritative Bureau PR writer-retirement readback",
            confirmed=confirmed,
        )
        observed = _historical_pickup_lease_status(intent, resource_db=resource_db)
        if confirmed:
            resource_path = runtime_refresh._validate_resource_database_path(resource_db)
            uri = resource_path.as_uri() + "?mode=ro"
            with sqlite3.connect(uri, uri=True) as resources:
                owner_present = resources.execute(
                    "SELECT 1 FROM leases WHERE owner_id=? LIMIT 1",
                    (intent["lease_owner_id"],),
                ).fetchone() is not None
            lease_status = {
                "status": "pr-handoff-release-drift" if owner_present
                else "pr-handoff-release-confirmed",
                "observed": observed,
            }
        else:
            lease_status = {"status": "pr-handoff-release-pending", "observed": observed}
    else:
        lease_status = _coordinated_live_lease_status(
            run["state"], intent, resource_db=resource_db,
        )
    return {
        "status": "coordinated",
        "run": run,
        "claim_intent_sha256": intent["intent_sha256"],
        "stored_lease_binding": binding,
        "lease": lease_status,
        "release": release,
        "blocking": lease_status["status"] in {
            "active-binding-drift", "pr-handoff-release-drift",
        },
    }


class RunStateConflict(legacy.StateError):
    """A close attempt lost against an authoritative close precondition."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        run_id: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.run_id = run_id
        self.details = details or {}

    def payload(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "kind": "bureau_run_state_conflict",
            "status": "rejected",
            "code": self.code,
            "message": str(self),
            "run_id": self.run_id,
            "effect_applied": False,
            "details": self.details,
            "does_not_establish": [
                "safe_retry_without_readback",
                "task_verification",
                "receipt_validity",
            ],
        }


@dataclass(frozen=True)
class _CloseRevision:
    """One task and plan revision derived from their authoritative sources."""

    task_id: str
    initiative_id: str
    task_sha256: str
    plan_sha256: str
    task_path: str
    initiative_path: str
    task_authority: str = "legacy-git-bootstrap"
    task_spec_revision: int | None = None
    task_spec_sha256: str | None = None

    @property
    def digests(self) -> tuple[str, str]:
        return (self.task_sha256, self.plan_sha256)


def _authoritative_document(
    registry: Registry,
    directory: Path,
    document_id: str,
    kind: str,
    *,
    run_id: str,
) -> tuple[Path, dict[str, Any]]:
    """Resolve exactly one registry document by id, or fail closed.

    The registry is Git-backed, so ``BEGIN IMMEDIATE`` orders SQLite writers but
    never the files. Anything that must not be read from a caller's snapshot is
    read here, from the documents themselves.
    """
    expected = directory / f"{document_id}.json"
    matches: list[tuple[Path, dict[str, Any]]] = []
    invalid_matches: list[str] = []
    for candidate in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        try:
            raw = legacy.read_json(candidate)
        except legacy.ValidationError as exc:
            if candidate == expected:
                invalid_matches.append(f"{candidate}: {exc}")
            continue
        candidate_id = raw.get("id")
        if candidate == expected and candidate_id != document_id:
            invalid_matches.append(
                f"{candidate}: canonical path contains id {candidate_id!r}"
            )
        if not document_id or candidate_id != document_id:
            continue
        try:
            registry.schemas.validate(kind, raw, candidate)
        except DocumentSchemaError as exc:
            invalid_matches.append(f"{candidate}: {exc}")
            continue
        matches.append((candidate, raw))
    if invalid_matches or len(matches) != 1:
        raise RunStateConflict(
            "registry-revision-unavailable",
            f"authoritative {kind} document for {document_id!r} is unavailable or ambiguous",
            run_id=run_id,
            details={
                "document_kind": kind,
                "document_id": document_id,
                "directory": str(directory),
                "matches": len(matches),
                "match_paths": [str(path) for path, _raw in matches],
                "invalid_matches": invalid_matches,
            },
        )
    return matches[0]


def _state_store_task_for_close(
    registry: Registry,
    connection: sqlite3.Connection,
    task_id: str,
    *,
    run_id: str,
) -> tuple[dict[str, Any], int, str] | None:
    """Return the current authoritative TaskSpec, or the legacy-bootstrap sentinel."""
    try:
        current = task_specs.get_current(connection, task_id)
    except task_specs.TaskSpecError as exc:
        raise RunStateConflict(
            "registry-revision-unavailable",
            f"authoritative StateStore TaskSpec for {task_id!r} is unavailable",
            run_id=run_id,
            details={"task_id": task_id, "authority": "bureau-state-store-task-specs"},
        ) from exc
    if current is not None:
        spec = dict(current["spec"])
        canonical_path = registry.root / "registry" / "tasks" / f"{task_id}.json"
        try:
            registry.schemas.validate("task", spec, canonical_path)
        except DocumentSchemaError as exc:
            raise RunStateConflict(
                "registry-revision-unavailable",
                f"authoritative StateStore TaskSpec for {task_id!r} is invalid",
                run_id=run_id,
                details={
                    "task_id": task_id,
                    "authority": "bureau-state-store-task-specs",
                    "task_spec_revision": int(current["revision"]),
                    "task_spec_sha256": str(current["spec_sha256"]),
                },
            ) from exc
        return spec, int(current["revision"]), str(current["spec_sha256"])

    # A non-empty TaskSpec table establishes StateStore authority globally.
    # Missing tasks must not silently fall back to an older Git projection.
    state_store_authoritative = connection.execute(
        "SELECT 1 FROM task_specs LIMIT 1"
    ).fetchone()
    if state_store_authoritative is not None:
        raise RunStateConflict(
            "registry-revision-unavailable",
            f"authoritative StateStore TaskSpec for {task_id!r} is missing",
            run_id=run_id,
            details={"task_id": task_id, "authority": "bureau-state-store-task-specs"},
        )
    return None


def _authoritative_close_revision(
    registry: Registry, task_id: str, *, run_id: str
) -> _CloseRevision:
    """Re-read the task and its initiative plan from the Git-backed registry.

    This remains the bootstrap/legacy helper and its stable private signature is
    intentionally preserved for existing close-CAS instrumentation. StateStore
    TaskSpec authority is selected by ``_close_revision`` instead.
    """
    task_path, task_raw = _authoritative_document(
        registry,
        registry.root / "registry" / "tasks",
        task_id,
        "task",
        run_id=run_id,
    )
    initiative_id = task_raw.get("initiative")
    if not isinstance(initiative_id, str) or not initiative_id:
        raise RunStateConflict(
            "registry-revision-unavailable",
            f"authoritative task document for {task_id!r} names no initiative",
            run_id=run_id,
            details={
                "document_kind": "task",
                "document_id": task_id,
                "task_path": str(task_path),
            },
        )
    initiative_path, initiative_raw = _authoritative_document(
        registry,
        registry.root / "registry" / "initiatives",
        initiative_id,
        "initiative",
        run_id=run_id,
    )
    return _CloseRevision(
        task_id=task_id,
        initiative_id=initiative_id,
        task_sha256=task_revision_sha256(task_raw),
        plan_sha256=legacy.sha256_json(initiative_raw.get("current_plan") or {}),
        task_path=str(task_path),
        initiative_path=str(initiative_path),
    )


def _close_revision(
    registry: Registry,
    connection: sqlite3.Connection,
    task_id: str,
    *,
    run_id: str,
) -> _CloseRevision:
    """Select StateStore task truth when available, else the Git bootstrap path."""
    # Test doubles and legacy non-SQLite stores exercise the historical Git
    # close contract; production StateStore connections are sqlite3.Connection.
    if isinstance(connection, sqlite3.Connection):
        state_store_task = _state_store_task_for_close(
            registry, connection, task_id, run_id=run_id
        )
        if state_store_task is not None:
            task_raw, task_spec_revision, task_spec_sha256 = state_store_task
            initiative_id = task_raw.get("initiative")
            if not isinstance(initiative_id, str) or not initiative_id:
                raise RunStateConflict(
                    "registry-revision-unavailable",
                    f"authoritative StateStore TaskSpec for {task_id!r} names no initiative",
                    run_id=run_id,
                    details={
                        "task_id": task_id,
                        "authority": "bureau-state-store-task-specs",
                        "task_spec_revision": task_spec_revision,
                        "task_spec_sha256": task_spec_sha256,
                    },
                )
            initiative_path, initiative_raw = _authoritative_document(
                registry,
                registry.root / "registry" / "initiatives",
                initiative_id,
                "initiative",
                run_id=run_id,
            )
            return _CloseRevision(
                task_id=task_id,
                initiative_id=initiative_id,
                task_sha256=task_revision_sha256(task_raw),
                plan_sha256=legacy.sha256_json(initiative_raw.get("current_plan") or {}),
                task_path=f"state-store:task-spec:{task_id}@{task_spec_revision}",
                initiative_path=str(initiative_path),
                task_authority="bureau-state-store-task-specs",
                task_spec_revision=task_spec_revision,
                task_spec_sha256=task_spec_sha256,
            )
    return _authoritative_close_revision(registry, task_id, run_id=run_id)


def _runtime_refresh_closeout_evolution_matches(
    connection: sqlite3.Connection,
    task_id: str,
    claimed_task: dict[str, Any],
    *,
    observed_revision: int,
    observed_spec_sha256: str,
) -> bool:
    """Accept only the two canonical TaskSpec receipts written by runtime refresh.

    Runtime refresh binds and consumes its own single-use authority after the
    Bureau run has already frozen the TaskSpec baseline.  Those two mutations
    are operational receipts, not a change to the requested work.  Closeout may
    therefore accept them only when the complete StateStore lineage proves that
    the current TaskSpec is the claimed TaskSpec plus exactly those two receipts.
    Any other revision, field drift, source, idempotency key, or receipt binding
    remains stale baseline.
    """
    if not isinstance(claimed_task, dict) or claimed_task.get("id") != task_id:
        return False
    try:
        _claimed_metadata, claimed_authority, _claimed_state = (
            runtime_refresh._validate_runtime_refresh_authority_contract(
                spec=claimed_task,
                approval_task_id=task_id,
                allow_planned=False,
            )
        )
    except runtime_refresh.RuntimeRefreshError:
        return False
    if (
        claimed_authority.get("target_binding_receipt") is not None
        or claimed_authority.get("consumption") is not None
    ):
        return False

    try:
        current = task_specs.get_current(connection, task_id)
    except task_specs.TaskSpecError:
        return False
    if (
        current is None
        or int(current["revision"]) != observed_revision
        or str(current["spec_sha256"]) != observed_spec_sha256
    ):
        return False
    current_spec = current.get("spec")
    if not isinstance(current_spec, dict):
        return False
    current_metadata = current_spec.get("metadata")
    if not isinstance(current_metadata, dict):
        return False
    current_authority = current_metadata.get("runtime_refresh_authority")
    if not isinstance(current_authority, dict):
        return False
    binding = current_authority.get("target_binding_receipt")
    consumption = current_authority.get("consumption")
    if not isinstance(binding, dict) or not isinstance(consumption, dict):
        return False

    normalized_current = copy.deepcopy(current_spec)
    normalized_authority = normalized_current.get("metadata", {}).get(
        "runtime_refresh_authority"
    )
    if not isinstance(normalized_authority, dict):
        return False
    normalized_authority.pop("target_binding_receipt", None)
    normalized_authority.pop("consumption", None)
    if normalized_current != claimed_task:
        return False

    try:
        binding = runtime_refresh._validated_authority_target_binding(binding)
        consumption = runtime_refresh._validated_authority_consumption(consumption)
    except runtime_refresh.RuntimeRefreshError:
        return False
    baseline_spec_sha256 = task_specs.task_spec_digest(claimed_task)
    authority_revision = binding["authority_revision"]
    if (
        consumption["authority_revision"] != authority_revision
        or observed_revision != authority_revision + 2
        or binding["task_id"] != task_id
        or consumption["task_id"] != task_id
        or binding["authority_spec_sha256"] != baseline_spec_sha256
        or consumption["authority_spec_sha256"] != baseline_spec_sha256
        or consumption["intent_sha256"] != binding["intent_sha256"]
        or consumption["target_sha256"] != binding["target_sha256"]
    ):
        return False
    intent_sha256 = binding["intent_sha256"]
    result_sha256 = consumption["result_sha256"]

    rows = connection.execute(
        "SELECT revision,parent_revision,spec_sha256,spec_json,source "
        "FROM task_spec_revisions WHERE task_id=? AND revision BETWEEN ? AND ? "
        "ORDER BY revision",
        (task_id, authority_revision, observed_revision),
    ).fetchall()
    if len(rows) != 3:
        return False
    baseline_row, binding_row, consumption_row = rows
    if (
        int(baseline_row["revision"]) != authority_revision
        or baseline_row["parent_revision"]
        != (None if authority_revision == 1 else authority_revision - 1)
        or str(baseline_row["spec_sha256"]) != baseline_spec_sha256
        or int(binding_row["revision"]) != authority_revision + 1
        or int(binding_row["parent_revision"]) != authority_revision
        or str(binding_row["source"])
        != "runtime-refresh-authority-target-binding"
        or int(consumption_row["revision"]) != observed_revision
        or int(consumption_row["parent_revision"]) != authority_revision + 1
        or str(consumption_row["source"])
        != "runtime-refresh-authority-consumption"
        or str(consumption_row["spec_sha256"]) != observed_spec_sha256
    ):
        return False
    try:
        binding_spec = json.loads(str(binding_row["spec_json"]))
        consumption_spec = json.loads(str(consumption_row["spec_json"]))
    except json.JSONDecodeError:
        return False
    if (
        not isinstance(binding_spec, dict)
        or not isinstance(consumption_spec, dict)
        or task_specs.task_spec_digest(binding_spec) != str(binding_row["spec_sha256"])
        or task_specs.task_spec_digest(consumption_spec)
        != str(consumption_row["spec_sha256"])
        or consumption_spec != current_spec
    ):
        return False
    binding_spec_authority = binding_spec.get("metadata", {}).get(
        "runtime_refresh_authority"
    )
    if not isinstance(binding_spec_authority, dict):
        return False
    intermediate_binding = binding_spec_authority.get("target_binding_receipt")
    if intermediate_binding != binding or "consumption" in binding_spec_authority:
        return False
    binding_spec_authority = copy.deepcopy(binding_spec_authority)
    binding_spec_authority.pop("target_binding_receipt", None)
    normalized_binding_spec = copy.deepcopy(binding_spec)
    normalized_binding_spec["metadata"]["runtime_refresh_authority"] = binding_spec_authority
    if normalized_binding_spec != claimed_task:
        return False

    expected_mutations = [
        (
            f"runtime-refresh-bind:{task_id}:{intent_sha256}",
            authority_revision,
            str(binding_row["spec_sha256"]),
            authority_revision + 1,
        ),
        (
            f"runtime-refresh-consume:{task_id}:{result_sha256}",
            authority_revision + 1,
            str(consumption_row["spec_sha256"]),
            observed_revision,
        ),
    ]
    mutation_rows = connection.execute(
        "SELECT idempotency_key,expected_revision,requested_sha256,resulting_revision "
        "FROM task_spec_mutations WHERE task_id=? AND resulting_revision>? "
        "AND resulting_revision<=? ORDER BY resulting_revision",
        (task_id, authority_revision, observed_revision),
    ).fetchall()
    if len(mutation_rows) != len(expected_mutations):
        return False
    observed_mutations = [
        (
            str(row["idempotency_key"]),
            None if row["expected_revision"] is None else int(row["expected_revision"]),
            str(row["requested_sha256"]),
            int(row["resulting_revision"]),
        )
        for row in mutation_rows
    ]
    return observed_mutations == expected_mutations


def _repository_identity_rebind_transition_parameters(
    before: dict[str, Any], after: dict[str, Any]
) -> tuple[str, str, str, str] | None:
    """Infer one fully observable canonical repository identity rebind."""
    before_claims = before.get("claims")
    after_claims = after.get("claims")
    if (
        not isinstance(before_claims, list)
        or not isinstance(after_claims, list)
        or len(before_claims) != len(after_claims)
    ):
        return None
    changed_claims: list[tuple[str, str]] = []
    for before_claim, after_claim in zip(before_claims, after_claims, strict=True):
        if before_claim == after_claim:
            continue
        if not isinstance(before_claim, dict) or not isinstance(after_claim, dict):
            return None
        keys = set(before_claim) | set(after_claim)
        changed_fields = {
            key for key in keys if before_claim.get(key) != after_claim.get(key)
        }
        if changed_fields != {"resource"}:
            return None
        old_resource_id = before_claim.get("resource")
        new_resource_id = after_claim.get("resource")
        if (
            not isinstance(old_resource_id, str)
            or not old_resource_id
            or not isinstance(new_resource_id, str)
            or not new_resource_id
            or old_resource_id == new_resource_id
        ):
            return None
        changed_claims.append((old_resource_id, new_resource_id))
    if len(changed_claims) != 1:
        return None

    before_execution = before.get("execution")
    after_execution = after.get("execution")
    if not isinstance(before_execution, dict) or not isinstance(after_execution, dict):
        return None
    old_repository_path = before_execution.get("working_repository")
    new_repository_path = after_execution.get("working_repository")
    if (
        not isinstance(old_repository_path, str)
        or not old_repository_path
        or not isinstance(new_repository_path, str)
        or not new_repository_path
        or old_repository_path == new_repository_path
    ):
        return None
    old_resource_id, new_resource_id = changed_claims[0]
    return old_resource_id, new_resource_id, old_repository_path, new_repository_path


def _repository_identity_rebind_closeout_evolution_matches(
    connection: sqlite3.Connection,
    task_id: str,
    claimed_task: dict[str, Any],
    *,
    observed_revision: int,
    observed_spec_sha256: str,
    rebind_after_event_id: int,
    evidence_out: dict[str, Any] | None = None,
) -> bool:
    """Accept only a complete receipt-bound post-orphan repository rebind chain."""
    if (
        not isinstance(claimed_task, dict)
        or claimed_task.get("id") != task_id
        or type(rebind_after_event_id) is not int
        or rebind_after_event_id < 1
    ):
        return False
    baseline_sha256 = task_specs.task_spec_digest(claimed_task)
    baseline_rows = connection.execute(
        "SELECT revision FROM task_spec_revisions "
        "WHERE task_id=? AND spec_sha256=? AND revision<? ORDER BY revision",
        (task_id, baseline_sha256, observed_revision),
    ).fetchall()
    if len(baseline_rows) != 1:
        return False
    baseline_revision = int(baseline_rows[0]["revision"])
    try:
        baseline = task_specs.get_revision(connection, task_id, baseline_revision)
        current = task_specs.get_current(connection, task_id)
        revisions = [
            task_specs.get_revision(connection, task_id, revision)
            for revision in range(baseline_revision, observed_revision + 1)
        ]
    except task_specs.TaskSpecError:
        return False
    if (
        current is None
        or baseline["spec"] != claimed_task
        or baseline["spec_sha256"] != baseline_sha256
        or int(current["revision"]) != observed_revision
        or str(current["spec_sha256"]) != observed_spec_sha256
        or revisions[-1]["spec"] != current.get("spec")
    ):
        return False

    mutation_rows = connection.execute(
        "SELECT idempotency_key,expected_revision,requested_sha256,resulting_revision "
        "FROM task_spec_mutations WHERE task_id=? AND resulting_revision>? "
        "AND resulting_revision<=? ORDER BY resulting_revision,idempotency_key",
        (task_id, baseline_revision, observed_revision),
    ).fetchall()
    if len(mutation_rows) != observed_revision - baseline_revision:
        return False
    try:
        mutation_by_revision = {
            int(row["resulting_revision"]): row for row in mutation_rows
        }
    except (TypeError, ValueError):
        return False
    if len(mutation_by_revision) != len(mutation_rows):
        return False
    task_spec_event_rows = connection.execute(
        "SELECT event_id,run_id,event_schema_version,payload_json FROM events "
        "WHERE event_type=? AND CASE WHEN json_valid(payload_json) "
        "THEN json_extract(payload_json, '$.task_id')=? ELSE 0 END "
        "ORDER BY event_id",
        (task_specs.TASK_SPEC_EVENT_TYPE, task_id),
    ).fetchall()
    task_spec_events_by_revision: dict[int, tuple[int, dict[str, Any]]] = {}
    for row in task_spec_event_rows:
        try:
            raw_payload = json.loads(str(row["payload_json"]))
        except json.JSONDecodeError:
            return False
        if not isinstance(raw_payload, dict):
            return False
        if raw_payload.get("task_id") != task_id:
            continue
        event_revision = raw_payload.get("revision")
        if type(event_revision) is not int:
            return False
        if not baseline_revision < event_revision <= observed_revision:
            continue
        try:
            payload = task_specs.validate_event_payload(raw_payload)
            event_id = int(row["event_id"])
            event_schema_version = int(row["event_schema_version"])
        except (task_specs.TaskSpecError, TypeError, ValueError):
            return False
        if (
            row["run_id"] is not None
            or event_schema_version != task_specs.TASK_SPEC_EVENT_SCHEMA_VERSION
            or event_revision in task_spec_events_by_revision
        ):
            return False
        task_spec_events_by_revision[event_revision] = (event_id, payload)
    if len(task_spec_events_by_revision) != observed_revision - baseline_revision:
        return False

    rebind_steps: list[dict[str, Any]] = []
    for before_revision, after_revision in pairwise(revisions):
        if (
            int(after_revision["revision"]) != int(before_revision["revision"]) + 1
            or after_revision["parent_revision"] != before_revision["revision"]
            or after_revision["source"] != "repository-identity-rebind"
        ):
            return False
        parameters = _repository_identity_rebind_transition_parameters(
            before_revision["spec"], after_revision["spec"]
        )
        if parameters is None:
            return False
        (
            old_resource_id,
            new_resource_id,
            old_repository_path,
            new_repository_path,
        ) = parameters
        try:
            preview = task_specs.preview_repository_identity_rebind(
                before_revision["spec"],
                old_resource_id=old_resource_id,
                new_resource_id=new_resource_id,
                old_repository_path=old_repository_path,
                new_repository_path=new_repository_path,
            )
        except task_specs.TaskSpecError:
            return False
        if (
            preview["spec"] != after_revision["spec"]
            or preview["spec_sha256"] != after_revision["spec_sha256"]
        ):
            return False
        expected_key = task_specs.repository_identity_rebind_idempotency_key(
            task_id=task_id,
            expected_revision=int(before_revision["revision"]),
            expected_spec_sha256=str(before_revision["spec_sha256"]),
            resulting_spec_sha256=str(after_revision["spec_sha256"]),
            old_resource_id=old_resource_id,
            new_resource_id=new_resource_id,
            old_repository_path=old_repository_path,
            new_repository_path=new_repository_path,
        )
        after_revision_number = int(after_revision["revision"])
        mutation = mutation_by_revision.get(after_revision_number)
        task_spec_event = task_spec_events_by_revision.get(after_revision_number)
        if task_spec_event is None:
            return False
        task_spec_event_id, task_spec_event_payload = task_spec_event
        if (
            mutation is None
            or task_spec_event_id <= rebind_after_event_id
            or task_spec_event_payload["source"] != "repository-identity-rebind"
            or task_spec_event_payload["idempotency_key"] != expected_key
            or task_spec_event_payload["parent_revision"] != before_revision["revision"]
            or task_spec_event_payload["revision"] != after_revision["revision"]
            or task_spec_event_payload["spec_sha256"] != after_revision["spec_sha256"]
            or task_spec_event_payload["spec"] != after_revision["spec"]
            or type(mutation["expected_revision"]) is not int
            or type(mutation["resulting_revision"]) is not int
            or str(mutation["idempotency_key"]) != expected_key
            or mutation["expected_revision"] != before_revision["revision"]
            or str(mutation["requested_sha256"])
            != str(after_revision["spec_sha256"])
            or mutation["resulting_revision"] != after_revision["revision"]
        ):
            return False
        rebind_steps.append(
            {
                "from_revision": int(before_revision["revision"]),
                "to_revision": int(after_revision["revision"]),
                "from_spec_sha256": str(before_revision["spec_sha256"]),
                "to_spec_sha256": str(after_revision["spec_sha256"]),
                "event_id": task_spec_event_id,
                "idempotency_key": expected_key,
                "old_resource_id": old_resource_id,
                "new_resource_id": new_resource_id,
                "old_repository_path": old_repository_path,
                "new_repository_path": new_repository_path,
            }
        )
    if evidence_out is not None:
        evidence_out.update(
            {
                "schema_version": 1,
                "kind": "bureau_historical_repository_rebind_verification",
                "task_id": task_id,
                "source_task_sha256": task_revision_sha256(claimed_task),
                "source_task_spec_sha256": baseline_sha256,
                "baseline_revision": baseline_revision,
                "verified_task_sha256": task_revision_sha256(current["spec"]),
                "verified_task_spec_sha256": observed_spec_sha256,
                "verified_revision": observed_revision,
                "orphan_event_id": rebind_after_event_id,
                "transition_count": len(rebind_steps),
                "rebind_steps": rebind_steps,
                "rebind_chain_sha256": legacy.sha256_json(rebind_steps),
            }
        )
    return True


def _close_revision_task_matches_claim_baseline(
    connection: sqlite3.Connection,
    revision: _CloseRevision,
    claimed_task: dict[str, Any] | None,
    *,
    expected_task_sha256: str,
) -> bool:
    """Match the frozen run task, permitting only authenticated refresh receipts."""
    if getattr(revision, "task_authority", "git") != "bureau-state-store-task-specs":
        return revision.task_sha256 == expected_task_sha256
    if not isinstance(claimed_task, dict):
        return False
    claimed_spec_sha256 = task_specs.task_spec_digest(claimed_task)
    if (
        revision.task_sha256 == expected_task_sha256
        and revision.task_spec_sha256 == claimed_spec_sha256
    ):
        return True
    task_spec_revision = revision.task_spec_revision
    task_spec_sha256 = revision.task_spec_sha256
    if not isinstance(task_spec_revision, int) or not isinstance(task_spec_sha256, str):
        return False
    evolution_matches = _runtime_refresh_closeout_evolution_matches(
        connection,
        revision.task_id,
        claimed_task,
        observed_revision=task_spec_revision,
        observed_spec_sha256=task_spec_sha256,
    )
    if not evolution_matches:
        return False
    return task_revision_sha256(claimed_task) == expected_task_sha256


def _historical_orphaned_closeout_precondition_reason(
    connection: sqlite3.Connection, run_row: sqlite3.Row, *,
    allow_resumed_lifecycle: bool = False,
    check_active_owners: bool = True,
) -> str | None:
    """Check a canonical orphan; only same-run resume may accept prior resumes.

    Receipt replay validates the historical rows, not unrelated later worker activity.
    """
    if run_row["state"] != "orphaned":
        return "run is not orphaned"
    if run_row["error"] != ORPHANED_STALE_WORKER_ERROR:
        return "orphan reason is not the canonical stale-worker condition"
    if any(
        run_row[field] is not None
        for field in (
            "external_system",
            "external_id",
            "external_state",
            "external_observed_at",
        )
    ):
        return "historical run still has an external executor binding"
    if connection.execute(
        "SELECT 1 FROM reservations WHERE run_id=? LIMIT 1",
        (run_row["run_id"],),
    ).fetchone() is not None:
        return "historical run still owns reservations"
    lifecycle = [
        str(row["event_type"])
        for row in connection.execute(
            "SELECT event_type FROM events WHERE run_id=? "
            "AND event_type IN ('run-orphaned','run-orphan-resumed','run-completed') "
            "ORDER BY event_id",
            (run_row["run_id"],),
        ).fetchall()
    ]
    expected_lifecycle = (
        ["run-orphaned", "run-orphan-resumed"] * (len(lifecycle) // 2)
        + ["run-orphaned"]
        if allow_resumed_lifecycle else ["run-orphaned"]
    )
    if lifecycle != expected_lifecycle:
        return "historical orphan lifecycle is missing, duplicated, resumed, or completed"
    worker_id = run_row["worker_id"]
    if not isinstance(worker_id, str) or not worker_id:
        return "historical orphan has no worker identity"
    if not check_active_owners:
        return None
    active_states = tuple(sorted(legacy.ACTIVE_STATES))
    placeholders = ",".join("?" for _ in active_states)
    active_owner = connection.execute(
        "SELECT run_id FROM runs WHERE worker_id=? AND run_id<>? AND "
        + _WORKER_ACTIVE_SQL + " LIMIT 1",
        (worker_id, run_row["run_id"]),
    ).fetchone()
    if active_owner is not None:
        return "historical worker identity currently owns an active run"
    active_task = connection.execute(
        f"SELECT run_id FROM runs WHERE task_id=? AND run_id<>? "
        f"AND state IN ({placeholders}) LIMIT 1",
        (run_row["task_id"], run_row["run_id"], *active_states),
    ).fetchone()
    if active_task is not None:
        return "historical task currently has an active run"
    return None


def _historical_orphaned_repository_rebind_matches(
    connection: sqlite3.Connection,
    revision: _CloseRevision,
    claimed_task: dict[str, Any] | None,
    run_row: sqlite3.Row,
    *,
    evidence_out: dict[str, Any] | None = None,
) -> bool:
    """Match only a receipt-bound repository rebind for one safe historical orphan."""
    if _historical_orphaned_closeout_precondition_reason(connection, run_row) is not None:
        return False
    if not isinstance(claimed_task, dict):
        return False
    if claimed_task.get("id") != run_row["task_id"]:
        return False
    if task_revision_sha256(claimed_task) != run_row["task_sha256"]:
        return False
    if revision.task_id != run_row["task_id"]:
        return False
    task_spec_revision = revision.task_spec_revision
    task_spec_sha256 = revision.task_spec_sha256
    if not isinstance(task_spec_revision, int) or not isinstance(task_spec_sha256, str):
        return False
    orphan_event_rows = connection.execute(
        "SELECT event_id FROM events WHERE run_id=? AND event_type='run-orphaned' "
        "ORDER BY event_id",
        (run_row["run_id"],),
    ).fetchall()
    if len(orphan_event_rows) != 1:
        return False
    try:
        orphan_event_id = int(orphan_event_rows[0]["event_id"])
    except (TypeError, ValueError):
        return False
    return _repository_identity_rebind_closeout_evolution_matches(
        connection,
        revision.task_id,
        claimed_task,
        observed_revision=task_spec_revision,
        observed_spec_sha256=task_spec_sha256,
        rebind_after_event_id=orphan_event_id,
        evidence_out=evidence_out,
    )


def _receipt_binds_current_revision(registry: Registry, receipt: dict[str, Any]) -> bool:
    """Report whether a stored receipt still describes the authoritative revision.

    ``current`` is a positive claim about registry truth, so a revision that
    cannot be read is reported as not current rather than assumed to match.
    """
    task_id = receipt.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        return False
    try:
        revision = _authoritative_close_revision(
            registry, task_id, run_id=str(receipt.get("run_id", ""))
        )
    except RunStateConflict:
        return False
    return revision.digests == (receipt.get("task_sha256"), receipt.get("plan_sha256"))


def grabowski_execution_pending(run: dict[str, Any]) -> bool:
    """A verified result cannot stand in for an unobserved external execution."""
    return run.get("external_system") in {"grabowski-task", "grabowski-job"} and not (
        run.get("external_id")
        and run.get("external_state") == "succeeded"
        and run.get("state") == "verifying"
    )


def _complete_run_after_typed_evaluation(
    registry: Registry,
    store: StateStore,
    run_id: str,
    evidence: dict[str, Any],
    *,
    historical_orphaned_repository_rebind: bool = False,
    pr_publication: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write a typed-evaluation-authorized close under one authoritative CAS.

    This is an internal mutation boundary for ``closure_observer`` after its
    in-memory evaluator has produced a PASSED result from authenticated typed
    evidence. It is intentionally not a public completion authority and does
    not accept a serializable authorization marker.

    Every expectation the close depends on — receipt absence, run state, and the
    claim baseline — is read and enforced inside the same immediate transaction
    that writes the effect, so a concurrent fail, cancel or re-claim rejects the
    close instead of silently overwriting it.

    On a first close, the task and plan revision is read from the registry files
    immediately before the SQLite effects and compared with the run baseline. It
    is read again after the SQLite effects and before commit. Detected drift
    rolls the full transaction back. A non-cooperating registry writer can still
    land in the residual interval between that second read and SQLite commit; no
    cross-domain atomicity is claimed.
    """
    now = legacy.utc_now()
    replay_receipt: dict[str, Any] | None = None
    receipt: dict[str, Any] | None = None
    envelope: dict[str, Any] = {}
    with store.immediate() as connection:
        run_row = connection.execute(
            "SELECT * FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
        duplicate = connection.execute(
            "SELECT receipt_json,receipt_sha256 FROM receipts WHERE run_id=?",
            (run_id,),
        ).fetchone()
        if duplicate is not None:
            replay_receipt = _load_validated_stored_receipt(registry, run_id, duplicate)
            envelope = json.loads(run_row["envelope_json"]) if run_row is not None else {}
        else:
            if run_row is None:
                raise RunStateConflict(
                    "unknown-run",
                    f"unknown run {run_id}",
                    run_id=run_id,
                )
            if historical_orphaned_repository_rebind:
                historical_reason = _historical_orphaned_closeout_precondition_reason(
                    connection, run_row
                )
                if historical_reason is not None:
                    raise RunStateConflict(
                        "historical-orphaned-closeout-ineligible",
                        historical_reason,
                        run_id=run_id,
                        details={
                            "observed_state": run_row["state"],
                            "observed_error": run_row["error"],
                        },
                    )
            elif run_row["state"] not in legacy.ACTIVE_STATES:
                raise RunStateConflict(
                    "run-not-active",
                    f"run {run_id} is not active",
                    run_id=run_id,
                    details={
                        "observed_state": run_row["state"],
                        "expected_states": list(legacy.ACTIVE_STATES),
                    },
                )
            run = store.public_run(run_row)
            if grabowski_execution_pending(run):
                raise RunStateConflict(
                    "grabowski-execution-pending",
                    "Recover and observe the original Grabowski dispatch before closeout",
                    run_id=run_id,
                )
            if run.get("external_system") == PR_VERIFICATION_SYSTEM:
                if not _merged_pr_publication_matches(
                    run, pr_publication,
                    successor_head=_pr_head_successor(connection, run),
                ):
                    raise RunStateConflict(
                        "pr-verification-merge-unproven",
                        "PR handoff requires an exact primary merged observation",
                        run_id=run_id,
                    )
                if (
                    not _pr_handoff_release_confirmed(connection, run)
                    or connection.execute(
                        "SELECT 1 FROM reservations WHERE run_id=? LIMIT 1", (run_id,)
                    ).fetchone()
                ):
                    raise RunStateConflict(
                        "pr-verification-reservations-retained",
                        "PR handoff writer reservations are not released",
                        run_id=run_id,
                    )
            envelope = json.loads(run_row["envelope_json"])
            criteria = [
                item if isinstance(item, dict) else {"id": f"criterion-{index}"}
                for index, item in enumerate(envelope["task"]["acceptance"], 1)
            ]
            missing = _validate_evidence(criteria, evidence)
            if missing:
                raise legacy.StateError("missing evidence for: " + ", ".join(sorted(missing)))
            _require_independent_completion_evidence(criteria)
            receipt = {
                "schema_version": 1,
                "run_id": run_id,
                "task_id": run["task_id"],
                "task_sha256": run["task_sha256"],
                "plan_sha256": run["plan_sha256"],
                "envelope_sha256": run["envelope_sha256"],
                "verified_at": now,
                "external": (
                    {"system": run["external_system"], "id": run["external_id"]}
                    if run["external_system"]
                    else None
                ),
                "evidence": {item["id"]: evidence[item["id"]] for item in criteria},
            }
            if isinstance(envelope.get("rlens_context_ref"), dict):
                receipt["rlens_context_ref"] = envelope["rlens_context_ref"]
            if isinstance(envelope.get("rlens_context_policy"), dict):
                receipt["rlens_context_policy"] = envelope["rlens_context_policy"]
            preliminary_receipt_sha = legacy.sha256_json(receipt)
            receipt["receipt_sha256"] = preliminary_receipt_sha
            registry.schemas.validate("receipt", receipt, f"receipt:{run_id}")

            # This is the last precondition read before the first SQLite effect.
            revision = _close_revision(
                registry, connection, run["task_id"], run_id=run_id
            )
            observed_task_spec_sha256 = getattr(revision, "task_spec_sha256", None)
            claimed_task = envelope.get("task")
            claimed_task_spec_sha256 = (
                task_specs.task_spec_digest(claimed_task)
                if observed_task_spec_sha256 is not None and isinstance(claimed_task, dict)
                else None
            )
            historical_repository_rebind: dict[str, Any] | None = None
            if historical_orphaned_repository_rebind:
                historical_repository_rebind = {}
                task_revision_matches = _historical_orphaned_repository_rebind_matches(
                    connection,
                    revision,
                    claimed_task if isinstance(claimed_task, dict) else None,
                    run_row,
                    evidence_out=historical_repository_rebind,
                )
            else:
                task_revision_matches = _close_revision_task_matches_claim_baseline(
                    connection,
                    revision,
                    claimed_task if isinstance(claimed_task, dict) else None,
                    expected_task_sha256=run["task_sha256"],
                )
            if not task_revision_matches or revision.plan_sha256 != run["plan_sha256"]:
                raise RunStateConflict(
                    "stale-baseline",
                    "run baseline is stale; task or plan changed after claim",
                    run_id=run_id,
                    details={
                        "task_id": run["task_id"],
                        "initiative_id": revision.initiative_id,
                        "expected_task_sha256": run["task_sha256"],
                        "observed_task_sha256": revision.task_sha256,
                        "expected_plan_sha256": run["plan_sha256"],
                        "observed_plan_sha256": revision.plan_sha256,
                        "task_path": revision.task_path,
                        "initiative_path": revision.initiative_path,
                        "task_authority": getattr(
                            revision, "task_authority", "legacy-git-bootstrap"
                        ),
                        "expected_task_spec_sha256": claimed_task_spec_sha256,
                        "observed_task_spec_sha256": observed_task_spec_sha256,
                        "observed_task_spec_revision": getattr(
                            revision, "task_spec_revision", None
                        ),
                    },
                )
            if historical_orphaned_repository_rebind:
                if (
                    not historical_repository_rebind
                    or historical_repository_rebind.get("verified_task_sha256")
                    != revision.task_sha256
                ):
                    raise RunStateConflict(
                        "historical-orphaned-rebind-verification-invalid",
                        "historical repository rebind proof does not bind "
                        "the verified task revision",
                        run_id=run_id,
                    )
                historical_repository_rebind.update(
                    {
                        "run_id": run_id,
                        "plan_sha256": run["plan_sha256"],
                    }
                )
                receipt["historical_repository_rebind"] = historical_repository_rebind
            receipt.pop("receipt_sha256", None)
            receipt_sha = legacy.sha256_json(receipt)
            receipt["receipt_sha256"] = receipt_sha
            registry.schemas.validate("receipt", receipt, f"receipt:{run_id}")

            connection.execute(
                (
                    "INSERT INTO receipts("
                    "run_id,receipt_json,receipt_sha256,created_at"
                    ") VALUES(?,?,?,?)"
                ),
                (run_id, legacy.canonical_json(receipt), receipt_sha, now),
            )
            verified_task_sha256 = (
                revision.task_sha256
                if historical_orphaned_repository_rebind
                else run["task_sha256"]
            )
            connection.execute(
                """
                INSERT INTO task_status(
                    task_id,task_sha256,plan_sha256,state,receipt_sha256,updated_at
                )
                VALUES(?,?,?,'verified',?,?)
                ON CONFLICT(task_id) DO UPDATE SET
                    task_sha256=excluded.task_sha256,
                    plan_sha256=excluded.plan_sha256,
                    state='verified',
                    receipt_sha256=excluded.receipt_sha256,
                    updated_at=excluded.updated_at
                """,
                (
                    run["task_id"],
                    verified_task_sha256,
                    run["plan_sha256"],
                    receipt_sha,
                    now,
                ),
            )
            if run.get("external_system") == PR_VERIFICATION_SYSTEM:
                # The exact merge fact and typed receipt are part of the same
                # transaction. The native trigger excludes an old closer.
                connection.execute(
                    "UPDATE runs SET external_state='succeeded',external_observed_at=? "
                    "WHERE run_id=?", (now, run_id),
                )
                store._insert_event(connection, "external-succeeded", {
                    "state": "succeeded", "publication": pr_publication,
                }, run_id)
            if historical_orphaned_repository_rebind:
                historical_update = connection.execute(
                    "UPDATE runs SET state='succeeded',error=NULL,updated_at=? "
                    "WHERE run_id=? AND state='orphaned' AND error=? "
                    "AND updated_at=? AND worker_id=? AND task_sha256=? "
                    "AND plan_sha256=? AND envelope_sha256=? "
                    "AND external_system IS NULL AND external_id IS NULL "
                    "AND external_state IS NULL AND external_observed_at IS NULL",
                    (
                        now,
                        run_id,
                        ORPHANED_STALE_WORKER_ERROR,
                        run_row["updated_at"],
                        run_row["worker_id"],
                        run_row["task_sha256"],
                        run_row["plan_sha256"],
                        run_row["envelope_sha256"],
                    ),
                )
                if historical_update.rowcount != 1:
                    raise RunStateConflict(
                        "historical-orphaned-closeout-cas-failed",
                        "historical orphan changed before terminalization",
                        run_id=run_id,
                    )
            else:
                active_states = tuple(sorted(legacy.ACTIVE_STATES))
                active_placeholders = ",".join("?" for _ in active_states)
                connection.execute(
                    f"UPDATE runs SET state='succeeded',updated_at=? "
                    f"WHERE run_id=? AND state IN ({active_placeholders})",
                    (now, run_id, *active_states),
                )
                connection.execute("DELETE FROM reservations WHERE run_id=?", (run_id,))
            store.event(connection, "run-completed", {"receipt_sha256": receipt_sha}, run_id)
            readback = connection.execute(
                "SELECT state FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if readback is None or readback["state"] != "succeeded":
                raise RunStateConflict(
                    "close-readback-mismatch",
                    f"run {run_id} did not read back as succeeded after close",
                    run_id=run_id,
                    details={
                        "observed_state": None if readback is None else readback["state"],
                        "expected_state": "succeeded",
                    },
                )

            # This is the final guard before the context manager commits SQLite.
            rebound = _close_revision(
                registry, connection, run["task_id"], run_id=run_id
            )
            revision_authority = getattr(
                revision, "task_authority", "legacy-git-bootstrap"
            )
            rebound_authority = getattr(
                rebound, "task_authority", "legacy-git-bootstrap"
            )
            if (
                rebound.digests != revision.digests
                or rebound.initiative_id != revision.initiative_id
                or rebound_authority != revision_authority
                or getattr(rebound, "task_spec_revision", None)
                != getattr(revision, "task_spec_revision", None)
                or getattr(rebound, "task_spec_sha256", None)
                != getattr(revision, "task_spec_sha256", None)
            ):
                raise RunStateConflict(
                    "close-revision-drift",
                    "task or plan revision changed while the close was being written",
                    run_id=run_id,
                    details={
                        "task_id": run["task_id"],
                        "expected_task_sha256": revision.task_sha256,
                        "observed_task_sha256": rebound.task_sha256,
                        "expected_plan_sha256": revision.plan_sha256,
                        "observed_plan_sha256": rebound.plan_sha256,
                        "expected_initiative_id": revision.initiative_id,
                        "observed_initiative_id": rebound.initiative_id,
                        "task_path": rebound.task_path,
                        "initiative_path": rebound.initiative_path,
                        "expected_task_authority": revision_authority,
                        "observed_task_authority": rebound_authority,
                        "expected_task_spec_revision": getattr(
                            revision, "task_spec_revision", None
                        ),
                        "observed_task_spec_revision": getattr(rebound, "task_spec_revision", None),
                        "expected_task_spec_sha256": getattr(revision, "task_spec_sha256", None),
                        "observed_task_spec_sha256": getattr(rebound, "task_spec_sha256", None),
                    },
                )

    if replay_receipt is not None:
        replay_path = _materialize_receipt(store, replay_receipt)
        return {
            "receipt": replay_receipt,
            "receipt_path": str(replay_path),
            "idempotent": True,
            "current": _receipt_binds_current_revision(registry, replay_receipt),
            "lease_release": coordinated_lease_release_projection(envelope),
        }
    if receipt is None:  # pragma: no cover - every transaction branch assigns or raises
        raise AssertionError("close transaction produced neither a receipt nor a replay")
    path = _materialize_receipt(store, receipt)
    return {
        "receipt": receipt,
        "receipt_path": str(path),
        "idempotent": False,
        "current": True,
        "lease_release": coordinated_lease_release_projection(envelope),
    }


def complete_run(
    registry: Registry,
    store: StateStore,
    run_id: str,
    evidence: dict[str, Any],
) -> dict[str, Any]:
    """Replay an existing receipt, but never directly terminalize an active run.

    Typed acceptance is evaluated and authorized only by the canonical closure
    observer. The public API remains available for safe idempotent receipt
    replay so an already committed close can be read back after a caller crash.
    """
    del evidence
    replay_receipt: dict[str, Any] | None = None
    envelope: dict[str, Any] = {}
    with store.immediate() as connection:
        run_row = connection.execute(
            "SELECT * FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
        duplicate = connection.execute(
            "SELECT receipt_json,receipt_sha256 FROM receipts WHERE run_id=?",
            (run_id,),
        ).fetchone()
        if duplicate is not None:
            replay_receipt = _load_validated_stored_receipt(
                registry, run_id, duplicate
            )
            envelope = (
                json.loads(run_row["envelope_json"]) if run_row is not None else {}
            )
        elif run_row is None:
            raise RunStateConflict(
                "unknown-run",
                f"unknown run {run_id}",
                run_id=run_id,
            )
        elif run_row["state"] in legacy.ACTIVE_STATES:
            raise RunStateConflict(
                "typed-acceptance-required",
                (
                    f"run {run_id} cannot be completed directly; publish authenticated "
                    "typed acceptance evidence and use the canonical `bureau reconcile` "
                    "closure path"
                ),
                run_id=run_id,
                details={
                    "observed_state": run_row["state"],
                    "required_command": "bureau reconcile",
                    "required_authority": (
                        "closure_observer PASSED authenticated typed evaluation"
                    ),
                },
            )
        else:
            raise RunStateConflict(
                "run-not-active",
                f"run {run_id} is not active and has no completion receipt",
                run_id=run_id,
                details={
                    "observed_state": run_row["state"],
                    "expected_states": list(legacy.ACTIVE_STATES),
                },
            )

    if replay_receipt is None:  # pragma: no cover - every branch assigns or raises
        raise AssertionError("public completion replay produced no receipt")
    replay_path = _materialize_receipt(store, replay_receipt)
    return {
        "receipt": replay_receipt,
        "receipt_path": str(replay_path),
        "idempotent": True,
        "current": _receipt_binds_current_revision(registry, replay_receipt),
        "lease_release": coordinated_lease_release_projection(envelope),
    }


# This binding is reserved for the native publication handoff, not generic
# external dispatch. The existing verifying state remains non-terminal.
def _pr_verification_state_fence_sql() -> str:
    # Version 7 prevents a legacy process from opening this StateStore after
    # the first handoff. This invariant also protects a previously opened
    # connection from the old generic successful-close or writer-rebind path.
    return """
        CREATE TRIGGER bureau_pr_verification_state_fence_v1
        BEFORE UPDATE ON runs
        WHEN OLD.state='verifying' AND OLD.external_system='github-pr'
        BEGIN
            SELECT CASE WHEN NEW.external_system IS NOT OLD.external_system
                OR NEW.external_id IS NOT OLD.external_id
                OR NEW.worker_id IS NOT OLD.worker_id
                OR NEW.task_id IS NOT OLD.task_id
                OR NEW.task_sha256 IS NOT OLD.task_sha256
                OR NEW.plan_sha256 IS NOT OLD.plan_sha256
                OR NEW.envelope_sha256 IS NOT OLD.envelope_sha256
                OR NEW.heartbeat_at IS NOT OLD.heartbeat_at
                OR NEW.state IN ('assigned','running')
                THEN RAISE(ABORT, 'retired PR writer cannot resume') END;
            SELECT CASE WHEN NEW.state IN ('succeeded','failed','cancelled','orphaned')
                AND NOT EXISTS (
                    SELECT 1 FROM events
                    WHERE run_id=OLD.run_id AND event_type='run-heartbeat'
                    AND json_extract(payload_json,'$.source')='pr-verification-owner-release'
                    AND json_extract(payload_json,'$.external_id')=OLD.external_id
                    AND json_extract(payload_json,'$.envelope_sha256')=OLD.envelope_sha256
                ) THEN RAISE(ABORT, 'PR owner release is not confirmed') END;
            SELECT CASE WHEN NEW.state='succeeded' AND NOT EXISTS (
                SELECT 1 FROM events
                WHERE run_id=OLD.run_id AND event_type='external-succeeded'
                AND json_extract(payload_json,'$.publication.kind')=
                    'bureau.run_pr_publication_observation'
                AND json_extract(payload_json,'$.publication.publication_state')='merged'
                AND json_extract(payload_json,'$.publication.run_id')=OLD.run_id
                AND json_extract(payload_json,'$.publication.task_sha256')=OLD.task_sha256
                AND json_extract(payload_json,'$.publication.plan_sha256')=OLD.plan_sha256
                AND json_extract(payload_json,'$.publication.envelope_sha256')=OLD.envelope_sha256
                AND ('github-pr:' || json_extract(payload_json,'$.publication.repository')
                    || '#' || json_extract(payload_json,'$.publication.pull_request')
                    || '@' || json_extract(payload_json,'$.publication.head_sha'))=OLD.external_id
                AND length(json_extract(payload_json,'$.publication.merge_commit_sha'))=40
            ) THEN RAISE(ABORT, 'exact PR merge observation required') END;
        END
    """


def _require_pr_verification_state_fence(
    connection: sqlite3.Connection, *, install: bool = False,
) -> None:
    name = "bureau_pr_verification_state_fence_v1"
    expected = _pr_verification_state_fence_sql()
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,),
    ).fetchone()
    if row is None and install:
        connection.execute(expected)
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,),
        ).fetchone()
    if row is None or " ".join(row["sql"].split()) != " ".join(expected.split()):
        raise legacy.StateError("PR verification StateStore fence missing or drifted")


def _unfenced_pr_verification_exists(connection: sqlite3.Connection) -> bool:
    """Distinguish terminal legacy PR bindings from native writer retirement."""
    for run in connection.execute(
        "SELECT run_id,state,external_id FROM runs WHERE external_system=?",
        (PR_VERIFICATION_SYSTEM,),
    ):
        external_id = run["external_id"]
        # Native handoffs reserve the prefixed identity. Active or ambiguous
        # legacy bindings must not enter the new worker-slot semantics unfenced.
        if (
            run["state"] not in TERMINAL_STATES
            or not isinstance(external_id, str)
            or not external_id.strip()
            or external_id.startswith("github-pr:")
        ):
            return True
        bindings = connection.execute(
            "SELECT payload_json FROM events WHERE run_id=? AND event_type='external-bound'",
            (run["run_id"],),
        ).fetchall()
        if len(bindings) != 1:
            return True
        try:
            binding = json.loads(bindings[0]["payload_json"])
        except (TypeError, ValueError):
            return True
        if (
            not isinstance(binding, dict)
            or binding.get("system") != PR_VERIFICATION_SYSTEM
            or binding.get("external_id") != external_id
            or any(key in binding for key in ("writer_retired", "publication", "retirement_sha256"))
        ):
            return True
    return False


def _bound_pr_identity(run: dict[str, Any]) -> tuple[str, int, str]:
    external_id = run.get("external_id")
    match = re.fullmatch(
        r"github-pr:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*)@([0-9a-f]{40})",
        external_id if isinstance(external_id, str) else "",
    )
    if (
        run.get("state") != "verifying"
        or run.get("external_system") != PR_VERIFICATION_SYSTEM
        or match is None
    ):
        raise legacy.StateError("invalid PR verification binding")
    repository, number, head_sha = match.groups()
    return repository, int(number), head_sha


def _observe_bound_run_pr(
    run: dict[str, Any], *, successor_head: str | None = None
) -> dict[str, Any]:
    """Resolve the immutable external binding through the existing PR observer.

    A journaled PR head successor (proven descendant of the bound head on the
    same merged PR) replaces only the head that the observer expects.
    """
    from .github_observer import observe_run_pr_publication

    repository, number, head_sha = _bound_pr_identity(run)
    return observe_run_pr_publication(
        run, repository, number, head_sha, successor_head=successor_head
    )


def _merged_pr_publication_matches(
    run: dict[str, Any], publication: dict[str, Any] | None,
    *, successor_head: str | None = None,
) -> bool:
    """Bind the primary observation to the exact active run at completion CAS."""
    if not isinstance(publication, dict):
        return False
    return (
        publication.get("kind") == "bureau.run_pr_publication_observation"
        and publication.get("publication_state") == "merged"
        and isinstance(publication.get("merge_commit_sha"), str)
        and _GIT_OID_RE.fullmatch(publication["merge_commit_sha"]) is not None
        and bool(publication.get("merged_at"))
        and all(publication.get(field) == run.get(field) for field in (
            "run_id", "task_id", "task_sha256", "plan_sha256", "envelope_sha256"
        ))
        and publication.get("head_ref") == run.get("workspace_branch")
        and publication.get("base_ref") == "main"
        and run.get("state") == "verifying"
        and run.get("external_id") == (
            f"github-pr:{publication.get('repository')}#"
            f"{publication.get('pull_request')}@{publication.get('head_sha')}"
        )
        # Only a journaled successor may name a later merged head.
        and publication.get("merged_head_sha") == successor_head
    )


def _pr_handoff_publication(
    connection: sqlite3.Connection, run: dict[str, Any],
    *, terminal: TerminalPRRelease | None = None,
) -> dict[str, Any]:
    """Recover the immutable writer-retirement binding from the existing event journal."""
    rows = connection.execute(
        "SELECT payload_json FROM events WHERE run_id=? AND event_type='external-bound' "
        "ORDER BY event_id", (run["run_id"],),
    ).fetchall()
    facts = []
    for row in rows:
        payload = json.loads(row["payload_json"])
        if payload.get("system") == PR_VERIFICATION_SYSTEM:
            facts.append(payload)
    if len(facts) != 1:
        raise legacy.StateError("PR handoff retirement binding is missing or ambiguous")
    fact = facts[0]
    if terminal and (
        fact.get("terminal_release") != terminal.pins()
        or fact.get("retirement_sha256") != terminal.retirement_sha256
    ):
        raise legacy.StateError("terminal PR replay evidence mismatch")
    publication = fact.get("publication")
    if (
        fact.get("writer_retired") is not True
        or fact.get("external_id") != run.get("external_id")
        or not isinstance(publication, dict)
        or publication.get("kind") != "bureau.run_pr_publication_observation"
        or any(publication.get(key) != run.get(key) for key in (
            "run_id", "task_id", "task_sha256", "plan_sha256", "envelope_sha256"
        ))
        or publication.get("head_ref") != run.get("workspace_branch")
        or run.get("external_id") != (
            f"github-pr:{publication.get('repository')}#"
            f"{publication.get('pull_request')}@{publication.get('head_sha')}"
        )
    ):
        raise legacy.StateError("PR handoff retirement binding drift")
    return publication


def _pr_handoff_release_confirmed(
    connection: sqlite3.Connection, run: dict[str, Any],
    *, terminal: TerminalPRRelease | None = None,
) -> bool:
    _pr_handoff_publication(connection, run, terminal=terminal)
    rows = connection.execute(
        "SELECT payload_json FROM events WHERE run_id=? AND event_type='run-heartbeat' "
        "ORDER BY event_id", (run["run_id"],),
    )
    matches = [
        payload for row in rows
        if (payload := json.loads(row["payload_json"])).get("source")
        == "pr-verification-owner-release"
    ]
    if not matches:
        return False
    if len(matches) != 1:
        raise legacy.StateError("PR handoff release binding is ambiguous")
    fact = matches[0]
    if terminal and (
        fact.get("terminal_release") != terminal.pins()
        or fact.get("release_receipt_sha256") != terminal.release_sha256
    ):
        raise legacy.StateError("terminal PR replay evidence mismatch")
    if (
        fact.get("external_id") != run.get("external_id")
        or fact.get("envelope_sha256") != run.get("envelope_sha256")
        or not isinstance(fact.get("release_receipt_sha256"), str)
        or re.fullmatch(r"[0-9a-f]{64}", fact["release_receipt_sha256"]) is None
    ):
        raise legacy.StateError("PR handoff release binding drift")
    return True


def pr_handoff_release_confirmed(store: StateStore, run: dict[str, Any]) -> bool:
    with store.connect() as connection:
        return _pr_handoff_release_confirmed(connection, run)


VERIFICATION_SUCCESSOR_MIN_STALE_SECONDS = 24 * 60 * 60
VERIFICATION_PRODUCER_PROGRESS_SOURCE = "verification-producer-progress"


def record_verification_producer_activity(
    store: StateStore, connection: sqlite3.Connection, run: dict[str, Any],
    *, worker_id: str, criterion_id: str, evidence_sha256: str,
) -> None:
    """Journal staged progress of a verifying PR run's producer.

    The retired writer's heartbeat is frozen by the schema fence, so producer
    liveness for successor staleness is recorded as its own activity event.
    """
    if (
        run.get("state") != "verifying"
        or run.get("external_system") != PR_VERIFICATION_SYSTEM
    ):
        return
    store.event(connection, "run-heartbeat", {
        "source": VERIFICATION_PRODUCER_PROGRESS_SOURCE,
        "worker_id": worker_id,
        "criterion_id": criterion_id,
        "evidence_sha256": evidence_sha256,
    }, run["run_id"])


def _last_producer_activity(
    connection: sqlite3.Connection, run_id: str, producer: str,
) -> str | None:
    rows = connection.execute(
        "SELECT created_at FROM events WHERE run_id=? AND event_type='run-heartbeat' "
        "AND json_extract(payload_json,'$.source')=? "
        "AND json_extract(payload_json,'$.worker_id')=? "
        "ORDER BY event_id DESC LIMIT 1",
        (run_id, VERIFICATION_PRODUCER_PROGRESS_SOURCE, producer),
    ).fetchone()
    return rows[0] if rows else None


def _validated_event_payloads(
    connection: sqlite3.Connection, run: dict[str, Any], event_type: str,
) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT payload_json FROM events WHERE run_id=? AND event_type=? ORDER BY event_id",
        (run["run_id"], event_type),
    ).fetchall()
    payloads = []
    for row in rows:
        payload = json.loads(row["payload_json"])
        try:
            state_events.validate_event(event_type, payload, run["run_id"])
        except state_events.StateEventError as exc:
            raise legacy.StateError(str(exc)) from exc
        if any(payload[key] != run.get(key) for key in (
            "task_id", "envelope_sha256", "external_id"
        )):
            raise legacy.StateError(f"{event_type} binding drift")
        payloads.append(payload)
    return payloads


def _verification_successors(
    connection: sqlite3.Connection, run: dict[str, Any]
) -> list[dict[str, Any]]:
    """The journaled producer chain of one verification run, oldest first."""
    chain = _validated_event_payloads(
        connection, run, state_events.VERIFICATION_SUCCESSOR_EVENT_TYPE
    )
    producer = run.get("worker_id")
    seen = {producer}
    for payload in chain:
        if (
            payload["predecessor_worker_id"] != producer
            or payload["successor_worker_id"] in seen
        ):
            raise legacy.StateError("verification successor chain drift")
        producer = payload["successor_worker_id"]
        seen.add(producer)
    return chain


def verification_producers(
    connection: sqlite3.Connection, run: dict[str, Any]
) -> list[str]:
    """Original worker followed by every bound successor; the last one is active."""
    return [
        str(run.get("worker_id")),
        *(item["successor_worker_id"] for item in _verification_successors(connection, run)),
    ]


def _pr_head_successor(
    connection: sqlite3.Connection, run: dict[str, Any]
) -> str | None:
    if run.get("external_system") != PR_VERIFICATION_SYSTEM:
        return None
    facts = _validated_event_payloads(
        connection, run, state_events.PR_HEAD_SUCCESSOR_EVENT_TYPE
    )
    if len(facts) > 1:
        raise legacy.StateError("PR head successor binding is ambiguous")
    return facts[0]["successor_head_sha"] if facts else None


def pr_head_successor(store: StateStore, run: dict[str, Any]) -> str | None:
    with store.connect() as connection:
        return _pr_head_successor(connection, run)


def _verification_run(connection: sqlite3.Connection, store: StateStore, run_id: str):
    row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        raise legacy.StateError(f"unknown run: {run_id}")
    run = store.public_run(row)
    if (
        run.get("state") != "verifying"
        or run.get("external_system") != PR_VERIFICATION_SYSTEM
    ):
        raise legacy.StateError("successor binding requires a verifying PR run")
    return row, run


def bind_verification_successor(
    store: StateStore,
    run_id: str,
    *,
    successor_worker_id: str,
    expected_producer: str,
    approval_source: str,
    stale_after_seconds: int = VERIFICATION_SUCCESSOR_MIN_STALE_SECONDS,
    now: str | None = None,
) -> dict[str, Any]:
    """Hand an orphaned manual acceptance to a successor producer.

    Only a verifying PR run whose writer is retired and released, and whose
    active producer has been silent for at least a day, qualifies. The frozen
    envelope and original worker stay unchanged; the successor may stage
    evidence but, like every earlier producer, can never authenticate it.
    """
    successor = successor_worker_id.strip() if isinstance(successor_worker_id, str) else ""
    if not successor or len(successor) > 200:
        raise legacy.StateError("successor worker id is invalid")
    if not isinstance(approval_source, str) or not approval_source.strip():
        raise legacy.StateError("successor binding requires an approval source")
    if stale_after_seconds < VERIFICATION_SUCCESSOR_MIN_STALE_SECONDS:
        raise legacy.StateError("successor staleness bound is below one day")
    current = legacy.parse_time(now) if now else legacy.parse_time(legacy.utc_now())
    with store.immediate() as connection:
        row, run = _verification_run(connection, store, run_id)
        if not _pr_handoff_release_confirmed(connection, run):
            raise legacy.StateError("successor binding requires a released PR writer")
        chain = _verification_successors(connection, run)
        producers = [str(run.get("worker_id")), *(i["successor_worker_id"] for i in chain)]
        if producers[-1] != expected_producer:
            raise legacy.StateError(
                f"active producer changed: expected {expected_producer!r}, "
                f"observed {producers[-1]!r}"
            )
        if successor in producers:
            raise legacy.StateError("successor must differ from every earlier producer")
        heartbeat_at = row["heartbeat_at"]
        if not heartbeat_at:
            raise legacy.StateError("run has no producer heartbeat")
        last_activity = legacy.parse_time(heartbeat_at)
        if chain:
            bound_at = connection.execute(
                "SELECT MAX(created_at) FROM events WHERE run_id=? AND event_type=?",
                (run_id, state_events.VERIFICATION_SUCCESSOR_EVENT_TYPE),
            ).fetchone()[0]
            last_activity = max(last_activity, legacy.parse_time(bound_at))
        progressed_at = _last_producer_activity(connection, run_id, producers[-1])
        if progressed_at:
            last_activity = max(last_activity, legacy.parse_time(progressed_at))
        if (current - last_activity).total_seconds() < stale_after_seconds:
            raise legacy.StateError("active producer is not stale")
        payload = {
            "schema_version": state_events.EVENT_SCHEMA_VERSION,
            "kind": state_events.VERIFICATION_SUCCESSOR_KIND,
            "run_id": run_id,
            "task_id": run["task_id"],
            "envelope_sha256": run["envelope_sha256"],
            "external_id": run["external_id"],
            "predecessor_worker_id": producers[-1],
            "successor_worker_id": successor,
            "heartbeat_at": heartbeat_at,
            "approval_source": approval_source.strip(),
        }
        store.event(
            connection, state_events.VERIFICATION_SUCCESSOR_EVENT_TYPE, payload, run_id
        )
    return {
        "schema_version": 1,
        "kind": "bureau.verification_successor_receipt",
        "binding": payload,
        "producers": [*producers, successor],
        "does_not_establish": [
            "acceptance", "reviewer_authority", "envelope_change", "lease_authority",
        ],
    }


def bind_pr_head_successor(
    store: StateStore,
    run_id: str,
    *,
    approval_source: str,
    observer: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Rebind a verifying run to its merged PR's final, descendant head.

    The original external binding and handoff facts stay untouched. GitHub's
    compare API must prove the bound head an ancestor of the merged final head
    on the same PR, branch and markers; acceptance stays fully open.
    """
    if not isinstance(approval_source, str) or not approval_source.strip():
        raise legacy.StateError("PR head successor requires an approval source")
    if observer is None:
        from .github_observer import observe_pr_head_successor as observer
    with store.connect() as connection:
        _, run = _verification_run(connection, store, run_id)
        existing = _pr_head_successor(connection, run)
    repository, number, bound_head = _bound_pr_identity(run)
    try:
        observation = observer(run, repository, number, bound_head)
    except OpenPullRequestObservationError as exc:
        raise legacy.StateError(f"PR head successor unproven: {exc}") from exc
    if (
        not isinstance(observation, dict)
        or observation.get("kind") != "bureau.pr_head_successor_observation"
        or observation.get("run_id") != run_id
        or observation.get("repository") != repository
        or observation.get("pull_request") != number
        or observation.get("bound_head_sha") != bound_head
    ):
        raise legacy.StateError("PR head successor observation mismatch")
    payload = {
        "schema_version": state_events.EVENT_SCHEMA_VERSION,
        "kind": state_events.PR_HEAD_SUCCESSOR_KIND,
        "run_id": run_id,
        "task_id": run["task_id"],
        "envelope_sha256": run["envelope_sha256"],
        "external_id": run["external_id"],
        "repository": repository,
        "pull_request": number,
        "bound_head_sha": bound_head,
        "successor_head_sha": observation.get("successor_head_sha"),
        "merge_commit_sha": observation.get("merge_commit_sha"),
        "merged_at": observation.get("merged_at"),
        "approval_source": approval_source.strip(),
    }
    if existing is not None:
        if existing != payload["successor_head_sha"]:
            raise legacy.StateError("PR head successor already bound to another head")
        return {
            "schema_version": 1, "kind": "bureau.pr_head_successor_receipt",
            "idempotent": True, "successor_head_sha": existing,
        }
    with store.immediate() as connection:
        _, current = _verification_run(connection, store, run_id)
        if any(current.get(k) != run.get(k) for k in (
            "external_id", "envelope_sha256", "task_id", "state"
        )):
            raise legacy.StateError("run changed during PR head successor observation")
        if _pr_head_successor(connection, current) is not None:
            raise legacy.StateError("PR head successor was bound concurrently")
        store.event(connection, state_events.PR_HEAD_SUCCESSOR_EVENT_TYPE, payload, run_id)
    return {
        "schema_version": 1,
        "kind": "bureau.pr_head_successor_receipt",
        "idempotent": False,
        "binding": payload,
        "observation": observation,
        "does_not_establish": ["acceptance", "ci_success", "deployment"],
    }


@dataclass(frozen=True)
class TerminalPRRelease:
    """Independent pins from the original pickup journal and verified audit chain."""

    retirement_sha256: str
    terminal_sha256: str
    release_sha256: str
    audit_sha256: str

    def pins(self) -> dict[str, str]:
        pins = vars(self).copy()
        if any(not isinstance(v, str) or not re.fullmatch(r"[a-f0-9]{64}", v)
               for v in pins.values()):
            raise legacy.StateError("invalid terminal PR evidence digest")
        return pins


def _check_terminal_release(
    run: dict[str, Any], envelope: dict[str, Any], retirement: dict[str, Any],
    terminal: dict[str, Any], release: dict[str, Any], audit: dict[str, Any],
    pins: TerminalPRRelease,
) -> None:
    intent = envelope["claim_intent"]
    owner = intent["lease_owner_id"]
    keys = intent["required_resource_keys"]
    claim = intent["intent_sha256"]
    original = envelope["lease_binding"]
    saved = terminal["run"]
    request = terminal["release"]
    binding = terminal["lease"]["binding"]
    material = dict(audit)
    digest = material.pop("record_sha256")
    observed = binding["observed_at_unix"]
    released_at = datetime.fromisoformat(audit["timestamp"]).timestamp()
    if (
        digest != pins.audit_sha256 or legacy.sha256_json(material) != digest
        or audit["operation"] != "bureau-pickup-release"
        or audit["bureau_result_kind"] != "grabowski_bureau_pickup_release"
        or audit["bureau_status"] != "released" or audit["ambiguity"] is not False
        or audit["run_id"] != run["run_id"] or owner != f"bureau-run:{run['run_id']}"
        or terminal["status"] != "coordinated" or terminal["claim_intent_sha256"] != claim
        or terminal["lease"]["status"] != "terminal-release-pending"
        or any(saved[k] != v for k, v in run.items())
        or request["required"] is not True or request["claim_intent_sha256"] != claim
        or request["owner_id"] != owner or request["resource_keys"] != keys
        or binding["owner_id"] != owner or binding["resource_keys"] != keys
        or binding["task_id"] != run["task_id"]
        or binding["resource_db"] != original["resource_db"]
        or release["owner_id"] != owner or release["force"] is not False
        or release["snapshot_guarded"] is not True or release["preserved_resource_keys"] != []
        or release["released_resource_keys"] != keys
        or not retirement["observed_at_unix"] <= observed <= released_at
        or not keys or len(set(keys)) != len(keys)
    ):
        raise legacy.StateError("terminal PR release binding mismatch")
    for key, first, last, actual in zip(
        keys, original["lease_snapshots"], binding["lease_snapshots"], release["released"],
        strict=True,
    ):
        if (
            last["resource_key"] != key or last["owner_id"] != owner
            or any(last[k] != first[k] for k in (
                "resource_key", "owner_id", "acquired_at_unix", "metadata_sha256",
            ))
            or any(actual[k] != last[k] for k in last)
            or not first["updated_at_unix"] <= last["updated_at_unix"] <= observed
            or last["expires_at_unix"] < first["expires_at_unix"]
            or released_at >= last["expires_at_unix"]
            or first["acquired_at_unix"] > retirement["observed_at_unix"]
        ):
            raise legacy.StateError("terminal PR release snapshot mismatch")


def _exclude_terminal_writers(
    resources: sqlite3.Connection, intent: dict[str, Any], workspace: Path,
    repository: Path, branch: str,
) -> None:
    keys = set(intent["required_resource_keys"])
    keys.update(_own_pr_continuation_resource_keys({"workspace": {
        "workspace_branch": branch, "workspace_path": str(workspace),
        "repository": str(repository),
    }}))
    # Path leases and physical checkout identity are distinct from a
    # canonical branch key. Never erase a branch suffix to infer a repo guard.
    roots = {Path(k[5:]) for k in keys if k.startswith("path:")}
    roots.update(Path(k[5:]) for k in keys if k.startswith("repo:") and (
        k == f"repo:{repository}" or os.path.lexists(k[5:])
    ))
    now = datetime.now(timezone.utc).timestamp()
    if resources.execute(
        "SELECT 1 FROM metadata WHERE key=?", ("bureau-pr-owner-release-v1:" + intent["run_id"],)
    ).fetchone():
        raise legacy.StateError("terminal PR has a competing release receipt")
    for key, owner, expires in resources.execute(
        "SELECT resource_key, owner_id, expires_at_unix FROM leases"
    ):
        if owner == intent["lease_owner_id"]:
            raise legacy.StateError("terminal PR owner still present")
        if expires <= now:
            continue
        path = Path(key[5:]) if key.startswith(("path:", "repo:")) else None
        if key.startswith(f"repo:{workspace}:") and not os.path.lexists(key[5:]):
            raise legacy.StateError("terminal PR has a competing writer in checkout")
        if key in keys or (path and any(
            root == path or root in path.parents or path in root.parents for root in roots
        )):
            raise legacy.StateError("terminal PR has a competing writer")


def _record_pr_verification_handoff(
    registry: Registry,
    store: StateStore,
    run_id: str,
    pull_request: int,
    expected_head: str,
    *,
    terminal: TerminalPRRelease | None = None,
    verify_writer_retired: Callable[[dict[str, Any], dict[str, Any]], str | None],
    resource_db: Path = runtime_refresh.DEFAULT_GRABOWSKI_RESOURCE_DB,
) -> dict[str, Any]:
    """Persist native writer retirement before original lease release.

    The native coordinator must prove actual retirement under its writer
    barrier. This is not a serialized caller assertion or a public CLI.
    Keep the run and its reservations until the same coordinator confirms
    its exact owner-CAS release. A lost reply can replay the immutable binding.
    """
    from .github_observer import observe_run_pr_publication

    run = store.run(run_id)
    envelope = _claim_bound_envelope(store, run_id, run["envelope_sha256"])
    intent = envelope.get("claim_intent")
    binding = envelope.get("lease_binding")
    if (
        not isinstance(intent, dict)
        or not isinstance(binding, dict)
        or not intent.get("required_resource_keys")
        or intent.get("run_id") != run_id
        or intent.get("task_id") != run["task_id"]
        or binding.get("owner_id") != intent.get("lease_owner_id")
        or binding.get("resource_keys") != intent.get("required_resource_keys")
        or binding.get("resource_db") != str(resource_db.resolve())
    ):
        raise legacy.StateError("PR handoff requires an exact coordinated claim")
    _validate_coordinated_claim_intent(intent)
    task = envelope.get("task")
    execution = task.get("execution") if isinstance(task, dict) else None
    repository_path = execution.get("working_repository") if isinstance(execution, dict) else None
    if (
        not isinstance(repository_path, str)
        or not isinstance(run.get("workspace_path"), str)
        or not isinstance(run.get("workspace_branch"), str)
    ):
        raise legacy.StateError("PR handoff requires a claim-bound workspace")
    workspace = Path(run["workspace_path"])
    repository = _github_repository_for_path(Path(repository_path))
    if not repository or _github_repository_for_path(workspace) != repository:
        raise legacy.StateError("PR handoff workspace repository mismatch")
    external_id = f"github-pr:{repository}#{pull_request}@{expected_head}"
    if run.get("external_system") == PR_VERIFICATION_SYSTEM:
        with store.connect() as connection:
            publication = _pr_handoff_publication(connection, run)
            confirmed = _pr_handoff_release_confirmed(connection, run, terminal=terminal)
        if run.get("external_id") != external_id or run["state"] != "verifying":
            raise legacy.StateError("PR handoff replay target mismatch")
        if terminal and not confirmed:
            raise legacy.StateError("terminal PR replay lacks release confirmation")
        return {
            "status": "already-recorded", "run": run, "publication": publication,
            "release_confirmed": confirmed,
        }
    # Active native retirement observes an exact published head, not an
    # ancestry relation. Keep the full-history guard for historical terminal
    # recovery and compare the identical physical/index observation at commit.
    require_full_history = terminal is not None
    checkout = _own_pr_convergence_observation(
        workspace, run["workspace_branch"], require_full_history=require_full_history,
    )
    if checkout["head"] != expected_head:
        raise legacy.StateError("PR handoff checkout head mismatch")
    publication = observe_run_pr_publication(run, repository, pull_request, expected_head)
    if terminal:
        if run["state"] != "orphaned" or run["reservations"]:
            raise legacy.StateError("terminal PR requires an unreserved orphan")
    elif run["state"] not in legacy.ACTIVE_STATES:
        raise legacy.StateError("PR handoff run is not active")
    if run.get("external_system") is not None and (
        run.get("external_system") != PR_VERIFICATION_SYSTEM
        or run.get("external_id") != external_id
        or run["state"] != "verifying"
    ):
        raise legacy.StateError("PR handoff conflicts with existing external binding")

    # The native caller retains its writer-retirement barrier across this
    # callback and the transaction. An exception leaves Bureau unchanged.
    retirement_sha256 = verify_writer_retired(run, envelope)
    barrier = (
        _runtime_closeout_resource_write_barrier(resource_db, run_id=run_id)
        if terminal else nullcontext()
    )
    with barrier as resources, store.immediate() as connection:
        row = connection.execute(
            "SELECT * FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
        if row is None or store.public_run(row) != {
            key: value for key, value in run.items() if key != "reservations"
        }:
            raise legacy.StateError("PR handoff run changed before commit")
        revision = _close_revision(registry, connection, run["task_id"], run_id=run_id)
        if (
            not _close_revision_task_matches_claim_baseline(
                connection, revision, task, expected_task_sha256=run["task_sha256"]
            )
            or revision.plan_sha256 != run["plan_sha256"]
        ):
            raise legacy.StateError("PR handoff task or plan revision changed")
        if _own_pr_convergence_observation(
            workspace, run["workspace_branch"], require_full_history=require_full_history,
        ) != checkout:
            raise legacy.StateError("PR handoff checkout changed")
        if terminal:
            reason = _historical_orphaned_closeout_precondition_reason(connection, row)
            if reason:
                raise legacy.StateError(reason)
            if _runtime_registry_snapshot_identity(registry) is None:
                raise legacy.StateError("terminal PR requires authoritative registry")
            _exclude_terminal_writers(
                resources, intent, workspace, Path(repository_path), run["workspace_branch"],
            )
        else:
            lease = _coordinated_live_lease_status(run["state"], intent, resource_db=resource_db)
            if lease.get("status") != "active-bound":
                raise legacy.StateError("PR handoff requires the original live owner binding")
        _require_pr_verification_state_fence(connection, install=True)
        connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        now = legacy.utc_now()
        connection.execute(
            "UPDATE runs SET state='verifying',external_system=?,external_id=?,"
            "external_state=?,external_observed_at=?,updated_at=?,heartbeat_at=? "
            "WHERE run_id=?",
            (
                PR_VERIFICATION_SYSTEM, external_id,
                "succeeded" if publication["publication_state"] == "merged" else "running",
                now, now, run["heartbeat_at"] if terminal else now, run_id,
            ),
        )
        store.event(
            connection, "external-bound",
            {"system": PR_VERIFICATION_SYSTEM, "external_id": external_id,
             "writer_retired": True, "publication": publication,
             "retirement_sha256": retirement_sha256,
             **({"terminal_release": terminal.pins()} if terminal else {})}, run_id,
        )
        if terminal:
            # Existing release event consumed by the v7 fence. No heartbeat
            # renewal, reservation, Resource mutation or PR release receipt.
            store.event(connection, "run-heartbeat", {
                "source": "pr-verification-owner-release",
                "external_id": external_id, "envelope_sha256": run["envelope_sha256"],
                "release_receipt_sha256": terminal.release_sha256,
                "terminal_release": terminal.pins(),
            }, run_id)
            if not _pr_handoff_release_confirmed(
                connection, {**run, "external_id": external_id}, terminal=terminal,
            ):
                raise legacy.StateError("terminal PR release readback failed")
    return {
        "status": "recorded",
        "run": store.run(run_id),
        "publication": publication,
        "release_confirmed": terminal is not None,
        "does_not_establish": [
            *([] if terminal else ["lease_release"]), "task_verification", "runtime_correctness",
        ],
    }


def _pickup_journal_evidence(journal: Path, name: str, digest: str) -> dict[str, Any]:
    return _read_pickup_evidence(journal, name, digest)


def _read_pickup_evidence(journal: Path, name: str, digest: str | None) -> dict[str, Any]:
    receipt_path = journal / name
    # The private, digest-named pickup journal is the native evidence
    # transport, never an arbitrary caller-supplied path or boolean.
    for directory in (journal.parent.parent, journal.parent, journal):
        observed = directory.lstat()
        if (
            directory.resolve() != directory
            or not stat.S_ISDIR(observed.st_mode)
            or observed.st_uid != os.getuid()
            or stat.S_IMODE(observed.st_mode) != 0o700
        ):
            raise legacy.StateError("native PR retirement journal unsafe")
    descriptor = os.open(
        receipt_path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
    )
    with os.fdopen(descriptor, "rb") as stream:
        observed = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(observed.st_mode)
            or observed.st_uid != os.getuid()
            or stat.S_IMODE(observed.st_mode) != 0o600
            or observed.st_nlink != 1
            or observed.st_size > 262144
        ):
            raise legacy.StateError("native PR retirement evidence unsafe")
        raw = stream.read(262145)
    if len(raw) != observed.st_size or (
        digest is not None and hashlib.sha256(raw).hexdigest() != digest
    ):
        raise legacy.StateError("native PR retirement evidence digest mismatch")
    try:
        proof = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise legacy.StateError("native PR retirement evidence invalid") from exc
    if not isinstance(proof, dict):
        raise legacy.StateError("invalid native pickup journal object")
    return proof


def record_native_pr_writer_retirement(
    registry: Registry,
    store: StateStore,
    run_id: str,
    pull_request: int,
    expected_head: str,
    retirement_sha256: str,
    *,
    terminal: TerminalPRRelease | None = None,
    verified_audit: Callable[[str], dict[str, Any]] | None = None,
    observe_writers: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    resource_db: Path = runtime_refresh.DEFAULT_GRABOWSKI_RESOURCE_DB,
) -> dict[str, Any]:
    """Consume only the existing pickup coordinator's exact direct-writer proof.

    The native caller holds the pickup run lock and derives positive
    checkout/task/process/lease observations itself. External/scoped
    executor retirement is not inferred from a missing heartbeat.

    For a terminal release the native controller must supply independent
    journal pins, a verified audit-chain lookup, and a fresh linked-checkout
    observation (processes, tasks and leases) under the same run lock.
    Only the original terminal CAS is recorded. No owner is reacquired.
    """
    if (
        re.fullmatch(r"BUR-RUN-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{10}", run_id) is None
        or re.fullmatch(r"[0-9a-f]{64}", retirement_sha256) is None
    ):
        raise legacy.StateError("native PR retirement identity invalid")
    resource_path = runtime_refresh._validate_resource_database_path(resource_db)
    journal = resource_path.parent / "bureau-pickup" / "runs" / run_id

    if terminal:
        terminal.pins()
        if terminal.retirement_sha256 != retirement_sha256:
            raise legacy.StateError("terminal PR retirement pin mismatch")

    def verify(run: dict[str, Any], envelope: dict[str, Any]) -> str:
        proof = _pickup_journal_evidence(
            journal, f"pr-retirement-{retirement_sha256}.json", retirement_sha256,
        )
        intent = envelope["claim_intent"]
        task = envelope["task"]
        identity = {
            key: run[key] for key in (
                "run_id", "task_id", "worker_id", "task_sha256", "plan_sha256",
                "envelope_sha256", "attempt", "workspace_path", "workspace_branch",
            )
        }
        expected = {
            "schema_version": 1,
            "kind": "grabowski.bureau_pr_writer_retirement",
            "identity": identity,
            "owner_id": intent["lease_owner_id"],
            "claim_intent_sha256": intent["intent_sha256"],
            "resource_keys": intent["required_resource_keys"],
            "pull_request": pull_request,
            "head_sha": expected_head,
            "writer_kind": "direct-controller",
        }
        if (
            not isinstance(proof, dict)
            or any(proof.get(key) != value for key, value in expected.items())
            or task.get("execution", {}).get("mode") != "interactive-agent"
            or (not terminal and run["state"] not in {"assigned", "running"})
            or any(run.get(key) is not None for key in (
                "external_system", "external_id", "external_state", "external_observed_at",
            ))
            or proof.get("checkout_blocking") is not False
            or proof.get("blocking_counts") != {
                "resource_leases": 0, "tasks": 0, "processes": 0,
            }
            or type(proof.get("observed_at_unix")) is not int
            or (not terminal and not (
                0 <= datetime.now(timezone.utc).timestamp() - proof["observed_at_unix"] <= 120
            ))
        ):
            raise legacy.StateError("native PR retirement proof binding or liveness invalid")
        if terminal:
            if verified_audit is None or observe_writers is None:
                raise legacy.StateError("terminal PR requires native audit and writer observers")
            audit = verified_audit(terminal.audit_sha256)
            try:
                _check_terminal_release(
                    run, envelope, proof,
                    _pickup_journal_evidence(
                        journal, "terminal-readback.json", terminal.terminal_sha256,
                    ),
                    _pickup_journal_evidence(
                        journal, "release-result.json", terminal.release_sha256,
                    ),
                    audit, terminal,
                )
            except (TypeError, KeyError, ValueError, AttributeError) as exc:
                raise legacy.StateError("malformed terminal PR evidence") from exc
            current = observe_writers(run)
            if (
                current.get("blocking") is not False
                or current.get("blocking_counts") != proof["blocking_counts"]
            ):
                raise legacy.StateError("terminal PR writer retirement unproven")
        return retirement_sha256

    return _record_pr_verification_handoff(
        registry, store, run_id, pull_request, expected_head,
        verify_writer_retired=verify, resource_db=resource_db, terminal=terminal,
    )


def _pr_renewed(before, after):
    """Same generation, allowing only monotone heartbeat movement."""
    return (
        all(after[k] == before[k] for k in (
            "owner_id", "resource_key", "metadata_sha256", "acquired_at_unix",
        ))
        and all(type(s[k]) is int for s in (before, after)
                for k in ("acquired_at_unix", "updated_at_unix", "expires_at_unix"))
        and before["acquired_at_unix"] <= before["updated_at_unix"] < before["expires_at_unix"]
        and before["updated_at_unix"] <= after["updated_at_unix"] < after["expires_at_unix"]
        and before["expires_at_unix"] <= after["expires_at_unix"]
    )


def _pr_continuity(before, after, links):
    """Replay only the resource writer's atomic expired-owner transitions."""
    try:
        if not isinstance(links, list) or len(links) > 128:
            return False
        for expired, acquired in links:
            if (not _pr_renewed(before, expired)
                    or not _pr_renewed(acquired, acquired)
                    or acquired["resource_key"] != expired["resource_key"]
                    or acquired["owner_id"] != expired["owner_id"]
                    or expired["expires_at_unix"] > acquired["acquired_at_unix"]
                    or acquired["updated_at_unix"] != acquired["acquired_at_unix"]
                    or not isinstance(acquired["metadata_sha256"], str)
                    or re.fullmatch("[0-9a-f]{64}", acquired["metadata_sha256"]) is None):
                return False
            before = acquired
        return _pr_renewed(before, after)
    except (ValueError, KeyError, TypeError):
        return False


# Reviewed disposal of one expired generation after irreversible PR retirement.
# This pin covers the full input, including both snapshots and the reservation.
# It is not a continuity proof. Retain the reader after writer expiry for replay.
_RETIRED_EXPIRY_CASE = "4085e4c107603f8424b7ec797796c59a875e1cd344bd7aeff48edb6f59314d3a"
_RETIRED_EXPIRY_END = 1798761600  # 2027-01-01 UTC


def _native_pr_owner_release_receipt(
    run: dict[str, Any],
    envelope: dict[str, Any],
    publication: dict[str, Any],
    *,
    resource_db: Path,
) -> dict[str, Any] | None:
    """Read the exact immutable proof atomically committed by the Resource writer."""
    intent = envelope.get("claim_intent")
    binding = envelope.get("lease_binding")
    if not isinstance(intent, dict) or not isinstance(binding, dict):
        raise legacy.StateError("native PR owner release lacks coordinated binding")
    _validate_coordinated_claim_intent(intent)
    resource_path = runtime_refresh._validate_resource_database_path(resource_db)
    owner = intent["lease_owner_id"]
    keys = intent["required_resource_keys"]
    if (
        owner != f"bureau-run:{run['run_id']}"
        or binding.get("resource_db") != str(resource_path)
        or binding.get("owner_id") != owner
    ):
        raise legacy.StateError("native PR owner release resource identity mismatch")
    with sqlite3.connect(resource_path.as_uri() + "?mode=ro", uri=True) as connection:
        row = connection.execute(
            "SELECT value FROM metadata WHERE key=?",
            ("bureau-pr-owner-release-v1:" + run["run_id"],),
        ).fetchone()
    if row is None:
        return None
    try:
        receipt = json.loads(row[0])
        material = dict(receipt)
        digest = material.pop("receipt_sha256")
    except (TypeError, ValueError, KeyError) as exc:
        raise legacy.StateError("native PR owner release receipt invalid") from exc
    expected = {
        "schema_version": 1,
        "kind": "grabowski.bureau_pr_owner_release",
        "run_id": run["run_id"],
        "owner_id": owner,
        "claim_intent_sha256": intent["intent_sha256"],
        "publication_sha256": legacy.sha256_json(publication),
        "resource_keys": keys,
        "release_confirmed": True,
    }
    if (
        legacy.sha256_json(material) != digest
        or any(receipt.get(key) != value for key, value in expected.items())
        or type(receipt.get("released_at_unix")) is not int
    ):
        raise legacy.StateError("native PR owner release receipt binding drift")
    original = binding.get("lease_snapshots")
    released = receipt.get("released")
    if (
        not isinstance(original, list) or not isinstance(released, list)
        or not all(isinstance(item, dict) for item in original + released)
        or [item.get("resource_key") for item in original] != keys
        or [item.get("resource_key") for item in released] != keys
    ):
        raise legacy.StateError("native PR owner release snapshots incomplete")
    if "unproven_history_expiry" in receipt:
        case = legacy.sha256_json([
            "retired-pr-expiry-v1", run["run_id"], intent["intent_sha256"],
            expected["publication_sha256"], original, released, run.get("reservations"),
        ])
        if (
            case != _RETIRED_EXPIRY_CASE
            or receipt["unproven_history_expiry"] != case
            or "reentries" in receipt
            or run.get("external_state") != "succeeded"
            or not released
            or not max(item["expires_at_unix"] for item in released)
            < receipt["released_at_unix"] < _RETIRED_EXPIRY_END
        ):
            raise legacy.StateError("retired PR expiry decision drift")
        return receipt
    histories = receipt.get("reentries", {})
    if not isinstance(histories, dict) or set(histories).difference(keys):
        raise legacy.StateError("native PR owner release history keys invalid")
    for before, after in zip(original, released, strict=True):
        if (after.get("owner_id") != owner
                or not _pr_continuity(before, after, histories.get(before["resource_key"], []))):
            raise legacy.StateError("native PR owner release original lineage drift")
    return receipt


def reconcile_pr_handoff_release(
    store: StateStore,
    run_id: str,
    *,
    resource_db: Path = runtime_refresh.DEFAULT_GRABOWSKI_RESOURCE_DB,
) -> dict[str, Any]:
    """Converge the existing verification run from the primary Resource receipt."""
    run = store.run(run_id)
    if run.get("state") != "verifying" or run.get("external_system") != PR_VERIFICATION_SYSTEM:
        raise legacy.StateError("PR handoff release reconciliation requires a verification run")
    with store.connect() as connection:
        publication = _pr_handoff_publication(connection, run)
        if _pr_handoff_release_confirmed(connection, run):
            return {"status": "already-confirmed", "run": run}
    envelope = _claim_bound_envelope(store, run_id, run["envelope_sha256"])
    receipt = _native_pr_owner_release_receipt(
        run, envelope, publication, resource_db=resource_db,
    )
    if receipt is None:
        return {"status": "release-pending", "run": run}
    return _confirm_pr_handoff_owner_release(
        store, run_id, resource_db=resource_db,
        verify_native_release=lambda *_: receipt,
    )


def _confirm_pr_handoff_owner_release(
    store: StateStore,
    run_id: str,
    *,
    verify_native_release: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
    resource_db: Path = runtime_refresh.DEFAULT_GRABOWSKI_RESOURCE_DB,
) -> dict[str, Any]:
    """Confirm the native coordinator's exact owner-CAS release, not lease expiry.

    The release verifier belongs to the existing native pickup coordinator.
    It must read the authoritative bound release receipt, not accept a caller
    assertion. Missing rows alone never authorize this transition.
    """
    run = store.run(run_id)
    if run.get("state") != "verifying" or run.get("external_system") != PR_VERIFICATION_SYSTEM:
        raise legacy.StateError("PR handoff release requires a verifying publication run")
    envelope = _claim_bound_envelope(store, run_id, run["envelope_sha256"])
    intent = envelope.get("claim_intent")
    binding = envelope.get("lease_binding")
    if not isinstance(intent, dict) or not isinstance(binding, dict):
        raise legacy.StateError("PR handoff release requires a coordinated claim")
    _validate_coordinated_claim_intent(intent)
    if binding.get("resource_db") != str(resource_db.resolve()):
        raise legacy.StateError("PR handoff release resource store mismatch")
    with store.connect() as connection:
        _pr_handoff_publication(connection, run)
        if _pr_handoff_release_confirmed(connection, run):
            return {"status": "already-confirmed", "run": run}
    receipt = verify_native_release(run, envelope)
    keys = intent["required_resource_keys"]
    if (
        not isinstance(receipt, dict)
        or receipt.get("owner_id") != intent["lease_owner_id"]
        or receipt.get("resource_keys") != keys
        or receipt.get("claim_intent_sha256") != intent["intent_sha256"]
        or receipt.get("run_id") != run_id
        or receipt.get("release_confirmed") is not True
    ):
        raise legacy.StateError("PR handoff native release receipt mismatch")
    digest = legacy.sha256_json(receipt)
    # The existing resource writer barrier orders the final readback before
    # the StateStore CAS. No lease row is written or removed by Bureau here.
    with _runtime_closeout_resource_write_barrier(resource_db, run_id=run_id) as resources:
        if resources.execute(
            "SELECT 1 FROM leases WHERE owner_id=? LIMIT 1", (intent["lease_owner_id"],)
        ).fetchone():
            raise legacy.StateError("PR handoff original owner still has resource rows")
        with store.immediate() as connection:
            row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None or store.public_run(row) != {
                key: value for key, value in run.items() if key != "reservations"
            }:
                raise legacy.StateError("PR handoff release run changed before commit")
            publication = _pr_handoff_publication(connection, run)
            if _pr_handoff_release_confirmed(connection, run):
                return {"status": "already-confirmed", "run": run}
            if "unproven_history_expiry" in receipt and (
                store._run_on(connection, run_id)["reservations"] != run["reservations"]
                or legacy.sha256_json(publication) != receipt["publication_sha256"]
            ):
                raise legacy.StateError("retired PR reservation or publication changed")
            connection.execute("DELETE FROM reservations WHERE run_id=?", (run_id,))
            store.event(connection, "run-heartbeat", {
                "source": "pr-verification-owner-release",
                "external_id": run["external_id"],
                "envelope_sha256": run["envelope_sha256"],
                "release_receipt_sha256": digest,
            }, run_id)
    return {"status": "confirmed", "run": store.run(run_id),
            "release_receipt_sha256": digest}


def fail_run(
    store: StateStore, run_id: str, error: str, state: str = "failed", *,
    require_unbound: bool = False, expected_assignment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if state not in {"failed", "cancelled", "orphaned"}:
        raise legacy.StateError(f"invalid terminal state {state}")
    with store.immediate() as connection:
        row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None or row["state"] not in legacy.ACTIVE_STATES:
            raise legacy.StateError(f"run {run_id} is not active")
        if expected_assignment is not None:
            # Only the operator can attest absence of external effects. Match
            # its exact unstarted assignment again under our writer lock.
            current = store._run_on(connection, run_id)
            if (not isinstance(expected_assignment, dict)
                    or legacy.canonical_json(current) != legacy.canonical_json(expected_assignment)
                    or state != "cancelled" or row["state"] != "assigned"
                    or row["dispatch_request_id"] != f"{run_id}:dispatch-1"
                    or not current["reservations"] or row["error"] is not None
                    or any(row[key] is not None for key in (
                        "external_system", "external_id", "external_state",
                        "external_observed_at",
                    ))):
                raise legacy.StateError("unstarted assignment changed")
            frozen = json.loads(row["envelope_json"])
            if (legacy.sha256_json(frozen) != row["envelope_sha256"]
                    or frozen["task"]["execution"]["mode"] != "interactive-agent"):
                raise legacy.StateError("expected an interactive assignment")
        # A concurrent sender may already have reached verification since preflight.
        if require_unbound and row["external_system"] is not None:
            raise legacy.StateError("external dispatch superseded preflight; reconcile only")
        if grabowski_execution_pending(store.public_run(row)):
            raise legacy.StateError("Grabowski execution pending; reconcile only")
        connection.execute(
            "UPDATE runs SET state=?,error=?,updated_at=? WHERE run_id=?",
            (state, error, legacy.utc_now(), run_id),
        )
        connection.execute("DELETE FROM reservations WHERE run_id=?", (run_id,))
        store.event(connection, "run-failed", {"state": state, "error": error}, run_id)
    result = store.run(run_id)
    with store.connect() as connection:
        envelope_row = connection.execute(
            "SELECT envelope_json FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
    if envelope_row is not None:
        envelope = json.loads(envelope_row["envelope_json"])
        result["lease_release"] = coordinated_lease_release_projection(envelope)
    return result


def coordinated_claim_intent_readback(
    store: StateStore, idempotency_key: str
) -> dict[str, Any]:
    """Read back the exact durable state for one idempotent claim-intent request."""
    issuance = store.claim_intent_issuance_by_idempotency_key(idempotency_key)
    if issuance is None:
        return {
            "schema_version": 1,
            "status": "not-issued",
            "idempotency_key": idempotency_key,
            "safe_to_retry_same_key": True,
            "does_not_establish": ["claim_intent_issuance", "Bureau claim"],
        }
    intent = issuance["intent"]
    contract = issuance["mutation_contract"]
    with store.connect() as connection:
        row = connection.execute(
            "SELECT * FROM runs WHERE run_id=?", (issuance["run_id"],)
        ).fetchone()
    expired = issuance["expires_at_unix"] <= int(
        datetime.now(timezone.utc).timestamp()
    )
    if row is None:
        return {
            "schema_version": 1,
            "status": "issued-uncommitted",
            "idempotency_key": idempotency_key,
            "expired": expired,
            "issuance": issuance,
            "intent": intent,
            "mutation_contract": contract,
            "claim_commit_handoff": coordinated_claim_commit_handoff(
                intent, contract
            ),
            "safe_to_retry_same_key": True,
            "next_action": (
                "issue-new-intent-with-new-explicit-idempotency-key"
                if expired
                else "claim-commit"
            ),
            "does_not_establish": ["Bureau claim", "workspace creation"],
        }
    run = store.public_run(row)
    return {
        "schema_version": 1,
        "status": "run-observed",
        "idempotency_key": idempotency_key,
        "expired": expired,
        "issuance": issuance,
        "intent": intent,
        "mutation_contract": contract,
        "run": run,
        "safe_to_retry_same_key": True,
        "next_action": "claim-coordination-status",
        "does_not_establish": ["external dispatch success", "task completion"],
    }


def _claim_bound_envelope(
    store: StateStore,
    run_id: str,
    expected_sha256: str,
) -> dict[str, Any]:
    with store.connect() as connection:
        row = connection.execute(
            "SELECT envelope_json,envelope_sha256 FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
    if row is None:
        raise legacy.StateError(f"unknown run {run_id}")
    try:
        envelope = json.loads(row["envelope_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise legacy.StateError(f"run {run_id} has invalid envelope JSON") from exc
    if not isinstance(envelope, dict):
        raise legacy.StateError(f"run {run_id} envelope root must be an object")
    observed_sha256 = legacy.sha256_json(envelope)
    if row["envelope_sha256"] != expected_sha256 or observed_sha256 != expected_sha256:
        raise legacy.StateError(f"run {run_id} envelope integrity mismatch")
    return envelope


def _runtime_closeout_validate_lease(
    intent: dict[str, Any],
    *,
    owner_id: str,
    task_id: str,
    run_id: str,
    resource_db: Path,
    min_remaining_seconds: int,
    required_metadata: dict[str, Any],
    failure_code: str,
    failure_message: str,
) -> dict[str, Any]:
    try:
        return runtime_refresh.validate_live_lease_binding(
            intent,
            {"owner_id": owner_id, "task_id": task_id},
            resource_db=resource_db,
            min_remaining_seconds=min_remaining_seconds,
            required_metadata=required_metadata,
        )
    except runtime_refresh.RuntimeRefreshError as exc:
        raise RunStateConflict(
            failure_code,
            failure_message,
            run_id=run_id,
            details={"lease_error": exc.as_dict()},
        ) from exc


@contextmanager
def _runtime_closeout_resource_write_barrier(
    resource_db: Path, *, run_id: str
) -> Iterator[sqlite3.Connection]:
    """Serialize lease writers across the final historical closeout CAS."""
    try:
        database = runtime_refresh._validate_resource_database_path(resource_db)
    except runtime_refresh.RuntimeRefreshError as exc:
        raise RunStateConflict(
            "historical-orphaned-pickup-lease-barrier-invalid",
            "historical closeout could not validate the pickup lease database",
            run_id=run_id,
            details={"lease_error": exc.as_dict()},
        ) from exc

    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(database, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("PRAGMA query_only=ON")
    except sqlite3.Error as exc:
        if connection is not None:
            connection.close()
        raise RunStateConflict(
            "historical-orphaned-pickup-lease-barrier-unavailable",
            "historical closeout could not serialize pickup lease writers",
            run_id=run_id,
            details={"error": str(exc)},
        ) from exc

    try:
        yield connection
    finally:
        with suppress(sqlite3.Error):
            connection.rollback()
        connection.close()


def _runtime_closeout_release_bindings(
    bindings: list[dict[str, Any]],
) -> dict[str, Any]:
    """Release only exact, unchanged lease rows after terminal readback."""
    concrete = [binding for binding in bindings if binding.get("lease_snapshots")]
    if not concrete:
        return {"released": True, "resource_keys": [], "bindings": []}

    database_paths = {str(binding.get("resource_db")) for binding in concrete}
    if len(database_paths) != 1:
        raise legacy.StateError(
            "runtime closeout lease bindings use different resource stores"
        )
    resource_db = runtime_refresh._validate_resource_database_path(
        Path(database_paths.pop())
    )

    snapshots: list[dict[str, Any]] = []
    for binding in concrete:
        value = binding.get("lease_snapshots")
        if not isinstance(value, list):
            raise legacy.StateError(
                "runtime closeout lease binding has invalid snapshots"
            )
        snapshots.extend(value)
    keys = [str(item.get("resource_key", "")) for item in snapshots]
    if any(not key for key in keys) or len(keys) != len(set(keys)):
        raise legacy.StateError(
            "runtime closeout lease bindings contain invalid or duplicate resources"
        )

    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(resource_db, timeout=5, isolation_level=None)
        connection.execute("BEGIN IMMEDIATE")
        for snapshot in snapshots:
            row = connection.execute(
                "SELECT owner_id,acquired_at_unix,updated_at_unix,expires_at_unix,"
                "metadata_sha256 FROM leases WHERE resource_key=?",
                (snapshot["resource_key"],),
            ).fetchone()
            expected = (
                snapshot["owner_id"],
                snapshot["acquired_at_unix"],
                snapshot["updated_at_unix"],
                snapshot["expires_at_unix"],
                snapshot["metadata_sha256"],
            )
            if row != expected:
                raise legacy.StateError(
                    "runtime closeout lease changed before release: "
                    f"{snapshot['resource_key']}"
                )
        for snapshot in snapshots:
            cursor = connection.execute(
                "DELETE FROM leases WHERE resource_key=? AND owner_id=? "
                "AND acquired_at_unix=? AND updated_at_unix=? AND expires_at_unix=? "
                "AND metadata_sha256=?",
                (
                    snapshot["resource_key"],
                    snapshot["owner_id"],
                    snapshot["acquired_at_unix"],
                    snapshot["updated_at_unix"],
                    snapshot["expires_at_unix"],
                    snapshot["metadata_sha256"],
                ),
            )
            if cursor.rowcount != 1:
                raise legacy.StateError(
                    "runtime closeout lease disappeared during release: "
                    f"{snapshot['resource_key']}"
                )
        connection.commit()
    except legacy.StateError:
        if connection is not None:
            with suppress(sqlite3.Error):
                connection.rollback()
        raise
    except sqlite3.Error as exc:
        if connection is not None:
            with suppress(sqlite3.Error):
                connection.rollback()
        raise legacy.StateError(
            f"runtime closeout lease release failed: {exc}"
        ) from exc
    finally:
        if connection is not None:
            connection.close()

    return {
        "released": True,
        "resource_keys": sorted(keys),
        "bindings": [
            binding.get("lease_binding_sha256") for binding in concrete
        ],
    }


def _runtime_closeout_read_evidence(path: Path, *, run_id: str) -> dict[str, Any]:
    """Read one bounded evidence object through a no-follow file descriptor."""
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise RunStateConflict(
            "runtime-closeout-evidence-invalid",
            "secure no-follow evidence reads are unavailable on this platform",
            run_id=run_id,
        )
    descriptor: int | None = None
    try:
        descriptor = os.open(path, os.O_RDONLY | nofollow)
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 1_048_576:
            raise RunStateConflict(
                "runtime-closeout-evidence-invalid",
                "completion evidence must be a bounded regular non-symlink JSON file",
                run_id=run_id,
            )
        with os.fdopen(descriptor, "rb", closefd=True) as stream:
            descriptor = None
            payload = stream.read(1_048_577)
    except RunStateConflict:
        raise
    except OSError as exc:
        raise RunStateConflict(
            "runtime-closeout-evidence-invalid",
            f"completion evidence is unavailable: {exc}",
            run_id=run_id,
        ) from exc
    finally:
        if descriptor is not None:
            with suppress(OSError):
                os.close(descriptor)
    if len(payload) > 1_048_576:
        raise RunStateConflict(
            "runtime-closeout-evidence-invalid",
            "completion evidence exceeds the 1 MiB closeout limit",
            run_id=run_id,
        )
    try:
        evidence = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RunStateConflict(
            "runtime-closeout-evidence-invalid",
            str(exc),
            run_id=run_id,
        ) from exc
    if not isinstance(evidence, dict):
        raise RunStateConflict(
            "runtime-closeout-evidence-invalid",
            "completion evidence must be a JSON object",
            run_id=run_id,
        )
    return evidence


def runtime_closeout(
    store: StateStore,
    run_id: str,
    evidence_path: Path,
    *,
    resource_db: Path = runtime_refresh.DEFAULT_GRABOWSKI_RESOURCE_DB,
) -> dict[str, Any]:
    """Close one active run through the deployed runtime's typed closure authority.

    Exact Registry truth comes from the digest-bound canonical snapshot already
    named by the deployed runtime manifest. Evidence must be the canonical
    revision-bound StateStore bundle for this run. This path never deploys Bureau,
    rewrites Git refs, invents source authentication, or force-releases leases.
    """
    from . import acceptance as acceptance_module
    from . import closure_observer
    from . import runtime_identity as runtime_identity_module

    run = store.run(run_id)
    historical_orphaned_repository_rebind = (
        run.get("state") == "orphaned"
        and run.get("error") == ORPHANED_STALE_WORKER_ERROR
    )
    if (
        run.get("state") not in legacy.ACTIVE_STATES
        and not historical_orphaned_repository_rebind
    ):
        raise RunStateConflict(
            "runtime-closeout-run-not-active",
            f"run {run_id} is not active or an eligible historical orphan",
            run_id=run_id,
            details={"state": run.get("state"), "error": run.get("error")},
        )

    envelope = _claim_bound_envelope(
        store, run_id, str(run["envelope_sha256"])
    )
    intent = envelope.get("claim_intent")
    if not isinstance(intent, dict):
        raise RunStateConflict(
            "runtime-closeout-pickup-lease-required",
            "exact-runtime closeout requires a coordinated pickup lease binding",
            run_id=run_id,
        )
    _validate_coordinated_claim_intent(intent)

    expected_evidence_path = (
        store.state_root.resolve()
        / closure_observer.EVIDENCE_DIRECTORY
        / f"{run_id}.json"
    )
    provided_evidence_path = evidence_path.expanduser()
    if (
        not provided_evidence_path.is_absolute()
        or provided_evidence_path != expected_evidence_path
    ):
        raise RunStateConflict(
            "runtime-closeout-evidence-path-invalid",
            "exact-runtime closeout requires the canonical StateStore evidence bundle path",
            run_id=run_id,
            details={
                "expected_path": str(expected_evidence_path),
                "observed_path": str(provided_evidence_path),
            },
        )
    try:
        evidence_root_stat = expected_evidence_path.parent.lstat()
    except OSError as exc:
        raise RunStateConflict(
            "runtime-closeout-evidence-path-invalid",
            f"canonical acceptance evidence directory is unavailable: {exc}",
            run_id=run_id,
        ) from exc
    if (
        stat.S_ISLNK(evidence_root_stat.st_mode)
        or not stat.S_ISDIR(evidence_root_stat.st_mode)
        or evidence_root_stat.st_uid != os.geteuid()
    ):
        raise RunStateConflict(
            "runtime-closeout-evidence-path-invalid",
            "canonical acceptance evidence directory is not a trusted real directory",
            run_id=run_id,
        )
    bundle = _runtime_closeout_read_evidence(provided_evidence_path, run_id=run_id)
    expected_bundle = {
        "schema_version": 1,
        "kind": closure_observer.EVIDENCE_BUNDLE_KIND,
        "run_id": run_id,
        "task_id": run.get("task_id"),
        "task_sha256": run.get("task_sha256"),
        "plan_sha256": run.get("plan_sha256"),
    }
    mismatched_bundle_fields = {
        key: {"expected": value, "observed": bundle.get(key)}
        for key, value in expected_bundle.items()
        if bundle.get(key) != value
    }
    if mismatched_bundle_fields:
        raise RunStateConflict(
            "runtime-closeout-evidence-binding-invalid",
            "completion evidence bundle does not match the active run revision",
            run_id=run_id,
            details={"mismatched": mismatched_bundle_fields},
        )
    evidence = bundle.get("evidence")
    if not isinstance(evidence, dict):
        raise RunStateConflict(
            "runtime-closeout-evidence-invalid",
            "completion evidence bundle must contain an evidence object",
            run_id=run_id,
        )
    context = runtime_identity_module.deployed_runtime_closeout_context(
        state_path=store.path
    )
    if context.get("status") != "ready":
        raise RunStateConflict(
            "runtime-closeout-runtime-identity-invalid",
            "deployed Bureau runtime identity is not valid for closeout",
            run_id=run_id,
            details={"runtime_context": context},
        )
    deployed_commit = str(context["source_commit"])
    canonical_value = context.get("canonical_registry_root")
    if not isinstance(canonical_value, str) or not canonical_value:
        raise RunStateConflict(
            "runtime-closeout-canonical-registry-unavailable",
            "deployed runtime has no canonical Registry snapshot for closeout",
            run_id=run_id,
        )
    canonical_registry_root = Path(canonical_value).expanduser().resolve()

    def exact_registry_binding() -> tuple[dict[str, Any], Registry]:
        identity = runtime_identity_module.bureau_runtime_identity(
            canonical_registry_root,
            state_path=store.path,
            module_path=Path(str(context["module_path"])),
        )
        registry_identity = identity.get("registry", {})
        compatibility = identity.get("compatibility", {})
        if (
            identity.get("manifest", {}).get("valid") is not True
            or registry_identity.get("role") != "canonical-runtime-snapshot"
            or compatibility.get("status") != "canonical-read-only"
            or registry_identity.get("head") != deployed_commit
            or registry_identity.get("dirty") is not False
        ):
            raise RunStateConflict(
                "runtime-closeout-exact-identity-mismatch",
                "canonical runtime Registry snapshot no longer matches the deployed runtime",
                run_id=run_id,
                details={"runtime_identity": identity},
            )
        exact_registry = Registry.load(canonical_registry_root)
        with store.connect() as connection:
            revision = _close_revision(
                exact_registry,
                connection,
                str(run["task_id"]),
                run_id=run_id,
            )
            claimed_task = envelope.get("task")
            if historical_orphaned_repository_rebind:
                run_row = connection.execute(
                    "SELECT * FROM runs WHERE run_id=?", (run_id,)
                ).fetchone()
                if run_row is None:
                    raise RunStateConflict(
                        "unknown-run", f"unknown run {run_id}", run_id=run_id
                    )
                historical_reason = _historical_orphaned_closeout_precondition_reason(
                    connection, run_row
                )
                if historical_reason is not None:
                    raise RunStateConflict(
                        "historical-orphaned-closeout-ineligible",
                        historical_reason,
                        run_id=run_id,
                    )
                task_revision_matches = _historical_orphaned_repository_rebind_matches(
                    connection,
                    revision,
                    claimed_task if isinstance(claimed_task, dict) else None,
                    run_row,
                )
            else:
                task_revision_matches = _close_revision_task_matches_claim_baseline(
                    connection,
                    revision,
                    claimed_task if isinstance(claimed_task, dict) else None,
                    expected_task_sha256=str(run.get("task_sha256") or ""),
                )
        revision_details = {
            "task_authority": revision.task_authority,
            "task_spec_revision": revision.task_spec_revision,
            "task_spec_sha256": revision.task_spec_sha256,
        }
        if not task_revision_matches:
            raise RunStateConflict(
                "task-revision-changed",
                "authoritative task revision differs from the run baseline",
                run_id=run_id,
                details={
                    "expected_task_sha256": run.get("task_sha256"),
                    "observed_task_sha256": revision.task_sha256,
                    **revision_details,
                },
            )
        if revision.plan_sha256 != run.get("plan_sha256"):
            raise RunStateConflict(
                "plan-revision-changed",
                "authoritative plan revision differs from the run baseline",
                run_id=run_id,
                details={
                    "expected_plan_sha256": run.get("plan_sha256"),
                    "observed_plan_sha256": revision.plan_sha256,
                    **revision_details,
                },
            )
        return identity, exact_registry

    exact_registry_binding()

    pickup_metadata = {
        "task_id": intent["task_id"],
        "run_id": intent["run_id"],
        "claim_intent_sha256": intent["intent_sha256"],
    }
    pickup_binding: dict[str, Any] | None = None
    historical_pickup_status: dict[str, Any] | None = None
    if historical_orphaned_repository_rebind:
        historical_pickup_status = _historical_pickup_lease_status(
            intent, resource_db=resource_db
        )
        if historical_pickup_status.get("status") not in {
            "terminal-released-or-expired",
            "not-required",
        }:
            raise RunStateConflict(
                "historical-orphaned-pickup-lease-still-live",
                (
                    "historical closeout requires all execution pickup leases "
                    "to be released or expired"
                ),
                run_id=run_id,
                details={"pickup_lease": historical_pickup_status},
            )
    else:
        pickup_binding = _runtime_closeout_validate_lease(
            intent,
            owner_id=intent["lease_owner_id"],
            task_id=intent["task_id"],
            run_id=run_id,
            resource_db=resource_db,
            min_remaining_seconds=180,
            required_metadata=pickup_metadata,
            failure_code="runtime-closeout-pickup-lease-invalid",
            failure_message="required coordinated pickup leases are missing or drifted",
        )

    state_root = store.state_root.resolve()
    closeout_parent = state_root / "runtime-closeout"
    closeout_root = closeout_parent / run_id
    if closeout_parent.is_symlink() or closeout_root.is_symlink():
        raise RunStateConflict(
            "runtime-closeout-temp-root-invalid",
            "runtime closeout path may not contain a symlink",
            run_id=run_id,
        )
    resolved_closeout_root = closeout_root.resolve(strict=False)
    if (
        resolved_closeout_root.parent != closeout_parent.resolve(strict=False)
        or state_root not in resolved_closeout_root.parents
    ):
        raise RunStateConflict(
            "runtime-closeout-temp-root-invalid",
            "runtime closeout path escaped the canonical StateStore root",
            run_id=run_id,
        )

    closeout_owner = f"bureau-runtime-closeout:{run_id}"
    closeout_key = f"path:{resolved_closeout_root}"
    closeout_intent = {"required_resource_keys": [closeout_key]}
    closeout_metadata = {
        "task_id": str(run["task_id"]),
        "run_id": run_id,
        "operation": "runtime-closeout",
    }
    closeout_binding = _runtime_closeout_validate_lease(
        closeout_intent,
        owner_id=closeout_owner,
        task_id=str(run["task_id"]),
        run_id=run_id,
        resource_db=resource_db,
        min_remaining_seconds=180,
        required_metadata=closeout_metadata,
        failure_code="runtime-closeout-temporary-lease-invalid",
        failure_message="required temporary closeout lease is missing or drifted",
    )

    try:
        closeout_parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        closeout_root.mkdir(mode=0o700, exist_ok=True)
    except OSError as exc:
        raise RunStateConflict(
            "runtime-closeout-temp-root-invalid",
            f"runtime closeout path could not be prepared: {exc}",
            run_id=run_id,
        ) from exc
    if (
        closeout_parent.is_symlink()
        or closeout_root.is_symlink()
        or not closeout_root.is_dir()
        or closeout_parent.stat().st_uid != os.geteuid()
        or closeout_root.stat().st_uid != os.geteuid()
    ):
        raise RunStateConflict(
            "runtime-closeout-temp-root-invalid",
            "runtime closeout path is not owned by the current user",
            run_id=run_id,
        )
    if any(closeout_root.iterdir()):
        raise RunStateConflict(
            "runtime-closeout-temp-root-not-empty",
            "runtime closeout root contains pre-existing artifacts",
            run_id=run_id,
        )

    success_payload: dict[str, Any] | None = None
    try:
        exact_identity, exact_registry = exact_registry_binding()
        if historical_orphaned_repository_rebind:
            historical_pickup_status = _historical_pickup_lease_status(
                intent, resource_db=resource_db
            )
            if historical_pickup_status.get("status") not in {
                "terminal-released-or-expired",
                "not-required",
            }:
                raise RunStateConflict(
                    "historical-orphaned-pickup-lease-still-live",
                    "historical execution pickup leases became live before completion",
                    run_id=run_id,
                    details={"pickup_lease": historical_pickup_status},
                )
        else:
            pickup_binding = _runtime_closeout_validate_lease(
                intent,
                owner_id=intent["lease_owner_id"],
                task_id=intent["task_id"],
                run_id=run_id,
                resource_db=resource_db,
                min_remaining_seconds=120,
                required_metadata=pickup_metadata,
                failure_code="runtime-closeout-pickup-lease-invalid",
                failure_message="required coordinated pickup leases changed before completion",
            )
        closeout_binding = _runtime_closeout_validate_lease(
            closeout_intent,
            owner_id=closeout_owner,
            task_id=str(run["task_id"]),
            run_id=run_id,
            resource_db=resource_db,
            min_remaining_seconds=120,
            required_metadata=closeout_metadata,
            failure_code="runtime-closeout-temporary-lease-invalid",
            failure_message="temporary closeout lease changed before completion",
        )

        unavailable: list[dict[str, Any]] = []
        try:
            authentication_records = closure_observer.authenticate_state_evidence(
                run,
                envelope,
                evidence,
                store=store,
                authentication_unavailable=unavailable,
            )
        except closure_observer.EvidenceAdapterUnavailable as exc:
            raise RunStateConflict(
                "runtime-closeout-evidence-authentication-unavailable",
                "a typed acceptance evidence source could not be authenticated",
                run_id=run_id,
                details={"adapter": exc.payload()},
            ) from exc
        if unavailable:
            raise RunStateConflict(
                "runtime-closeout-evidence-authentication-unavailable",
                "typed acceptance evidence lacks independent source authentication",
                run_id=run_id,
                details={"unavailable": unavailable},
            )

        if historical_orphaned_repository_rebind:
            claimed_task = envelope.get("task")
            if not isinstance(claimed_task, dict):
                raise RunStateConflict(
                    "historical-orphaned-envelope-invalid",
                    "historical run has no claim-bound task snapshot",
                    run_id=run_id,
                )
            try:
                validate_acceptance_contract(claimed_task)
            except AcceptanceContractError as exc:
                raise RunStateConflict(
                    "runtime-closeout-evidence-not-terminalizing",
                    "historical run acceptance contract is invalid",
                    run_id=run_id,
                    details={"error": str(exc)},
                ) from exc
            criteria = claimed_task.get("acceptance")
            if not isinstance(criteria, list):
                criteria = []
            evaluation = acceptance_module.evaluate_acceptance(
                criteria,
                evidence,
                task_id=str(run["task_id"]),
                run_id=run_id,
                task_sha256=str(run["task_sha256"]),
                plan_sha256=run.get("plan_sha256"),
                authenticated_criterion_ids=frozenset(authentication_records),
            )
            if (
                evaluation.get("state") != acceptance_module.PASSED
                or evaluation.get("automatic_terminalization") is not True
            ):
                raise RunStateConflict(
                    "runtime-closeout-evidence-not-terminalizing",
                    "typed acceptance did not authorize historical terminalization",
                    run_id=run_id,
                    details={"evaluation": evaluation},
                )
            completion_evidence: dict[str, Any] = {}
            for criterion_id, item in evidence.items():
                if isinstance(item, dict):
                    copied = dict(item)
                    authentication = authentication_records.get(str(criterion_id))
                    if isinstance(authentication, dict):
                        copied["_source_authentication"] = dict(authentication)
                    completion_evidence[str(criterion_id)] = copied
                else:
                    completion_evidence[str(criterion_id)] = item
            with _runtime_closeout_resource_write_barrier(
                resource_db, run_id=run_id
            ):
                historical_pickup_status = _historical_pickup_lease_status(
                    intent, resource_db=resource_db
                )
                if historical_pickup_status.get("status") not in {
                    "terminal-released-or-expired",
                    "not-required",
                }:
                    raise RunStateConflict(
                        "historical-orphaned-pickup-lease-still-live",
                        (
                            "historical execution pickup leases became live at "
                            "the terminal mutation boundary"
                        ),
                        run_id=run_id,
                        details={"pickup_lease": historical_pickup_status},
                    )
                completed = _complete_run_after_typed_evaluation(
                    exact_registry,
                    store,
                    run_id,
                    completion_evidence,
                    historical_orphaned_repository_rebind=True,
                )
            observation = {
                "state": "terminalized",
                "evaluation": evaluation,
                "completion": completed,
            }
        else:
            observation = closure_observer.reconcile_run(
                exact_registry,
                store,
                run_id,
                evidence,
                authenticated_criterion_ids=frozenset(authentication_records),
                authentication_records=authentication_records,
            )
            if observation.get("state") != "terminalized":
                raise RunStateConflict(
                    "runtime-closeout-evidence-not-terminalizing",
                    "typed acceptance did not authorize terminalization",
                    run_id=run_id,
                    details={"observation": observation},
                )

        readback = store.run(run_id)
        if readback.get("state") != "succeeded":
            raise legacy.StateError(
                "runtime closeout did not reach authoritative succeeded state"
            )
        with store.connect() as connection:
            receipt_row = connection.execute(
                "SELECT receipt_json,receipt_sha256 FROM receipts WHERE run_id=?",
                (run_id,),
            ).fetchone()
        if receipt_row is None:
            raise legacy.StateError(
                "runtime closeout succeeded without a durable completion receipt"
            )
        receipt = _load_validated_stored_receipt(
            exact_registry, run_id, receipt_row
        )
        for field in (
            "task_id",
            "task_sha256",
            "plan_sha256",
            "envelope_sha256",
        ):
            if receipt.get(field) != run.get(field):
                raise legacy.StateError(
                    f"runtime closeout receipt binding mismatch: {field}"
                )

        try:
            closeout_root.rmdir()
        except OSError as exc:
            raise legacy.StateError(
                "runtime closeout succeeded but temporary root cleanup failed: "
                f"{exc}"
            ) from exc
        if closeout_root.exists():
            raise legacy.StateError(
                "runtime closeout succeeded but temporary resources remain"
            )
        release_bindings = [closeout_binding]
        if pickup_binding is not None:
            release_bindings.insert(0, pickup_binding)
        lease_release = _runtime_closeout_release_bindings(release_bindings)
        success_payload = {
            "schema_version": 1,
            "kind": "bureau_runtime_closeout_receipt",
            "status": "succeeded",
            "run_id": run_id,
            "task_id": run["task_id"],
            "deployed_source_commit": deployed_commit,
            "runtime_release_id": context["release_id"],
            "exact_registry_head": exact_identity["registry"]["head"],
            "exact_registry_dirty": exact_identity["registry"]["dirty"],
            "canonical_registry_root": str(canonical_registry_root),
            "canonical_registry_tree_sha256": context.get(
                "canonical_registry_tree_sha256"
            ),
            "evidence_bundle_sha256": legacy.sha256_json(bundle),
            "authenticated_criterion_ids": sorted(authentication_records),
            "completion_receipt_sha256": receipt["receipt_sha256"],
            "authoritative_run_state": readback["state"],
            "historical_orphaned_repository_rebind": historical_orphaned_repository_rebind,
            "historical_pickup_lease_status": historical_pickup_status,
            "lease_release": lease_release,
            "temporary_resources_removed": True,
            "does_not_establish": [
                "runtime-deployment",
                "deployment-intent-mutation",
                "registry-checkout-mutation",
                "foreign-lease-release-authority",
                "force-release-authority",
                "manual-evidence-authentication-authority",
            ],
        }
    finally:
        if success_payload is None:
            with suppress(OSError):
                closeout_root.rmdir()

    if success_payload is None:
        raise legacy.StateError("runtime closeout ended without a result")
    return success_payload

def grabowski_handoff(registry: Registry, store: StateStore, run_id: str) -> dict[str, Any]:
    run = store.run(run_id)
    envelope = _claim_bound_envelope(store, run_id, run["envelope_sha256"])
    task_raw = envelope.get("task")
    if not isinstance(task_raw, dict):
        raise legacy.StateError(f"run {run_id} has no claim-bound task snapshot")
    task = _task_from_authoritative_spec(task_raw, run["task_sha256"])
    if task.id != run["task_id"]:
        raise legacy.StateError(f"run {run_id} claim-bound task id mismatch")
    if task.sha256 != run["task_sha256"]:
        raise legacy.StateError(f"run {run_id} claim-bound task revision mismatch")
    missing_claim_resources = sorted(
        {claim.resource for claim in task.claims if claim.resource not in registry.resources}
    )
    if missing_claim_resources:
        raise legacy.StateError(
            f"run {run_id} claim-bound task references unknown resources: "
            + ", ".join(missing_claim_resources)
        )
    # Coordinated runs already freeze the concrete lease projection in their
    # hash-bound envelope. Never recompute it after a policy/runtime change.
    intent = envelope.get("claim_intent")
    if isinstance(intent, dict):
        required_keys = intent.get("required_resource_keys")
        if not isinstance(required_keys, list) or not all(
            isinstance(key, str) and key for key in required_keys
        ):
            raise legacy.StateError(f"run {run_id} has invalid claim-bound resource keys")
        keys = set(required_keys)
    else:
        keys = grabowski_resource_keys_for_task(registry.resources, task)
    if task.mode == "grabowski-task" and not keys:
        raise legacy.StateError(
            f"run {run_id} claim-bound grabowski-task has no Grabowski resource keys"
        )
    result: dict[str, Any] = {
        "origin_ref": f"bureau:{run_id}",
        "request_id": run["dispatch_request_id"] or f"{run_id}:dispatch-1",
        "run_id": run_id,
        "task_id": task.id,
        "task_sha256": run["task_sha256"],
        "plan_sha256": run["plan_sha256"],
        "envelope_sha256": run["envelope_sha256"],
        "envelope_path": str(store.envelope_path(run_id)),
        "mode": task.mode,
        "policy": task.policy,
        "host": task.execution.get("preferred_host", "heim-pc"),
        "cwd": run["workspace_path"] or task.execution.get("cwd"),
        "resource_keys": sorted(keys),
        "acceptance": list(task.acceptance),
        "agent_brief_path": task.execution.get("agent_brief_path")
        or task.execution.get("grabowski_agent_brief")
        or task.raw.get("metadata", {}).get("agent_brief_path"),
        "worker_profile": task.execution.get("worker_profile")
        or task.execution.get("preferred_worker_profile"),
        "cpu_weight": int(task.execution.get("cpu_weight", 100)),
        "io_weight": int(task.execution.get("io_weight", 100)),
        "memory_max_bytes": task.execution.get("memory_max_bytes"),
    }
    coordination_scope = envelope.get("coordination_scope")
    if coordination_scope is not None:
        if not isinstance(coordination_scope, dict):
            raise legacy.StateError(f"run {run_id} has invalid claim-bound coordination scope")
        scope_sha256 = coordination_scope.get("scope_sha256")
        if scope_sha256 != coordination_scope_sha256(coordination_scope):
            raise legacy.StateError(f"run {run_id} coordination scope integrity mismatch")
        result["coordination_scope"] = coordination_scope
        result["coordination_scope_sha256"] = scope_sha256
    rlens_context_policy = evaluate_task_rlens_policy(task.raw)
    result["rlens_context_policy"] = rlens_context_policy
    rlens_context_ref = task_rlens_context_ref(task.raw)
    if isinstance(rlens_context_ref, dict):
        result["rlens_context_ref"] = rlens_context_ref
    if task.mode == "grabowski-task":
        result.update(
            argv=task.execution["argv"],
            runtime_seconds=int(task.execution.get("runtime_seconds", 7200)),
            resume_policy=task.execution.get("resume_policy", "verify-then-retry"),
        )
    if task.mode == "grabowski-operation":
        result.update(
            operation=task.execution["operation"],
            parameters=task.execution.get("operation_parameters", {}),
        )
    return result


def _git(repo: Path, *arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(repo), *arguments],
        text=True,
        capture_output=True,
        check=False,
    )
    if check and result.returncode:
        raise legacy.StateError(result.stderr.strip() or result.stdout.strip())
    return result


def _worktree_paths(repo: Path) -> set[Path]:
    output = _git(repo, "worktree", "list", "--porcelain").stdout
    result: set[Path] = set()
    for line in output.splitlines():
        if line.startswith("worktree "):
            result.add(Path(line.removeprefix("worktree ")).resolve())
    return result


def create_workspace(
    registry: Registry,
    store: StateStore,
    run_id: str,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    run = store.run(run_id)
    task = registry.tasks[run["task_id"]]
    repository = task.execution.get("working_repository")
    if not repository:
        raise legacy.StateError(f"task {task.id} has no working_repository")
    if not _task_uses_worktree_workspace(task):
        raise legacy.StateError(
            f"task {task.id} has no worktree-isolated claim or workspace contract"
        )
    if run["workspace_path"]:
        return run
    repo = Path(repository).expanduser().resolve()
    _git(repo, "rev-parse", "--git-dir")
    with store.connect() as connection:
        envelope = json.loads(
            connection.execute(
                "SELECT envelope_json FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()[0]
        )
    baseline = envelope.get("baseline_commit") or _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "cat-file", "-e", f"{baseline}^{{commit}}")
    root = base_dir.resolve() if base_dir else repo.parent / ".bureau-worktrees"
    destination = (root / run_id).resolve()
    branch_task = re.sub(r"[^A-Za-z0-9._-]+", "-", task.id).lower()
    branch = f"bureau/{branch_task}/{run_id.rsplit('-', 1)[-1].lower()}"

    identity = (
        envelope.get("claim_intent", {}).get("operator_approval", {})
        .get("current_baseline_identity_sha256")
    )
    if identity:
        planned = envelope["claim_intent"]["workspace"]
        if base_dir is None:
            root = Path(planned["workspace_path"]).parent
            destination = (root / run_id).resolve()
        if (
            planned["repository"] != str(repo)
            or planned["workspace_path"] != str(destination)
            or planned["workspace_branch"] != branch
            or planned["baseline_commit"] != baseline
            or _current_followup_identity(repo) != identity
        ):
            raise legacy.StateError("current baseline workspace identity changed")
    root.mkdir(parents=True, exist_ok=True)
    registered = _worktree_paths(repo)
    created = False
    if destination in registered:
        current_branch = _git(destination, "branch", "--show-current").stdout.strip()
        if current_branch != branch:
            raise legacy.StateError(
                f"existing workspace {destination} uses unexpected branch {current_branch}"
            )
        if identity and (
            _git(destination, "rev-parse", "HEAD").stdout.strip() != baseline
            or _git(destination, "status", "--porcelain").stdout.strip()
        ):
            raise legacy.StateError(
                "existing unbound workspace is dirty or does not match current baseline"
            )
    elif destination.exists():
        raise legacy.StateError(
            f"workspace destination exists but is not registered: {destination}"
        )
    else:
        branch_exists = (
            _git(
                repo,
                "show-ref",
                "--verify",
                f"refs/heads/{branch}",
                check=False,
            ).returncode
            == 0
        )
        if branch_exists:
            if identity and (
                _git(repo, "rev-parse", f"refs/heads/{branch}").stdout.strip() != baseline
            ):
                raise legacy.StateError("existing unbound branch does not match current baseline")
            _git(repo, "worktree", "add", str(destination), branch)
        else:
            _git(repo, "worktree", "add", "-b", branch, str(destination), baseline)
        created = True

    now = legacy.utc_now()
    try:
        with store.immediate() as connection:
            connection.execute(
                "UPDATE runs SET workspace_path=?,workspace_branch=?,updated_at=? WHERE run_id=?",
                (str(destination), branch, now, run_id),
            )
            connection.execute(
                """
                INSERT INTO workspaces(run_id,repository_path,workspace_path,branch,baseline_commit,
                    state,created_at,updated_at)
                VALUES(?,?,?,?,?,'active',?,?)
                ON CONFLICT(run_id) DO UPDATE SET workspace_path=excluded.workspace_path,
                    branch=excluded.branch,baseline_commit=excluded.baseline_commit,
                    state='active',updated_at=excluded.updated_at
                """,
                (run_id, str(repo), str(destination), branch, baseline, now, now),
            )
            store.event(connection, "workspace-created", {"path": str(destination)}, run_id)
    except Exception:
        if created:
            _git(repo, "worktree", "remove", "--force", str(destination), check=False)
        raise
    return store.run(run_id)


def workspace_status(store: StateStore, run_id: str) -> dict[str, Any]:
    with store.connect() as connection:
        row = connection.execute("SELECT * FROM workspaces WHERE run_id=?", (run_id,)).fetchone()
        run = connection.execute("SELECT state FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        raise legacy.StateError(f"run {run_id} has no workspace")
    repo = Path(row["repository_path"])
    path = Path(row["workspace_path"])
    result = dict(row)
    result["exists"] = path.is_dir()
    result["run_state"] = run["state"] if run else None
    if not path.is_dir():
        result.update(dirty=None, head=None, merged=None)
        return result
    result["dirty"] = bool(_git(path, "status", "--porcelain").stdout.strip())
    result["head"] = _git(path, "rev-parse", "HEAD").stdout.strip()
    contains = _git(repo, "branch", "-r", "--contains", result["head"], check=False).stdout
    result["merged"] = any(
        line.strip().endswith(("/main", "/master")) for line in contains.splitlines()
    )
    return result


def preserve_workspace(store: StateStore, run_id: str, reason: str) -> dict[str, Any]:
    with store.immediate() as connection:
        row = connection.execute(
            "SELECT state FROM workspaces WHERE run_id=?", (run_id,)
        ).fetchone()
        if row is None:
            raise legacy.StateError(f"run {run_id} has no workspace")
        if row["state"] == "transferred":
            raise legacy.StateError("workspace ownership was transferred")
        connection.execute(
            "UPDATE workspaces SET state='preserved',detail=?,updated_at=? WHERE run_id=?",
            (reason, legacy.utc_now(), run_id),
        )
        store.event(connection, "workspace-preserved", {"reason": reason}, run_id)
    return workspace_status(store, run_id)


WORKSPACE_MERGE_PROOF_SCHEMA_VERSION = 1
WORKSPACE_MERGE_PROOF_PR_LIMIT = 100


def _workspace_github_api_json(endpoint: str, *, diagnostic: str) -> Any:
    binary = os.environ.get("BUREAU_GH_BIN", "gh")
    try:
        result = subprocess.run(
            [binary, "api", endpoint],
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OpenPullRequestObservationError(f"{diagnostic}: {exc}") from exc
    if result.returncode != 0:
        detail = "\n".join(
            part for part in (result.stdout.strip(), result.stderr.strip()) if part
        )
        raise OpenPullRequestObservationError(
            f"{diagnostic}: {detail or 'no diagnostic'}"
        )
    try:
        return json.loads(result.stdout or "null")
    except json.JSONDecodeError as exc:
        raise OpenPullRequestObservationError(
            f"{diagnostic}: invalid JSON: {exc}"
        ) from exc


def _workspace_squash_merge_proof(repo: Path, head_sha: str) -> dict[str, Any] | None:
    """Return exact GitHub evidence that a non-ancestor workspace head was squash-merged.

    This is deliberately a fallback for the normal Git ancestry proof.  Every network
    read is rebound to the exact workspace head and the current base branch tip; an
    absent, stale, ambiguous or contradictory observation fails closed.
    """
    if _GIT_OID_RE.fullmatch(head_sha) is None:
        raise OpenPullRequestObservationError("workspace head is not a canonical git OID")
    repository = _github_repository_for_path(repo)
    if repository is None:
        return None
    try:
        repository_identity = github_repository.resolve_canonical_repository_identity(
            repository
        )
    except github_repository.RepositoryCanonicalIdentityError as exc:
        raise OpenPullRequestObservationError(
            f"cannot resolve canonical workspace repository identity: {exc}"
        ) from exc
    repository = repository_identity.canonical_slug

    pulls = _workspace_github_api_json(
        f"repos/{repository}/commits/{head_sha}/pulls?per_page={WORKSPACE_MERGE_PROOF_PR_LIMIT}",
        diagnostic=f"cannot observe pull requests for workspace head {head_sha}",
    )
    if not isinstance(pulls, list):
        raise OpenPullRequestObservationError(
            "workspace-head pull request observation is not a list"
        )
    if len(pulls) >= WORKSPACE_MERGE_PROOF_PR_LIMIT:
        raise OpenPullRequestObservationError(
            "workspace-head pull request observation reached its bound"
        )

    candidates: list[dict[str, Any]] = []
    for item in pulls:
        if not isinstance(item, dict):
            raise OpenPullRequestObservationError(
                "workspace-head pull request observation contains a non-object"
            )
        head = item.get("head")
        if not isinstance(head, dict) or head.get("sha") != head_sha:
            continue
        base = item.get("base")
        if not isinstance(base, dict) or base.get("ref") not in {"main", "master"}:
            continue
        base_repo = base.get("repo")
        base_repo_name = base_repo.get("full_name") if isinstance(base_repo, dict) else None
        if (
            not isinstance(base_repo_name, str)
            or base_repo_name.casefold() != repository.casefold()
        ):
            raise OpenPullRequestObservationError(
                "workspace merge proof base repository is contradictory"
            )
        if item.get("state") != "closed" or not isinstance(item.get("merged_at"), str):
            continue
        number = item.get("number")
        merge_commit_sha = item.get("merge_commit_sha")
        if type(number) is not int or number <= 0:
            raise OpenPullRequestObservationError(
                "workspace merge proof has an invalid pull request number"
            )
        if not isinstance(merge_commit_sha, str) or _GIT_OID_RE.fullmatch(merge_commit_sha) is None:
            raise OpenPullRequestObservationError(
                "workspace merge proof has an invalid merge commit"
            )
        candidates.append(item)

    if not candidates:
        return None
    if len(candidates) != 1:
        raise OpenPullRequestObservationError(
            "workspace head has ambiguous merged pull request evidence"
        )

    pull_request = candidates[0]
    base = pull_request["base"]
    base_ref = base["ref"]
    merge_commit_sha = pull_request["merge_commit_sha"]
    number = pull_request["number"]
    merged_at = pull_request["merged_at"]

    exact_pull_request = _workspace_github_api_json(
        f"repos/{repository}/pulls/{number}",
        diagnostic=f"cannot revalidate merged pull request {repository}#{number}",
    )
    exact_head = exact_pull_request.get("head") if isinstance(exact_pull_request, dict) else None
    exact_base = exact_pull_request.get("base") if isinstance(exact_pull_request, dict) else None
    exact_base_repo = exact_base.get("repo") if isinstance(exact_base, dict) else None
    if (
        not isinstance(exact_pull_request, dict)
        or exact_pull_request.get("number") != number
        or exact_pull_request.get("state") != "closed"
        or exact_pull_request.get("merged") is not True
        or exact_pull_request.get("merged_at") != merged_at
        or exact_pull_request.get("merge_commit_sha") != merge_commit_sha
        or not isinstance(exact_head, dict)
        or exact_head.get("sha") != head_sha
        or not isinstance(exact_base, dict)
        or exact_base.get("ref") != base_ref
        or not isinstance(exact_base_repo, dict)
        or not isinstance(exact_base_repo.get("full_name"), str)
        or exact_base_repo["full_name"].casefold() != repository.casefold()
    ):
        raise OpenPullRequestObservationError(
            "workspace merge proof pull request identity changed during observation"
        )

    branch = _workspace_github_api_json(
        f"repos/{repository}/branches/{base_ref}",
        diagnostic=f"cannot read current {repository}:{base_ref}",
    )
    branch_commit = branch.get("commit") if isinstance(branch, dict) else None
    main_sha = branch_commit.get("sha") if isinstance(branch_commit, dict) else None
    if (
        not isinstance(branch, dict)
        or branch.get("name") != base_ref
        or not isinstance(main_sha, str)
        or _GIT_OID_RE.fullmatch(main_sha) is None
    ):
        raise OpenPullRequestObservationError(
            "workspace merge proof base-branch readback is invalid"
        )

    comparison = _workspace_github_api_json(
        f"repos/{repository}/compare/{merge_commit_sha}...{main_sha}",
        diagnostic=f"cannot bind merge commit {merge_commit_sha} to current {base_ref}",
    )
    base_commit = comparison.get("base_commit") if isinstance(comparison, dict) else None
    merge_base = comparison.get("merge_base_commit") if isinstance(comparison, dict) else None
    if (
        not isinstance(comparison, dict)
        or comparison.get("status") not in {"ahead", "identical"}
        or comparison.get("behind_by") != 0
        or not isinstance(base_commit, dict)
        or base_commit.get("sha") != merge_commit_sha
        or not isinstance(merge_base, dict)
        or merge_base.get("sha") != merge_commit_sha
    ):
        raise OpenPullRequestObservationError(
            "workspace merge proof does not establish that the merge commit is on current main"
        )

    final_branch = _workspace_github_api_json(
        f"repos/{repository}/branches/{base_ref}",
        diagnostic=f"cannot revalidate current {repository}:{base_ref}",
    )
    final_commit = final_branch.get("commit") if isinstance(final_branch, dict) else None
    if (
        not isinstance(final_branch, dict)
        or final_branch.get("name") != base_ref
        or not isinstance(final_commit, dict)
        or final_commit.get("sha") != main_sha
    ):
        raise OpenPullRequestObservationError(
            "workspace merge proof base branch changed during observation"
        )

    material = {
        "schema_version": WORKSPACE_MERGE_PROOF_SCHEMA_VERSION,
        "status": "verified",
        "repository": repository,
        "pull_request": number,
        "head_sha": head_sha,
        "merge_commit_sha": merge_commit_sha,
        "merged_at": merged_at,
        "base_ref": base_ref,
        "main_sha": main_sha,
        "comparison_status": comparison["status"],
    }
    return {**material, "proof_sha256": legacy.sha256_json(material)}


def _cleanup_missing_workspace(
    store: StateStore, run_id: str, *, force: bool = False
) -> dict[str, Any]:
    """Reconcile an absent path without ever entering the Git cleanup path."""
    with store.immediate() as connection:
        row = connection.execute(
            "SELECT w.*,r.state AS run_state FROM workspaces w "
            "LEFT JOIN runs r ON r.run_id=w.run_id WHERE w.run_id=?", (run_id,)
        ).fetchone()
        if row is None:
            raise legacy.StateError(f"run {run_id} has no workspace")
        if row["run_state"] not in TERMINAL_STATES:
            raise legacy.StateError("workspace cleanup requires a terminal run")
        if row["state"] == "transferred":
            raise legacy.StateError("workspace ownership was transferred")
        # is_dir()/exists() alone would misclassify regular files and dangling
        # symlinks as absent. Recheck the exact path inside the state transaction.
        try:
            Path(row["workspace_path"]).lstat()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise legacy.StateError(f"workspace path cannot be observed: {exc}") from exc
        else:
            raise legacy.StateError("workspace path is present; missing-only cleanup refused")
        if row["state"] != "removed":
            connection.execute(
                "UPDATE workspaces SET state='removed',updated_at=? WHERE run_id=?",
                (legacy.utc_now(), run_id),
            )
            store.event(connection, "workspace-removed", {"force": force}, run_id)
        current = connection.execute(
            "SELECT w.*,r.state AS run_state FROM workspaces w "
            "JOIN runs r ON r.run_id=w.run_id WHERE w.run_id=?", (run_id,)
        ).fetchone()
        assert current is not None
        result = dict(current)
    return {
        **result, "exists": False, "dirty": None, "head": None, "merged": None,
        "cleanup": "already-missing",
    }


def cleanup_workspace(
    store: StateStore, run_id: str, force: bool = False, *, missing_only: bool = False
) -> dict[str, Any]:
    if missing_only:
        if force:
            raise legacy.StateError("missing-only workspace cleanup cannot be forced")
        return _cleanup_missing_workspace(store, run_id)
    status = workspace_status(store, run_id)
    if status["run_state"] not in TERMINAL_STATES:
        raise legacy.StateError("workspace cleanup requires a terminal run")
    if status["state"] == "transferred":
        raise legacy.StateError("workspace ownership was transferred")
    if not status["exists"]:
        return _cleanup_missing_workspace(store, run_id, force=force)
    if status["dirty"] and not force:
        return preserve_workspace(store, run_id, "dirty workspace")
    repo = Path(status["repository_path"])
    merge_proof = None
    if not status["merged"] and not force:
        try:
            merge_proof = _workspace_squash_merge_proof(repo, status["head"])
        except OpenPullRequestObservationError as exc:
            preserved = preserve_workspace(store, run_id, "branch not merged")
            return {
                **preserved,
                "merge_proof": {"status": "unavailable", "diagnostic": str(exc)},
            }
        if merge_proof is None:
            return preserve_workspace(store, run_id, "branch not merged")
        current_status = workspace_status(store, run_id)
        if (
            current_status.get("head") != status["head"]
            or current_status.get("dirty") is not False
        ):
            return preserve_workspace(
                store,
                run_id,
                "workspace changed during merge proof",
            )
    event_payload: dict[str, Any] = {"force": force}
    if merge_proof is not None:
        event_payload["merge_proof"] = merge_proof
    with store.immediate() as connection:
        row = connection.execute(
            "SELECT w.*,r.state AS run_state FROM workspaces w "
            "JOIN runs r ON r.run_id=w.run_id WHERE w.run_id=?", (run_id,)
        ).fetchone()
        if (
            row is None or row["state"] == "transferred"
            or row["run_state"] not in TERMINAL_STATES
            or row["workspace_path"] != status["workspace_path"]
            or row["branch"] != status["branch"]
        ):
            raise legacy.StateError("workspace ownership changed before cleanup")
        path = Path(status["workspace_path"])
        if not force and (
            _git(path, "rev-parse", "HEAD").stdout.strip() != status["head"]
            or _git(path, "status", "--porcelain").stdout.strip()
        ):
            raise legacy.StateError("workspace changed before cleanup")
        _git(repo, "worktree", "remove", *(["--force"] if force else []),
             status["workspace_path"])
        if status["merged"]:
            _git(repo, "branch", "-d", status["branch"], check=False)
        connection.execute(
            "UPDATE workspaces SET state='removed',updated_at=? WHERE run_id=?",
            (legacy.utc_now(), run_id),
        )
        store.event(connection, "workspace-removed", event_payload, run_id)
    current = workspace_status(store, run_id)
    result = {**current, "cleanup": "removed"}
    if merge_proof is not None:
        result["merge_proof"] = merge_proof
    return result


def _runtime_registry_snapshot_identity(
    registry: Registry,
) -> tuple[str, str] | None:
    """Return the manifest-bound source and digest of an intact runtime snapshot."""
    root = registry.root.expanduser().resolve()
    if root.parent.name != "registry-snapshots":
        return None
    manifest_path = root.parent.parent / "deployment-manifest.json"
    try:
        if manifest_path.is_symlink() or not manifest_path.is_file():
            return None
        manifest, manifest_sha256 = runtime_refresh.load_manifest(manifest_path)
        source_commit = manifest.get("source_commit")
        if not isinstance(source_commit, str) or _GIT_OID_RE.fullmatch(source_commit) is None:
            return None
        identity = registry_snapshot.canonical_registry_identity(manifest)
    except (OSError, TypeError, ValueError, runtime_refresh.RuntimeRefreshError):
        return None
    if (
        identity.get("valid") is not True
        or identity.get("root") != str(root)
        or identity.get("source_commit") != source_commit
    ):
        return None
    return source_commit, manifest_sha256


class _TaskSpecConnectionReader:
    """Expose replay reads on the caller's existing StateStore snapshot."""

    def __init__(self, connection: sqlite3.Connection):
        self._connection = connection

    def task_spec_by_digest(
        self, task_id: str, spec_sha256: str
    ) -> dict[str, Any] | None:
        try:
            return task_specs.get_by_digest(self._connection, task_id, spec_sha256)
        except task_specs.TaskSpecError as exc:
            raise legacy.StateError(str(exc)) from exc

    def task_spec_mutation_receipt(
        self, idempotency_key: str
    ) -> dict[str, Any] | None:
        try:
            return task_specs.get_mutation_receipt(self._connection, idempotency_key)
        except task_specs.TaskSpecError as exc:
            raise legacy.StateError(str(exc)) from exc


def _runtime_closeout_matches_receipt_bound_task(
    task: legacy.Task,
    runtime_closeout: dict[str, Any],
    connection: sqlite3.Connection,
) -> bool:
    """Authenticate one runtime closeout against its immutable verified TaskSpec."""
    result_sha256 = runtime_closeout.get("runtime_result_sha256")
    if not isinstance(result_sha256, str):
        return False
    idempotency_key = (
        f"runtime-refresh-no-run-closeout:{task.id}:{result_sha256}"
    )
    try:
        receipt = task_specs.get_mutation_receipt(connection, idempotency_key)
    except task_specs.TaskSpecError:
        return False
    if receipt is None or receipt.get("task_id") != task.id:
        return False
    historical = receipt.get("resulting_task_spec")
    if (
        not isinstance(historical, dict)
        or historical.get("source") != "runtime-refresh-no-run-closeout"
        or historical.get("spec_sha256") != receipt.get("requested_sha256")
    ):
        return False
    historical_spec = historical.get("spec")
    if (
        not isinstance(historical_spec, dict)
        or historical_spec.get("id") != task.id
        or historical_spec.get("state") != "verified"
    ):
        return False
    historical_metadata = historical_spec.get("metadata")
    historical_closeout_value = (
        historical_metadata.get("runtime_closeout")
        if isinstance(historical_metadata, dict)
        else None
    )
    try:
        historical_closeout = runtime_refresh._validated_runtime_closeout(
            historical_closeout_value
        )
    except runtime_refresh.RuntimeRefreshError:
        return False
    if (
        historical_closeout != runtime_closeout
        or task_revision_sha256(historical_spec) != task.sha256
    ):
        return False
    try:
        _, authority = runtime_refresh._runtime_authority_metadata(historical_spec)
        runtime_refresh._validate_no_run_acceptance_replay_binding(
            store=_TaskSpecConnectionReader(connection),
            current=historical,
            spec=historical_spec,
            authority=authority,
            closeout=runtime_closeout,
        )
    except runtime_refresh.RuntimeRefreshError:
        return False
    return True


def _validated_historical_repository_rebind_verification(
    value: Any,
) -> dict[str, Any] | None:
    """Validate one receipt-bound repository-rebind verification transfer."""
    if not isinstance(value, dict):
        return None
    required = {
        "schema_version",
        "kind",
        "run_id",
        "task_id",
        "plan_sha256",
        "source_task_sha256",
        "source_task_spec_sha256",
        "baseline_revision",
        "verified_task_sha256",
        "verified_task_spec_sha256",
        "verified_revision",
        "orphan_event_id",
        "transition_count",
        "rebind_steps",
        "rebind_chain_sha256",
    }
    if set(value) != required:
        return None
    if (
        value.get("schema_version") != 1
        or value.get("kind") != "bureau_historical_repository_rebind_verification"
        or type(value.get("baseline_revision")) is not int
        or type(value.get("verified_revision")) is not int
        or type(value.get("orphan_event_id")) is not int
        or type(value.get("transition_count")) is not int
    ):
        return None
    baseline_revision = int(value["baseline_revision"])
    verified_revision = int(value["verified_revision"])
    orphan_event_id = int(value["orphan_event_id"])
    transition_count = int(value["transition_count"])
    steps = value.get("rebind_steps")
    if (
        baseline_revision < 1
        or verified_revision <= baseline_revision
        or orphan_event_id < 1
        or not isinstance(steps, list)
        or not steps
        or transition_count != len(steps)
        or transition_count != verified_revision - baseline_revision
        or value.get("rebind_chain_sha256") != legacy.sha256_json(steps)
    ):
        return None
    previous_spec_sha256 = value.get("source_task_spec_sha256")
    previous_event_id = orphan_event_id
    for offset, step in enumerate(steps):
        if not isinstance(step, dict):
            return None
        from_revision = baseline_revision + offset
        to_revision = from_revision + 1
        event_id = step.get("event_id")
        if (
            step.get("from_revision") != from_revision
            or step.get("to_revision") != to_revision
            or step.get("from_spec_sha256") != previous_spec_sha256
            or type(event_id) is not int
            or event_id <= previous_event_id
        ):
            return None
        previous_spec_sha256 = step.get("to_spec_sha256")
        previous_event_id = event_id
    if previous_spec_sha256 != value.get("verified_task_spec_sha256"):
        return None
    return dict(value)


def _task_status_receipt_binds_current_revision(
    registry: Registry,
    task: legacy.Task,
    current_plan: str,
    row: sqlite3.Row,
    connection: sqlite3.Connection,
) -> bool:
    """Require canonical receipt support when a verified row cites one."""
    receipt_sha256 = row["receipt_sha256"]
    if receipt_sha256 is None:
        return True
    if not isinstance(receipt_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", receipt_sha256) is None:
        # Preserve legacy pre-digest overlays; new canonical receipts are strict.
        return True
    receipt_rows = connection.execute(
        "SELECT run_id,receipt_json,receipt_sha256 FROM receipts WHERE receipt_sha256=?",
        (receipt_sha256,),
    ).fetchall()
    if not receipt_rows:
        # Preserve legacy status rows that predate durable receipt persistence.
        return True
    if len(receipt_rows) != 1:
        return False
    receipt_row = receipt_rows[0]
    run_id = str(receipt_row["run_id"])
    try:
        receipt = _load_validated_stored_receipt(registry, run_id, receipt_row)
    except legacy.StateError:
        return False
    if (
        receipt.get("task_id") != task.id
        or receipt.get("plan_sha256") != current_plan
        or receipt.get("receipt_sha256") != receipt_sha256
    ):
        return False
    if receipt.get("task_sha256") == task.sha256:
        return True
    transfer = _validated_historical_repository_rebind_verification(
        receipt.get("historical_repository_rebind")
    )
    return bool(
        transfer
        and transfer.get("run_id") == run_id
        and transfer.get("task_id") == task.id
        and transfer.get("plan_sha256") == current_plan
        and transfer.get("source_task_sha256") == receipt.get("task_sha256")
        and transfer.get("verified_task_sha256") == task.sha256
    )


def _current_verification_stamp(
    registry: Registry,
    task_id: str,
    row: sqlite3.Row | None,
    connection: sqlite3.Connection,
    runtime_snapshot_identity: tuple[str, str] | None,
) -> dict[str, Any] | None:
    task = registry.tasks.get(task_id)
    if task is None:
        return None
    current_plan = plan_sha256(registry, task.initiative)
    if row and (
        row["state"] == "verified"
        and row["task_sha256"] == task.sha256
        and row["plan_sha256"] == current_plan
        and _task_status_receipt_binds_current_revision(
            registry, task, current_plan, row, connection
        )
    ):
        return {
            "task_sha256": task.sha256,
            "plan_sha256": current_plan,
            "receipt_sha256": row["receipt_sha256"],
        }
    verification = task.raw.get("metadata", {}).get("verification", {})
    if (
        verification.get("task_sha256") == task.sha256
        and verification.get("plan_sha256") == current_plan
    ):
        return dict(verification)
    runtime_closeout = _validated_task_runtime_closeout(task)
    if (
        runtime_closeout is not None
        and runtime_snapshot_identity is not None
        and _runtime_closeout_matches_receipt_bound_task(
            task, runtime_closeout, connection
        )
    ):
        snapshot_source_commit, manifest_sha256 = runtime_snapshot_identity
        if (
            snapshot_source_commit == runtime_closeout.get("source_commit")
            and manifest_sha256 == runtime_closeout.get("manifest_sha256")
        ):
            return {
                "schema_version": 1,
                "kind": "bureau_runtime_refresh_snapshot_verification",
                "task_sha256": task.sha256,
                "plan_sha256": current_plan,
                "receipt_sha256": legacy.sha256_json(runtime_closeout),
                "source_commit": snapshot_source_commit,
                "manifest_sha256": manifest_sha256,
            }
    return None


def _current_verification_stamps(
    registry: Registry, connection: sqlite3.Connection
) -> dict[str, dict[str, Any]]:
    rows = {
        row["task_id"]: row
        for row in connection.execute("SELECT * FROM task_status")
    }
    runtime_snapshot_identity = None
    if any(
        _validated_task_runtime_closeout(task) is not None
        for task in registry.tasks.values()
    ):
        runtime_snapshot_identity = _runtime_registry_snapshot_identity(registry)
    return {
        task_id: stamp
        for task_id in registry.tasks
        if (
            stamp := _current_verification_stamp(
                registry,
                task_id,
                rows.get(task_id),
                connection,
                runtime_snapshot_identity,
            )
        )
        is not None
    }


def _legacy_verified_disposition_record(row: sqlite3.Row) -> dict[str, Any]:
    if row["event_type"] != state_events.LEGACY_VERIFIED_DISPOSITION_EVENT_TYPE:
        raise legacy.StateError("legacy verified disposition event type is invalid")
    if row["event_schema_version"] != state_events.EVENT_SCHEMA_VERSION:
        raise legacy.StateError("legacy verified disposition event schema version is invalid")
    try:
        payload = json.loads(str(row["payload_json"]))
    except (TypeError, json.JSONDecodeError) as exc:
        raise legacy.StateError("legacy verified disposition payload JSON is invalid") from exc
    try:
        state_events.validate_event(
            state_events.LEGACY_VERIFIED_DISPOSITION_EVENT_TYPE, payload, row["run_id"]
        )
    except state_events.StateEventError as exc:
        raise legacy.StateError(str(exc)) from exc
    return {
        "event_id": int(row["event_id"]),
        "created_at": str(row["created_at"]),
        **payload,
    }


def _legacy_verified_disposition_records(
    connection: sqlite3.Connection,
) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT event_id,run_id,event_type,event_schema_version,payload_json,created_at "
        "FROM events WHERE run_id IS NULL AND event_type=? ORDER BY event_id",
        (state_events.LEGACY_VERIFIED_DISPOSITION_EVENT_TYPE,),
    ).fetchall()
    return [_legacy_verified_disposition_record(row) for row in rows]


def _legacy_verified_disposition_evidence_refs(task: legacy.Task) -> set[str]:
    metadata = task.raw.get("metadata")
    if not isinstance(metadata, dict):
        return set()
    refs: set[str] = set()
    runtime_closeout = metadata.get("runtime_closeout")
    if isinstance(runtime_closeout, dict):
        refs.add(
            f"taskspec-runtime-closeout-sha256:{legacy.sha256_json(runtime_closeout)}"
        )
    verification = metadata.get("verification")
    if isinstance(verification, dict):
        refs.add(f"taskspec-verification-sha256:{legacy.sha256_json(verification)}")
    return refs


def _legacy_verified_disposition_evidence_ref_is_taskspec_bound(
    evidence_ref: str,
) -> bool:
    return evidence_ref.startswith(
        (
            "taskspec-runtime-closeout-sha256:",
            "taskspec-verification-sha256:",
        )
    )


def _current_legacy_verified_dispositions(
    registry: Registry,
    connection: sqlite3.Connection,
    verification_stamps: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    active: dict[str, dict[str, Any]] = {}
    conflicts: set[str] = set()
    historical: list[dict[str, Any]] = []
    for record in _legacy_verified_disposition_records(connection):
        task_id = record["task_id"]
        task = registry.tasks.get(task_id)
        status = "active"
        if task is None:
            status = "unknown_task"
        elif record["task_sha256"] != task.sha256:
            status = "stale_task_sha256"
        elif task.state != "verified":
            status = "task_not_verified"
        elif task_id in verification_stamps:
            status = "superseded_by_current_verification"
        elif (
            _legacy_verified_disposition_evidence_ref_is_taskspec_bound(
                record["evidence_ref"]
            )
            and record["evidence_ref"]
            not in _legacy_verified_disposition_evidence_refs(task)
        ):
            status = "stale_evidence_ref"
        elif task_id in conflicts:
            status = "conflicting_current_disposition"
        elif task_id in active:
            status = "conflicting_current_disposition"
            conflicts.add(task_id)
            active.pop(task_id, None)
        else:
            active[task_id] = record
        historical.append({**record, "status": status})
    return {
        "active": active,
        "conflicting_task_ids": sorted(conflicts),
        "historical": historical,
    }


def _legacy_verified_disposition_payload(
    *, task_id: str, task_sha256: str, reason: str, evidence_ref: str
) -> dict[str, Any]:
    payload = {
        "schema_version": state_events.EVENT_SCHEMA_VERSION,
        "kind": state_events.LEGACY_VERIFIED_DISPOSITION_KIND,
        "disposition": state_events.LEGACY_VERIFIED_DISPOSITION_VALUE,
        "task_id": task_id,
        "task_sha256": task_sha256,
        "reason": reason.strip(),
        "evidence_ref": evidence_ref.strip(),
    }
    try:
        state_events.validate_event(
            state_events.LEGACY_VERIFIED_DISPOSITION_EVENT_TYPE, payload, None
        )
    except state_events.StateEventError as exc:
        raise legacy.StateError(str(exc)) from exc
    return payload


def _legacy_verified_disposition_preview_from_connection(
    registry: Registry,
    connection: sqlite3.Connection,
    *,
    task_id: str,
    expected_task_sha256: str,
    reason: str,
    evidence_ref: str,
) -> dict[str, Any]:
    operational_registry, authority, _ = _authoritative_task_registry_from_connection(
        registry, connection
    )
    task = operational_registry.tasks.get(task_id)
    if task is None:
        raise legacy.StateError(f"unknown task {task_id}")
    if task.state != "verified":
        raise legacy.StateError(
            f"task {task_id} must be verified before legacy disposition"
        )
    if task.sha256 != expected_task_sha256:
        raise legacy.StateError(
            f"task {task_id} revision changed before legacy disposition"
        )
    verification_stamps = _current_verification_stamps(operational_registry, connection)
    if task_id in verification_stamps:
        raise legacy.StateError(
            f"task {task_id} has current verification and cannot be legacy-dispositioned"
        )
    current_evidence_refs = _legacy_verified_disposition_evidence_refs(task)
    normalized_evidence_ref = evidence_ref.strip()
    if (
        _legacy_verified_disposition_evidence_ref_is_taskspec_bound(
            normalized_evidence_ref
        )
        and normalized_evidence_ref not in current_evidence_refs
    ):
        raise legacy.StateError(
            f"task {task_id} evidence_ref does not match current embedded historical evidence"
        )
    payload = _legacy_verified_disposition_payload(
        task_id=task_id,
        task_sha256=task.sha256,
        reason=reason,
        evidence_ref=evidence_ref,
    )
    matching_binding: list[dict[str, Any]] = []
    identical: list[dict[str, Any]] = []
    for record in _legacy_verified_disposition_records(connection):
        if record["task_id"] != task_id or record["task_sha256"] != task.sha256:
            continue
        if (
            _legacy_verified_disposition_evidence_ref_is_taskspec_bound(
                record["evidence_ref"]
            )
            and record["evidence_ref"] not in current_evidence_refs
        ):
            continue
        matching_binding.append(record)
        if all(record.get(key) == value for key, value in payload.items()):
            identical.append(record)
    if len(matching_binding) > 1 or len(identical) > 1:
        raise legacy.StateError(
            f"task {task_id} legacy disposition journal has duplicate current bindings"
        )
    if matching_binding and not identical:
        raise legacy.StateError(
            f"task {task_id} legacy disposition conflicts with existing current binding"
        )
    existing = identical[0] if identical else None
    preview = {
        "schema_version": 1,
        "kind": "bureau.legacy_verified_disposition_preview",
        "status": "already-dispositioned" if existing else "ready-to-apply",
        "task_id": task_id,
        "task_sha256": task.sha256,
        "task_state": task.state,
        "disposition": state_events.LEGACY_VERIFIED_DISPOSITION_VALUE,
        "reason": payload["reason"],
        "evidence_ref": payload["evidence_ref"],
        "idempotent": existing is not None,
        "existing_event_id": existing["event_id"] if existing else None,
        "authority_kind": authority["kind"],
        "does_not_establish": [
            "current_verification",
            "dependency_satisfaction",
            "task_readiness",
            "claim_authority",
            "dispatch_authority",
            "initiative_completion",
        ],
    }
    preview["preview_sha256"] = legacy.sha256_json(preview)
    return preview


def legacy_verified_disposition(
    registry: Registry,
    store: StateStore,
    *,
    task_id: str,
    expected_task_sha256: str,
    reason: str,
    evidence_ref: str,
    apply: bool = False,
    expected_preview_sha256: str | None = None,
) -> dict[str, Any]:
    if not apply:
        with store.connect() as connection:
            return _legacy_verified_disposition_preview_from_connection(
                registry,
                connection,
                task_id=task_id,
                expected_task_sha256=expected_task_sha256,
                reason=reason,
                evidence_ref=evidence_ref,
            )
    if not expected_preview_sha256:
        raise legacy.StateError(
            "legacy verified disposition apply requires expected preview SHA-256"
        )
    with store.immediate() as connection:
        preview = _legacy_verified_disposition_preview_from_connection(
            registry,
            connection,
            task_id=task_id,
            expected_task_sha256=expected_task_sha256,
            reason=reason,
            evidence_ref=evidence_ref,
        )
        if preview["preview_sha256"] != expected_preview_sha256:
            raise legacy.StateError(
                "legacy verified disposition preview changed before apply"
            )
        if preview["idempotent"]:
            return {
                **preview,
                "kind": "bureau.legacy_verified_disposition_receipt",
                "status": "already-dispositioned",
                "effect_started": False,
            }
        payload = _legacy_verified_disposition_payload(
            task_id=task_id,
            task_sha256=expected_task_sha256,
            reason=reason,
            evidence_ref=evidence_ref,
        )
        store.event(
            connection,
            state_events.LEGACY_VERIFIED_DISPOSITION_EVENT_TYPE,
            payload,
        )
        canonical_payload = legacy.canonical_json(payload)
        rows = connection.execute(
            "SELECT event_id,run_id,event_type,event_schema_version,payload_json,created_at "
            "FROM events WHERE event_type=? AND run_id IS NULL AND payload_json=? "
            "ORDER BY event_id",
            (state_events.LEGACY_VERIFIED_DISPOSITION_EVENT_TYPE, canonical_payload),
        ).fetchall()
        if len(rows) != 1:
            raise legacy.StateError(
                "legacy verified disposition write did not read back uniquely"
            )
        record = _legacy_verified_disposition_record(rows[0])
    return {
        **preview,
        "kind": "bureau.legacy_verified_disposition_receipt",
        "status": "applied",
        "effect_started": True,
        "event_id": record["event_id"],
        "created_at": record["created_at"],
    }



def verification_stamp(registry: Registry, store: StateStore, task_id: str) -> dict[str, Any]:
    task = registry.tasks.get(task_id)
    if task is None:
        raise legacy.StateError(f"unknown task {task_id}")
    runtime_snapshot_identity = (
        _runtime_registry_snapshot_identity(registry)
        if _validated_task_runtime_closeout(task) is not None
        else None
    )
    with store.connect() as connection:
        row = connection.execute(
            "SELECT * FROM task_status WHERE task_id=?", (task_id,)
        ).fetchone()
        stamp = _current_verification_stamp(
            registry, task_id, row, connection, runtime_snapshot_identity
        )
    if stamp is not None:
        return stamp
    raise legacy.StateError(f"task {task_id} has no current verification")


def _lifecycle_recommendation(
    initiative_state: str,
    states: dict[str, str],
    *,
    verification_stamps: dict[str, dict[str, Any]] | None = None,
    legacy_dispositioned_task_ids: set[str] | None = None,
) -> str:
    task_states = tuple(states.values())
    dispositioned = legacy_dispositioned_task_ids or set()
    unverified_verified_task_ids = (
        {
            task_id
            for task_id, state in states.items()
            if state == "verified"
            and task_id not in verification_stamps
            and task_id not in dispositioned
        }
        if verification_stamps is not None
        else set()
    )
    all_terminal = (
        bool(task_states)
        and not unverified_verified_task_ids
        and all(state in TERMINAL_TASK_STATES for state in task_states)
    )
    all_verified = (
        bool(task_states)
        and not unverified_verified_task_ids
        and not dispositioned
        and all(state == "verified" for state in task_states)
    )

    if initiative_state == "completed":
        return "completed" if all_terminal else "reopen-required"
    if all_verified:
        return "completion-ready"
    if "blocked" in task_states and "ready" not in task_states:
        return "waiting"
    if any(state in OPEN_TASK_STATES for state in task_states):
        return "active"
    return initiative_state


def _lifecycle_diagnostics_from_overlays(
    operational_registry: Registry,
    source_registry: Registry,
    overlays: dict[str, str],
    verification_stamps: dict[str, dict[str, Any]],
    legacy_dispositions: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    bridge_task_ids = closure_bridge_task_ids()
    for initiative in operational_registry.initiatives.values():
        tasks = [
            task
            for task in operational_registry.tasks.values()
            if task.initiative == initiative.id
        ]
        states = {task.id: overlays.get(task.id, task.state) for task in tasks}
        active_dispositions = (legacy_dispositions or {}).get("active", {})
        legacy_dispositioned_verified_task_ids = sorted(
            task_id
            for task_id, state in states.items()
            if state == "verified"
            and task_id not in verification_stamps
            and task_id in active_dispositions
        )
        historical_statuses: dict[str, set[str]] = {}
        for record in (legacy_dispositions or {}).get("historical", []):
            task_id = record.get("task_id")
            status = record.get("status")
            if (
                task_id in states
                and isinstance(status, str)
                and status
                and status != "active"
            ):
                historical_statuses.setdefault(task_id, set()).add(status)
        legacy_disposition_historical_statuses = {
            task_id: sorted(statuses)
            for task_id, statuses in sorted(historical_statuses.items())
        }
        recommendation = _lifecycle_recommendation(
            initiative.state,
            states,
            verification_stamps=verification_stamps,
            legacy_dispositioned_task_ids=set(legacy_dispositioned_verified_task_ids),
        )
        source = source_registry.initiatives[initiative.id]
        if (
            initiative.state == "completion-ready"
            and source.state == "completed"
            and all(
                state in TERMINAL_TASK_STATES
                or _closure_bridge_contract_applies(
                    task,
                    state,
                    initiative,
                    task_ids=bridge_task_ids,
                )
                for task in tasks
                for state in (states[task.id],)
            )
            and all(
                state != "verified" or task_id in verification_stamps
                for task_id, state in states.items()
            )
        ):
            # A completed Git commitment can precede its StateStore completion
            # during registry-first recovery. Keep the projected initiative and
            # its selected repair task in the closure-bridge interval.
            recommendation = "completion-ready"
        unverified_verified_task_ids = sorted(
            task_id
            for task_id, state in states.items()
            if state == "verified"
            and task_id not in verification_stamps
            and task_id not in active_dispositions
        )
        result.append(
            {
                "initiative_id": initiative.id,
                "declared_state": initiative.state,
                "registry_state": source.state,
                "recommended_state": recommendation,
                "task_states": states,
                "unverified_verified_task_ids": unverified_verified_task_ids,
                "legacy_dispositioned_verified_task_ids": (
                    legacy_dispositioned_verified_task_ids
                ),
                "legacy_disposition_conflict_task_ids": sorted(
                    task_id
                    for task_id in (legacy_dispositions or {}).get(
                        "conflicting_task_ids", []
                    )
                    if task_id in states
                ),
                "legacy_disposition_historical_statuses": (
                    legacy_disposition_historical_statuses
                ),
                "consistent": initiative.state == recommendation,
            }
        )
    return result


def lifecycle_diagnostics(registry: Registry, store: StateStore) -> list[dict[str, Any]]:
    operational_registry, _, _ = authoritative_task_registry(registry, store)
    with store.connect() as connection:
        overlays = store.overlays(connection, operational_registry)
        verification_stamps = _current_verification_stamps(
            operational_registry, connection
        )
        legacy_dispositions = _current_legacy_verified_dispositions(
            operational_registry, connection, verification_stamps
        )
    return _lifecycle_diagnostics_from_overlays(
        operational_registry,
        registry,
        overlays,
        verification_stamps,
        legacy_dispositions=legacy_dispositions,
    )


def _active_run_ids_by_task(runs: list[Any]) -> dict[str, tuple[str, ...]]:
    by_task: dict[str, list[str]] = {}
    for row in runs:
        task_id = str(row["task_id"])
        run_id = str(row["run_id"])
        by_task.setdefault(task_id, []).append(run_id)
    return {
        task_id: tuple(sorted(run_ids))
        for task_id, run_ids in by_task.items()
    }


def _structural_task_reconcile_candidates(
    registry: Registry,
    overlays: dict[str, str],
    task_revisions: dict[str, dict[str, Any]],
    verification_stamps: dict[str, dict[str, Any]],
    *,
    source_registry: Registry | None = None,
    active_runs_by_task: dict[str, tuple[str, ...]] | None = None,
    rejection_reasons: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    bridge_task_ids = closure_bridge_task_ids()
    canonical_registry = source_registry or registry
    active_runs = active_runs_by_task or {}
    for task in registry.tasks.values():
        revision = task_revisions.get(task.id, {})
        current_revision = revision.get("revision")
        if not isinstance(current_revision, int):
            continue
        effective_state = overlays.get(task.id, task.state)
        source_task = canonical_registry.tasks.get(task.id)
        if source_task is not None and source_task.state == "superseded":
            if effective_state != "ready":
                if rejection_reasons is not None:
                    rejection_reasons[task.id] = (
                        f"StateStore state is {effective_state}, expected ready"
                    )
                continue
            metadata = source_task.raw.get("metadata")
            successor_id = (
                metadata.get("superseded_by") if isinstance(metadata, dict) else None
            )
            if not isinstance(successor_id, str) or not successor_id.strip():
                if rejection_reasons is not None:
                    rejection_reasons[task.id] = (
                        "registry metadata.superseded_by must name exactly one successor"
                    )
                continue
            successor_id = successor_id.strip()
            if successor_id == task.id:
                if rejection_reasons is not None:
                    rejection_reasons[task.id] = (
                        "registry supersession successor must not reference the same task"
                    )
                continue
            successor = canonical_registry.tasks.get(successor_id)
            if successor is None:
                if rejection_reasons is not None:
                    rejection_reasons[task.id] = (
                        f"registry supersession successor {successor_id} is missing"
                    )
                continue
            spec_sha256 = revision.get("spec_sha256")
            if not isinstance(spec_sha256, str) or not spec_sha256:
                if rejection_reasons is not None:
                    rejection_reasons[task.id] = "StateStore TaskSpec digest is missing"
                continue
            active_run_ids = active_runs.get(task.id, ())
            if active_run_ids:
                if rejection_reasons is not None:
                    rejection_reasons[task.id] = (
                        "active run exists: " + ", ".join(active_run_ids)
                    )
                continue
            candidates.append(
                {
                    "task_id": task.id,
                    "from_state": "ready",
                    "to_state": "superseded",
                    "revision": current_revision,
                    "spec_sha256": spec_sha256,
                    "successor_task_id": successor_id,
                    "registry_task_sha256": source_task.sha256,
                    "successor_task_sha256": successor.sha256,
                    "active_run_ids": [],
                    "gate": "explicit-registry-supersession-no-active-run-cas",
                }
            )
            continue
        if task.state != "planned" or effective_state != "planned":
            continue
        initiative = registry.initiatives[task.initiative]
        if _closure_bridge_contract_applies(
            task, effective_state, initiative, task_ids=bridge_task_ids
        ):
            # The bridge exception itself is defined by planned state.  Promoting
            # it would make a completed initiative block the very repair task
            # selected to reconcile that initiative.
            continue
        parent_child = registry.parent_child_projection(task, overlays)
        has_child_gate = (
            bool(parent_child.child_task_ids)
            and not parent_child.independently_executable
        )
        if not task.depends_on and not has_child_gate:
            continue
        dependency_states = {
            dependency: overlays.get(dependency, registry.tasks[dependency].state)
            for dependency in task.depends_on
        }
        if any(state != "verified" for state in dependency_states.values()):
            continue
        if any(dependency not in verification_stamps for dependency in dependency_states):
            continue
        if parent_child.blocker_reason is not None:
            continue
        child_states = {
            child_task_id: overlays.get(
                child_task_id, registry.tasks[child_task_id].state
            )
            for child_task_id in parent_child.child_task_ids
        }
        if any(
            state == "verified" and child_task_id not in verification_stamps
            for child_task_id, state in child_states.items()
        ):
            continue
        candidates.append(
            {
                "task_id": task.id,
                "from_state": "planned",
                "to_state": "ready",
                "revision": current_revision,
                "spec_sha256": revision.get("spec_sha256"),
                "dependency_states": dependency_states,
                "child_task_states": child_states,
                "gate": "schema-and-evidence-deterministic-structural-gates",
            }
        )
    return candidates


def _runtime_state_db_path(
    state_db: Path | None = None,
    state_root: Path | None = None,
) -> Path:
    if state_db is not None:
        return state_db.expanduser().resolve()
    if state_root is not None:
        return (state_root.expanduser().resolve() / "bureau.sqlite3")
    configured = os.environ.get("BUREAU_STATE_DIR")
    root = Path(configured).expanduser() if configured else Path.home() / ".local/state/bureau"
    return (root / "bureau.sqlite3").resolve()


def _git_read(repo: Path, arguments: list[str]) -> dict[str, Any]:
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo), *arguments],
        text=True,
        capture_output=True,
        check=False,
    )
    return {
        "returncode": result.returncode,
        "stdout": result.stdout.rstrip("\n"),
        "stderr": result.stderr.rstrip("\n"),
    }


def _canonical_snapshot_identity_valid(
    root: Path, runtime_identity: dict[str, Any] | None
) -> bool:
    if not isinstance(runtime_identity, dict):
        return False
    compatibility = runtime_identity.get("compatibility")
    registry = runtime_identity.get("registry")
    manifest = runtime_identity.get("manifest")
    module = runtime_identity.get("module")
    if (
        not isinstance(compatibility, dict)
        or not isinstance(registry, dict)
        or not isinstance(manifest, dict)
        or not isinstance(module, dict)
    ):
        return False
    canonical = manifest.get("canonical_registry")
    if not isinstance(canonical, dict):
        return False
    source_commit = manifest.get("source_commit")
    return (
        compatibility.get("status") == "canonical-read-only"
        and compatibility.get("mutation_allowed") is False
        and module.get("source_kind") == "immutable-release"
        and manifest.get("valid") is True
        and canonical.get("valid") is True
        and registry.get("role") == "canonical-runtime-snapshot"
        and registry.get("dirty") is False
        and Path(str(registry.get("root", ""))).expanduser().resolve() == root
        and Path(str(canonical.get("root", ""))).expanduser().resolve() == root
        and isinstance(source_commit, str)
        and bool(source_commit)
        and canonical.get("source_commit") == source_commit
        and registry.get("head") == source_commit
        and registry.get("origin_main") == source_commit
        and registry.get("head_equals_origin_main") is True
    )


def _checkout_drift(
    root: Path,
    findings: list[dict[str, Any]],
    runtime_identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    inside = _git_read(root, ["rev-parse", "--is-inside-work-tree"])
    if inside["returncode"] != 0 or inside["stdout"] != "true":
        if _canonical_snapshot_identity_valid(root, runtime_identity):
            findings.append(
                {
                    "severity": "info",
                    "code": "canonical-snapshot-no-git",
                    "message": (
                        "Canonical immutable Registry snapshot intentionally has no Git metadata; "
                        "validated runtime identity supplies the bound source commit."
                    ),
                }
            )
            return {
                "available": False,
                "root": str(root),
                "error": inside["stderr"],
                "git_required": False,
                "role": "canonical-runtime-snapshot",
            }
        findings.append(
            {
                "severity": "blocker",
                "code": "checkout-not-git",
                "message": "Bureau root is not a readable Git worktree.",
            }
        )
        return {"available": False, "root": str(root), "error": inside["stderr"]}

    branch = _git_read(root, ["branch", "--show-current"])
    head = _git_read(root, ["rev-parse", "HEAD"])
    origin_main = _git_read(root, ["rev-parse", "--verify", "origin/main^{commit}"])
    status = _git_read(root, ["status", "--porcelain=v1", "--untracked-files=all"])
    status_failed = status["returncode"] != 0
    dirty_lines = [] if status_failed else [line for line in status["stdout"].splitlines() if line]
    detached = not branch["stdout"]

    report = {
        "available": True,
        "root": str(root),
        "branch": branch["stdout"] or None,
        "detached": detached,
        "head": head["stdout"] if head["returncode"] == 0 else None,
        "origin_main": origin_main["stdout"] if origin_main["returncode"] == 0 else None,
        "head_equals_origin_main": None,
        "dirty": None if status_failed else bool(dirty_lines),
        "dirty_paths": dirty_lines,
    }
    if report["head"] and report["origin_main"]:
        report["head_equals_origin_main"] = report["head"] == report["origin_main"]
    if detached:
        findings.append(
            {
                "severity": "info",
                "code": "checkout-detached",
                "message": "Checkout is detached; this is acceptable for read-only inspection.",
            }
        )
    if status_failed:
        findings.append(
            {
                "severity": "blocker",
                "code": "checkout-status-unreadable",
                "message": "Git status could not be read; checkout cleanliness is unknown.",
                "error": status["stderr"],
            }
        )
    elif dirty_lines:
        findings.append(
            {
                "severity": "warning",
                "code": "checkout-dirty",
                "message": "Checkout contains uncommitted or untracked paths.",
                "paths": dirty_lines,
            }
        )
    else:
        findings.append(
            {
                "severity": "info",
                "code": "checkout-clean",
                "message": "Checkout has no uncommitted or untracked paths.",
            }
        )
    if origin_main["returncode"] != 0:
        findings.append(
            {
                "severity": "warning",
                "code": "origin-main-missing",
                "message": "origin/main is not available locally; no fetch was attempted.",
            }
        )
    elif report["head"] != report["origin_main"]:
        findings.append(
            {
                "severity": "warning",
                "code": "head-differs-origin-main",
                "message": "Checkout HEAD differs from local origin/main.",
                "head": report["head"],
                "origin_main": report["origin_main"],
            }
        )
    return report


def _historical_task_status_verification(
    registry: Registry, task: legacy.Task, row: dict[str, Any], connection: sqlite3.Connection,
) -> dict[str, Any] | None:
    """Prove that a terminal status belongs to an earlier authoritative revision.

    A historical receipt never verifies the new task. Unbound legacy rows,
    plan drift, and a mismatched active run remain stale.
    """
    if task.state != "ready" or row.get("state") != "verified":
        return None
    previous_sha = row.get("task_sha256")
    receipt_sha = row.get("receipt_sha256")
    plan = plan_sha256(registry, task.initiative)
    if (
        previous_sha == task.sha256
        or row.get("plan_sha256") != plan
        or not all(
            isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
            for value in (previous_sha, receipt_sha, plan)
        )
    ):
        return None
    current = task_specs.get_current(connection, task.id)
    if (
        current is None
        or current["spec_sha256"] != task_specs.task_spec_digest(task.raw)
        or current["revision"] <= 1
        or current["spec"].get("state") != "ready"
        or current["spec"].get("metadata", {}).get("verification") is not None
    ):
        return None
    if connection.execute(
        "SELECT 1 FROM runs WHERE task_id=? AND state IN ('assigned','running','verifying') "
        "AND (task_sha256<>? OR plan_sha256<>?) LIMIT 1",
        (task.id, task.sha256, plan),
    ).fetchone() is not None:
        return None

    # Native run receipts and embedded no-run closeouts already retain the
    # historical evidence. Do not copy it to a new store or bless a digest
    # without its actual immutable record.
    receipts = connection.execute(
        "SELECT run_id,receipt_json,receipt_sha256 FROM receipts WHERE receipt_sha256=?",
        (receipt_sha,),
    ).fetchall()
    run_receipt = None
    if receipts:
        if len(receipts) != 1:
            return None
        stored = receipts[0]
        try:
            run_receipt = _load_validated_stored_receipt(
                registry, stored["run_id"], stored,
            )
        except (legacy.StateError, DocumentSchemaError):
            return None
        run = connection.execute(
            "SELECT task_id,task_sha256,plan_sha256,envelope_sha256,state "
            "FROM runs WHERE run_id=?", (stored["run_id"],),
        ).fetchone()
        if (
            run is None or run["state"] != "succeeded"
            or run["task_id"] != task.id or run["task_sha256"] != previous_sha
            or run["plan_sha256"] != plan
            or run_receipt.get("task_id") != task.id
            or run_receipt.get("task_sha256") != previous_sha
            or run_receipt.get("plan_sha256") != plan
            or run_receipt.get("envelope_sha256") != run["envelope_sha256"]
        ):
            return None

    for number in range(current["revision"] - 1, 0, -1):
        previous = task_specs.get_revision(connection, task.id, number)
        spec = previous["spec"]
        if task_revision_sha256(spec) != previous_sha:
            continue
        if run_receipt is not None:
            kind = "run-receipt"
        else:
            verification = spec.get("metadata", {}).get("verification")
            if (
                spec.get("state") != "verified"
                or not isinstance(verification, dict)
                or verification.get("kind") != "bureau.task_no_run_closeout_verification"
                or verification.get("task_sha256") != previous_sha
                or verification.get("plan_sha256") != plan
                or verification.get("receipt_sha256") != receipt_sha
            ):
                continue
            receipt = verification.get("receipt")
            if not isinstance(receipt, dict):
                return None
            if (
                receipt.get("kind") != "bureau.task_no_run_closeout_receipt"
                or receipt.get("status") != "verified"
                or receipt.get("task_id") != task.id
                or receipt.get("task_sha256") != previous_sha
                or receipt.get("plan_sha256") != plan
                or receipt.get("receipt_sha256") != receipt_sha
                or legacy.sha256_json({
                    key: value for key, value in receipt.items() if key != "receipt_sha256"
                }) != receipt_sha
                or receipt.get("task_spec_revision") != number - 1
                or number < 2
            ):
                return None
            source = task_specs.get_revision(connection, task.id, number - 1)
            if (
                source["spec_sha256"] != receipt.get("task_spec_sha256")
                or task_revision_sha256(source["spec"]) != previous_sha
                or source["spec"].get("state") != "ready"
            ):
                return None
            kind = "embedded-no-run-receipt"
        return {
            "kind": kind, "task_spec_revision": number,
            "current_task_spec_revision": current["revision"],
            "task_sha256": previous_sha, "plan_sha256": plan,
            "receipt_sha256": receipt_sha,
        }
    return None


def _read_only_state_rows(
    state_path: Path, *, registry: Registry | None = None
) -> dict[str, Any]:
    if not state_path.is_file():
        return {"available": False, "path": str(state_path), "error": "missing"}
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(f"file:{state_path}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign = [dict(row) for row in connection.execute("PRAGMA foreign_key_check")]
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        required_tables = {"task_status", "runs", "receipts"}
        missing_tables = sorted(required_tables - tables)
        if missing_tables:
            return {
                "available": False,
                "path": str(state_path),
                "integrity": integrity,
                "foreign_key_errors": foreign,
                "schema_version": version,
                "missing_tables": missing_tables,
                "error": "missing required tables: " + ", ".join(missing_tables),
            }
        if version > SCHEMA_VERSION:
            return {
                "available": False,
                "path": str(state_path),
                "integrity": integrity,
                "foreign_key_errors": foreign,
                "schema_version": version,
                "unsupported_schema_version": version,
                "error": (
                    f"unsupported schema version: {version}; "
                    f"maximum supported is {SCHEMA_VERSION}"
                ),
            }
        rows: dict[str, list[dict[str, Any]]] = {}
        for table in ("task_status", "runs", "receipts"):
            if table in tables:
                rows[table] = [dict(row) for row in connection.execute(f"SELECT * FROM {table}")]
            else:
                rows[table] = []
        result: dict[str, Any] = {
            "available": True,
            "path": str(state_path),
            "integrity": integrity,
            "foreign_key_errors": foreign,
            "schema_version": version,
            "rows": rows,
        }
        if registry is not None:
            try:
                operational_registry, task_authority, _ = (
                    _authoritative_task_registry_from_connection(registry, connection)
                )
            except legacy.StateError as exc:
                result["task_authority_error"] = str(exc)
            else:
                result["operational_registry"] = operational_registry
                result["task_authority"] = task_authority
                if (
                    integrity == "ok" and not foreign
                    and task_authority.get("kind") == "bureau-state-store-task-specs"
                ):
                    historical = {}
                    for row in rows["task_status"]:
                        task = operational_registry.tasks.get(row.get("task_id"))
                        if task is None:
                            continue
                        proof = _historical_task_status_verification(
                            operational_registry, task, row, connection,
                        )
                        if proof is not None:
                            historical[task.id] = proof
                    result["historical_verifications"] = historical
        return result
    except (sqlite3.Error, task_specs.TaskSpecError) as exc:
        return {
            "available": False,
            "path": str(state_path),
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        if connection is not None:
            connection.close()


def _read_only_overlays(
    registry: Registry, task_status_rows: list[dict[str, Any]],
    historical_verifications: dict[str, Any] | None = None,
) -> dict[str, str]:
    result: dict[str, str] = {}
    historical = historical_verifications or {}
    rows = {row["task_id"]: row for row in task_status_rows if "task_id" in row}
    for task in registry.tasks.values():
        if task.state in TERMINAL_TASK_STATES:
            result[task.id] = task.state
            continue
        row = rows.get(task.id)
        if row is None:
            continue
        state = row.get("state")
        if not isinstance(state, str):
            continue
        if state not in TERMINAL_TASK_STATES:
            result[task.id] = state
            continue
        current_plan = plan_sha256(registry, task.initiative)
        if (
            row.get("task_sha256") == task.sha256
            and row.get("plan_sha256") == current_plan
        ):
            result[task.id] = state
        elif task.id in historical:
            result[task.id] = task.state
        else:
            result[task.id] = "stale"
    return result


def _read_only_lifecycle(registry: Registry, overlays: dict[str, str]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for initiative in registry.initiatives.values():
        tasks = [task for task in registry.tasks.values() if task.initiative == initiative.id]
        states = {task.id: overlays.get(task.id, task.state) for task in tasks}
        recommendation = _lifecycle_recommendation(initiative.state, states)
        result.append(
            {
                "initiative_id": initiative.id,
                "declared_state": initiative.state,
                "recommended_state": recommendation,
                "task_states": states,
                "consistent": initiative.state == recommendation,
            }
        )
    return result


def _registry_drift(
    registry: Registry, overlays: dict[str, str], findings: list[dict[str, Any]]
) -> dict[str, Any]:
    task_states: dict[str, int] = {}
    stale_verified: list[str] = []
    for task in registry.tasks.values():
        state = overlays.get(task.id, task.state)
        task_states[state] = task_states.get(state, 0) + 1
        if task.state == "verified" and state == "stale":
            stale_verified.append(task.id)
    lifecycle = _read_only_lifecycle(registry, overlays)
    mismatches = [item for item in lifecycle if not item["consistent"]]
    for item in mismatches:
        findings.append(
            {
                "severity": "warning",
                "code": "lifecycle-mismatch",
                "message": "Initiative lifecycle does not match current task states.",
                "initiative_id": item["initiative_id"],
                "declared_state": item["declared_state"],
                "recommended_state": item["recommended_state"],
            }
        )
    if stale_verified:
        findings.append(
            {
                "severity": "blocker",
                "code": "verified-task-drift",
                "message": "Verified registry tasks have stale or missing embedded verification.",
                "task_ids": stale_verified,
            }
        )
    return {
        "valid": True,
        "initiatives": len(registry.initiatives),
        "tasks": len(registry.tasks),
        "resources": len(registry.resources),
        "task_states": task_states,
        "verified_task_drift": stale_verified,
        "lifecycle": lifecycle,
    }


def _validated_task_runtime_closeout(task: legacy.Task) -> dict[str, Any] | None:
    if task.state != "verified":
        return None
    metadata = task.raw.get("metadata")
    if not isinstance(metadata, dict) or "runtime_closeout" not in metadata:
        return None
    authority = metadata.get("runtime_refresh_authority")
    if not isinstance(authority, dict):
        return None
    try:
        closeout = runtime_refresh._validated_runtime_closeout(metadata["runtime_closeout"])
        target_binding = runtime_refresh._validated_authority_target_binding(
            authority.get("target_binding_receipt")
        )
        consumption = runtime_refresh._validated_authority_consumption(
            authority.get("consumption")
        )
    except runtime_refresh.RuntimeRefreshError:
        return None
    if closeout.get("task_id") != task.id:
        return None
    shared_fields = (
        "task_id",
        "authority_revision",
        "authority_spec_sha256",
        "target_sha256",
        "intent_sha256",
    )
    if any(
        record.get(field) != closeout.get(field)
        for record in (target_binding, consumption)
        for field in shared_fields
    ):
        return None
    if consumption.get("result_sha256") != closeout.get("runtime_result_sha256"):
        return None
    return closeout


def _receipt_drift(
    registry: Registry,
    state: dict[str, Any],
    findings: list[dict[str, Any]],
) -> dict[str, Any]:
    if not state.get("available"):
        findings.append(
            {
                "severity": "blocker",
                "code": "state-db-unavailable",
                "message": "Bureau state database is unavailable for receipt drift inspection.",
                "path": state.get("path"),
                "error": state.get("error"),
            }
        )
        return {"available": False, "stale_tasks": [], "unknown_task_status_rows": []}
    if state.get("integrity") != "ok" or state.get("foreign_key_errors"):
        findings.append(
            {
                "severity": "blocker",
                "code": "state-db-integrity",
                "message": "Bureau state database failed read-only integrity checks.",
                "integrity": state.get("integrity"),
                "foreign_key_errors": state.get("foreign_key_errors"),
            }
        )

    task_status_rows = state["rows"]["task_status"]
    stale_tasks: list[dict[str, Any]] = []
    reopened_receipt_tasks: list[dict[str, Any]] = []
    terminal_receipt_tasks: list[dict[str, Any]] = []
    runtime_closeout_receipt_tasks: list[dict[str, Any]] = []
    superseded_receipt_tasks: list[dict[str, Any]] = []
    unknown_status_rows: list[str] = []
    for row in task_status_rows:
        task_id = row.get("task_id")
        if not isinstance(task_id, str) or task_id not in registry.tasks:
            if isinstance(task_id, str):
                unknown_status_rows.append(task_id)
            continue
        task = registry.tasks[task_id]
        current_plan = plan_sha256(registry, task.initiative)
        if row.get("state") == "verified" and (
            row.get("task_sha256") != task.sha256 or row.get("plan_sha256") != current_plan
        ):
            verification = task.raw.get("metadata", {}).get("verification", {})
            drift = {
                "task_id": task_id,
                "stored_task_sha256": row.get("task_sha256"),
                "current_task_sha256": task.sha256,
                "stored_plan_sha256": row.get("plan_sha256"),
                "current_plan_sha256": current_plan,
                "receipt_sha256": row.get("receipt_sha256"),
            }
            if task_id in state.get("historical_verifications", {}):
                reopened_receipt_tasks.append({
                    **drift, "historical_verification": state["historical_verifications"][task_id],
                })
            elif task.state in {"cancelled", "superseded"}:
                terminal_receipt_tasks.append(
                    {
                        **drift,
                        "reason": "registry-terminal-state",
                        "terminal_state": task.state,
                    }
                )
            else:
                runtime_closeout = _validated_task_runtime_closeout(task)
                if runtime_closeout is not None:
                    runtime_closeout_receipt_tasks.append(
                        {
                            **drift,
                            "reason": "validated-runtime-closeout",
                            "runtime_result_sha256": runtime_closeout[
                                "runtime_result_sha256"
                            ],
                            "target_sha256": runtime_closeout["target_sha256"],
                        }
                    )
                elif (
                    task.state == "verified"
                    and verification.get("task_sha256") == task.sha256
                    and verification.get("plan_sha256") == current_plan
                ):
                    superseded_receipt_tasks.append(
                        {**drift, "reason": "embedded-verification-current"}
                    )
                else:
                    stale_tasks.append(drift)
    active_run_drift: list[dict[str, Any]] = []
    for row in state["rows"]["runs"]:
        if row.get("state") not in legacy.ACTIVE_STATES:
            continue
        task_id = row.get("task_id")
        if not isinstance(task_id, str) or task_id not in registry.tasks:
            active_run_drift.append(
                {"run_id": row.get("run_id"), "task_id": task_id, "reason": "unknown-task"}
            )
            continue
        task = registry.tasks[task_id]
        current_plan = plan_sha256(registry, task.initiative)
        if row.get("task_sha256") != task.sha256 or row.get("plan_sha256") != current_plan:
            active_run_drift.append(
                {
                    "run_id": row.get("run_id"),
                    "task_id": task_id,
                    "stored_task_sha256": row.get("task_sha256"),
                    "current_task_sha256": task.sha256,
                    "stored_plan_sha256": row.get("plan_sha256"),
                    "current_plan_sha256": current_plan,
                }
            )
    if reopened_receipt_tasks:
        findings.append({
            "severity": "info",
            "code": "historical-verification-reopened",
            "message": (
                "Earlier valid receipts are historical; "
                "current revisions require verification."
            ),
            "task_ids": [item["task_id"] for item in reopened_receipt_tasks],
        })
    if stale_tasks:
        findings.append(
            {
                "severity": "blocker",
                "code": "receipt-drift",
                "message": "Verified task receipts no longer match current task or plan revisions.",
                "task_ids": [item["task_id"] for item in stale_tasks],
            }
        )
    if terminal_receipt_tasks:
        findings.append(
            {
                "severity": "info",
                "code": "receipt-drift-superseded-by-registry-terminal-state",
                "message": (
                    "Historical verified task_status receipts no longer match current "
                    "task or plan revisions, but the canonical Registry now declares "
                    "each affected task cancelled or superseded. Registry terminal truth "
                    "already wins in the runtime overlay, so the historical receipts do "
                    "not block execution."
                ),
                "task_ids": [item["task_id"] for item in terminal_receipt_tasks],
            }
        )
    if runtime_closeout_receipt_tasks:
        findings.append(
            {
                "severity": "info",
                "code": "receipt-drift-superseded-by-runtime-closeout",
                "message": (
                    "Historical verified task_status receipts no longer match current task "
                    "revisions, but each affected authoritative TaskSpec is terminally "
                    "verified by a structurally valid runtime-refresh closeout bound to the "
                    "same task. The older task_status rows are historical and do not block "
                    "runtime health."
                ),
                "task_ids": [
                    item["task_id"] for item in runtime_closeout_receipt_tasks
                ],
            }
        )
    if superseded_receipt_tasks:
        findings.append(
            {
                "severity": "info",
                "code": "receipt-drift-superseded-by-registry-verification",
                "message": (
                    "Historical task_status receipts no longer match current task or plan "
                    "revisions, but each affected verified task has current embedded "
                    "registry verification. The stale state-store rows are historical and "
                    "do not block runtime health."
                ),
                "task_ids": [item["task_id"] for item in superseded_receipt_tasks],
            }
        )
    if (
        not stale_tasks
        and not reopened_receipt_tasks
        and not terminal_receipt_tasks
        and not runtime_closeout_receipt_tasks
        and not superseded_receipt_tasks
    ):
        findings.append(
            {
                "severity": "info",
                "code": "receipt-drift-clear",
                "message": "No verified receipt drift was found.",
            }
        )
    if unknown_status_rows:
        findings.append(
            {
                "severity": "warning",
                "code": "unknown-task-status-row",
                "message": (
                    "State database has task_status rows for tasks absent from the "
                    "registry."
                ),
                "task_ids": unknown_status_rows,
            }
        )
    if active_run_drift:
        findings.append(
            {
                "severity": "blocker",
                "code": "active-run-drift",
                "message": "Active runs no longer match current task or plan revisions.",
                "run_ids": [str(item.get("run_id")) for item in active_run_drift],
            }
        )
    return {
        "available": True,
        "stale_tasks": stale_tasks,
        "reopened_receipt_tasks": reopened_receipt_tasks,
        "terminal_receipt_tasks": terminal_receipt_tasks,
        "runtime_closeout_receipt_tasks": runtime_closeout_receipt_tasks,
        "superseded_receipt_tasks": superseded_receipt_tasks,
        "active_run_drift": active_run_drift,
        "unknown_task_status_rows": unknown_status_rows,
        "task_status_rows": len(task_status_rows),
        "receipt_rows": len(state["rows"]["receipts"]),
    }


def _runtime_status(findings: list[dict[str, Any]]) -> str:
    severities = {str(item.get("severity")) for item in findings}
    if "blocker" in severities:
        return "blocked"
    if "warning" in severities:
        return "warning"
    return "ok"


_RUNTIME_EXECUTION_BLOCK_CODES = {
    "checkout-dirty",
    "checkout-status-unreadable",
    "head-differs-origin-main",
}
_RUNTIME_EXECUTION_NONBLOCKING_FINDING_CODES = {
    "checkout-not-git",
}


def _receipt_drift_is_task_revision_only(report: dict[str, Any]) -> bool:
    registry_report = report.get("registry") if isinstance(report, dict) else None
    if (
        not isinstance(registry_report, dict)
        or registry_report.get("task_authority_kind")
        != "bureau-state-store-task-specs"
    ):
        return False
    receipts = report.get("receipts") if isinstance(report, dict) else None
    if not isinstance(receipts, dict):
        return False
    stale_tasks = receipts.get("stale_tasks")
    if not isinstance(stale_tasks, list) or not stale_tasks:
        return False
    for item in stale_tasks:
        if not isinstance(item, dict):
            return False
        stored_task = item.get("stored_task_sha256")
        current_task = item.get("current_task_sha256")
        stored_plan = item.get("stored_plan_sha256")
        current_plan = item.get("current_plan_sha256")
        if not all(
            isinstance(value, str) and value
            for value in (stored_task, current_task, stored_plan, current_plan)
        ):
            return False
        if stored_task == current_task or stored_plan != current_plan:
            return False
    return True


def _runtime_execution_truth(report: dict[str, Any]) -> dict[str, Any]:
    checkout = report.get("checkout") if isinstance(report, dict) else {}
    if not isinstance(checkout, dict):
        checkout = {}
    findings = report.get("findings") if isinstance(report, dict) else []
    if not isinstance(findings, list):
        findings = []
    receipt_drift_nonblocking = _receipt_drift_is_task_revision_only(report)
    blocker_findings = [
        item
        for item in findings
        if isinstance(item, dict)
        and (
            item.get("code") in _RUNTIME_EXECUTION_BLOCK_CODES
            or (
                item.get("severity") == "blocker"
                and item.get("code")
                not in _RUNTIME_EXECUTION_NONBLOCKING_FINDING_CODES
                and not (
                    item.get("code") == "receipt-drift"
                    and receipt_drift_nonblocking
                )
            )
        )
    ]
    available = checkout.get("available") is True
    execution_blocked = available and bool(blocker_findings)
    if not available:
        drift_classification = "not-git"
        gate_status = "not-applicable"
    elif execution_blocked:
        drift_classification = "blocked"
        gate_status = "blocked"
    elif checkout.get("dirty") is False and checkout.get("head_equals_origin_main") is True:
        drift_classification = "clean"
        gate_status = "clear"
    else:
        drift_classification = "warning"
        gate_status = "clear"
    return {
        "schema_version": 1,
        "read_only": True,
        "gate": "steering-runtime-preflight",
        "status": gate_status,
        "execution_blocked": execution_blocked,
        "drift_classification": drift_classification,
        "blocker_codes": [str(item.get("code")) for item in blocker_findings],
        "checkout": {
            "available": checkout.get("available"),
            "root": checkout.get("root"),
            "branch": checkout.get("branch"),
            "head": checkout.get("head"),
            "base": checkout.get("origin_main"),
            "head_equals_base": checkout.get("head_equals_origin_main"),
            "dirty": checkout.get("dirty"),
            "dirty_paths": checkout.get("dirty_paths", []),
        },
        "runtime_status": report.get("status") if isinstance(report, dict) else None,
        "findings": findings,
    }


def runtime_drift_check(
    root: Path,
    *,
    state_db: Path | None = None,
    state_root: Path | None = None,
    runtime_identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read-only runtime drift report for Bureau's local registry and state."""
    resolved_root = root.expanduser().resolve()
    findings: list[dict[str, Any]] = []
    checkout = _checkout_drift(resolved_root, findings, runtime_identity)
    state_path = _runtime_state_db_path(state_db, state_root)
    registry_report: dict[str, Any]
    receipt_report: dict[str, Any]
    state: dict[str, Any]
    try:
        registry = Registry.load(resolved_root)
    except legacy.BureauError as exc:
        state = _read_only_state_rows(state_path)
        findings.append(
            {
                "severity": "blocker",
                "code": "registry-invalid",
                "message": "Bureau registry failed validation.",
                "error": str(exc),
            }
        )
        registry_report = {"valid": False, "error": str(exc)}
        receipt_report = {"available": False, "stale_tasks": [], "unknown_task_status_rows": []}
    else:
        state = _read_only_state_rows(state_path, registry=registry)
        task_status_rows = state.get("rows", {}).get("task_status", [])
        authority_error = state.get("task_authority_error")
        task_authority = state.get("task_authority")
        operational_registry = state.get("operational_registry")
        if isinstance(authority_error, str):
            findings.append(
                {
                    "severity": "blocker",
                    "code": "state-store-task-authority-unavailable",
                    "message": (
                        "Bureau StateStore TaskSpec authority could not be verified for "
                        "runtime drift inspection."
                    ),
                    "error": authority_error,
                }
            )
            registry_report = {"valid": False, "error": authority_error}
            receipt_report = {
                "available": state.get("available") is True,
                "stale_tasks": [],
                "unknown_task_status_rows": [],
                "inspection": "blocked-by-task-authority",
            }
        else:
            effective_registry = (
                operational_registry
                if (
                    isinstance(operational_registry, Registry)
                    and isinstance(task_authority, dict)
                    and task_authority.get("kind") == "bureau-state-store-task-specs"
                )
                else registry
            )
            overlays = _read_only_overlays(
                effective_registry, task_status_rows, state.get("historical_verifications"),
            )
            registry_report = _registry_drift(effective_registry, overlays, findings)
            registry_report["task_authority_kind"] = (
                task_authority.get("kind") if isinstance(task_authority, dict) else None
            )
            receipt_report = _receipt_drift(effective_registry, state, findings)
    runtime = {
        "root": str(resolved_root),
        "state_db": str(state_path),
        "state_available": state.get("available") is True,
        "state_integrity": state.get("integrity"),
        "state_schema_version": state.get("schema_version"),
        "read_only": True,
    }
    return {
        "schema_version": 1,
        "command": "runtime-drift-check",
        "read_only": True,
        "status": _runtime_status(findings),
        "runtime": runtime,
        "checkout": checkout,
        "registry": registry_report,
        "receipts": receipt_report,
        "findings": findings,
    }

SAFE_LIFECYCLE_RECONCILE_TRANSITIONS = frozenset(
    {
        ("active", "waiting"),
        ("waiting", "active"),
        ("active", "completion-ready"),
        ("waiting", "completion-ready"),
        ("completion-ready", "active"),
        ("completion-ready", "waiting"),
    }
)
SAFE_TASK_LIFECYCLE_RECONCILE_TRANSITIONS = frozenset(
    {
        ("planned", "ready"),
        ("ready", "superseded"),
    }
)


def _initiative_lifecycle_reconcile_candidates(
    diagnostics: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for item in diagnostics:
        transition = (item["declared_state"], item["recommended_state"])
        if item["consistent"] or transition not in SAFE_LIFECYCLE_RECONCILE_TRANSITIONS:
            continue
        candidates.append(
            {
                "initiative_id": item["initiative_id"],
                "from_state": item["declared_state"],
                "to_state": item["recommended_state"],
                "task_states": item["task_states"],
            }
        )
    return candidates


def reconcile_initiative_lifecycle(
    registry: Registry,
    store: StateStore,
    *,
    apply: bool = False,
    task_id: str | None = None,
    initiative_id: str | None = None,
) -> dict[str, Any]:
    if task_id is not None and initiative_id is not None:
        raise legacy.StateError(
            "task_id and initiative_id are mutually exclusive lifecycle reconcile selectors"
        )
    source_registry = Registry.load(registry.root)
    operational_registry, task_authority, task_revisions = authoritative_task_registry(
        source_registry, store
    )
    with store.connect() as connection:
        overlays = store.overlays(connection, operational_registry)
        verification_stamps = _current_verification_stamps(
            operational_registry, connection
        )
        active_runs_by_task = _active_run_ids_by_task(store.active_runs(connection))
    task_rejection_reasons: dict[str, str] = {}
    task_candidates = _structural_task_reconcile_candidates(
        operational_registry,
        overlays,
        task_revisions,
        verification_stamps,
        source_registry=source_registry,
        active_runs_by_task=active_runs_by_task,
        rejection_reasons=task_rejection_reasons,
    )
    if task_id is not None:
        if task_id not in operational_registry.tasks:
            raise legacy.StateError(f"unknown task {task_id}")
        matching_task_candidates = [
            candidate for candidate in task_candidates if candidate["task_id"] == task_id
        ]
        if len(matching_task_candidates) != 1:
            rejection = task_rejection_reasons.get(task_id)
            suffix = f": {rejection}" if rejection else ""
            raise legacy.StateError(
                f"task {task_id} has no deterministic lifecycle reconcile candidate"
                f"{suffix}"
            )
        task_candidates = matching_task_candidates
    elif initiative_id is not None:
        if (
            initiative_id not in source_registry.initiatives
            or initiative_id not in operational_registry.initiatives
        ):
            raise legacy.StateError(f"unknown initiative {initiative_id}")
        # Initiative-scoped reconciliation must not project or apply unrelated
        # task lifecycle candidates. The initiative recommendation is derived
        # from the current authoritative task states exactly as observed.
        task_candidates = []

    projected_overlays = dict(overlays)
    for candidate in task_candidates:
        projected_overlays[candidate["task_id"]] = candidate["to_state"]

    diagnostics = _lifecycle_diagnostics_from_overlays(
        operational_registry, source_registry, projected_overlays, verification_stamps
    )
    initiative_candidates = (
        []
        if task_id is not None
        else _initiative_lifecycle_reconcile_candidates(diagnostics)
    )
    if initiative_id is not None:
        matching_initiative_candidates = [
            candidate
            for candidate in initiative_candidates
            if candidate["initiative_id"] == initiative_id
        ]
        if len(matching_initiative_candidates) != 1:
            raise legacy.StateError(
                f"initiative {initiative_id} has no deterministic lifecycle reconcile candidate"
            )
        initiative_candidates = matching_initiative_candidates

    response_diagnostics = (
        [item for item in diagnostics if item["initiative_id"] == initiative_id]
        if initiative_id is not None
        else diagnostics
    )

    changed_tasks: list[dict[str, Any]] = []
    changed_initiatives: list[dict[str, Any]] = []
    if apply and (task_candidates or initiative_candidates):
        with store.immediate() as connection:
            try:
                current_projection = task_specs.current_projection(connection)
            except task_specs.TaskSpecError as exc:
                raise legacy.StateError(str(exc)) from exc
            if task_authority.get("kind") == "bureau-state-store-task-specs":
                if (
                    task_specs.projection_root(current_projection)
                    != task_authority.get("task_spec_root_sha256")
                ):
                    raise legacy.StateError(
                        "TaskSpec projection changed during lifecycle reconcile"
                    )
            elif current_projection["tasks"]:
                raise legacy.StateError(
                    "TaskSpec projection changed during lifecycle reconcile"
                )
            elif task_candidates or initiative_candidates:
                raise legacy.StateError(
                    "automatic lifecycle reconciliation requires StateStore TaskSpec authority"
                )

            fresh_source_registry = Registry.load(registry.root)
            fresh_initiative_registry, _ = _state_store_initiative_registry(
                fresh_source_registry, store, connection=connection
            )
            fresh_operational_registry = copy.copy(operational_registry)
            fresh_operational_registry.initiatives = fresh_initiative_registry.initiatives
            fresh_overlays = store.overlays(connection, fresh_operational_registry)
            fresh_verification_stamps = _current_verification_stamps(
                fresh_operational_registry, connection
            )
            fresh_active_runs_by_task = _active_run_ids_by_task(
                store.active_runs(connection)
            )
            fresh_task_rejection_reasons: dict[str, str] = {}
            fresh_task_candidates = _structural_task_reconcile_candidates(
                fresh_operational_registry,
                fresh_overlays,
                task_revisions,
                fresh_verification_stamps,
                source_registry=fresh_source_registry,
                active_runs_by_task=fresh_active_runs_by_task,
                rejection_reasons=fresh_task_rejection_reasons,
            )
            if task_id is not None:
                fresh_task_candidates = [
                    candidate
                    for candidate in fresh_task_candidates
                    if candidate["task_id"] == task_id
                ]
            elif initiative_id is not None:
                if (
                    initiative_id not in fresh_source_registry.initiatives
                    or initiative_id not in fresh_operational_registry.initiatives
                ):
                    raise legacy.StateError(
                        f"initiative {initiative_id} changed during lifecycle reconcile"
                    )
                fresh_task_candidates = []
            if fresh_task_candidates != task_candidates:
                rejection = (
                    fresh_task_rejection_reasons.get(task_id) if task_id else None
                )
                suffix = f": {rejection}" if rejection else ""
                raise legacy.StateError(
                    "task lifecycle gates changed during lifecycle reconcile" + suffix
                )

            fresh_projected_overlays = dict(fresh_overlays)
            for candidate in fresh_task_candidates:
                fresh_projected_overlays[candidate["task_id"]] = candidate["to_state"]
            fresh_diagnostics = _lifecycle_diagnostics_from_overlays(
                fresh_operational_registry,
                fresh_source_registry,
                fresh_projected_overlays,
                fresh_verification_stamps,
            )
            fresh_diagnostics_by_id = {
                item["initiative_id"]: item for item in fresh_diagnostics
            }
            fresh_initiative_candidates = (
                []
                if task_id is not None
                else _initiative_lifecycle_reconcile_candidates(fresh_diagnostics)
            )
            if initiative_id is not None:
                fresh_initiative_candidates = [
                    candidate
                    for candidate in fresh_initiative_candidates
                    if candidate["initiative_id"] == initiative_id
                ]
            if fresh_initiative_candidates != initiative_candidates:
                raise legacy.StateError(
                    "initiative lifecycle inputs changed during reconcile"
                )

            for candidate in task_candidates:
                candidate_task_id = candidate["task_id"]
                try:
                    current = task_specs.get_current(connection, candidate_task_id)
                except task_specs.TaskSpecError as exc:
                    raise legacy.StateError(str(exc)) from exc
                if (
                    current is None
                    or current["revision"] != candidate["revision"]
                    or current["spec_sha256"] != candidate["spec_sha256"]
                    or current["spec"].get("state") != candidate["from_state"]
                ):
                    raise legacy.StateError(
                        f"task {candidate_task_id} changed during lifecycle reconcile"
                    )
                spec = copy.deepcopy(current["spec"])
                spec["state"] = candidate["to_state"]
                if candidate["to_state"] == "superseded":
                    successor_task_id = candidate.get("successor_task_id")
                    if not isinstance(successor_task_id, str) or not successor_task_id:
                        raise legacy.StateError(
                            f"task {candidate_task_id} supersession candidate is incomplete"
                        )
                    metadata = spec.get("metadata")
                    metadata = (
                        copy.deepcopy(metadata) if isinstance(metadata, dict) else {}
                    )
                    metadata["superseded_by"] = successor_task_id
                    spec["metadata"] = metadata
                key = (
                    f"lifecycle-reconcile:{candidate_task_id}:r{current['revision']}:"
                    f"{candidate['from_state']}->{candidate['to_state']}:"
                    f"{current['spec_sha256']}"
                )
                try:
                    mutation = task_specs.put(
                        connection,
                        spec,
                        idempotency_key=key,
                        expected_revision=int(current["revision"]),
                        source="lifecycle-reconcile",
                    )
                except task_specs.TaskSpecError as exc:
                    raise legacy.StateError(str(exc)) from exc
                changed_tasks.append(
                    {
                        "task_id": candidate_task_id,
                        "from_state": candidate["from_state"],
                        "to_state": candidate["to_state"],
                        "revision": mutation["revision"],
                        "spec_sha256": mutation["spec_sha256"],
                    }
                )

            for candidate in initiative_candidates:
                candidate_initiative_id = candidate["initiative_id"]
                row = connection.execute(
                    "SELECT state FROM initiative_status WHERE initiative_id=?",
                    (candidate_initiative_id,),
                ).fetchone()
                current_state = (
                    str(row["state"])
                    if row is not None
                    else fresh_source_registry.initiatives[candidate_initiative_id].state
                )
                if current_state != candidate["from_state"]:
                    raise legacy.StateError(
                        f"initiative {initiative_id} changed during lifecycle reconcile"
                    )
                fresh_task_states = {
                    task.id: fresh_projected_overlays.get(task.id, task.state)
                    for task in operational_registry.tasks.values()
                    if task.initiative == candidate_initiative_id
                }
                fresh_diagnostic = fresh_diagnostics_by_id[candidate_initiative_id]
                if (
                    fresh_task_states != candidate["task_states"]
                    or fresh_diagnostic["declared_state"] != current_state
                    or fresh_diagnostic["recommended_state"] != candidate["to_state"]
                ):
                    raise legacy.StateError(
                        f"initiative {candidate_initiative_id} lifecycle inputs changed "
                        "during reconcile"
                    )
                now = legacy.utc_now()
                connection.execute(
                    "INSERT INTO initiative_status(initiative_id,state,updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(initiative_id) DO UPDATE SET "
                    "state=excluded.state,updated_at=excluded.updated_at",
                    (candidate_initiative_id, candidate["to_state"], now),
                )
                store.event(
                    connection,
                    "initiative-state-set",
                    {
                        "initiative_id": candidate_initiative_id,
                        "state": candidate["to_state"],
                    },
                    initiative_id=candidate_initiative_id,
                )
                changed_initiatives.append(
                    {
                        "initiative_id": candidate_initiative_id,
                        "from_state": candidate["from_state"],
                        "to_state": candidate["to_state"],
                        "authority": "state-store",
                    }
                )

    return {
        "schema_version": 2,
        "command": "lifecycle-reconcile",
        "apply": apply,
        **(
            {"task_selector": task_id, "scope": "task"}
            if task_id is not None
            else {"initiative_selector": initiative_id, "scope": "initiative"}
            if initiative_id is not None
            else {}
        ),
        "state_store_only": True,
        "registry_mutated": False,
        "safe_transitions": [
            {"from_state": source, "to_state": target}
            for source, target in sorted(SAFE_LIFECYCLE_RECONCILE_TRANSITIONS)
        ],
        "safe_task_transitions": [
            {"from_state": source, "to_state": target}
            for source, target in sorted(SAFE_TASK_LIFECYCLE_RECONCILE_TRANSITIONS)
        ],
        "task_candidate_count": len(task_candidates),
        "task_candidates": task_candidates,
        "candidate_count": len(initiative_candidates),
        "candidates": initiative_candidates,
        "changed_task_count": len(changed_tasks),
        "changed_tasks": changed_tasks,
        "changed_count": len(changed_initiatives),
        "changed": changed_initiatives,
        "total_changed_count": len(changed_tasks) + len(changed_initiatives),
        "executable_projection": {
            "authority": "state-store-dynamic-frontier",
            "compatibility_queue_mutated": False,
        },
        "excluded_recommendations": sorted(
            {
                item["recommended_state"]
                for item in response_diagnostics
                if not item["consistent"]
                and (item["declared_state"], item["recommended_state"])
                not in SAFE_LIFECYCLE_RECONCILE_TRANSITIONS
            }
        ),
    }


def close_ready_initiatives(registry: Registry, store: StateStore) -> list[dict[str, Any]]:
    source_registry = Registry.load(registry.root)
    operational_registry, task_authority, _ = authoritative_task_registry(
        source_registry, store
    )
    changed: list[dict[str, Any]] = []
    with store.immediate() as connection:
        try:
            current_projection = task_specs.current_projection(connection)
        except task_specs.TaskSpecError as exc:
            raise legacy.StateError(str(exc)) from exc
        if task_authority.get("kind") == "bureau-state-store-task-specs":
            if (
                task_specs.projection_root(current_projection)
                != task_authority.get("task_spec_root_sha256")
            ):
                raise legacy.StateError(
                    "TaskSpec projection changed during explicit closure"
                )
        elif current_projection["tasks"]:
            raise legacy.StateError(
                "TaskSpec projection changed during explicit closure"
            )
        else:
            raise legacy.StateError(
                "explicit closure requires StateStore TaskSpec authority"
            )

        fresh_source_registry = Registry.load(registry.root)
        fresh_initiative_registry, _ = _state_store_initiative_registry(
            fresh_source_registry, store, connection=connection
        )
        fresh_operational_registry = copy.copy(operational_registry)
        fresh_operational_registry.initiatives = fresh_initiative_registry.initiatives
        overlays = store.overlays(connection, fresh_operational_registry)
        verification_stamps = _current_verification_stamps(
            fresh_operational_registry, connection
        )
        diagnostics = {
            item["initiative_id"]: item
            for item in _lifecycle_diagnostics_from_overlays(
                fresh_operational_registry,
                fresh_source_registry,
                overlays,
                verification_stamps,
            )
        }

        for path in registry._files(registry.root / "registry/initiatives"):
            raw = legacy.read_json(path)
            diagnostic = diagnostics.get(raw.get("id"))
            if (
                diagnostic is None
                or diagnostic["recommended_state"] != "completion-ready"
                or diagnostic["unverified_verified_task_ids"]
            ):
                continue
            raw["state"] = "completed"
            raw["commitment"] = "completed"
            metadata = raw.setdefault("metadata", {})
            lifecycle = metadata.setdefault("lifecycle", {})
            lifecycle.setdefault("completed_at", legacy.utc_now())
            legacy.atomic_write(path, json.dumps(raw, indent=2, ensure_ascii=False) + "\n")

            # Registry-first recovery remains intentional: if the DB write or
            # commit fails, the stale completion-ready row selects this already
            # completed file on retry. Evidence and the authoritative StateStore
            # completion share this one write transaction and canonical writer.
            store.set_initiative_state(
                raw["id"], "completed", connection=connection
            )
            changed.append({"initiative_id": raw["id"], "path": str(path)})
    return changed
