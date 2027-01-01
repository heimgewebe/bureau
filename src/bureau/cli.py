from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from .adapters import AdapterRegistry
from .approval import ApprovalRequired
from .closure_observer import (
    manual_acceptance_progress,
    read_manual_progress_item,
    reconcile_state_evidence,
    record_manual_acceptance_authentication,
    record_manual_acceptance_progress,
)
from .core import (
    ACTIVE_STATES,
    BureauError,
    Claim,
    Dispatcher,
    NoEligibleTask,
    Registry,
    RunStateConflict,
    StateError,
    StateStore,
    cleanup_workspace,
    close_ready_initiatives,
    complete_run,
    create_workspace,
    fail_run,
    grabowski_handoff,
    lifecycle_diagnostics,
    preserve_workspace,
    runtime_drift_check,
    sha256_json,
    verification_stamp,
    workspace_status,
)
from .effect_scope import (
    COORDINATION_STATE_MUTATION as _COMMAND_EFFECT_COORDINATION_STATE_MUTATION,
)
from .effect_scope import (
    READ_ONLY as _COMMAND_EFFECT_READ_ONLY,
)
from .effect_scope import (
    canonical_coordination_state_binding,
    classify_command_effect_scope,
)
from .effect_scope import (
    coordination_state_block as _coordination_state_block,
)
from .lease_contract import bureau_lease_contract, diagnose_bureau_resource_keys
from .live_register import (
    live_register_export,
    live_register_list,
    live_register_record,
    live_retention_report,
    write_live_promote_plan,
)
from .merged_task_intake import intake_merged_task_specs
from .operator_intake import (
    DEFAULT_GRABOWSKI_RESOURCE_DB,
    OperatorIntakeError,
    candidate_assess,
    candidate_record_request,
    candidate_record_request_contract,
    promote_task_ready,
    publication_preview,
    publish_task_proposal,
    read_json_object_file,
    review_task_proposal,
    task_propose,
)
from .read_only_state import ReadOnlyStateStore
from .resource_lifecycle import resource_lifecycle_contract
from .rlens_policy import evaluate_registry_rlens_policy
from .runtime_identity import bureau_runtime_identity, require_mutation_compatible
from .task_closeout import (
    apply_task_no_run_closeout,
    preview_task_no_run_closeout,
)
from .v2 import (
    ORPHANED_STALE_WORKER_ERROR,
    coordinated_claim_intent_readback,
    coordinated_claim_status,
    pr_head_successor,
    runtime_closeout,
)

_CLI_RUNTIME_IDENTITY: dict[str, Any] | None = None
_CLI_JSON_ENVELOPE = False


def _json_value_with_identity(value: Any) -> Any:
    if _CLI_RUNTIME_IDENTITY is None:
        return value
    if _CLI_JSON_ENVELOPE:
        return {
            "schema_version": 1,
            "runtime_identity": _CLI_RUNTIME_IDENTITY,
            "result": value,
        }
    if isinstance(value, dict) and "runtime_identity" not in value:
        return {**value, "runtime_identity": _CLI_RUNTIME_IDENTITY}
    return value


def emit(value: Any, as_json: bool) -> None:
    if as_json:
        brief = isinstance(value, dict) and value.get("projection") == "brief"
        print(
            json.dumps(
                _json_value_with_identity(value),
                indent=None if brief else 2,
                separators=(",", ":") if brief else None,
                ensure_ascii=False,
                sort_keys=True,
            )
        )
    elif isinstance(value, list):
        for item in value:
            print(json.dumps(item, ensure_ascii=False, sort_keys=True))
    elif isinstance(value, dict):
        for key, item in value.items():
            rendered = (
                json.dumps(item, ensure_ascii=False, sort_keys=True)
                if isinstance(item, (dict, list))
                else item
            )
            print(f"{key}: {rendered}")
    else:
        print(value)


def _cli_error_payload(
    args: argparse.Namespace, exc: BureauError, *, code: str
) -> dict[str, Any]:
    command = str(getattr(args, "command", "unknown"))
    mutates = _command_mutates(args)
    return {
        "schema_version": 1,
        "kind": "bureau_cli_failure",
        "status": "failed",
        "code": code,
        "command": command,
        "detail": str(exc),
        "error_type": type(exc).__name__,
        "effect_started": mutates,
        "ambiguity": mutates,
        "retryable": False,
        "required_readback": (
            [f"bureau-command:{command}"] if mutates else []
        ),
        "does_not_establish": (
            ["effect_absence", "safe_retry"] if mutates else []
        ),
    }


def _emit_cli_error(
    args: argparse.Namespace, exc: BureauError, *, code: str
) -> None:
    if bool(getattr(args, "json", False) or getattr(args, "json_envelope", False)):
        emit(_cli_error_payload(args, exc, code=code), True)
        return
    print(f"bureau: {exc}", file=sys.stderr)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="bureau")
    result.add_argument("--root")
    result.add_argument("--state-db")
    result.add_argument("--state-root")
    result.add_argument("--json", action="store_true")
    result.add_argument("--json-envelope", action="store_true")
    result.add_argument("--grabowski-source")
    sub = result.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    sub.add_parser("runtime-identity")
    authority_inventory_parser = sub.add_parser("authority-inventory")
    authority_inventory_parser.add_argument("--skip-systemd", action="store_true")
    cycle_run = sub.add_parser("cycle-run")
    cycle_run.add_argument(
        "stage", choices=("discovery", "curator", "operator", "verifier", "closure")
    )
    cycle_run.add_argument("stage_args", nargs=argparse.REMAINDER)
    cycle_deployment = sub.add_parser("cycle-deployment")
    cycle_deployment.add_argument("--manifest", type=Path)
    cycle_deployment.add_argument("--canonical-root", type=Path)
    cycle_deployment.add_argument("--unit-root", type=Path)
    cycle_deployment.add_argument("--shim-root", type=Path)
    state_backup_command = sub.add_parser("state-backup")
    state_backup_command.add_argument("--backup-root", type=Path)
    state_restore_test = sub.add_parser("state-restore-test")
    state_restore_test.add_argument("--backup-root", type=Path)
    state_restore_test.add_argument("--scratch-root", type=Path)
    state_restore_test.add_argument("--receipt", type=Path)
    state_retention = sub.add_parser("state-retention")
    state_retention.add_argument("--backup-root", type=Path)
    source_pr_bridge = sub.add_parser("source-pr-bridge")
    source_pr_bridge.add_argument("bridge_args", nargs=argparse.REMAINDER)
    task_supply_run = sub.add_parser("task-supply-run")
    task_supply_run.add_argument("task_supply_args", nargs=argparse.REMAINDER)
    sub.add_parser("status")
    doctor = sub.add_parser("doctor")
    doctor_mode = doctor.add_mutually_exclusive_group()
    doctor_mode.add_argument("--repair", action="store_true")
    doctor_mode.add_argument(
        "--inventory",
        choices=["broad-bureau-leases"],
        help="emit one stable machine-readable Doctor inventory",
    )
    migrate_leases = sub.add_parser("migrate-leases")
    migrate_mode = migrate_leases.add_mutually_exclusive_group(required=True)
    migrate_mode.add_argument("--dry-run", action="store_true")
    migrate_mode.add_argument("--apply-plan")
    migrate_leases.add_argument("--write-plan")
    migrate_leases.add_argument("--batch-size", type=int, default=5)
    migrate_leases.add_argument("--after-task-id")
    sub.add_parser("runtime-drift-check")
    resource_lifecycle = sub.add_parser("resource-lifecycle-contract")
    resource_lifecycle.add_argument("--kind", dest="resource_kind")
    lease_contract = sub.add_parser("lease-contract")
    lease_contract.add_argument("--operation", dest="operation")
    lease_contract.add_argument("--subject")
    lease_contract.add_argument(
        "--phase",
        choices=["work", "worktree-admin", "merge", "emergency-recovery"],
        default="work",
    )
    lease_contract.add_argument("--resource-key", action="append", default=[])
    lease_contract.add_argument("--ttl-seconds", type=int)
    lease_contract.add_argument("--justification")
    lease_contract.add_argument("--expected-head")
    lease_contract.add_argument("--expected-state")
    queue_reconcile = sub.add_parser("queue-reconcile")
    queue_reconcile.add_argument("--resource")
    queue_reconcile.add_argument("--write-plan")
    queue_reconcile.add_argument("--apply-plan")
    queue_reconcile.add_argument("--allow-action-class", action="append")
    queue_reconcile.add_argument("--allow-finding-code", action="append")
    worktree_hygiene = sub.add_parser("worktree-hygiene")
    worktree_hygiene.add_argument("--max-count", type=int, default=25)
    worktree_hygiene.add_argument("--candidate", action="append", default=[])
    worktree_hygiene.add_argument("--write-plan")
    worktree_hygiene.add_argument("--apply-plan")
    state_root_artifacts = sub.add_parser("state-root-artifacts")
    state_root_artifacts.add_argument("--entry", action="append", default=[])
    state_root_artifacts.add_argument("--destination-root")
    state_root_artifacts.add_argument("--write-plan")
    state_root_artifacts.add_argument("--apply-plan")
    state_root_artifacts.add_argument("--rollback-receipt")
    registry_truth = sub.add_parser("registry-truth")
    registry_truth.add_argument("--strict", action="store_true")
    registry_truth.add_argument("--no-baseline-probe", action="store_true")
    registration_preflight = sub.add_parser("registry-registration-preflight")
    registration_preflight.add_argument("--repo-slug", required=True, metavar="OWNER/REPO")
    registration_preflight.add_argument("--task-json", required=True)
    registration_preflight.add_argument("--checked-base-sha", required=True)
    registration_preflight.add_argument("--base-ref", default="main")
    registration_preflight.add_argument("--pr-number", type=int)
    registration_preflight.add_argument("--head-sha")
    registration_preflight.add_argument("--receipt-out")
    sub.add_parser("conflicts")
    rlens_policy = sub.add_parser("rlens-policy")
    rlens_policy.add_argument("--strict", action="store_true")
    rlens_policy.add_argument("--task-id")
    sub.add_parser("lifecycle")
    lifecycle_reconcile = sub.add_parser("lifecycle-reconcile")
    lifecycle_reconcile_selectors = lifecycle_reconcile.add_mutually_exclusive_group()
    lifecycle_reconcile_selectors.add_argument("--task-id")
    lifecycle_reconcile_selectors.add_argument("--initiative-id")
    lifecycle_reconcile_selectors.add_argument("--legacy-verified-task-id")
    lifecycle_reconcile.add_argument("--expected-task-sha256")
    lifecycle_reconcile.add_argument("--reason")
    lifecycle_reconcile.add_argument("--evidence-ref")
    lifecycle_reconcile_apply = sub.add_parser("lifecycle-reconcile-apply")
    lifecycle_reconcile_apply_selectors = (
        lifecycle_reconcile_apply.add_mutually_exclusive_group()
    )
    lifecycle_reconcile_apply_selectors.add_argument("--task-id")
    lifecycle_reconcile_apply_selectors.add_argument("--initiative-id")
    lifecycle_reconcile_apply_selectors.add_argument("--legacy-verified-task-id")
    lifecycle_reconcile_apply.add_argument("--expected-task-sha256")
    lifecycle_reconcile_apply.add_argument("--reason")
    lifecycle_reconcile_apply.add_argument("--evidence-ref")
    lifecycle_reconcile_apply.add_argument("--expected-preview-sha256")
    source_check = sub.add_parser("source-check")
    source_check.add_argument("source", choices=["commonthing"])
    source_check.add_argument("--repo", required=True)
    source_check.add_argument("--ref", default="origin/main")
    source_sync = sub.add_parser("source-sync")
    source_sync.add_argument("source", choices=["commonthing"])
    source_sync.add_argument("--repo", required=True)
    source_sync.add_argument("--ref", default="origin/main")
    source_sync.add_argument("--apply", action="store_true")
    source_import = sub.add_parser("source-import")
    source_import.add_argument("source", choices=["commonthing"])
    source_import.add_argument("--repo", required=True)
    source_import.add_argument("--ref", default="origin/main")
    source_import.add_argument("--task-id")
    source_import.add_argument("--apply-plan")
    source_import.add_argument("--reviewed-receipt", action="store_true")
    source_import.add_argument("--reviewer")
    promote = sub.add_parser("source-promote-plan")
    promote.add_argument("source", choices=["commonthing"])
    promote.add_argument("--task-id", required=True)
    sub.add_parser("close-ready")

    frontier = sub.add_parser("frontier")
    frontier.add_argument("--capability", action="append", default=[])
    frontier.add_argument("--resource")
    frontier.add_argument(
        "--live-pr", action="store_true",
        help="Explicitly observe live GitHub PR scope (default: local advisory projection)",
    )
    coordination_snapshot = sub.add_parser(
        "coordination-snapshot",
        help="Observe one exact TaskSpec and local coordination state",
        description="Read committed Bureau state for one exact task ID. A local observation "
        "provides no live claim, lease, GitHub or acceptance decision.",
    )
    coordination_snapshot.add_argument("task_id")
    coordination_events = sub.add_parser(
        "coordination-events",
        help="Read a bounded page of committed event metadata",
        description="Page committed event metadata. While has_more is true, use "
        "next_after_event_id and keep through_event_id fixed, even on a filtered page. "
        "A gap or rewind requires reconciliation before choosing a new cursor.",
    )
    coordination_events.add_argument(
        "--after", type=int, default=0, help="Exclusive event ID cursor (default: 0)"
    )
    coordination_events.add_argument(
        "--through", type=int, help="Inclusive high water returned by the first page"
    )
    coordination_events.add_argument(
        "--limit", type=int, default=50, help="Raw event IDs to scan (1-100, default: 50)"
    )
    coordination_events.add_argument(
        "--anchor-sha256",
        help="Exact previous next_anchor_sha256; required for a verified nonzero cursor",
    )
    explain = sub.add_parser("explain-next")
    explain.add_argument("--capability", action="append", default=[])
    explain.add_argument("--resource")
    what_now = sub.add_parser("what-now")
    what_now.add_argument("--capability", action="append", default=[])
    what_now.add_argument("--resource")
    what_now.add_argument("--limit", type=int, default=5)
    what_now.add_argument("--compact", action="store_true")
    what_now.add_argument(
        "--brief", action="store_true", help="Deduplicate advice and show existing work first."
    )
    repo_balls = sub.add_parser("repo-balls")
    repo_balls.add_argument("--capability", action="append", default=[])
    repo_scan = sub.add_parser("repo-scan")
    repo_scan.add_argument("--discovery-registry", type=Path)
    repo_scan.add_argument("--repo")
    repo_scan.add_argument("--dry-run", action="store_true")
    repo_fetch = sub.add_parser("repo-fetch")
    repo_fetch.add_argument("--repo", required=True)
    repo_fetch.add_argument("--branch", default="main")
    repo_fetch.add_argument("--remote", default="origin")
    repo_fetch.add_argument("--task-id")
    repo_fetch.add_argument("--run-id")
    repo_fetch.add_argument("--discovery-registry", type=Path)
    repo_fetch.add_argument("--apply-plan")
    repo_fetch.add_argument("--approve", action="store_true")
    repo_fetch.add_argument("--approval-source", default="bureau-cli")
    repo_fetch.add_argument("--reviewer")
    live_register = sub.add_parser("live-register")
    live_register.add_argument(
        "--kind",
        required=True,
        choices=["thread_focus", "candidate_task", "focus_override"],
    )
    live_register.add_argument("--title", required=True)
    live_register.add_argument("--source", default="operator")
    live_register.add_argument("--thread-id")
    live_register.add_argument("--worker-id")
    live_register.add_argument("--repo")
    live_register.add_argument("--task-id")
    live_register.add_argument("--candidate-id")
    live_register.add_argument("--supersedes-event-id", type=int)
    live_register.add_argument(
        "--status",
        choices=["active", "paused", "closed", "observed", "promoted", "dropped"],
    )
    live_register.add_argument(
        "--promotion-required",
        action=argparse.BooleanOptionalAction,
        default=None,
    )
    live_register.add_argument("--note")
    live_register.add_argument(
        "--catalog-validation",
        choices=["strict", "deferred"],
        default="strict",
    )
    live_list = sub.add_parser("live-list")
    live_list.add_argument("--kind", choices=["thread_focus", "candidate_task", "focus_override"])
    live_list.add_argument("--repo")
    live_list.add_argument("--thread-id")
    live_list.add_argument("--limit", type=int, default=50)
    live_conflicts = sub.add_parser("live-conflicts")
    live_conflicts.add_argument("--capability", action="append", default=[])
    live_conflicts.add_argument("--repo")
    live_conflicts.add_argument("--limit", type=int, default=100)
    live_promote = sub.add_parser("live-promote-plan")
    live_promote.add_argument("--event-id", type=int)
    live_promote.add_argument("--initiative")
    live_promote.add_argument("--task-id")
    live_promote.add_argument("--write-plan")
    live_promote.add_argument("--apply-plan")
    live_export = sub.add_parser("live-export")
    live_export.add_argument("--format", choices=["chronik"], default="chronik")
    live_export.add_argument("--repo")
    live_export.add_argument("--limit", type=int, default=100)
    live_retention = sub.add_parser("live-retention")
    live_retention.add_argument("--limit", type=int, default=500)
    sub.add_parser("operator-candidate-contract")
    candidate_record_parser = sub.add_parser("operator-candidate-record")
    candidate_record_parser.add_argument("--request", required=True)
    candidate_assess_parser = sub.add_parser("operator-candidate-assess")
    candidate_assess_selector = candidate_assess_parser.add_mutually_exclusive_group(required=True)
    candidate_assess_selector.add_argument("--candidate-id")
    candidate_assess_selector.add_argument("--event-id", type=int)
    candidate_assess_selector.add_argument("--idempotency-key")
    candidate_assess_parser.add_argument("--initiative")
    candidate_assess_parser.add_argument("--task-id")
    task_propose_parser = sub.add_parser("operator-task-propose")
    task_propose_selector = task_propose_parser.add_mutually_exclusive_group(required=True)
    task_propose_selector.add_argument("--candidate-id")
    task_propose_selector.add_argument("--event-id", type=int)
    task_propose_parser.add_argument("--task-json", required=True)
    task_propose_parser.add_argument(
        "--publishing-task-id",
        help="Legacy publisher selector; omit to bind publication to the target TaskSpec.",
    )
    task_propose_parser.add_argument("--write-plan", required=True)
    task_propose_parser.add_argument("--unresolved-field", action="append", default=[])
    task_propose_parser.add_argument("--placeholder-justification")
    task_review_parser = sub.add_parser("operator-task-review")
    task_review_parser.add_argument("--plan", required=True)
    task_review_parser.add_argument("--reviewer", required=True)
    task_review_parser.add_argument("--proposal-sha256", required=True)
    task_publish_parser = sub.add_parser("operator-task-publish")
    task_publish_parser.add_argument("--plan", required=True)
    task_publish_mode = task_publish_parser.add_mutually_exclusive_group()
    task_publish_mode.add_argument("--preview", action="store_true")
    task_publish_mode.add_argument("--apply", action="store_true")
    task_publish_parser.add_argument("--lease-binding")
    task_publish_parser.add_argument("--workspace-root")
    task_publish_parser.add_argument("--receipt")
    task_ready_parser = sub.add_parser("operator-task-ready")
    task_ready_parser.add_argument("--publication-receipt", required=True)
    task_ready_mode = task_ready_parser.add_mutually_exclusive_group(required=True)
    task_ready_mode.add_argument("--preview", action="store_true")
    task_ready_mode.add_argument("--apply", action="store_true")
    task_ready_mode.add_argument("--readback", action="store_true")
    task_ready_parser.add_argument("--promotion-receipt")
    claim_intent = sub.add_parser("claim-intent")
    claim_intent.add_argument("--worker", required=True)
    claim_intent.add_argument("--kind", default="interactive-agent")
    claim_intent.add_argument("--capability", action="append", default=[])
    claim_intent.add_argument("--resource")
    claim_intent.add_argument("--task-id")
    claim_intent.add_argument("--base-dir")
    claim_approval = claim_intent.add_mutually_exclusive_group()
    claim_approval.add_argument("--approve", action="store_true")
    claim_approval.add_argument("--break-glass", action="store_true")
    claim_intent.add_argument(
        "--approval-source",
        default="cli claim-intent explicit approval",
    )
    claim_intent.add_argument("--idempotency-key")
    claim_readback = sub.add_parser("claim-intent-readback")
    claim_readback.add_argument("--idempotency-key", required=True)
    claim_commit = sub.add_parser("claim-commit")
    claim_commit.add_argument("--intent", required=True)
    claim_commit.add_argument("--lease-binding")
    claim_commit.add_argument("--workspace", action="store_true")
    claim_status = sub.add_parser("claim-coordination-status")
    claim_status.add_argument("run_id")
    claim_status.add_argument("--activity-id")
    claim = sub.add_parser("claim-next")
    claim.add_argument("--worker", required=True)
    claim.add_argument("--kind", default="interactive-agent")
    claim.add_argument("--capability", action="append", default=[])
    claim.add_argument("--resource")
    checkout = sub.add_parser("checkout-next")
    checkout.add_argument("--worker", required=True)
    checkout.add_argument("--kind", default="interactive-agent")
    checkout.add_argument("--capability", action="append", default=[])
    checkout.add_argument("--resource")
    checkout.add_argument("--base-dir")
    checkout.add_argument("--dispatch", action="store_true")
    checkout.add_argument(
        "--resume-dispatch", nargs=2, metavar=("RUN", "ENVELOPE_SHA256"),
        help="Resume only the named prepared checkout with --dispatch, never claim another task",
    )
    sub.add_parser("runs")
    run = sub.add_parser("run")
    run.add_argument("run_id")
    run_view = run.add_mutually_exclusive_group()
    run_view.add_argument("--progress", action="store_true")
    run_view.add_argument(
        "--summary",
        action="store_true",
        help="Show run and delivery status only. Use --progress for acceptance evidence.",
    )
    bind = sub.add_parser("bind")
    bind.add_argument("run_id")
    bind.add_argument("--system", required=True)
    bind.add_argument("--external-id", required=True)
    heartbeat = sub.add_parser("heartbeat")
    heartbeat.add_argument("run_id")
    heartbeat.add_argument("--worker")
    heartbeat.add_argument("--bound-activity", action="store_true")
    heartbeat.add_argument("--activity-id")
    heartbeat.add_argument("--task-id")
    heartbeat.add_argument("--task-sha256")
    heartbeat.add_argument("--plan-sha256")
    heartbeat.add_argument("--envelope-sha256")
    heartbeat.add_argument(
        "--external-unbound",
        "--external-absent",
        dest="external_unbound",
        action="store_true",
    )
    heartbeat.add_argument("--external-system")
    heartbeat.add_argument("--external-id")
    heartbeat.add_argument("--external-state")
    heartbeat.add_argument("--external-observed-at")
    orphan_resume = sub.add_parser("orphan-resume")
    active_scope = sub.add_parser("active-scope-preview")
    active_scope.set_defaults(scope_amendment_preview=True)
    prepare_scope = sub.add_parser("active-scope-prepare")
    prepare_scope.set_defaults(scope_amendment_preview=True)
    prepare_scope.add_argument("--preview-sha256", required=True)
    apply_scope = sub.add_parser("active-scope-apply")
    apply_scope.add_argument("--scope-amendment-apply", required=True, metavar="PREVIEW_SHA256")
    apply_scope.add_argument("--prior-snapshots-json", required=True)
    for scope_parser in (orphan_resume, active_scope, prepare_scope, apply_scope):
        scope_parser.add_argument("run_id")
        scope_parser.add_argument("--worker", required=True)
        scope_parser.add_argument("--expected-updated-at", required=True)
        scope_parser.add_argument("--expected-task-sha256", required=True)
        scope_parser.add_argument("--expected-plan-sha256", required=True)
        scope_parser.add_argument("--expected-envelope-sha256", required=True)
        scope_parser.add_argument("--expected-task-spec-sha256")
        scope_parser.add_argument("--expected-workspace-head")
        scope_parser.add_argument("--approve-scope-amendment", action="store_true")
        scope_parser.add_argument("--scope-approval-source")
    scope_mode = orphan_resume.add_mutually_exclusive_group()
    scope_mode.add_argument("--scope-amendment-preview", action="store_true")
    scope_mode.add_argument("--scope-amendment-apply", metavar="PREVIEW_SHA256")
    expand = sub.add_parser("claim-expand")
    expand.add_argument("run_id")
    expand.add_argument("--resource", required=True)
    expand.add_argument("--mode", required=True, choices=["read", "write", "exclusive", "capacity"])
    expand.add_argument("--amount", type=int, default=1)
    expand.add_argument("--isolation", default="none")
    expand.add_argument("--reason", required=True)
    reconcile = sub.add_parser("reconcile")
    reconcile.add_argument("--stale-after", type=int, default=900)
    reconcile.add_argument("--periodic-runs-only", action="store_true",
                           help="Only retire expired unbound coordinated assignments")
    acceptance_record = sub.add_parser("acceptance-record")
    acceptance_record.add_argument("run_id")
    acceptance_record.add_argument("criterion_id")
    acceptance_record.add_argument("--worker-id", required=True)
    evidence_source = acceptance_record.add_mutually_exclusive_group(required=True)
    evidence_source.add_argument("--evidence")
    evidence_source.add_argument("--reuse-from", metavar="PRIOR_RUN_ID")
    acceptance_record.add_argument("--expected-existing-sha256")
    acceptance_authenticate = sub.add_parser("acceptance-authenticate")
    acceptance_authenticate.add_argument("run_id")
    acceptance_authenticate.add_argument("criterion_id")
    acceptance_authenticate.add_argument("--expected-evidence-sha256", required=True)
    acceptance_authenticate.add_argument("--reviewer", required=True)
    successor_bind = sub.add_parser(
        "verification-successor-bind",
        help="Hand an orphaned manual acceptance of a verifying PR run to a successor",
    )
    successor_bind.add_argument("run_id")
    successor_bind.add_argument("--successor-worker-id", required=True)
    successor_bind.add_argument("--expected-producer", required=True)
    successor_bind.add_argument("--approval-source", required=True)
    head_successor_bind = sub.add_parser(
        "pr-head-successor-bind",
        help="Rebind a verifying run to its merged PR's proven descendant head",
    )
    head_successor_bind.add_argument("run_id")
    head_successor_bind.add_argument("--approval-source", required=True)
    task_no_run_closeout = sub.add_parser("task-no-run-closeout")
    task_no_run_closeout.add_argument("task_id")
    task_no_run_closeout.add_argument("--evidence", required=True)
    task_no_run_closeout.add_argument("--reviewer", required=True)
    task_no_run_closeout.add_argument(
        "--reuse-evidence", action="append", default=[], metavar="PATH",
        help="Reuse disjoint manual criteria with identical revision and history flags.",
    )
    closeout_mode = task_no_run_closeout.add_mutually_exclusive_group()
    closeout_mode.add_argument("--apply", action="store_true")
    closeout_mode.add_argument(
        "--progress", action="store_true",
        help="Show incomplete criteria without issuing an apply token. Merge and CI are read live.",
    )
    task_no_run_closeout.add_argument("--expected-preview-sha256")
    runtime_closeout_prepare_parser = sub.add_parser("runtime-closeout-prepare")
    runtime_closeout_prepare_parser.add_argument("run_id")
    complete = sub.add_parser("complete")
    complete.add_argument("run_id")
    complete.add_argument("--evidence", required=True)
    complete.add_argument("--exact-runtime", action="store_true")
    fail = sub.add_parser("fail")
    fail.add_argument("run_id")
    fail.add_argument("--error", required=True)
    handoff = sub.add_parser("handoff")
    handoff.add_argument("run_id")
    handoff_effect = handoff.add_mutually_exclusive_group()
    handoff_effect.add_argument("--retire-published-pr", type=int)
    handoff_effect.add_argument("--confirm-pr-release", action="store_true")
    handoff.add_argument("--expected-head")
    handoff.add_argument("--retirement-sha256")
    workspace = sub.add_parser("workspace-create")
    workspace.add_argument("run_id")
    workspace.add_argument("--base-dir")
    workspace_show = sub.add_parser("workspace-status")
    workspace_show.add_argument("run_id")
    workspace_clean = sub.add_parser("workspace-cleanup")
    workspace_clean.add_argument("run_id")
    workspace_clean_mode = workspace_clean.add_mutually_exclusive_group()
    workspace_clean_mode.add_argument("--force", action="store_true")
    workspace_clean_mode.add_argument(
        "--missing-only", action="store_true",
        help="reconcile an already absent workspace without removing files or invoking Git",
    )
    workspace_keep = sub.add_parser("workspace-preserve")
    workspace_keep.add_argument("run_id")
    workspace_keep.add_argument("--reason", required=True)
    stamp = sub.add_parser("verification-stamp")
    stamp.add_argument("task_id")
    github_observe = sub.add_parser("github-observe")
    github_observe.add_argument(
        "--repo-slug",
        metavar="OWNER/REPO",
        help="observe one explicit GitHub repository slug",
    )
    github_observe.add_argument(
        "--repo-resource",
        metavar="RESOURCE_ID",
        help="resolve one Bureau git-repository resource through its github_slug",
    )
    github_observe.add_argument(
        "--repo",
        dest="legacy_repo",
        metavar="OWNER/REPO",
        help="deprecated compatibility alias for --repo-slug",
    )
    github_observe.add_argument("--task-id")
    projection = sub.add_parser("status-projection")
    projection.add_argument("--repo")
    projection.add_argument("--github-observations")
    projection.add_argument("--skip-github", action="store_true")
    projection.add_argument("--github-max-age", type=int, default=3600)
    projection.add_argument("--backup-root", type=Path)
    projection.add_argument("--restore-receipt-root", type=Path)

    projection_repair = sub.add_parser("projection-repair")
    projection_repair_mode = projection_repair.add_mutually_exclusive_group(required=True)
    projection_repair_mode.add_argument("--assess", action="store_true")
    projection_repair_mode.add_argument("--apply", action="store_true")
    projection_repair.add_argument("--candidate-sha256")
    projection_repair.add_argument("--reviewer")
    projection_repair.add_argument("--authority-reference")
    projection_repair.add_argument("--reason")

    receipt_normalize = sub.add_parser("receipt-normalize")
    receipt_normalize_mode = receipt_normalize.add_mutually_exclusive_group(required=True)
    receipt_normalize_mode.add_argument("--dry-run", action="store_true")
    receipt_normalize_mode.add_argument("--apply", action="store_true")

    return result


def default_grabowski_source() -> Path | None:
    configured_manifest = os.environ.get("BUREAU_GRABOWSKI_MANIFEST")
    manifest = (
        Path(configured_manifest).expanduser()
        if configured_manifest
        else Path.home() / ".local/share/grabowski-mcp/deployment-manifest.json"
    )
    try:
        deployment = json.loads(manifest.read_text(encoding="utf-8"))
        release = Path(deployment["immutable_release_path"]).expanduser().resolve()
        tasks_module = Path(deployment["module_paths"]["grabowski_tasks"]).expanduser().resolve()
        if (
            tasks_module.name == "grabowski_tasks.py"
            and tasks_module.is_file()
            and tasks_module.is_relative_to(release)
        ):
            return tasks_module.parent
    except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError):
        pass
    checkout = Path.home() / "repos/grabowski/src"
    return checkout if checkout.is_dir() else None


def adapters(args: argparse.Namespace) -> AdapterRegistry:
    registry = AdapterRegistry()
    source = args.grabowski_source or os.environ.get("BUREAU_GRABOWSKI_SRC")
    candidate = Path(source).expanduser() if source else default_grabowski_source()
    if candidate is not None or not source:
        try:
            from .grabowski_adapter import GrabowskiTaskAdapter

            if source:
                registry.add(GrabowskiTaskAdapter(candidate))
            else:
                registry.add(GrabowskiTaskAdapter(candidate, prefer_live_operator=True))
        except Exception as exc:
            registry.mark_unavailable("grabowski-task", exc)
    return registry


def _runs_with_heartbeat_projections(
    store: StateStore, runs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    from .bound_activity import run_heartbeat_projections

    projections = {
        item["run_id"]: item
        for item in run_heartbeat_projections(
            store, [run["run_id"] for run in runs]
        )
    }
    return [
        {**run, "heartbeat_projection": projections[run["run_id"]]}
        for run in runs
    ]


def _run_progress(store: StateStore, run: dict[str, Any]) -> dict[str, Any]:
    value = _runs_with_heartbeat_projections(store, [run])[0]
    value["acceptance_progress"] = manual_acceptance_progress(store, run["run_id"])
    # Preserve the frozen external_id. Only the validated journal
    # may supply a later head, never a live branch tip.
    successor = pr_head_successor(store, run)
    if successor is not None:
        value["pr_head_successor_sha"] = successor
    return value


def read_only_state_integrity(args: argparse.Namespace) -> dict[str, Any]:
    if args.state_db:
        state_path = Path(args.state_db).expanduser()
    elif args.state_root:
        state_path = Path(args.state_root).expanduser() / "bureau.sqlite3"
    else:
        state_path = Path(os.environ.get("BUREAU_STATE_DIR", "~/.local/state/bureau")).expanduser()
        state_path = state_path / "bureau.sqlite3"
    if not state_path.is_file():
        return {"available": False, "path": str(state_path), "error": "missing"}
    try:
        connection = sqlite3.connect(f"file:{state_path}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign = [dict(row) for row in connection.execute("PRAGMA foreign_key_check")]
        version = connection.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error as exc:
        return {
            "available": False,
            "path": str(state_path),
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        if "connection" in locals():
            connection.close()
    return {
        "available": True,
        "path": str(state_path),
        "integrity": integrity,
        "foreign_key_errors": foreign,
        "schema_version": version,
    }


def _state_path(args: argparse.Namespace) -> Path:
    if args.state_db:
        return Path(args.state_db).expanduser()
    if args.state_root:
        return Path(args.state_root).expanduser() / "bureau.sqlite3"
    configured = os.environ.get("BUREAU_STATE_DIR", "~/.local/state/bureau")
    return Path(configured).expanduser() / "bureau.sqlite3"


def resolve_registry_root(configured: str | None) -> tuple[Path, str]:
    if configured is not None:
        return Path(configured).expanduser(), "explicit-cli"
    environment = os.environ.get("BUREAU_REGISTRY_ROOT")
    if environment:
        mode = os.environ.get("BUREAU_REGISTRY_ROOT_MODE", "explicit-environment")
        return Path(environment).expanduser(), mode
    return Path.cwd(), "ambient-cwd"


def _state_root_path(args: argparse.Namespace) -> Path:
    if args.state_root:
        return Path(args.state_root).expanduser()
    return _state_path(args).parent


_RUNTIME_CLOSEOUT_PREPARE_TTL_SECONDS = 300
_RUNTIME_CLOSEOUT_PREPARE_MIN_REMAINING_SECONDS = 180


def runtime_closeout_prepare(store: StateStore, run_id: str) -> dict[str, Any]:
    """Build the exact narrow Grabowski lease request for one runtime closeout.

    Active runs and the same narrowly eligible historical stale-worker orphan
    corridor accepted by :func:`runtime_closeout` may prepare this temporary
    lease. This is deliberately read-only. Grabowski remains the lease writer, while
    :func:`runtime_closeout` remains the authority that revalidates the live
    lease, runtime/Registry identity, task/plan revisions and terminal result.
    """
    run = store.run(run_id)
    historical_orphaned_repository_rebind = (
        run.get("state") == "orphaned"
        and run.get("error") == ORPHANED_STALE_WORKER_ERROR
    )
    if (
        run.get("state") not in ACTIVE_STATES
        and not historical_orphaned_repository_rebind
    ):
        raise RunStateConflict(
            "runtime-closeout-run-not-active",
            (
                f"run {run_id} is not active or an eligible historical orphan "
                "for exact-runtime closeout preparation"
            ),
            run_id=run_id,
            details={"state": run.get("state"), "error": run.get("error")},
        )
    if run.get("run_id") != run_id:
        raise RunStateConflict(
            "runtime-closeout-run-binding-invalid",
            "StateStore returned a run with a different identity",
            run_id=run_id,
        )
    required_run_bindings: dict[str, str] = {}
    for field in ("task_id", "task_sha256", "plan_sha256", "envelope_sha256"):
        value = run.get(field)
        if not isinstance(value, str) or not value:
            raise RunStateConflict(
                "runtime-closeout-run-binding-invalid",
                f"active run lacks required {field} binding",
                run_id=run_id,
                details={"field": field},
            )
        required_run_bindings[field] = value

    state_root = store.state_root.resolve()
    closeout_parent = state_root / "runtime-closeout"
    closeout_root = closeout_parent / run_id
    if closeout_parent.is_symlink() or closeout_root.is_symlink():
        raise RunStateConflict(
            "runtime-closeout-temp-root-invalid",
            "runtime closeout path may not contain a symlink",
            run_id=run_id,
        )
    resolved_parent = closeout_parent.resolve(strict=False)
    resolved_closeout_root = closeout_root.resolve(strict=False)
    if (
        resolved_closeout_root.parent != resolved_parent
        or state_root not in resolved_closeout_root.parents
    ):
        raise RunStateConflict(
            "runtime-closeout-temp-root-invalid",
            "runtime closeout path escaped the canonical StateStore root",
            run_id=run_id,
        )
    for candidate in (closeout_parent, closeout_root):
        if candidate.exists() and (
            not candidate.is_dir() or candidate.stat().st_uid != os.geteuid()
        ):
            raise RunStateConflict(
                "runtime-closeout-temp-root-invalid",
                "existing runtime closeout path is not an owned real directory",
                run_id=run_id,
            )
    if closeout_root.exists() and any(closeout_root.iterdir()):
        raise RunStateConflict(
            "runtime-closeout-temp-root-not-empty",
            "runtime closeout root contains pre-existing artifacts",
            run_id=run_id,
        )

    # Reuse the exact hash-bound envelope and structural claim-intent admission
    # that runtime_closeout applies before it touches live lease state. This
    # prevents a "ready" receipt for legacy claim-next runs that completion
    # would deterministically reject after the temporary lease was acquired.
    from . import v2 as bureau_v2

    envelope = bureau_v2._claim_bound_envelope(
        store, run_id, required_run_bindings["envelope_sha256"]
    )
    intent = envelope.get("claim_intent")
    if not isinstance(intent, dict):
        raise RunStateConflict(
            "runtime-closeout-pickup-lease-required",
            "exact-runtime closeout requires a coordinated pickup lease binding",
            run_id=run_id,
        )
    bureau_v2._validate_coordinated_claim_intent(intent)

    task_id = required_run_bindings["task_id"]
    owner_id = f"bureau-runtime-closeout:{run_id}"
    resource_key = f"path:{resolved_closeout_root}"
    metadata = {
        "task_id": task_id,
        "run_id": run_id,
        "operation": "runtime-closeout",
    }
    lease_request = {
        "owner_id": owner_id,
        "resource_keys": [resource_key],
        "purpose": f"Bureau exact-runtime closeout {run_id}",
        "ttl_seconds": _RUNTIME_CLOSEOUT_PREPARE_TTL_SECONDS,
        "metadata": metadata,
    }
    lease_request_sha256 = sha256_json(lease_request)
    receipt = {
        "schema_version": 1,
        "kind": "bureau_runtime_closeout_lease_prepare",
        "status": "ready",
        "effect_started": False,
        "run_id": run_id,
        "task_id": task_id,
        "task_sha256": required_run_bindings["task_sha256"],
        "plan_sha256": required_run_bindings["plan_sha256"],
        "envelope_sha256": required_run_bindings["envelope_sha256"],
        "state_root": str(state_root),
        "closeout_owner_id": owner_id,
        "closeout_resource_key": resource_key,
        "minimum_remaining_seconds": _RUNTIME_CLOSEOUT_PREPARE_MIN_REMAINING_SECONDS,
        "grabowski_resource_acquire": {
            "tool": "grabowski_resource_acquire",
            "arguments": lease_request,
            "arguments_sha256": lease_request_sha256,
        },
        "required_live_validation": {
            "owner_id": owner_id,
            "task_id": task_id,
            "required_resource_keys": [resource_key],
            "required_metadata": metadata,
            "minimum_remaining_seconds": _RUNTIME_CLOSEOUT_PREPARE_MIN_REMAINING_SECONDS,
        },
        "next_action": (
            "Acquire exactly grabowski_resource_acquire.arguments through Grabowski, "
            "then invoke complete --exact-runtime with the canonical evidence bundle. "
            "The completion path revalidates all lease and revision bindings."
        ),
        "does_not_establish": [
            "lease_acquisition",
            "lease_ownership",
            "pickup_lease_validity",
            "runtime_identity_validity",
            "registry_identity_validity",
            "task_or_plan_revision_validity",
            "acceptance_authentication",
            "completion_authority",
            "foreign_lease_release_authority",
            "force_release_authority",
            "deployment_authority",
        ],
    }
    return {**receipt, "prepare_receipt_sha256": sha256_json(receipt)}


_READ_ONLY_COMMANDS = frozenset(
    {
        "authority-inventory",
        "check",
        "conflicts",
        "coordination-events",
        "coordination-snapshot",
        "cycle-deployment",
        "explain-next",
        "frontier",
        "handoff",
        "runtime-identity",
        "runtime-closeout-prepare",
        "runtime-drift-check",
        "lease-contract",
        "lifecycle",
        "lifecycle-reconcile",
        "live-conflicts",
        "live-export",
        "live-list",
        "live-retention",
        "operator-candidate-assess",
        "operator-candidate-contract",
        "repo-balls",
        "repo-scan",
        "resource-lifecycle-contract",
        "registry-truth",
        "registry-registration-preflight",
        "rlens-policy",
        "run",
        "runs",
        "source-check",
        "source-promote-plan",
        "status",
        "github-observe",
        "claim-coordination-status",
        "claim-intent-readback",
        "status-projection",
        "verification-stamp",
        "what-now",
        "workspace-status",
        "receipt-normalize",
    }
)


def _orphan_scope_amendment_request(args: argparse.Namespace) -> dict[str, Any] | None:
    """Preserve the legacy resume path; require an explicit bound scope operation."""
    preview = getattr(args, "scope_amendment_preview", False)
    apply_sha = getattr(args, "scope_amendment_apply", None)
    approved = getattr(args, "approve_scope_amendment", False)
    source = getattr(args, "scope_approval_source", None)
    spec_sha = getattr(args, "expected_task_spec_sha256", None)
    head = getattr(args, "expected_workspace_head", None)
    if not preview and apply_sha is None:
        if approved or any(value is not None for value in (source, spec_sha, head)):
            raise StateError("scope amendment options require an explicit preview or apply")
        return None
    if preview and apply_sha is not None:
        raise StateError("scope amendment preview and apply are mutually exclusive")
    if not approved or not source or not source.strip() or not spec_sha or not head:
        raise StateError("scope amendment requires explicit approval and exact revision and head")
    if apply_sha is not None and not apply_sha:
        raise StateError("scope amendment apply requires the preview digest")
    return {
        "approved": True,
        "approval_source": source,
        "expected_task_spec_sha256": spec_sha,
        "expected_workspace_head": head,
        "expected_amendment_sha256": apply_sha,
    }


def _command_mutates(args: argparse.Namespace) -> bool:
    command = args.command
    if command in {
        "orphan-resume", "active-scope-preview", "active-scope-prepare", "active-scope-apply",
    }:
        amendment = _orphan_scope_amendment_request(args)
        return amendment is None or amendment["expected_amendment_sha256"] is not None
    if command == "worktree-hygiene":
        return bool(args.write_plan or args.apply_plan)
    if command == "state-root-artifacts":
        return bool(args.write_plan or args.apply_plan or args.rollback_receipt)
    if command == "source-sync":
        return bool(args.apply)
    if command in {"repo-fetch", "source-import"}:
        return bool(args.apply_plan)
    if command == "doctor":
        if getattr(args, "inventory", None) is not None:
            return False
        return bool(getattr(args, "repair", True))
    if command == "migrate-leases":
        if not hasattr(args, "apply_plan") or not hasattr(args, "write_plan"):
            return True
        return bool(args.apply_plan or args.write_plan)
    if command == "queue-reconcile":
        return bool(args.write_plan or args.apply_plan)
    if command == "live-promote-plan":
        return bool(args.write_plan or args.apply_plan)
    if command == "operator-task-publish":
        return bool(args.apply)
    if command == "operator-task-ready":
        return bool(args.apply)
    if command == "projection-repair":
        return bool(args.apply)
    if command == "receipt-normalize":
        return bool(args.apply)
    if command == "task-no-run-closeout":
        return bool(args.apply)
    if command == "handoff":
        return bool(
            getattr(args, "retire_published_pr", None) is not None
            or getattr(args, "confirm_pr_release", False)
        )
    # Fail closed for every command not explicitly proven read-only. This also
    # makes newly added commands mutation-gated until they are classified.
    return command not in _READ_ONLY_COMMANDS


def _command_effect_scope(args: argparse.Namespace) -> str:
    mutates = _command_mutates(args)
    if args.command in {"operator-task-ready", "handoff"} and mutates:
        # This command changes only authoritative coordination StateStore state.
        # It never mutates Registry/Queue truth, so use the canonical state binding.
        return _COMMAND_EFFECT_COORDINATION_STATE_MUTATION
    return classify_command_effect_scope(args.command, mutates=mutates)


def _canonical_coordination_state_binding(
    args: argparse.Namespace,
    registry_root: Path,
    runtime_identity: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    return canonical_coordination_state_binding(
        state_root_value=getattr(args, "state_root", None),
        state_db_value=getattr(args, "state_db", None),
        registry_root=registry_root,
        runtime_identity=runtime_identity,
    )


def _brief_work(result: dict[str, Any], store: StateStore, limit: int) -> dict[str, Any]:
    """Rank existing work within the bounded advisory, without granting claim authority."""
    cards = {}
    for group in ("ranked_eligible", "advisory_candidates", "blocked"):
        for card in result[group]:
            cards.setdefault(card["task_id"], card)
    history = {}
    if cards:
        keys = ",".join("?" for _ in cards)
        with store.connect() as connection:
            rows = connection.execute(
                "SELECT task_id, run_id, state, external_system, substr(error, 1, 19), "
                "count(*) OVER (PARTITION BY task_id, task_sha256, plan_sha256) "
                f"FROM runs WHERE task_id IN ({keys}) "
                "ORDER BY created_at DESC, run_id DESC",
                tuple(cards),
            )
            for task_id, *row in rows:
                history.setdefault(task_id, row)
    queues: dict[str, list] = {
        k: []
        for k in (
            "verify",
            "continue",
            "check_existing",
            "check_new",
            "check_handoff",
            "decide",
            "wait",
        )
    }
    for task_id, card in cards.items():
        run_id, state, external, marker, attempts = history.get(task_id, (None,) * 5)
        entry = {"task_id": task_id, "title": card["title"]}
        if run_id:
            entry.update(last_run=run_id, last_state=state)
            if attempts > 1:
                entry["last_revision_runs"] = attempts
        if state in ACTIVE_STATES:
            action = "verify" if state == "verifying" else "continue"
            entry["next"] = (
                "check bound PR release, merge and unmet criteria"
                if external == "github-pr"
                else "inspect bound run without claiming"
            )
        elif card.get("blocking_child_task_ids"):
            action = "wait"
            entry["reason"] = "blocking child"
            entry["child"] = card["blocking_child_task_ids"][0]
        elif card.get("advisory_only") or card["eligible"]:
            if card["effective_state"] == "planned":
                action, entry["next"] = "decide", "review plan"
            elif state == "orphaned":
                action, entry["next"] = "decide", "check original owner and recovery before pickup"
            elif state == "failed" and marker == "PR_HANDOFF_PENDING:":
                # A historical marker routes inspection. It cannot prove a current wait.
                action = "check_handoff"
                entry["next"] = "check existing publication and outstanding observations"
            elif state == "failed" and (marker or "").startswith("PARTIAL:"):
                action = "check_existing"
                entry["next"] = "inspect partial work and remaining criteria before pickup"
            else:
                action = "check_existing" if run_id else "check_new"
                entry["next"] = (
                    "check prior evidence and live scope" if run_id else "check live scope"
                )
            if card.get("missing_capabilities"):
                entry["missing"] = card["missing_capabilities"]
        else:
            action = "wait"
            entry["reason"] = (card.get("blocker_reasons") or ["not eligible"])[0]
        queues[action].append(entry)
    # Keep one representative per action before filling spare slots in frontier order.
    ordered = [
        {"action": action, **entries[index]}
        for index in range(min(max(limit, 0), len(cards)))
        for action, entries in queues.items()
        if index < len(entries)
    ]
    return {
        "schema_version": 1,
        "projection": "brief",
        "advisory_only": True,
        "pr_scope": result["open_pr_observation"]["status"],
        "lifecycle": result["lifecycle"].get("status", "observed"),
        "sample_counts": {k: len(v) for k, v in queues.items() if v},
        "sample_truncated": result["blocker_summary"]["blocked_truncated"]
        or result["advisory_candidate_count"] > len(result["advisory_candidates"])
        or result["runtime_truth"]["eligible_task_count"] > len(result["ranked_eligible"]),
        "items": ordered[: max(limit, 0)],
        "does_not_establish": [
            "claim authority",
            "writer liveness",
            "acceptance",
            "PR nonconflict",
        ],
    }


def _parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    raw = list(sys.argv[1:] if argv is None else argv)
    value_options = {"--root", "--state-db", "--state-root", "--grabowski-source"}
    flag_options = {"--json", "--json-envelope"}
    command_index = 0
    while command_index < len(raw):
        value = raw[command_index]
        if value in value_options:
            command_index += 2
            continue
        if any(value.startswith(f"{option}=") for option in value_options):
            command_index += 1
            continue
        if value in flag_options:
            command_index += 1
            continue
        break
    if command_index < len(raw) and raw[command_index] in {
        "source-pr-bridge",
        "task-supply-run",
    }:
        command = raw[command_index]
        args = parser().parse_args(raw[: command_index + 1])
        forwarded = raw[command_index + 1 :]
        if command == "source-pr-bridge":
            args.bridge_args = forwarded
        else:
            args.task_supply_args = forwarded
        return args
    if (
        command_index < len(raw)
        and raw[command_index] == "cycle-run"
        and len(raw) == command_index + 3
        and raw[-1] in {"-h", "--help"}
    ):
        return parser().parse_args([*raw[: command_index + 1], raw[-1]])
    return parser().parse_args(raw)


def main(argv: list[str] | None = None) -> int:
    global _CLI_JSON_ENVELOPE, _CLI_RUNTIME_IDENTITY
    args = _parse_arguments(argv)
    args.json = bool(args.json or args.json_envelope)
    try:
        if args.command in {"coordination-snapshot", "coordination-events"}:
            from .coordination_read import EventCursor, coordination_events, coordination_snapshot

            # These commands only read the StateStore. The generic runtime identity
            # probes the Registry and opens a separate state connection.
            _CLI_RUNTIME_IDENTITY = None
            _CLI_JSON_ENVELOPE = args.json_envelope or os.environ.get("BUREAU_JSON_ENVELOPE") == "1"
            try:
                path, state_root = _state_path(args), _state_root_path(args)
                if args.command == "coordination-snapshot":
                    result = coordination_snapshot(path, state_root, args.task_id)
                else:
                    cursor = EventCursor(args.after, args.through, args.limit, args.anchor_sha256)
                    result = coordination_events(path, state_root, cursor)
            except ValueError as exc:
                raise StateError(str(exc)) from exc
            if _CLI_JSON_ENVELOPE:
                source = result["source"]
                _CLI_RUNTIME_IDENTITY = {
                    "module": {"package_version": source["package_version"]},
                    "state": {"schema_version": source["state_schema_version"]},
                    "command_effect_scope": _command_effect_scope(args),
                }
            emit(result, args.json)
            return 0 if result["status"] == "ok" else 2
        root, registry_selection = resolve_registry_root(args.root)

        state_path = Path(args.state_db).expanduser() if args.state_db else None
        state_root = Path(args.state_root).expanduser() if args.state_root else None
        _CLI_RUNTIME_IDENTITY = bureau_runtime_identity(root, state_path=_state_path(args))
        _CLI_RUNTIME_IDENTITY["registry_selection"] = registry_selection
        operational_registry = bool(_CLI_RUNTIME_IDENTITY.get("registry", {}).get("bureau_project"))
        _CLI_JSON_ENVELOPE = (
            args.json_envelope
            or os.environ.get("BUREAU_JSON_ENVELOPE") == "1"
            or operational_registry
        )
        if args.command == "runtime-identity":
            emit({"status": "ok"}, args.json)
            return 0
        canonical_registry = _CLI_RUNTIME_IDENTITY.get("manifest", {}).get("canonical_registry", {})
        if (
            registry_selection == "canonical-runtime-default"
            and canonical_registry.get("valid") is not True
        ):
            emit(
                {
                    "schema_version": 1,
                    "status": "canonical-registry-invalid",
                    "reason_codes": canonical_registry.get("reasons", ["not-configured"]),
                    "runtime_identity": _CLI_RUNTIME_IDENTITY,
                    "does_not_establish": ["registry_truth", "safe_retry"],
                },
                args.json,
            )
            return 2
        if args.command == "authority-inventory":
            from .authority_inventory import authority_inventory

            value = authority_inventory(
                root,
                state_path=_state_path(args),
                probe_systemd=not args.skip_systemd,
            )
            emit(value, args.json)
            return 0 if value["complete"] else 2
        if args.command in {"state-backup", "state-restore-test", "state-retention"}:
            module_value = _CLI_RUNTIME_IDENTITY.get("module")
            manifest_value = _CLI_RUNTIME_IDENTITY.get("manifest")
            registry_value = _CLI_RUNTIME_IDENTITY.get("registry")
            module_identity = module_value if isinstance(module_value, dict) else {}
            manifest_identity = manifest_value if isinstance(manifest_value, dict) else {}
            registry_identity = registry_value if isinstance(registry_value, dict) else {}
            canonical_value = manifest_identity.get("canonical_registry")
            canonical_registry = canonical_value if isinstance(canonical_value, dict) else {}
            if (
                module_identity.get("source_kind") != "immutable-release"
                or manifest_identity.get("valid") is not True
                or canonical_registry.get("valid") is not True
                or _CLI_RUNTIME_IDENTITY.get("registry_selection") != "canonical-runtime-default"
                or registry_identity.get("root") != canonical_registry.get("root")
                or str(root) != canonical_registry.get("root")
            ):
                emit(
                    {
                        "schema_version": 1,
                        "status": "immutable-runtime-required",
                        "reason_codes": ["state-backup-outside-manifest-release"],
                        "does_not_establish": ["backup_execution", "safe_retry"],
                    },
                    args.json,
                )
                return 2
            from . import state_backup as state_backup_module

            try:
                if args.command == "state-backup":
                    effective_state_root = (
                        state_root
                        if state_root is not None
                        else state_backup_module.DEFAULT_STATE_ROOT
                    )
                    effective_backup_root = (
                        args.backup_root
                        if args.backup_root is not None
                        else state_backup_module.DEFAULT_BACKUP_ROOT
                    )
                    value = state_backup_module.create_backup(
                        state_root=effective_state_root,
                        backup_root=effective_backup_root,
                    )
                elif args.command == "state-restore-test":
                    effective_backup_root = (
                        args.backup_root
                        if args.backup_root is not None
                        else state_backup_module.DEFAULT_BACKUP_ROOT
                    )
                    effective_receipt = (
                        args.receipt
                        if args.receipt is not None
                        else state_backup_module.DEFAULT_RESTORE_RECEIPT_ROOT / "latest.json"
                    )
                    value = state_backup_module.restore_test(
                        backup_root=effective_backup_root,
                        scratch_root=args.scratch_root,
                        receipt_path=effective_receipt,
                        registry_root=root,
                    )
                else:
                    effective_backup_root = (
                        args.backup_root
                        if args.backup_root is not None
                        else state_backup_module.DEFAULT_BACKUP_ROOT
                    )
                    value = state_backup_module.run_scheduled_retention(
                        backup_root=effective_backup_root,
                    )
            except state_backup_module.StateBackupError as exc:
                raise StateError(str(exc)) from exc
            emit(value, args.json)
            return 0
        if args.command == "source-pr-bridge":
            module_value = _CLI_RUNTIME_IDENTITY.get("module")
            manifest_value = _CLI_RUNTIME_IDENTITY.get("manifest")
            registry_value = _CLI_RUNTIME_IDENTITY.get("registry")
            module_identity = module_value if isinstance(module_value, dict) else {}
            manifest_identity = manifest_value if isinstance(manifest_value, dict) else {}
            registry_identity = registry_value if isinstance(registry_value, dict) else {}
            canonical_value = manifest_identity.get("canonical_registry")
            canonical_registry = canonical_value if isinstance(canonical_value, dict) else {}
            if (
                module_identity.get("source_kind") != "immutable-release"
                or manifest_identity.get("valid") is not True
                or canonical_registry.get("valid") is not True
                or _CLI_RUNTIME_IDENTITY.get("registry_selection") != "canonical-runtime-default"
                or registry_identity.get("root") != canonical_registry.get("root")
                or str(root) != canonical_registry.get("root")
            ):
                emit(
                    {
                        "schema_version": 1,
                        "status": "immutable-runtime-required",
                        "reason_codes": ["source-pr-bridge-outside-manifest-release"],
                        "does_not_establish": ["bridge_execution", "safe_retry"],
                    },
                    args.json,
                )
                return 2
            from .source_pr_bridge import main as run_source_pr_bridge

            return run_source_pr_bridge(args.bridge_args)
        if args.command == "task-supply-run":
            module_value = _CLI_RUNTIME_IDENTITY.get("module")
            manifest_value = _CLI_RUNTIME_IDENTITY.get("manifest")
            registry_value = _CLI_RUNTIME_IDENTITY.get("registry")
            module_identity = module_value if isinstance(module_value, dict) else {}
            manifest_identity = manifest_value if isinstance(manifest_value, dict) else {}
            registry_identity = registry_value if isinstance(registry_value, dict) else {}
            canonical_value = manifest_identity.get("canonical_registry")
            canonical_registry = canonical_value if isinstance(canonical_value, dict) else {}
            if (
                module_identity.get("source_kind") != "immutable-release"
                or manifest_identity.get("valid") is not True
                or canonical_registry.get("valid") is not True
                or _CLI_RUNTIME_IDENTITY.get("registry_selection")
                != "canonical-runtime-default"
                or registry_identity.get("root") != canonical_registry.get("root")
                or str(root) != canonical_registry.get("root")
            ):
                emit(
                    {
                        "schema_version": 1,
                        "status": "immutable-runtime-required",
                        "reason_codes": ["task-supply-outside-manifest-release"],
                        "does_not_establish": ["task_supply_execution", "safe_retry"],
                    },
                    args.json,
                )
                return 2
            from .supply_runner import main as run_supply_runner

            return run_supply_runner(
                [*args.task_supply_args, "--registry-root", str(root)]
            )
        if args.command == "cycle-run":
            module_value = _CLI_RUNTIME_IDENTITY.get("module")
            manifest_value = _CLI_RUNTIME_IDENTITY.get("manifest")
            registry_value = _CLI_RUNTIME_IDENTITY.get("registry")
            module_identity = module_value if isinstance(module_value, dict) else {}
            manifest_identity = manifest_value if isinstance(manifest_value, dict) else {}
            registry_identity = registry_value if isinstance(registry_value, dict) else {}
            canonical_value = manifest_identity.get("canonical_registry")
            canonical_registry = canonical_value if isinstance(canonical_value, dict) else {}
            if (
                module_identity.get("source_kind") != "immutable-release"
                or manifest_identity.get("valid") is not True
                or canonical_registry.get("valid") is not True
                or _CLI_RUNTIME_IDENTITY.get("registry_selection") != "canonical-runtime-default"
                or registry_identity.get("root") != canonical_registry.get("root")
                or str(root) != canonical_registry.get("root")
            ):
                emit(
                    {
                        "schema_version": 1,
                        "status": "immutable-runtime-required",
                        "reason_codes": ["cycle-stage-outside-manifest-release"],
                        "does_not_establish": ["scheduler_execution", "safe_retry"],
                    },
                    args.json,
                )
                return 2
            from .cycle_stage import run_stage

            return run_stage(args.stage, args.stage_args)
        if args.command == "cycle-deployment":
            from .cycle_deployment import (
                CycleDeploymentError,
                audit_cycle_deployment,
            )

            manifest_path = (
                args.manifest
                or Path(
                    os.environ.get(
                        "BUREAU_RUNTIME_MANIFEST",
                        "~/.local/share/bureau/deployment-manifest.json",
                    )
                ).expanduser()
            )
            try:
                value = audit_cycle_deployment(
                    manifest_path=manifest_path,
                    canonical_root=args.canonical_root,
                    unit_root=args.unit_root or Path("~/.config/systemd/user").expanduser(),
                    shim_root=args.shim_root or Path("~/.local/libexec").expanduser(),
                )
            except CycleDeploymentError as exc:
                value = {
                    "schema_version": 1,
                    "kind": "bureau_cycle_deployment_audit",
                    "status": "invalid",
                    "activatable": False,
                    "read_only": True,
                    "self_heal": False,
                    "findings": [exc.finding()],
                }
                emit(value, args.json)
                return 2
            emit(value, args.json)
            return 0 if value["status"] == "ok" else 1
        if args.command in {"live-register", "operator-candidate-record"}:
            append_registry = (
                Registry.load(root)
                if (args.command == "live-register" and args.catalog_validation == "strict")
                else None
            )
            request: dict[str, Any] | None = None
            if args.command == "operator-candidate-record":
                request = read_json_object_file(args.request, field="request")
                if request.get("catalog_validation", "strict") == "strict":
                    append_registry = Registry.load(root)
            store = StateStore(state_path, state_root)
            if args.command == "live-register":
                value = live_register_record(
                    append_registry,
                    store,
                    kind=args.kind,
                    title=args.title,
                    source=args.source,
                    thread_id=args.thread_id,
                    worker_id=args.worker_id,
                    repo=args.repo,
                    task_id=args.task_id,
                    candidate_id=args.candidate_id,
                    supersedes_event_id=args.supersedes_event_id,
                    status=args.status,
                    promotion_required=args.promotion_required,
                    note=args.note,
                    catalog_validation=args.catalog_validation,
                )
            else:
                assert request is not None
                value = candidate_record_request(append_registry, store, request)
            emit(value, args.json)
            return 0
        effect_scope = _command_effect_scope(args)
        _CLI_RUNTIME_IDENTITY["command_effect_scope"] = effect_scope
        canonical_snapshot_selected = (
            registry_selection == "canonical-runtime-default"
            or _CLI_RUNTIME_IDENTITY.get("registry", {}).get("role") == "canonical-runtime-snapshot"
        )
        coordination_binding: dict[str, Any] | None = None
        if (
            effect_scope == _COMMAND_EFFECT_COORDINATION_STATE_MUTATION
            and canonical_snapshot_selected
        ):
            blocked, coordination_binding = _canonical_coordination_state_binding(
                args, root, _CLI_RUNTIME_IDENTITY
            )
            if blocked is not None:
                emit(blocked, args.json)
                return 2
            assert coordination_binding is not None
            state_root = Path(coordination_binding["state_root"])
            state_path = Path(coordination_binding["state_db"])
            _CLI_RUNTIME_IDENTITY["coordination_state_binding"] = coordination_binding
        elif effect_scope != _COMMAND_EFFECT_READ_ONLY:
            if registry_selection == "canonical-runtime-default":
                emit(
                    {
                        "schema_version": 1,
                        "status": "explicit-registry-root-required",
                        "reason_codes": ["canonical-registry-read-only"],
                        "required_action": "rerun with --root bound to a clean task worktree",
                        "runtime_identity": _CLI_RUNTIME_IDENTITY,
                        "does_not_establish": [
                            "mutation_authority",
                            "task_worktree_identity",
                        ],
                    },
                    args.json,
                )
                return 2
            blocked = require_mutation_compatible(_CLI_RUNTIME_IDENTITY)
            if blocked is not None:
                emit(blocked, args.json)
                return 2
        if args.command == "projection-repair":
            store = StateStore(state_path, state_root)
            if args.assess:
                value = store.projection_repair_candidate()
            else:
                missing = [
                    name
                    for name, value in (
                        ("candidate-sha256", args.candidate_sha256),
                        ("reviewer", args.reviewer),
                        ("authority-reference", args.authority_reference),
                        ("reason", args.reason),
                    )
                    if not value
                ]
                if missing:
                    raise StateError(
                        "projection repair apply requires " + ", ".join(missing)
                    )
                value = store.apply_projection_repair(
                    expected_candidate_sha256=args.candidate_sha256,
                    reviewer=args.reviewer,
                    reference=args.authority_reference,
                    reason=args.reason,
                )
            if coordination_binding is not None:
                value["coordination_state_binding"] = coordination_binding
            emit(value, args.json)
            return 0
        if args.command == "receipt-normalize":
            from .receipt_normalization import receipt_normalize
            value = receipt_normalize(
                Registry.load(root),
                StateStore(state_path, state_root),
                dry_run=args.dry_run,
                runtime_identity=_CLI_RUNTIME_IDENTITY,
            )
            emit(value, args.json)
            return 0
        if args.command == "resource-lifecycle-contract":
            try:
                value = resource_lifecycle_contract(args.resource_kind)
            except ValueError as exc:
                raise StateError(str(exc)) from exc
            emit(value, args.json)
            return 0
        if args.command == "operator-candidate-contract":
            emit(candidate_record_request_contract(), args.json)
            return 0
        if args.command == "lease-contract":
            try:
                if args.resource_key:
                    if args.operation or args.subject:
                        raise ValueError(
                            "--resource-key diagnosis cannot be combined with "
                            "--operation or --subject"
                        )
                    value = diagnose_bureau_resource_keys(
                        args.resource_key,
                        phase=args.phase,
                        ttl_seconds=args.ttl_seconds,
                        justification=args.justification,
                        expected_head=args.expected_head,
                        expected_state=args.expected_state,
                    )
                else:
                    value = bureau_lease_contract(args.operation, subject=args.subject)
            except ValueError as exc:
                raise StateError(str(exc)) from exc
            emit(value, args.json)
            return 0
        if args.command in {"live-list", "live-export", "live-retention"}:
            store = ReadOnlyStateStore(state_path, state_root)
            if args.command == "live-list":
                repo_filter = args.repo
                if repo_filter is not None:
                    from .github_repository import (
                        RepositoryIdentifierError,
                        resolve_read_repository_resource,
                    )

                    try:
                        repo_filter = resolve_read_repository_resource(
                            Registry.load(root), repo_filter
                        )
                    except RepositoryIdentifierError as exc:
                        emit(exc.payload(), args.json)
                        return 2
                value = live_register_list(
                    store,
                    kind=args.kind,
                    repo=repo_filter,
                    thread_id=args.thread_id,
                    limit=args.limit,
                )
            elif args.command == "live-export":
                value = live_register_export(
                    store, repo=args.repo, limit=args.limit, export_format=args.format
                )
            else:
                value = live_retention_report(store, limit=args.limit)
            emit(value, args.json)
            return 0
        if args.command == "runtime-drift-check":
            value = runtime_drift_check(
                root,
                state_db=state_path,
                state_root=state_root,
                runtime_identity=_CLI_RUNTIME_IDENTITY,
            )
            emit(value, args.json)
            return 0
        if args.command == "repo-fetch":
            from .approval import explicit_operator_approval
            from .fetch_orchestration import apply_repo_fetch_plan, repo_fetch_plan
            from .repo_scan import DEFAULT_DISCOVERY_REGISTRY

            fetch_registry = Registry.load(root)
            discovery_registry = args.discovery_registry or DEFAULT_DISCOVERY_REGISTRY
            if args.apply_plan:
                approval = (
                    explicit_operator_approval(
                        source=args.approval_source,
                        approved=True,
                        reviewer=args.reviewer,
                        reference=args.apply_plan,
                        task_id=args.task_id,
                    )
                    if args.approve
                    else None
                )
                value = apply_repo_fetch_plan(
                    root,
                    fetch_registry,
                    args.repo,
                    expected_plan_sha256=args.apply_plan,
                    approval=approval,
                    branch=args.branch,
                    remote=args.remote,
                    task_id=args.task_id,
                    run_id=args.run_id,
                    discovery_registry_path=discovery_registry,
                    state_db=state_path,
                    state_root=state_root,
                    runtime_identity=_CLI_RUNTIME_IDENTITY,
                )
            else:
                if args.approve:
                    raise StateError("repo-fetch --approve requires --apply-plan")
                value = repo_fetch_plan(
                    root,
                    fetch_registry,
                    args.repo,
                    branch=args.branch,
                    remote=args.remote,
                    task_id=args.task_id,
                    discovery_registry_path=discovery_registry,
                    state_db=state_path,
                    state_root=state_root,
                    runtime_identity=_CLI_RUNTIME_IDENTITY,
                )
            emit(value, args.json)
            return 0
        if args.command == "source-import":
            from .approval import reviewed_receipt_approval
            from .fetch_orchestration import (
                apply_source_import_plan,
                source_import_plan,
            )

            if args.apply_plan:
                if args.reviewed_receipt and not args.reviewer:
                    raise StateError(
                        "source-import --reviewed-receipt requires --reviewer"
                    )
                approval = (
                    reviewed_receipt_approval(
                        reviewer=args.reviewer,
                        reference=args.apply_plan,
                        task_id=args.task_id,
                    )
                    if args.reviewed_receipt
                    else None
                )
                value = apply_source_import_plan(
                    root,
                    args.repo,
                    args.ref,
                    expected_plan_sha256=args.apply_plan,
                    approval=approval,
                    task_id=args.task_id,
                    state_db=state_path,
                    state_root=state_root,
                    runtime_identity=_CLI_RUNTIME_IDENTITY,
                )
                Registry.load(root)
            else:
                if args.reviewed_receipt or args.reviewer:
                    raise StateError(
                        "source-import review evidence requires --apply-plan"
                    )
                value = source_import_plan(
                    root,
                    args.repo,
                    args.ref,
                    task_id=args.task_id,
                    state_db=state_path,
                    state_root=state_root,
                    runtime_identity=_CLI_RUNTIME_IDENTITY,
                )
            emit(value, args.json)
            return 0
        if args.command == "state-root-artifacts":
            from .state_root_artifacts import (
                apply_state_root_migration_plan,
                managed_state_root_inventory,
                rollback_state_root_migration,
                write_state_root_migration_plan,
            )
            from .v2 import state_root_hygiene

            effects = sum(
                bool(value)
                for value in (
                    args.write_plan,
                    args.apply_plan,
                    args.rollback_receipt,
                )
            )
            if effects > 1:
                raise StateError("use only one of --write-plan, --apply-plan or --rollback-receipt")
            artifact_root = _state_root_path(args)
            if args.write_plan:
                if not args.entry or not args.destination_root:
                    raise StateError("--write-plan requires --entry and --destination-root")
                value = write_state_root_migration_plan(
                    artifact_root,
                    args.entry,
                    Path(args.destination_root),
                    Path(args.write_plan),
                    reference_root=root,
                )
            elif args.apply_plan:
                if args.entry or args.destination_root:
                    raise StateError("--entry and --destination-root cannot accompany --apply-plan")
                value = apply_state_root_migration_plan(Path(args.apply_plan))
                value["post_hygiene"] = state_root_hygiene(artifact_root, _state_path(args))
            elif args.rollback_receipt:
                if args.entry or args.destination_root:
                    raise StateError(
                        "--entry and --destination-root cannot accompany --rollback-receipt"
                    )
                value = rollback_state_root_migration(Path(args.rollback_receipt))
                value["post_hygiene"] = state_root_hygiene(artifact_root, _state_path(args))
            else:
                if args.entry or args.destination_root:
                    raise StateError("--entry and --destination-root require --write-plan")
                value = managed_state_root_inventory(artifact_root)
                value["state_root_hygiene"] = state_root_hygiene(artifact_root, _state_path(args))
            emit(value, args.json)
            return 0
        if args.command == "worktree-hygiene":
            from .worktree_hygiene import (
                apply_worktree_cleanup_plan,
                worktree_hygiene_report,
                write_worktree_cleanup_plan,
            )

            if args.write_plan and args.apply_plan:
                raise StateError("use either --write-plan or --apply-plan, not both")
            if args.write_plan:
                if not args.candidate:
                    raise StateError("--write-plan requires at least one --candidate")
                value = write_worktree_cleanup_plan(
                    root, args.candidate, args.write_plan, max_count=args.max_count
                )
            elif args.apply_plan:
                if args.candidate:
                    raise StateError("--candidate cannot be combined with --apply-plan")
                value = apply_worktree_cleanup_plan(root, args.apply_plan)
            else:
                if args.candidate:
                    raise StateError("--candidate requires --write-plan")
                value = worktree_hygiene_report(root, max_count=args.max_count)
            emit(value, args.json)
            return 0
        if args.command == "registry-truth":
            from .registry_truth import registry_truth_diagnostics

            value = registry_truth_diagnostics(root, probe_baselines=not args.no_baseline_probe)
            emit(value, args.json)
            return 1 if args.strict and not value["healthy"] else 0
        if args.command == "registry-registration-preflight":
            from .registry_registration_preflight import (
                repository_registration_preflight,
                write_receipt,
            )

            value = repository_registration_preflight(
                root,
                repository=args.repo_slug,
                task_json_path=args.task_json,
                checked_base_sha=args.checked_base_sha,
                base_ref=args.base_ref,
                pr_number=args.pr_number,
                head_sha=args.head_sha,
            )
            if args.receipt_out:
                write_receipt(args.receipt_out, value)
            emit(value, args.json)
            return 0 if value["decision"] == "allow" else 2
        # A run projection uses the frozen envelope and validated journal,
        # not a Dispatcher or the global operational TaskSpec projection.
        # Only the verified immutable default can reuse its snapshot check.
        if (
            args.command == "run" and args.progress
            and effect_scope == _COMMAND_EFFECT_READ_ONLY
            and registry_selection == "canonical-runtime-default"
            and _CLI_RUNTIME_IDENTITY.get("module", {}).get("source_kind") == "immutable-release"
            and _CLI_RUNTIME_IDENTITY.get("manifest", {}).get("valid") is True
            and _CLI_RUNTIME_IDENTITY.get("compatibility", {}).get("status")
            == "canonical-read-only"
            and canonical_registry.get("valid") is True
            and canonical_registry.get("root") == str(root)
            and _CLI_RUNTIME_IDENTITY.get("registry", {}).get("role")
            == "canonical-runtime-snapshot"
            and _CLI_RUNTIME_IDENTITY["registry"].get("root") == str(root)
        ):
            store = ReadOnlyStateStore(state_path, state_root)
            emit(_run_progress(store, store.run(args.run_id)), args.json)
            return 0
        registry = Registry.load(root)

        if args.command == "doctor" and args.inventory == "broad-bureau-leases":
            from .lease_migration import broad_bureau_lease_inventory

            value = broad_bureau_lease_inventory(registry)
            emit(value, args.json)
            return 0
        if args.command == "migrate-leases":
            from .lease_migration import (
                apply_lease_migration_plan,
                lease_migration_plan,
                write_lease_migration_plan,
            )

            if args.apply_plan:
                if args.write_plan or args.after_task_id or args.batch_size != 5:
                    raise StateError("--apply-plan cannot be combined with planning options")
                value = apply_lease_migration_plan(registry, args.apply_plan)
            elif args.write_plan:
                value = write_lease_migration_plan(
                    registry,
                    args.write_plan,
                    batch_size=args.batch_size,
                    after_task_id=args.after_task_id,
                )
            else:
                value = lease_migration_plan(
                    registry,
                    batch_size=args.batch_size,
                    after_task_id=args.after_task_id,
                )
            emit(value, args.json)
            return 0

        if args.command == "rlens-policy":
            value = evaluate_registry_rlens_policy(registry.tasks)
            if args.task_id:
                value["tasks"] = [
                    item for item in value["tasks"] if item["task_id"] == args.task_id
                ]
                value["blockers"] = [
                    item for item in value["blockers"] if item["task_id"] == args.task_id
                ]
                value["summary"] = {
                    "tasks": len(value["tasks"]),
                    "blockers": len(value["blockers"]),
                    "policy_missing": sum(
                        1 for item in value["tasks"] if item["status"] == "policy-missing"
                    ),
                }
            emit(value, args.json)
            return 1 if args.strict and value["blockers"] else 0

        if args.command in {"source-check", "source-sync", "source-promote-plan"}:
            from .commonthing_source import source_check, source_promote_plan, source_sync

            if args.command == "source-check":
                value = source_check(args.repo, args.ref)
            elif args.command == "source-sync":
                value = source_sync(root, args.repo, args.ref, apply=args.apply)
                if args.apply:
                    Registry.load(root)
            else:
                value = source_promote_plan(root, registry, args.source, args.task_id)
            emit(value, args.json)
            return 0
        if args.command == "check":
            from .lease_contract import registry_bureau_lease_findings

            broad_scope_findings = registry_bureau_lease_findings(registry)
            value = {
                "valid": not broad_scope_findings,
                **registry.summary(),
                "state": read_only_state_integrity(args),
                "adapters": adapters(args).status(),
                "broad_bureau_scope_findings": broad_scope_findings,
            }
            emit(value, args.json)
            return 1 if broad_scope_findings else 0
        if args.command == "github-observe":
            from .github_observer import filter_observation_by_task, observe_pull_requests
            from .github_repository import (
                RepositoryIdentifierError,
                resolve_github_repository,
            )

            try:
                selection = resolve_github_repository(
                    registry,
                    repo_slug=args.repo_slug,
                    repo_resource=args.repo_resource,
                    legacy_repo=args.legacy_repo,
                )
            except RepositoryIdentifierError as exc:
                emit(exc.payload(), args.json)
                return 2
            value = observe_pull_requests(
                root,
                repository=selection.repository,
                registry=registry,
                state_db=state_path,
                state_root=state_root,
            )
            value["repository_input"] = selection.metadata()
            value["notes"] = list(dict.fromkeys([*value.get("notes", []), *selection.notes()]))
            if args.task_id:
                value = filter_observation_by_task(value, args.task_id)
            emit(value, args.json)
            return 0 if value["healthy"] and value.get("binding_healthy", True) else 1
        if args.command == "status-projection":
            from .doctor import observe_backup, observe_restore
            from .github_observer import (
                _blocked_observation,
                _utc_now,
                observe_pull_requests,
            )
            from .github_repository import (
                RepositoryIdentifierError,
                resolve_github_repository,
                resolve_read_repository_resource,
            )
            from .state_backup import DEFAULT_BACKUP_ROOT, DEFAULT_RESTORE_RECEIPT_ROOT
            from .status_projection import control_plane_summary, status_projection

            if args.skip_github:
                github = None
            elif args.github_observations:
                github = json.loads(
                    Path(args.github_observations).expanduser().read_text(encoding="utf-8")
                )
            else:
                try:
                    selection = resolve_github_repository(
                        registry,
                        repo_resource=(
                            "repo.bureau" if args.repo is None
                            else resolve_read_repository_resource(registry, args.repo)
                        ),
                    )
                except RepositoryIdentifierError as exc:
                    github = _blocked_observation(
                        None,
                        f"{exc.code}: {exc.message}",
                        _utc_now(),
                    )
                else:
                    github = observe_pull_requests(
                        root,
                        repository=selection.repository,
                        registry=registry,
                        state_db=state_path,
                        state_root=state_root,
                    )
            value = status_projection(
                root,
                registry=registry,
                state_db=state_path,
                state_root=state_root,
                github=github,
                github_max_age_seconds=args.github_max_age,
                repository_scope=args.repo,
            )
            backup_root = (
                args.backup_root
                if args.backup_root is not None
                else DEFAULT_BACKUP_ROOT
            )
            restore_receipt_root = (
                args.restore_receipt_root
                if args.restore_receipt_root is not None
                else DEFAULT_RESTORE_RECEIPT_ROOT
            )
            value["control_plane"] = control_plane_summary(
                value,
                backup=observe_backup(backup_root),
                restore=observe_restore(restore_receipt_root),
            )
            emit(value, args.json)
            return 0
        if coordination_binding is not None:
            rechecked_identity = bureau_runtime_identity(root, state_path=state_path)
            rechecked_identity["registry_selection"] = registry_selection
            rechecked_identity["command_effect_scope"] = effect_scope
            blocked, rechecked_binding = _canonical_coordination_state_binding(
                args, root, rechecked_identity
            )
            if blocked is not None:
                emit(blocked, args.json)
                return 2
            if rechecked_binding != coordination_binding:
                emit(
                    _coordination_state_block(
                        status="coordination-state-binding-changed",
                        reason_codes=["coordination-state-binding-changed-before-open"],
                        required_action="inspect the state path and retry from a stable root",
                        runtime_identity=rechecked_identity,
                        state_root=state_root,
                        state_db=state_path,
                    ),
                    args.json,
                )
                return 2
            assert rechecked_binding is not None
            rechecked_identity["coordination_state_binding"] = rechecked_binding
            _CLI_RUNTIME_IDENTITY = rechecked_identity
        store = (
            ReadOnlyStateStore(state_path, state_root)
            if effect_scope == _COMMAND_EFFECT_READ_ONLY
            else StateStore(state_path, state_root)
        )
        # A run-bound status read does not need the global operational TaskSpec
        # projection, which may refer to resources absent from a historical registry.
        if args.command == "claim-coordination-status":
            value = coordinated_claim_status(
                store,
                args.run_id,
                resource_db=DEFAULT_GRABOWSKI_RESOURCE_DB,
            )
            if args.activity_id is not None:
                from .bound_activity import bound_activity_status

                value["bound_activity"] = bound_activity_status(
                    store,
                    args.run_id,
                    args.activity_id,
                )
            emit(value, args.json)
            return 0
        if args.command == "reconcile" and args.periodic_runs_only:
            emit(store.reconcile_periodic_runs(args.stale_after), args.json)
            return 0
        adapter_registry = adapters(args)
        dispatcher = Dispatcher(
            registry,
            store,
            adapter_registry,
            enforce_runtime_gate=True,
            runtime_identity=_CLI_RUNTIME_IDENTITY,
        )
        if args.command == "status":
            value = {
                **registry.summary(),
                "runs": _runs_with_heartbeat_projections(store, store.list_runs()),
                "lifecycle": lifecycle_diagnostics(registry, store),
                "adapters": adapter_registry.status(),
            }
        elif args.command == "doctor":
            value = {**dispatcher.doctor(args.repair), "adapters": adapter_registry.status()}
        elif args.command == "conflicts":
            value = dispatcher.conflict_matrix()
        elif args.command == "lifecycle":
            value = lifecycle_diagnostics(registry, store)
        elif args.command in {"lifecycle-reconcile", "lifecycle-reconcile-apply"}:
            from .v2 import legacy_verified_disposition, reconcile_initiative_lifecycle

            apply_lifecycle = args.command == "lifecycle-reconcile-apply"
            if args.legacy_verified_task_id:
                required = {
                    "--expected-task-sha256": args.expected_task_sha256,
                    "--reason": args.reason,
                    "--evidence-ref": args.evidence_ref,
                }
                missing = [name for name, value in required.items() if not value]
                if missing:
                    raise StateError(
                        "legacy verified disposition requires " + ", ".join(missing)
                    )
                if apply_lifecycle and not args.expected_preview_sha256:
                    raise StateError(
                        "legacy verified disposition apply requires --expected-preview-sha256"
                    )
                value = legacy_verified_disposition(
                    registry,
                    store,
                    task_id=args.legacy_verified_task_id,
                    expected_task_sha256=args.expected_task_sha256,
                    reason=args.reason,
                    evidence_ref=args.evidence_ref,
                    apply=apply_lifecycle,
                    expected_preview_sha256=args.expected_preview_sha256
                    if apply_lifecycle
                    else None,
                )
            else:
                value = reconcile_initiative_lifecycle(
                    registry,
                    store,
                    apply=apply_lifecycle,
                    task_id=args.task_id,
                    initiative_id=args.initiative_id,
                )
        elif args.command == "task-no-run-closeout":
            evidence_path = Path(args.evidence).expanduser()
            reuse = tuple(Path(part).expanduser() for part in args.reuse_evidence)
            if args.apply:
                if not args.expected_preview_sha256:
                    raise StateError(
                        "task-no-run-closeout --apply requires --expected-preview-sha256"
                    )
                value = apply_task_no_run_closeout(
                    registry,
                    store,
                    args.task_id,
                    evidence_path,
                    reuse=reuse,
                    reviewer=args.reviewer,
                    expected_preview_sha256=args.expected_preview_sha256,
                )
            else:
                value = preview_task_no_run_closeout(
                    registry,
                    store,
                    args.task_id,
                    evidence_path,
                    reuse=reuse,
                    reviewer=args.reviewer,
                    progress=args.progress,
                )
        elif args.command == "close-ready":
            value = close_ready_initiatives(registry, store)
        elif args.command == "frontier":
            # Discovery is advisory. Claims still perform their own live PR checks.
            value = dispatcher.frontier(
                set(args.capability), resource=args.resource, advisory=not args.live_pr,
            )
        elif args.command == "explain-next":
            value = dispatcher.explain_next(set(args.capability), resource=args.resource)
        elif args.command == "what-now":
            value = dispatcher.what_now(
                set(args.capability),
                resource=args.resource,
                limit=128 if args.brief else args.limit,
                compact=args.compact or args.brief,
            )
            if args.brief:
                value = _brief_work(value, store, args.limit)
        elif args.command == "repo-balls":
            value = dispatcher.repo_balls(set(args.capability))
        elif args.command == "repo-scan":
            from .repo_scan import DEFAULT_DISCOVERY_REGISTRY, scan_repository_registry

            value = scan_repository_registry(
                registry,
                discovery_registry_path=(args.discovery_registry or DEFAULT_DISCOVERY_REGISTRY),
                resource_id=args.repo,
            )
        elif args.command == "queue-reconcile":
            from .queue_reconcile import (
                QUEUE_RECONCILE_ACTION_FILTER_SCHEMA_VERSION,
                apply_queue_reconcile_plan,
                queue_reconcile_report,
                write_queue_reconcile_plan,
            )

            if args.write_plan and args.apply_plan:
                raise StateError("use either --write-plan or --apply-plan, not both")
            action_filter = None
            if args.allow_action_class or args.allow_finding_code:
                action_filter = {
                    "schema_version": QUEUE_RECONCILE_ACTION_FILTER_SCHEMA_VERSION,
                    "selection": "allow",
                    "allowed_action_classes": args.allow_action_class or [],
                    "allowed_finding_codes": args.allow_finding_code or [],
                }
            if args.apply_plan and action_filter is not None:
                raise StateError(
                    "action filter options cannot accompany --apply-plan; "
                    "apply uses the reviewed plan filter"
                )
            if args.write_plan:
                value = write_queue_reconcile_plan(
                    registry,
                    store,
                    args.write_plan,
                    resource=args.resource,
                    action_filter=action_filter,
                )
            elif args.apply_plan:
                value = apply_queue_reconcile_plan(
                    registry, store, args.apply_plan, resource=args.resource
                )
            else:
                value = queue_reconcile_report(
                    registry,
                    store,
                    resource=args.resource,
                    action_filter=action_filter,
                )
        elif args.command == "live-conflicts":
            value = dispatcher.live_conflicts(
                set(args.capability), resource=args.repo, limit=args.limit
            )
        elif args.command == "live-promote-plan":
            if args.write_plan and args.apply_plan:
                raise StateError("use either --write-plan or --apply-plan, not both")
            if args.write_plan:
                if args.event_id is None or not args.initiative:
                    raise StateError("--event-id and --initiative are required with --write-plan")
                value = write_live_promote_plan(
                    registry,
                    store,
                    event_id=args.event_id,
                    initiative=args.initiative,
                    task_id=args.task_id,
                    path=args.write_plan,
                )
            elif args.apply_plan:
                raise StateError(
                    "live-promote-plan --apply-plan is retired after the StateStore "
                    "TaskSpec cutover; use reviewed operator-task-propose / "
                    "operator-task-publish instead"
                )
            else:
                raise StateError("live-promote-plan requires --write-plan or --apply-plan")
        elif args.command == "operator-candidate-assess":
            value = candidate_assess(
                registry,
                store,
                candidate_id=args.candidate_id,
                event_id=args.event_id,
                idempotency_key=args.idempotency_key,
                initiative=args.initiative,
                task_id=args.task_id,
            )
        elif args.command == "operator-task-propose":
            task_json = read_json_object_file(args.task_json, field="task")
            value = task_propose(
                registry,
                store,
                task_json=task_json,
                publishing_task_id=args.publishing_task_id,
                path=args.write_plan,
                candidate_id=args.candidate_id,
                event_id=args.event_id,
                unresolved_fields=args.unresolved_field,
                placeholder_justification=args.placeholder_justification,
            )
        elif args.command == "operator-task-review":
            value = review_task_proposal(
                plan_path=args.plan,
                reviewer=args.reviewer,
                expected_proposal_sha256=args.proposal_sha256,
            )
        elif args.command == "operator-task-publish":
            if args.apply:
                if not args.lease_binding or not args.workspace_root or not args.receipt:
                    raise StateError(
                        "--apply requires --lease-binding, --workspace-root and --receipt"
                    )
                lease_binding = read_json_object_file(args.lease_binding, field="lease-binding")
                value = publish_task_proposal(
                    registry,
                    store,
                    plan_path=args.plan,
                    lease_binding=lease_binding,
                    workspace_root=args.workspace_root,
                    receipt_path=args.receipt,
                    resource_db=DEFAULT_GRABOWSKI_RESOURCE_DB,
                )
            else:
                if args.lease_binding or args.workspace_root or args.receipt:
                    raise StateError("publication effect arguments require --apply")
                value = publication_preview(registry, store, plan_path=args.plan)
        elif args.command == "operator-task-ready":
            mode = "apply" if args.apply else "readback" if args.readback else "preview"
            if mode == "preview" and args.promotion_receipt:
                raise StateError("--promotion-receipt is valid only with --apply or --readback")
            if mode in {"apply", "readback"} and not args.promotion_receipt:
                raise StateError(f"--{mode} requires --promotion-receipt")
            value = promote_task_ready(
                registry,
                store,
                publication_receipt_path=args.publication_receipt,
                promotion_receipt_path=args.promotion_receipt,
                mode=mode,
            )
        elif args.command == "claim-intent":
            value = dispatcher.claim_intent(
                args.worker,
                tuple(sorted(set(args.capability))),
                args.kind,
                task_id=args.task_id,
                resource=args.resource,
                base_dir=Path(args.base_dir).expanduser() if args.base_dir else None,
                approved=args.approve,
                break_glass=args.break_glass,
                approval_source=args.approval_source,
                idempotency_key=args.idempotency_key,
            )
        elif args.command == "claim-intent-readback":
            value = coordinated_claim_intent_readback(
                store, args.idempotency_key
            )
        elif args.command == "claim-commit":
            intent = read_json_object_file(args.intent, field="intent")
            lease_binding = (
                read_json_object_file(args.lease_binding, field="lease_binding")
                if args.lease_binding
                else None
            )
            if args.workspace:
                value = dispatcher.checkout_claim_intent(
                    intent,
                    lease_binding,
                    resource_db=DEFAULT_GRABOWSKI_RESOURCE_DB,
                )
            else:
                value = dispatcher.commit_claim_intent(
                    intent,
                    lease_binding,
                    resource_db=DEFAULT_GRABOWSKI_RESOURCE_DB,
                )
        elif args.command == "claim-next":
            try:
                value = dispatcher.claim_next(
                    args.worker,
                    tuple(sorted(set(args.capability))),
                    args.kind,
                    resource=args.resource,
                )
                if value.get("status") == "runtime-drift-blocked":
                    emit(value, args.json)
                    return 2
            except NoEligibleTask as exc:
                value = {
                    "status": "no-eligible-task",
                    "detail": str(exc),
                    "explain_next": dispatcher.explain_next(
                        set(args.capability), resource=args.resource
                    ),
                }
                emit(value, args.json)
                return 1
        elif args.command == "checkout-next":
            base = Path(args.base_dir).expanduser() if args.base_dir else None
            try:
                value = dispatcher.checkout_next(
                    args.worker,
                    tuple(sorted(set(args.capability))),
                    args.kind,
                    base,
                    args.dispatch,
                    resource=args.resource,
                    resume_dispatch=args.resume_dispatch,
                )
                if value.get("status") == "runtime-drift-blocked":
                    emit(value, args.json)
                    return 2
            except NoEligibleTask as exc:
                value = {
                    "status": "no-eligible-task",
                    "detail": str(exc),
                    "explain_next": dispatcher.explain_next(
                        set(args.capability), resource=args.resource
                    ),
                }
                emit(value, args.json)
                return 1
        elif args.command == "runs":
            value = _runs_with_heartbeat_projections(store, store.list_runs())
        elif args.command == "run":
            run = store.run(args.run_id)
            if args.summary:
                fields = (
                    "run_id", "task_id", "worker_id", "state", "external_state",
                    "external_system", "attempt", "updated_at", "task_sha256",
                )
                value = {field: run[field] for field in fields}
                value["reservation_count"] = len(run["reservations"])
            elif args.progress:
                value = _run_progress(store, run)
            else:
                value = _runs_with_heartbeat_projections(store, [run])[0]
        elif args.command == "bind":
            value = store.bind(args.run_id, args.system, args.external_id)
        elif args.command == "heartbeat":
            bound_value_arguments = (
                args.activity_id,
                args.task_id,
                args.task_sha256,
                args.plan_sha256,
                args.envelope_sha256,
                args.external_system,
                args.external_id,
                args.external_state,
                args.external_observed_at,
            )
            bound_arguments_provided = args.external_unbound or any(
                item is not None for item in bound_value_arguments
            )
            if not args.bound_activity and bound_arguments_provided:
                raise StateError("bound activity arguments require --bound-activity")
            if args.bound_activity:
                from .bound_activity import bound_activity_heartbeat

                required = {
                    "activity-id": args.activity_id,
                    "task-id": args.task_id,
                    "worker": args.worker,
                    "task-sha256": args.task_sha256,
                    "plan-sha256": args.plan_sha256,
                    "envelope-sha256": args.envelope_sha256,
                }
                missing = [name for name, item in required.items() if not item]
                if missing:
                    raise StateError("bound activity heartbeat requires " + ", ".join(missing))
                value = bound_activity_heartbeat(
                    store,
                    root,
                    args.run_id,
                    activity_id=args.activity_id,
                    task_id=args.task_id,
                    worker_id=args.worker,
                    task_sha256=args.task_sha256,
                    plan_sha256=args.plan_sha256,
                    envelope_sha256=args.envelope_sha256,
                    external_unbound=args.external_unbound,
                    external_system=args.external_system,
                    external_id=args.external_id,
                    external_state=args.external_state,
                    external_observed_at=args.external_observed_at,
                    adapter_registry=adapter_registry,
                )
            else:
                value = store.heartbeat(args.run_id, args.worker)
        elif args.command in {
            "orphan-resume", "active-scope-preview", "active-scope-prepare", "active-scope-apply",
        }:
            amendment = _orphan_scope_amendment_request(args)
            scope_action = {
                "orphan-resume": dispatcher.resume_orphaned_run,
                "active-scope-preview": dispatcher.preview_active_scope,
                "active-scope-prepare": dispatcher.prepare_active_scope,
                "active-scope-apply": dispatcher.apply_active_scope,
            }[args.command]
            options = {}
            if args.command == "active-scope-prepare":
                options["preview_sha256"] = args.preview_sha256
            elif args.command == "active-scope-apply":
                try:
                    options["prior_snapshots"] = json.loads(args.prior_snapshots_json)
                except ValueError as exc:
                    raise StateError("invalid scope parent snapshots JSON") from exc
            value = scope_action(
                args.run_id,
                **options,
                worker_id=args.worker,
                expected_updated_at=args.expected_updated_at,
                expected_task_sha256=args.expected_task_sha256,
                expected_plan_sha256=args.expected_plan_sha256,
                expected_envelope_sha256=args.expected_envelope_sha256,
                resource_db=DEFAULT_GRABOWSKI_RESOURCE_DB,
                **({"scope_amendment": amendment} if amendment is not None else {}),
            )
        elif args.command == "claim-expand":
            value = dispatcher.expand_claim(
                args.run_id,
                Claim(args.resource, args.mode, args.amount, args.isolation),
                args.reason,
            )
        elif args.command == "reconcile":
            if canonical_snapshot_selected and coordination_binding is not None:
                # The canonical snapshot is exactly the merged main the runtime
                # refresh deployed: publish its new TaskSpecs missing-only.
                merged_task_intake = intake_merged_task_specs(registry, store)
            else:
                merged_task_intake = {
                    "kind": "bureau_merged_task_intake",
                    "status": "skipped",
                    "reason": "registry-is-not-the-canonical-runtime-snapshot",
                }
            acceptance_closeout = reconcile_state_evidence(registry, store)
            runtime_reconcile = dispatcher.reconcile(args.stale_after)
            # Preserve acceptance before stale-worker retirement for unbound runs.
            # Only newly verified Grabowski executions need their first evidence read.
            observations = acceptance_closeout.get("observations", [])
            verified = set(runtime_reconcile.get("verifying", ()))
            ready = [
                item["run_id"] for item in observations
                if item.get("reason") == "grabowski-execution-pending"
                and item["run_id"] in verified
            ]
            if ready:
                final = reconcile_state_evidence(registry, store, run_ids=ready)
                updates = {item["run_id"]: item for item in final["observations"]}
                acceptance_closeout["observations"] = [
                    updates.get(item["run_id"], item) for item in observations
                ]
                acceptance_closeout["terminalized_count"] += final["terminalized_count"]
                acceptance_closeout["open_count"] += final["open_count"] - len(ready)
                acceptance_closeout["post_dispatch_retirement"] = final["evidence_retirement"]
            value = {
                **runtime_reconcile,
                "acceptance_closeout": acceptance_closeout,
                "merged_task_intake": merged_task_intake,
            }
        elif args.command == "acceptance-record":
            item = read_manual_progress_item(Path(args.evidence)) if args.evidence else None
            value = record_manual_acceptance_progress(
                store, args.run_id, args.criterion_id, worker_id=args.worker_id,
                item=item, reuse_from=args.reuse_from,
                expected_existing_sha256=args.expected_existing_sha256,
            )
        elif args.command == "acceptance-authenticate":
            value = record_manual_acceptance_authentication(
                store,
                args.run_id,
                args.criterion_id,
                expected_evidence_sha256=args.expected_evidence_sha256,
                reviewer=args.reviewer,
            )
        elif args.command == "verification-successor-bind":
            from .v2 import bind_verification_successor

            value = bind_verification_successor(
                store, args.run_id,
                successor_worker_id=args.successor_worker_id,
                expected_producer=args.expected_producer,
                approval_source=args.approval_source,
            )
        elif args.command == "pr-head-successor-bind":
            from .v2 import bind_pr_head_successor

            value = bind_pr_head_successor(
                store, args.run_id, approval_source=args.approval_source,
            )
        elif args.command == "runtime-closeout-prepare":
            value = runtime_closeout_prepare(store, args.run_id)
        elif args.command == "complete":
            if args.exact_runtime:
                value = runtime_closeout(
                    store,
                    args.run_id,
                    Path(args.evidence),
                )
            else:
                evidence = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
                value = complete_run(registry, store, args.run_id, evidence)
        elif args.command == "fail":
            value = fail_run(store, args.run_id, args.error)
        elif args.command == "handoff":
            if args.retire_published_pr is not None:
                from .v2 import record_native_pr_writer_retirement

                if not args.expected_head or not args.retirement_sha256:
                    raise StateError(
                        "native PR retirement requires exact head and evidence binding"
                    )
                value = record_native_pr_writer_retirement(
                    registry, store, args.run_id, args.retire_published_pr,
                    args.expected_head, args.retirement_sha256,
                )
            elif args.confirm_pr_release:
                from .v2 import reconcile_pr_handoff_release

                if args.expected_head or args.retirement_sha256:
                    raise StateError("native PR release confirmation derives its own binding")
                value = reconcile_pr_handoff_release(store, args.run_id)
            else:
                if args.expected_head or args.retirement_sha256:
                    raise StateError("PR retirement arguments require --retire-published-pr")
                value = grabowski_handoff(registry, store, args.run_id)
        elif args.command == "workspace-create":
            base = Path(args.base_dir).expanduser() if args.base_dir else None
            value = create_workspace(registry, store, args.run_id, base)
        elif args.command == "workspace-status":
            value = workspace_status(store, args.run_id)
        elif args.command == "workspace-cleanup":
            value = cleanup_workspace(
                store, args.run_id, args.force, missing_only=args.missing_only
            )
        elif args.command == "workspace-preserve":
            value = preserve_workspace(store, args.run_id, args.reason)
        elif args.command == "verification-stamp":
            value = verification_stamp(dispatcher.registry, store, args.task_id)
        else:
            raise AssertionError(args.command)
        emit(value, args.json)
        return 0
    except NoEligibleTask as exc:
        emit({"status": "no-eligible-task", "detail": str(exc)}, args.json)
        return 3
    except OperatorIntakeError as exc:
        emit(exc.payload(), args.json)
        return 2
    except RunStateConflict as exc:
        emit(exc.payload(), args.json)
        return 2
    except ApprovalRequired as exc:
        if args.json:
            emit(exc.payload(), True)
        else:
            print(f"bureau: {exc}", file=sys.stderr)
        return 2
    except StateError as exc:
        if getattr(args, "command", "").startswith("operator-"):
            emit(
                OperatorIntakeError(
                    "operator-intake-invalid",
                    str(exc),
                ).payload(),
                bool(args.json or args.json_envelope),
            )
            return 2
        _emit_cli_error(args, exc, code="state-error")
        return 2
    except BureauError as exc:
        _emit_cli_error(args, exc, code="bureau-error")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
