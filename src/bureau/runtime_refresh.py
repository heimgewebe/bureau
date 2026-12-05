"""Gated, one-shot refresh of the immutable Bureau runtime.

The observer is read-only with respect to Git, Registry truth and the deployed
runtime.  The apply path requires an explicit hash-bound intent plus an externally
supplied owner/task binding verified against live Grabowski leases.  It never retries
an attempt whose durable
start record already exists.
"""

from __future__ import annotations

import argparse
import ast
import base64
import contextlib
import contextvars
import fcntl
import functools
import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import legacy, registry_snapshot

SCHEMA_VERSION = 1
RESERVED_EXECUTOR_AUTHORITY_MODE = "reserved_executor"
DEFAULT_REPOSITORY = "heimgewebe/bureau"
DEFAULT_REMOTE_URL = "git@github.com:heimgewebe/bureau.git"
DEFAULT_REQUIRED_CHECKS = (
    "validate (3.10)",
    "validate (3.12)",
    "registry-registration-preflight/freshness",
)
DEFAULT_AUTHORITY_ADOPTION_REQUIRED_CHECKS = DEFAULT_REQUIRED_CHECKS
DEFAULT_SLO_SECONDS = 5400
DEFAULT_INTENT_TTL_SECONDS = 900
DEFAULT_MIN_LEASE_REMAINING_SECONDS = 600
DEFAULT_MIN_RUNTIME_APPROVAL_REMAINING_SECONDS = DEFAULT_MIN_LEASE_REMAINING_SECONDS
DEFAULT_MIN_LEGACY_CUTOVER_REMAINING_SECONDS = 30
DEFAULT_RUNTIME_REFRESH_STATE_ROOT = Path(
    os.environ.get(
        "BUREAU_RUNTIME_REFRESH_STATE_ROOT",
        "~/.local/state/bureau/runtime-refresh",
    )
).expanduser()
DEFAULT_BUREAU_STATE_ROOT = legacy.default_state_dir()
DEFAULT_BUREAU_STATE_DB = DEFAULT_BUREAU_STATE_ROOT / "bureau.sqlite3"
GRABOWSKI_RESOURCE_LEASE_CONTRACT_METADATA_KEY = "resource_lease_contract_version"
SUPPORTED_GRABOWSKI_RESOURCE_LEASE_CONTRACTS = frozenset({"1"})
DEFAULT_GRABOWSKI_RESOURCE_DB = Path("~/.local/state/grabowski/resources.sqlite3").expanduser()
MAX_JSON_BYTES = 256 * 1024
MAX_RUNTIME_AUTHORITY_HISTORY_INTENTS = 4096
MAX_RUNTIME_BACKUP_ARTIFACT_DIRS = 4096
MAX_HISTORICAL_RUNTIME_ARTIFACT_BYTES = 4 * 1024 * 1024
MAX_GITHUB_FIRST_PARENT_LAG_COMMITS = 100
GITHUB_PREFLIGHT_RETRY_DELAYS_SECONDS = (0.5, 1.5)
RUNTIME_LAUNCHER_MANAGED_MARKER = "# managed-by: heimgewebe-bureau-runtime-v1"
RUNTIME_MANIFEST_PAYLOAD_DIGEST_FIELD = "manifest_payload_sha256"
RUNTIME_LAUNCHER_ENTRYPOINTS = (
    ("bureau", "bureau.cli"),
    ("bureau-runtime-refresh", "bureau.runtime_refresh"),
    ("bureau-status-capsule", "bureau.status_capsule"),
)
RUNTIME_SCHEDULER_NAMES = (
    "bureau-halfhour-operator",
    "bureau-curator",
    "bureau-operator-control",
    "bureau-verifier-control",
    "bureau-closure-planner",
    "bureau-task-supply",
)
REQUIRED_RUNTIME_TIMER = "bureau-task-supply"
DEFAULT_USER_SYSTEMD_UNIT_ROOT = Path("~/.config/systemd/user").expanduser()
DEFAULT_RUNTIME_LIBEXEC_ROOT = Path("~/.local/libexec").expanduser()
SYSTEMD_TIMER_PROPERTIES = (
    "LoadState",
    "UnitFileState",
    "ActiveState",
    "SubState",
    "FragmentPath",
)
SYSTEMD_SERVICE_PROPERTIES = (
    "LoadState",
    "UnitFileState",
    "ActiveState",
    "SubState",
    "FragmentPath",
    "Result",
)
SCHEDULER_RECONVERGEABLE_READBACK_CODES = frozenset(
    {
        "scheduler-readback-fragment-replaceable",
        "scheduler-readback-fragment-mismatch",
        "scheduler-readback-load-state-invalid",
        "scheduler-required-timer-invalid",
        "scheduler-timer-intent-drift",
    }
)
RUNTIME_AUTHORITY_SCHEMA_VERSION = 1
RUNTIME_AUTHORITY_MODE = "single-use-target-bound"
RUNTIME_AUTHORITY_MODE_SOURCE_PRECONDITION = "single-use-target-bound-source-precondition-v1"
RUNTIME_AUTHORITY_SUPPORTED_MODES = frozenset(
    {RUNTIME_AUTHORITY_MODE, RUNTIME_AUTHORITY_MODE_SOURCE_PRECONDITION}
)
RUNTIME_AUTHORITY_TARGET_BINDING = "candidate.target_sha256"
RUNTIME_AUTHORITY_ALLOWED_STATES = ("ready", "active")
RUNTIME_AUTHORITY_BINDING_KIND = "bureau_runtime_refresh_authority_target_binding"
RUNTIME_AUTHORITY_PROTECTED_PUBLICATION_ACCEPTANCE_ID = (
    "protected-publication-and-missing-only-adoption"
)
RUNTIME_AUTHORITY_POST_PUBLICATION_ACTIVATION_LEGACY_CUTOFF = datetime(
    2026, 9, 1, 6, 19, 42, tzinfo=timezone.utc
)
RUNTIME_AUTHORITY_ACTIVATION_OBSERVATION_FIELD = (
    "protected_publication_activation_observation"
)
RUNTIME_AUTHORITY_ACTIVATION_EVIDENCE_KIND = (
    "bureau_runtime_refresh_protected_publication_activation_evidence"
)
RUNTIME_AUTHORITY_ACTIVATION_EVIDENCE_REQUIRED_FIELDS = frozenset(
    {
        "schema_version",
        "kind",
        "task_id",
        "adoption_revision",
        "adoption_spec_sha256",
        "activation_spec_sha256",
        "idempotency_key",
        "publication_pr",
        "publication_merge_commit",
        "target_main_commit",
        "task_file_sha256",
        "target_sha256",
        "observation_sha256",
        "observation",
        "installed_runtime_validation_sha256",
        "installed_runtime_validation",
        "evidence_sha256",
    }
)
RUNTIME_AUTHORITY_ACTIVATION_OBSERVATION_REQUIRED_FIELDS = frozenset(
    {
        "schema_version",
        "kind",
        "repository",
        "main_commit",
        "pull_request",
        "merged_at",
        "required_checks",
        "check_summary",
        "deployed_source_commit",
        "deployed_manifest_sha256",
        "source_ancestry",
        "runtime_source_identity",
        "lag_commits",
        "scheduler_target_state",
        "age_seconds",
        "slo_seconds",
        "status",
        "reason_codes",
        "recovery_action",
        "observed_at",
        "does_not_establish",
        "target_sha256",
        "observation_sha256",
    }
)
RUNTIME_AUTHORITY_ACTIVATION_OBSERVATION_DOES_NOT_ESTABLISH = [
    "deployment_authority",
    "external_lease_liveness",
    "future_main_stability",
    "runtime_semantic_correctness",
]
RUNTIME_AUTHORITY_ACTIVATION_EVIDENCE_LEGACY_CUTOFF = datetime(
    2026, 9, 2, 0, 0, 0, tzinfo=timezone.utc
)
# Immutable package-tree identities from protected activation receipts produced by
# runtimes whose observation contract still reported manual authorization.  This
# allowlist grants replay compatibility only; it is not runtime-mutation authority.
RUNTIME_AUTHORITY_LEGACY_AUTHORIZATION_PACKAGE_TREE_SHA256S = frozenset(
    {
        "0d2a1acb029dda2fa4c419a8cb7e9de885ddf9e60cd03a271e6c3232507e8f0c",
        "19119c74435954fecfc3a06d6b1388ee58b97f410e9c176003ec8080c9741a3f",
        "3f0a3c8b82c2357ebea988f799ee8dd27747e732df64786d5cd0181f1f7d7b10",
        "591718b031383c305a56dcfe88d58a7673b04ee1af5d0c8cd9b07fa8616e1b45",
        "5ebaf6efdf75f7daec24b4d9655833053fa0807e2043757ba64769ebb6d702e6",
        "6f6bcd599a4f5fee6cae9b5e808be017730f5eb6548c74f9e78429964a8028af",
        "82bcd95f54957191fb40b3ec1d99782ba5a2a9119afb15de96db9f5737bec8d6",
        "a7bc6a89280ac3dfa35444d191cd6fb2dc745fa59529378ab5533669ccb09b9d",
        "df7a31d0688902c2d639023d1abcfdb2942195f3428103751ea9a502fd6035c4",
        "e2deb06512948f16d5d6293ed6759dddeab27e856d6df4552e3e573609bf0a95",
        "fc225dcd69097e448d62303e35d559b113e76368d0a9ccee8dc9d87467767992",
    }
)
RUNTIME_AUTHORITY_CONSUMPTION_KIND = "bureau_runtime_refresh_authority_consumption"
RUNTIME_AUTHORITY_CLOSEOUT_KIND = "bureau_runtime_refresh_no_run_closeout"
RUNTIME_AUTHORITY_UNUSED_CLOSEOUT_KIND = (
    "bureau_runtime_refresh_unused_authority_closeout"
)
RUNTIME_AUTHORITY_INCIDENT_CLOSEOUT_KIND = "bureau_runtime_refresh_multi_use_incident_closeout"
RUNTIME_AUTHORITY_NO_RUN_ACCEPTANCE_KIND = "bureau_runtime_refresh_no_run_acceptance_contract"
RUNTIME_AUTHORITY_NO_RUN_ACCEPTANCE_EVIDENCE_KIND = (
    "bureau_runtime_refresh_no_run_acceptance_evidence"
)
RUNTIME_AUTHORITY_NO_RUN_ACCEPTANCE_VERIFIER = "runtime-refresh-no-run-evidence-v1"
RUNTIME_AUTHORITY_STANDBY_ID_PREFIX = "BUREAU-RUNTIME-REFRESH-STANDBY-"
RUNTIME_AUTHORITY_STANDBY_KIND = "bureau_runtime_refresh_standby_successor"
RUNTIME_AUTHORITY_STANDBY_SOURCE = "runtime-refresh-standby-successor"
RUNTIME_AUTHORITY_STANDBY_IDEMPOTENCY_PREFIX = "runtime-refresh-standby-successor:"
RUNTIME_AUTHORITY_STANDBY_EVIDENCE_CLASSES = frozenset(
    {
        "approval-intent",
        "runtime-result",
        "single-use-history",
        "immutable-readback",
        "state-store-integrity",
        "lease-release",
        "run-lifecycle",
        "source-precondition",
    }
)
RUNTIME_AUTHORITY_STANDBY_AUTHORITY_FIELDS = (
    "schema_version",
    "mode",
    "single_use",
    "required_action_class",
    "required_approval_level",
    "required_claim_resource",
    "required_task_state",
    "target_binding",
    "forbid_foreign_task_substitution",
    "forbid_historical_target_reuse",
    "successor_task_required_after_terminal",
    "source_precondition",
    "no_run_closeout_acceptance",
)
RUNTIME_AUTHORITY_NO_RUN_EVIDENCE_CLASSES = frozenset(
    {
        "approval-intent",
        "runtime-result",
        "single-use-history",
        "immutable-readback",
        "state-store-integrity",
        "lease-release",
        "run-lifecycle",
        "source-precondition",
        "protected-publication-adoption",
        "registry-resource-intake",
    }
)


class RuntimeRefreshError(RuntimeError):
    """A typed fail-closed runtime refresh error."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def isoformat(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise RuntimeRefreshError("invalid-timestamp", f"invalid timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise RuntimeRefreshError("naive-timestamp", f"timestamp has no timezone: {value!r}")
    return parsed.astimezone(timezone.utc)


def canonical_bytes(value: Any) -> bytes:
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    ).encode()


def stable_launcher_bytes(
    manifest_path: Path,
    entrypoint: str = "bureau.cli",
) -> bytes:
    """Render the deployment-independent Bureau bootstrap launcher.

    The launcher validates the manifest canonical bytes and payload digest
    before it consumes any runtime paths, then retains the existing
    module/package-tree verification.  The raw manifest digest is
    still exported to the runtime identity layer, but it is no longer embedded
    in launcher bytes and therefore does not force a launcher rewrite for every
    ordinary deployment.
    """
    # Prefer the isolated Bureau runtime; keep fresh non-venv installs executable.
    runtime_python = manifest_path.parent / "venv" / "bin" / "python"
    interpreter = runtime_python if runtime_python.is_file() else Path(sys.executable)
    return f"""#!/usr/bin/env -S {shlex.quote(str(interpreter))} -I
{RUNTIME_LAUNCHER_MANAGED_MARKER}
import hashlib
import importlib
import json
import os
import sys
from pathlib import Path

manifest_path = Path({str(manifest_path)!r})
manifest_digest_field = {RUNTIME_MANIFEST_PAYLOAD_DIGEST_FIELD!r}
if manifest_path.is_symlink() or not manifest_path.is_file():
    raise SystemExit("bureau runtime manifest is not a regular file")
manifest_bytes = manifest_path.read_bytes()
observed_manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
try:
    manifest = json.loads(manifest_bytes)
    if manifest["schema_version"] != 1 or manifest["kind"] != "bureau_runtime_deployment":
        raise ValueError("unsupported manifest contract")
    canonical_manifest_bytes = (
        json.dumps(
            manifest,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\\n"
    ).encode()
    if manifest_bytes != canonical_manifest_bytes:
        raise ValueError("manifest digest mismatch: manifest bytes are not canonical")
    manifest_payload = dict(manifest)
    expected_manifest_payload_sha256 = manifest_payload.pop(manifest_digest_field)
    if (
        not isinstance(expected_manifest_payload_sha256, str)
        or len(expected_manifest_payload_sha256) != 64
        or any(
            character not in "0123456789abcdef"
            for character in expected_manifest_payload_sha256
        )
    ):
        raise ValueError("manifest payload digest is invalid")
    rendered_payload = (
        json.dumps(
            manifest_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\\n"
    ).encode()
    if hashlib.sha256(rendered_payload).hexdigest() != expected_manifest_payload_sha256:
        raise ValueError("manifest payload digest mismatch")
    release = Path(manifest["immutable_release_path"]).resolve()
    module = Path(manifest["module_path"]).resolve()
    expected_module_sha256 = manifest["module_sha256"]
    expected_tree_sha256 = manifest["package_tree_sha256"]
    canonical_registry_root = Path(manifest["canonical_registry_root"]).resolve()
    canonical_registry_inventory = Path(manifest["canonical_registry_inventory_path"]).resolve()
except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
    raise SystemExit(f"bureau runtime manifest invalid: {{exc}}")
if module.is_symlink() or not module.is_file():
    raise SystemExit("bureau runtime module is not a regular file")
if hashlib.sha256(module.read_bytes()).hexdigest() != expected_module_sha256:
    raise SystemExit("bureau runtime module digest mismatch")
try:
    module.relative_to(release)
except ValueError:
    raise SystemExit("bureau runtime module escaped immutable release")
pyproject = release / "pyproject.toml"
packages = [release / "src/bureau", release / "src/bureau_cycle"]
schemas = release / "schemas"
systemd = release / "ops/systemd"
schema_paths = sorted(schemas.glob("*.json")) if schemas.is_dir() else []
if (
    pyproject.is_symlink()
    or not pyproject.is_file()
    or schemas.is_symlink()
    or not schemas.is_dir()
    or not schema_paths
    or systemd.is_symlink()
    or not systemd.is_dir()
    or any(package.is_symlink() or not package.is_dir() for package in packages)
):
    raise SystemExit("bureau runtime package tree is incomplete")
digest = hashlib.sha256()
scheduler_names = {RUNTIME_SCHEDULER_NAMES!r}
paths = [
    pyproject,
    *schema_paths,
    *(path for package in packages for path in sorted(package.rglob("*.py"))),
    *(systemd / (name + ".service") for name in scheduler_names),
    *(systemd / (name + ".timer") for name in scheduler_names),
    *(systemd / "libexec" / name for name in scheduler_names),
]
for path in paths:
    if path.is_symlink() or not path.is_file():
        raise SystemExit("bureau runtime package tree contains a non-regular file")
    relative = path.relative_to(release).as_posix().encode()
    content = path.read_bytes()
    digest.update(len(relative).to_bytes(4, "big"))
    digest.update(relative)
    digest.update(b"x" if path.stat().st_mode & 0o111 else b"-")
    digest.update(len(content).to_bytes(8, "big"))
    digest.update(content)
if digest.hexdigest() != expected_tree_sha256:
    raise SystemExit("bureau runtime package tree digest mismatch")
if not canonical_registry_root.is_dir() or canonical_registry_root.is_symlink():
    raise SystemExit("bureau canonical Registry snapshot is invalid")
if not canonical_registry_inventory.is_file() or canonical_registry_inventory.is_symlink():
    raise SystemExit("bureau canonical Registry inventory is invalid")
sys.path.insert(0, str(release / "src"))
os.environ["BUREAU_RUNTIME_MANIFEST"] = str(manifest_path)
os.environ["BUREAU_RUNTIME_MANIFEST_SHA256"] = observed_manifest_sha256
os.environ["BUREAU_REGISTRY_ROOT"] = str(canonical_registry_root)
os.environ["BUREAU_REGISTRY_ROOT_MODE"] = "canonical-runtime-default"
os.environ.setdefault("BUREAU_JSON_ENVELOPE", "1")
module = importlib.import_module({entrypoint!r})
raise SystemExit(module.main())
""".encode()


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def payload_digest(value: dict[str, Any], field: str) -> str:
    payload = dict(value)
    payload.pop(field, None)
    return sha256_bytes(canonical_bytes(payload))


def bind_digest(value: dict[str, Any], field: str) -> dict[str, Any]:
    bound = dict(value)
    bound[field] = payload_digest(bound, field)
    return bound


def verify_digest(value: dict[str, Any], field: str) -> None:
    observed = value.get(field)
    expected = payload_digest(value, field)
    if observed != expected:
        raise RuntimeRefreshError(
            "digest-mismatch",
            f"{field} does not match payload",
            details={"expected": expected, "observed": observed},
        )


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write(
    path: Path,
    data: bytes,
    mode: int = 0o600,
    *,
    staging_path: Path | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if staging_path is None:
        temporary = path.parent / f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex}"
    else:
        temporary = staging_path
        if temporary == path or temporary.parent != path.parent:
            raise RuntimeRefreshError(
                "atomic-staging-path-invalid",
                "atomic staging path must be a distinct sibling of the target",
                details={"path": str(path), "staging_path": str(temporary)},
            )
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        if temporary.exists():
            temporary.unlink()


def create_only(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        _fsync_directory(path.parent)
    except Exception:
        if path.exists() and path.stat().st_size == 0:
            path.unlink()
        raise


def read_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise RuntimeRefreshError("invalid-json-path", f"not a regular file: {path}")
    if path.stat().st_size > MAX_JSON_BYTES:
        raise RuntimeRefreshError("json-too-large", f"JSON file exceeds limit: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeRefreshError("invalid-json", f"cannot read JSON: {path}") from exc
    if not isinstance(value, dict):
        raise RuntimeRefreshError("invalid-json-object", f"JSON root is not an object: {path}")
    return value


def _run(
    argv: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 60,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv,
            cwd=cwd,
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise
    except OSError as exc:
        raise RuntimeRefreshError(
            "command-unavailable",
            f"failed to start {argv[0]}",
            details={"argv": argv, "error": str(exc)},
        ) from exc


def _require_command(result: subprocess.CompletedProcess[str], argv: list[str]) -> str:
    if result.returncode:
        raise RuntimeRefreshError(
            "command-failed",
            f"command failed: {argv[0]}",
            details={
                "argv": argv,
                "returncode": result.returncode,
                "stdout": result.stdout[-4000:],
                "stderr": result.stderr[-4000:],
            },
        )
    return result.stdout.strip()


def gh_json(arguments: list[str], *, timeout: float = 60) -> Any:
    argv = ["gh", *arguments]
    output = _require_command(_run(argv, timeout=timeout), argv)
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise RuntimeRefreshError(
            "github-json-invalid",
            "GitHub command returned invalid JSON",
            details={"argv": argv, "output": output[-4000:]},
        ) from exc


def _github_arguments_are_read_only(arguments: list[str]) -> bool:
    if len(arguments) >= 2 and arguments[:2] == ["pr", "view"]:
        return True
    if not arguments or arguments[0] != "api":
        return False

    explicit_method_seen = False
    index = 1
    while index < len(arguments):
        item = arguments[index]
        method: str | None = None
        if item in {"-X", "--method"}:
            if index + 1 >= len(arguments):
                return False
            method = arguments[index + 1].upper()
            index += 2
        elif item.startswith("--method="):
            method = item.split("=", 1)[1].upper()
            index += 1
        elif item.startswith("-X") and item != "-X":
            method = item[2:].upper()
            index += 1
        else:
            if (
                item in {"-f", "-F", "--field", "--raw-field", "--input"}
                or item.startswith(("-f", "-F", "--field=", "--raw-field=", "--input="))
            ):
                return False
            index += 1
            continue
        if explicit_method_seen or method != "GET":
            return False
        explicit_method_seen = True
    return True


def _github_http_503(error: RuntimeRefreshError) -> bool:
    if error.code != "command-failed":
        return False
    text = f"{error.details.get('stdout', '')}\n{error.details.get('stderr', '')}"
    return any(
        marker in text
        for marker in (
            "HTTP 503",
            "503 Service Unavailable",
            '"status": "503"',
            '"status":"503"',
        )
    )


def gh_preflight_json(
    arguments: list[str],
    *,
    timeout: float = 60,
    sleeper: Callable[[float], None] = time.sleep,
) -> Any:
    """Read GitHub with bounded 503 retry only for positively read-only command shapes."""
    if not _github_arguments_are_read_only(arguments):
        return gh_json(arguments, timeout=timeout)

    for attempt in range(len(GITHUB_PREFLIGHT_RETRY_DELAYS_SECONDS) + 1):
        try:
            return gh_json(arguments, timeout=timeout)
        except RuntimeRefreshError as exc:
            if (
                not _github_http_503(exc)
                or attempt >= len(GITHUB_PREFLIGHT_RETRY_DELAYS_SECONDS)
            ):
                raise
            sleeper(GITHUB_PREFLIGHT_RETRY_DELAYS_SECONDS[attempt])
    raise AssertionError("bounded GitHub preflight retry loop exhausted unexpectedly")


def _github_compare_not_found(error: RuntimeRefreshError) -> bool:
    if error.code != "command-failed":
        return False
    argv = error.details.get("argv")
    if not isinstance(argv, list) or not any(
        isinstance(item, str) and "/compare/" in item for item in argv
    ):
        return False
    text = f"{error.details.get('stdout', '')}\n{error.details.get('stderr', '')}"
    return "HTTP 404" in text or ("Not Found" in text and '"status":"404"' in text)


def _first_parent_lag_commits(
    *,
    repository: str,
    deployed: str,
    main_commit: str,
    github: Callable[[list[str]], Any],
) -> int | None:
    current = main_commit
    seen: set[str] = set()
    for lag in range(MAX_GITHUB_FIRST_PARENT_LAG_COMMITS + 1):
        if current == deployed:
            return lag
        if lag == MAX_GITHUB_FIRST_PARENT_LAG_COMMITS or current in seen:
            return None
        seen.add(current)
        detail = github(["api", f"repos/{repository}/commits/{current}"])
        if not isinstance(detail, dict) or detail.get("sha") != current:
            return None
        parents = detail.get("parents")
        if not isinstance(parents, list) or not parents or not isinstance(parents[0], dict):
            return None
        parent = parents[0].get("sha")
        if not isinstance(parent, str) or len(parent) != 40:
            return None
        current = parent
    return None


def _registered_source_ancestry_proof(
    *,
    repository: str,
    registered_source_commit: str,
    deployed_source_commit: str,
    github: Callable[[list[str]], Any],
) -> dict[str, Any]:
    proof: dict[str, Any] = {
        "schema_version": 1,
        "status": (
            "proven"
            if registered_source_commit == deployed_source_commit
            else "unproven"
        ),
        "method": (
            "same-commit"
            if registered_source_commit == deployed_source_commit
            else "pending"
        ),
        "registered_source_commit": registered_source_commit,
        "deployed_source_commit": deployed_source_commit,
        "compare_status": (
            "identical" if registered_source_commit == deployed_source_commit else None
        ),
        "ahead_by": 0 if registered_source_commit == deployed_source_commit else None,
        "behind_by": 0 if registered_source_commit == deployed_source_commit else None,
        "merge_base_commit": (
            registered_source_commit
            if registered_source_commit == deployed_source_commit
            else None
        ),
    }
    if registered_source_commit == deployed_source_commit:
        return proof

    try:
        compare = github(
            [
                "api",
                f"repos/{repository}/compare/{registered_source_commit}...{deployed_source_commit}",
            ]
        )
    except RuntimeRefreshError as exc:
        if not _github_compare_not_found(exc):
            raise
        lag_commits = _first_parent_lag_commits(
            repository=repository,
            deployed=registered_source_commit,
            main_commit=deployed_source_commit,
            github=github,
        )
        if lag_commits is None or lag_commits <= 0:
            return {**proof, "status": "unproven", "method": "first-parent-walk"}
        return {
            **proof,
            "status": "proven",
            "method": "first-parent-walk",
            "ahead_by": lag_commits,
            "behind_by": 0,
            "merge_base_commit": registered_source_commit,
        }

    compare_status = compare.get("status") if isinstance(compare, dict) else None
    ahead_by = compare.get("ahead_by") if isinstance(compare, dict) else None
    behind_by = compare.get("behind_by") if isinstance(compare, dict) else None
    merge_base = compare.get("merge_base_commit") if isinstance(compare, dict) else None
    merge_base_commit = merge_base.get("sha") if isinstance(merge_base, dict) else None
    compare_shape_valid = (
        isinstance(compare_status, str)
        and isinstance(ahead_by, int)
        and not isinstance(ahead_by, bool)
        and isinstance(behind_by, int)
        and not isinstance(behind_by, bool)
        and isinstance(merge_base_commit, str)
    )
    if (
        compare_shape_valid
        and compare_status == "ahead"
        and ahead_by > 0
        and behind_by == 0
        and merge_base_commit == registered_source_commit
    ):
        return {
            **proof,
            "status": "proven",
            "method": "github-compare",
            "compare_status": compare_status,
            "ahead_by": ahead_by,
            "behind_by": behind_by,
            "merge_base_commit": merge_base_commit,
        }
    return {
        **proof,
        "status": "rejected" if compare_shape_valid else "unproven",
        "method": "github-compare",
        "compare_status": compare_status,
        "ahead_by": ahead_by,
        "behind_by": behind_by,
        "merge_base_commit": merge_base_commit,
    }


def load_manifest(path: Path) -> tuple[dict[str, Any], str]:
    no_follow = getattr(os, "O_NOFOLLOW", None)
    nonblocking = getattr(os, "O_NONBLOCK", None)
    if (
        not isinstance(no_follow, int)
        or no_follow == 0
        or not isinstance(nonblocking, int)
        or nonblocking == 0
    ):
        raise RuntimeRefreshError(
            "invalid-json-path",
            "secure non-following manifest open is unavailable on this platform",
        )
    descriptor = -1
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | no_follow
            | nonblocking,
        )
    except OSError as exc:
        raise RuntimeRefreshError("invalid-json-path", f"not a regular file: {path}") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise RuntimeRefreshError(
                "invalid-json-path", f"not a regular file: {path}"
            )
        if metadata.st_size > MAX_JSON_BYTES:
            raise RuntimeRefreshError("json-too-large", f"JSON file exceeds limit: {path}")
        with os.fdopen(descriptor, "rb", closefd=True) as stream:
            descriptor = -1
            manifest_bytes = stream.read(MAX_JSON_BYTES + 1)
        if len(manifest_bytes) > MAX_JSON_BYTES:
            raise RuntimeRefreshError("json-too-large", f"JSON file exceeds limit: {path}")
        value = json.loads(manifest_bytes.decode("utf-8"))
    except RuntimeRefreshError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeRefreshError("invalid-json", f"cannot read JSON: {path}") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if not isinstance(value, dict):
        raise RuntimeRefreshError(
            "invalid-json-object",
            f"JSON root is not an object: {path}",
        )
    if value.get("kind") != "bureau_runtime_deployment":
        raise RuntimeRefreshError(
            "manifest-kind-invalid", "Bureau deployment manifest kind is invalid"
        )
    source_commit = value.get("source_commit")
    if not isinstance(source_commit, str) or len(source_commit) != 40:
        raise RuntimeRefreshError("manifest-source-invalid", "manifest source_commit is invalid")
    manifest_payload_sha256 = value.get(RUNTIME_MANIFEST_PAYLOAD_DIGEST_FIELD)
    if manifest_payload_sha256 is not None:
        expected = payload_digest(value, RUNTIME_MANIFEST_PAYLOAD_DIGEST_FIELD)
        if (
            not isinstance(manifest_payload_sha256, str)
            or len(manifest_payload_sha256) != 64
            or any(character not in "0123456789abcdef" for character in manifest_payload_sha256)
            or manifest_payload_sha256 != expected
        ):
            raise RuntimeRefreshError(
                "manifest-payload-digest-mismatch",
                "Bureau deployment manifest payload digest is invalid",
                details={"expected": expected, "observed": manifest_payload_sha256},
            )
    return value, sha256_bytes(manifest_bytes)


def _resolve_manifest_parent_preserving_leaf(path: Path) -> Path:
    expanded = path.expanduser()
    return expanded.parent.resolve() / expanded.name


def _validate_installed_runtime_activation_candidate(
    *,
    manifest_path: Path,
    expected_deployed_source_commit: str,
    approval_task_id: str,
    candidate: dict[str, Any],
) -> dict[str, Any]:
    """Validate one Ready candidate with the authenticated installed runtime code."""
    resolved_manifest_path = _resolve_manifest_parent_preserving_leaf(manifest_path)
    expected_manifest_path = _resolve_manifest_parent_preserving_leaf(
        Path("~/.local/share/bureau/deployment-manifest.json")
    )
    if resolved_manifest_path != expected_manifest_path:
        raise RuntimeRefreshError(
            "authority-activation-installed-runtime-manifest-noncanonical",
            "installed runtime validation requires the canonical deployment manifest",
            details={
                "observed_manifest_path": str(resolved_manifest_path),
                "expected_manifest_path": str(expected_manifest_path),
            },
        )
    manifest_path = resolved_manifest_path
    manifest, manifest_sha256 = load_manifest(manifest_path)
    source_commit = manifest.get("source_commit")
    release_id = manifest.get("release_id")
    if (
        source_commit != expected_deployed_source_commit
        or not isinstance(release_id, str)
        or not release_id
    ):
        raise RuntimeRefreshError(
            "authority-activation-installed-runtime-identity-drift",
            "installed runtime identity differs from the fresh activation observation",
            details={
                "expected_source_commit": expected_deployed_source_commit,
                "observed_source_commit": source_commit,
            },
        )
    release = _historical_nonsymlink_path(
        Path(str(manifest.get("immutable_release_path", ""))),
        label="installed immutable release",
    )
    expected_release = _historical_nonsymlink_path(
        manifest_path.parent / "releases" / release_id,
        label="expected installed immutable release",
    )
    if release != expected_release or not release.is_dir():
        raise RuntimeRefreshError(
            "authority-activation-installed-runtime-release-invalid",
            "installed runtime release path is not the manifest-bound immutable release",
        )
    observed_package_tree_sha256 = _historical_package_tree_sha256(release)
    if observed_package_tree_sha256 != manifest.get("package_tree_sha256"):
        raise RuntimeRefreshError(
            "authority-activation-installed-runtime-package-mismatch",
            "installed runtime package tree digest differs from the deployment manifest",
            details={
                "expected": manifest.get("package_tree_sha256"),
                "observed": observed_package_tree_sha256,
            },
        )
    module = _historical_nonsymlink_path(
        Path(str(manifest.get("module_path", ""))),
        label="installed runtime module",
    )
    try:
        module.relative_to(release)
    except ValueError as exc:
        raise RuntimeRefreshError(
            "authority-activation-installed-runtime-module-invalid",
            "installed runtime module escaped the immutable release",
        ) from exc
    observed_module_sha256 = _historical_artifact_sha256(
        module, label="installed runtime module"
    )
    if observed_module_sha256 != manifest.get("module_sha256"):
        raise RuntimeRefreshError(
            "authority-activation-installed-runtime-module-mismatch",
            "installed runtime module digest differs from the deployment manifest",
        )
    release_src = release / "src"
    script = (
        "import json,sys; "
        "sys.path.insert(0,sys.argv[1]); "
        "from bureau import runtime_refresh as rr; "
        "payload=json.load(sys.stdin); spec=payload['spec']; tid=payload['task_id']; "
        "metadata,authority,state=rr._validate_runtime_refresh_authority_contract("
        "spec=spec,approval_task_id=tid,allow_planned=False); "
        "publication=rr._validated_protected_publication_adoption_contract(spec); "
        "activation=rr._validated_post_publication_activation_contract(metadata); "
        "no_run=rr._validated_no_run_acceptance_contract(spec=spec,authority=authority); "
        "assert state=='ready' and publication is not None and activation is not None; "
        "print(json.dumps({'state':state,'publication_pr':publication.get('publication_pr'),"
        "'criterion_ids':sorted(no_run['criteria'])},sort_keys=True))"
    )
    payload = legacy.canonical_json(
        {"task_id": approval_task_id, "spec": json.loads(json.dumps(candidate))}
    )
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", script, str(release_src)],
            cwd=release,
            input=payload,
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeRefreshError(
            "authority-activation-installed-runtime-validator-unavailable",
            "installed runtime candidate validator could not run",
            details={"error": str(exc)},
        ) from exc
    if result.returncode != 0:
        raise RuntimeRefreshError(
            "authority-activation-installed-runtime-candidate-rejected",
            "installed runtime rejected the activated candidate before CAS",
            details={"stderr": result.stderr[-2000:]},
        )
    try:
        observed = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeRefreshError(
            "authority-activation-installed-runtime-validator-invalid",
            "installed runtime validator returned invalid JSON",
        ) from exc
    if (
        not isinstance(observed, dict)
        or observed.get("state") != "ready"
        or not isinstance(observed.get("criterion_ids"), list)
    ):
        raise RuntimeRefreshError(
            "authority-activation-installed-runtime-validator-invalid",
            "installed runtime validator result is incomplete",
        )
    from . import task_specs

    receipt = {
        "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
        "kind": "bureau_runtime_refresh_installed_activation_candidate_validation",
        "task_id": approval_task_id,
        "candidate_spec_sha256": task_specs.task_spec_digest(candidate),
        "installed_source_commit": source_commit,
        "deployment_manifest_sha256": manifest_sha256,
        "package_tree_sha256": observed_package_tree_sha256,
        "runtime_module_sha256": observed_module_sha256,
        "criterion_ids": list(observed["criterion_ids"]),
    }
    return bind_digest(receipt, "validation_sha256")


def _check_state(item: dict[str, Any]) -> str:
    raw = item.get("conclusion") or item.get("state") or item.get("status") or ""
    value = str(raw).upper()
    if value == "SUCCESS":
        return "success"
    if value in {"QUEUED", "PENDING", "IN_PROGRESS", "WAITING", "EXPECTED", "REQUESTED"}:
        return "pending"
    return "failure"


def summarize_required_checks(
    rollup: Any, required_checks: Iterable[str]
) -> dict[str, dict[str, Any]]:
    entries = rollup if isinstance(rollup, list) else []
    by_name: dict[str, list[str]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name") or entry.get("context")
        if not isinstance(name, str):
            continue
        by_name.setdefault(name, []).append(_check_state(entry))
    result: dict[str, dict[str, Any]] = {}
    for name in required_checks:
        states = by_name.get(name, [])
        if not states:
            state = "missing"
        elif "failure" in states:
            state = "failure"
        elif "pending" in states:
            state = "pending"
        else:
            state = "success"
        result[name] = {"state": state, "observed_states": states}
    return result


def _target_payload(observation: dict[str, Any]) -> dict[str, Any]:
    return {
        "repository": observation.get("repository"),
        "main_commit": observation.get("main_commit"),
        "pull_request": observation.get("pull_request"),
        "merged_at": observation.get("merged_at"),
        "required_checks": observation.get("required_checks"),
        "check_summary": observation.get("check_summary"),
        "deployed_source_commit": observation.get("deployed_source_commit"),
        "deployed_manifest_sha256": observation.get("deployed_manifest_sha256"),
        "lag_commits": observation.get("lag_commits"),
        "scheduler_target_state": observation.get("scheduler_target_state"),
    }


def _runtime_refresh_pr_detail(
    github: Callable[[list[str]], Any], repository: str, number: int
) -> Any:
    """Read the merged PR; only a proven GraphQL quota failure uses REST."""
    fields = (
        "number,state,isDraft,mergedAt,mergeCommit,headRefOid,baseRefName,statusCheckRollup,url"
    )
    try:
        return github(["pr", "view", str(number), "--repo", repository, "--json", fields])
    except RuntimeRefreshError as exc:
        error_text = f"{exc.details.get('stdout', '')}\n{exc.details.get('stderr', '')}"
        if (
            exc.code != "command-failed"
            or "GraphQL: API rate limit already exceeded" not in error_text
        ):
            raise

    # Both API representations are authoritative GitHub reads. Bind every
    # required check to this exact PR head. Refuse incomplete pages instead
    # of making an optimistic projection or accepting a different commit.
    pr = github(["api", f"repos/{repository}/pulls/{number}"])
    head = pr.get("head") if isinstance(pr, dict) else None
    base = pr.get("base") if isinstance(pr, dict) else None
    base_repo = base.get("repo") if isinstance(base, dict) else None
    head_sha = head.get("sha") if isinstance(head, dict) else None
    merge_sha = pr.get("merge_commit_sha") if isinstance(pr, dict) else None

    def valid_sha(value: Any) -> bool:
        return (
            isinstance(value, str)
            and len(value) == 40
            and all(c in "0123456789abcdef" for c in value)
        )

    if (
        not isinstance(pr, dict)
        or pr.get("number") != number
        or pr.get("state") != "closed"
        or pr.get("merged") is not True
        or pr.get("draft") is not False
        or not isinstance(pr.get("merged_at"), str)
        or not pr["merged_at"]
        or not isinstance(pr.get("html_url"), str)
        or not pr["html_url"]
        or not isinstance(base, dict)
        or base.get("ref") != "main"
        or not isinstance(base_repo, dict)
        or not isinstance(base_repo.get("full_name"), str)
        or base_repo["full_name"].casefold() != repository.casefold()
        or not valid_sha(head_sha)
        or not valid_sha(merge_sha)
    ):
        raise RuntimeRefreshError("github-rest-pr-invalid", "REST pull request identity is invalid")

    prefix = f"repos/{repository}/commits/{head_sha}"
    checks = github(["api", f"{prefix}/check-runs?filter=latest&per_page=100"])
    statuses = github(["api", f"{prefix}/status?per_page=100"])

    def complete_page(document: Any, key: str) -> list[dict[str, Any]]:
        rows = document.get(key) if isinstance(document, dict) else None
        count = document.get("total_count") if isinstance(document, dict) else None
        if (
            not isinstance(rows, list)
            or type(count) is not int
            or count != len(rows)
            or any(not isinstance(row, dict) for row in rows)
        ):
            raise RuntimeRefreshError(
                "github-rest-checks-incomplete", f"REST {key} response is incomplete"
            )
        return rows

    rollup = []
    for item in complete_page(checks, "check_runs"):
        name = item.get("name")
        state = item.get("status")
        if (
            item.get("head_sha") != head_sha
            or not isinstance(name, str)
            or not name
            or state
            not in ("completed", "queued", "in_progress", "waiting", "requested", "pending")
        ):
            raise RuntimeRefreshError(
                "github-rest-checks-invalid", "REST check run identity or state is invalid"
            )
        # A stale conclusion must not make an unfinished check successful.
        rollup.append(
            {"name": name, "state": item.get("conclusion") if state == "completed" else state}
        )
    if not isinstance(statuses, dict) or statuses.get("sha") != head_sha:
        raise RuntimeRefreshError(
            "github-rest-checks-invalid", "REST combined status head differs from PR head"
        )
    for item in complete_page(statuses, "statuses"):
        name = item.get("context")
        state = item.get("state")
        if (
            not isinstance(name, str)
            or not name
            or state not in ("error", "failure", "pending", "success")
        ):
            raise RuntimeRefreshError(
                "github-rest-checks-invalid", "REST status context is invalid"
            )
        rollup.append({"context": name, "state": state})

    return {
        "number": number,
        "state": "MERGED",
        "isDraft": False,
        "mergedAt": pr["merged_at"],
        "mergeCommit": {"oid": merge_sha},
        "headRefOid": head_sha,
        "baseRefName": "main",
        "url": pr["html_url"],
        "statusCheckRollup": rollup,
    }


def observe_runtime_refresh(
    *,
    repository: str,
    manifest_path: Path,
    required_checks: tuple[str, ...] = DEFAULT_REQUIRED_CHECKS,
    slo_seconds: int = DEFAULT_SLO_SECONDS,
    now: datetime | None = None,
    github: Callable[[list[str]], Any] = gh_preflight_json,
    scheduler_reader: Callable[..., dict[str, Any]] | None = None,
    registered_source_commit: str | None = None,
) -> dict[str, Any]:
    observed_at = now or utc_now()
    reasons: list[str] = []
    manifest, manifest_sha = load_manifest(manifest_path)
    deployed = manifest["source_commit"]
    registry_identity = registry_snapshot.canonical_registry_identity(manifest)
    if registry_identity.get("available") is True:
        registry_reasons = [
            str(item)
            for item in registry_identity.get("reasons", [])
            if isinstance(item, str) and item
        ]
        registry_source_commit = registry_identity.get("source_commit")
        identity_proven = (
            registry_identity.get("valid") is True and registry_source_commit == deployed
        )
        runtime_source_identity = {
            "schema_version": 1,
            "status": "proven" if identity_proven else "invalid",
            "deployed_source_commit": deployed,
            "registry_source_commit": registry_source_commit,
            "registry_reasons": registry_reasons,
        }
    else:
        runtime_source_identity = {
            "schema_version": 1,
            "status": "unavailable",
            "deployed_source_commit": deployed,
            "registry_source_commit": None,
            "registry_reasons": ["canonical-registry-not-configured"],
        }

    first_main = github(["api", f"repos/{repository}/commits/main"])
    if not isinstance(first_main, dict) or not isinstance(first_main.get("sha"), str):
        raise RuntimeRefreshError("github-main-invalid", "GitHub main commit response is invalid")
    main_commit = first_main["sha"]
    pull_request: dict[str, Any] | None = None
    merged_at: str | None = None
    check_summary: dict[str, dict[str, Any]] = {}
    lag_commits: int | None = 0 if deployed == main_commit else None
    source_ancestry: dict[str, Any] = {
        "schema_version": 1,
        "status": "proven" if deployed == main_commit else "unproven",
        "method": "same-commit" if deployed == main_commit else "pending",
        "deployed_source_commit": deployed,
        "main_commit": main_commit,
        "compare_status": "identical" if deployed == main_commit else None,
        "ahead_by": 0 if deployed == main_commit else None,
        "behind_by": 0 if deployed == main_commit else None,
        "merge_base_commit": deployed if deployed == main_commit else None,
    }

    registered_source_ancestry: dict[str, Any] | None = None
    if registered_source_commit is not None:
        if (
            not isinstance(registered_source_commit, str)
            or len(registered_source_commit) != 40
            or any(character not in "0123456789abcdef" for character in registered_source_commit)
        ):
            raise RuntimeRefreshError(
                "registered-source-commit-invalid",
                "registered runtime-refresh source commit is invalid",
            )
        registered_source_ancestry = _registered_source_ancestry_proof(
            repository=repository,
            registered_source_commit=registered_source_commit,
            deployed_source_commit=deployed,
            github=github,
        )
        if registered_source_ancestry.get("status") != "proven":
            reasons.append("registered-source-lower-bound-unproven")

    if deployed != main_commit:
        associated = github(
            [
                "api",
                "-H",
                "Accept: application/vnd.github+json",
                f"repos/{repository}/commits/{main_commit}/pulls",
            ]
        )
        candidates = []
        for item in associated if isinstance(associated, list) else []:
            if not isinstance(item, dict):
                continue
            base = item.get("base") if isinstance(item.get("base"), dict) else {}
            if (
                item.get("merge_commit_sha") == main_commit
                and item.get("merged_at")
                and base.get("ref") == "main"
            ):
                candidates.append(item)
        if len(candidates) != 1:
            reasons.append("merged-main-pr-ambiguous")
        else:
            number = candidates[0].get("number")
            detail = _runtime_refresh_pr_detail(github, repository, number)
            merge_commit = detail.get("mergeCommit") if isinstance(detail, dict) else None
            merge_oid = merge_commit.get("oid") if isinstance(merge_commit, dict) else None
            if (
                not isinstance(detail, dict)
                or detail.get("state") != "MERGED"
                or detail.get("isDraft") is True
                or detail.get("baseRefName") != "main"
                or merge_oid != main_commit
                or not isinstance(detail.get("headRefOid"), str)
                or not detail.get("mergedAt")
            ):
                reasons.append("merged-main-pr-invalid")
            else:
                check_summary = summarize_required_checks(
                    detail.get("statusCheckRollup"), required_checks
                )
                bad_checks = [
                    name for name, item in check_summary.items() if item["state"] != "success"
                ]
                if bad_checks:
                    reasons.append("required-ci-not-green")
                pull_request = {
                    "number": detail["number"],
                    "url": detail.get("url"),
                    "head_commit": detail["headRefOid"],
                    "merge_commit": merge_oid,
                }
                merged_at = detail["mergedAt"]

        try:
            compare = github(["api", f"repos/{repository}/compare/{deployed}...{main_commit}"])
        except RuntimeRefreshError as exc:
            if not _github_compare_not_found(exc):
                raise
            lag_commits = _first_parent_lag_commits(
                repository=repository,
                deployed=deployed,
                main_commit=main_commit,
                github=github,
            )
            if lag_commits is None:
                reasons.append("commit-lag-unavailable")
                source_ancestry = {
                    **source_ancestry,
                    "status": "unproven",
                    "method": "first-parent-walk",
                }
            else:
                source_ancestry = {
                    **source_ancestry,
                    "status": "proven",
                    "method": "first-parent-walk",
                    "ahead_by": lag_commits,
                    "behind_by": 0,
                    "merge_base_commit": deployed,
                }
        else:
            compare_status = compare.get("status") if isinstance(compare, dict) else None
            ahead_by = compare.get("ahead_by") if isinstance(compare, dict) else None
            behind_by = compare.get("behind_by") if isinstance(compare, dict) else None
            merge_base = compare.get("merge_base_commit") if isinstance(compare, dict) else None
            merge_base_commit = merge_base.get("sha") if isinstance(merge_base, dict) else None
            compare_shape_valid = (
                isinstance(ahead_by, int)
                and not isinstance(ahead_by, bool)
                and isinstance(behind_by, int)
                and not isinstance(behind_by, bool)
                and isinstance(compare_status, str)
                and isinstance(merge_base_commit, str)
            )
            if (
                compare_shape_valid
                and compare_status == "ahead"
                and ahead_by > 0
                and behind_by == 0
                and merge_base_commit == deployed
            ):
                lag_commits = ahead_by
                source_ancestry = {
                    **source_ancestry,
                    "status": "proven",
                    "method": "github-compare",
                    "compare_status": compare_status,
                    "ahead_by": ahead_by,
                    "behind_by": behind_by,
                    "merge_base_commit": merge_base_commit,
                }
            elif compare_shape_valid:
                lag_commits = None
                reasons.append("deployed-source-not-main-ancestor")
                source_ancestry = {
                    **source_ancestry,
                    "status": "rejected",
                    "method": "github-compare",
                    "compare_status": compare_status,
                    "ahead_by": ahead_by,
                    "behind_by": behind_by,
                    "merge_base_commit": merge_base_commit,
                }
            else:
                lag_commits = None
                reasons.append("commit-lag-unavailable")
                source_ancestry = {
                    **source_ancestry,
                    "status": "unproven",
                    "method": "github-compare",
                    "compare_status": compare_status,
                    "ahead_by": ahead_by,
                    "behind_by": behind_by,
                    "merge_base_commit": merge_base_commit,
                }

        second_main = github(["api", f"repos/{repository}/commits/main"])
        if not isinstance(second_main, dict) or second_main.get("sha") != main_commit:
            reasons.append("main-changed-during-observation")

    age_seconds: int | None = None
    if merged_at:
        age_seconds = max(0, int((observed_at - parse_time(merged_at)).total_seconds()))

    scheduler_actionable = False
    scheduler_blocked = False
    scheduler_readback_evidence: dict[str, Any] | None = None
    scheduler_target_state = "source-not-current"
    if deployed == main_commit:
        scheduler_target_state = "converged"
        if "scheduler" not in manifest:
            reasons.append("scheduler-receipt-missing")
            scheduler_target_state = "missing-receipt"
            scheduler_actionable = True
        else:
            scheduler_receipt = manifest.get("scheduler")
            if not isinstance(scheduler_receipt, dict):
                reasons.append("scheduler-receipt-invalid")
                scheduler_target_state = "blocked:scheduler-receipt-invalid"
                scheduler_blocked = True
            else:
                reader = scheduler_reader or readback_user_scheduler
                try:
                    scheduler_readback_evidence = reader(
                        scheduler_receipt, expected_commit=main_commit
                    )
                except subprocess.TimeoutExpired:
                    reason = "scheduler-readback-timeout"
                    reasons.append(reason)
                    scheduler_target_state = f"blocked:{reason}"
                    scheduler_blocked = True
                except OSError:
                    reason = "scheduler-readback-io-failed"
                    reasons.append(reason)
                    scheduler_target_state = f"blocked:{reason}"
                    scheduler_blocked = True
                except RuntimeRefreshError as exc:
                    reasons.append(exc.code)
                    if exc.code in SCHEDULER_RECONVERGEABLE_READBACK_CODES:
                        scheduler_target_state = f"drift:{exc.code}"
                        scheduler_actionable = True
                    else:
                        scheduler_target_state = f"blocked:{exc.code}"
                        scheduler_blocked = True

    if deployed == main_commit:
        if "registered-source-lower-bound-unproven" in reasons or scheduler_blocked:
            status = "blocked"
        elif scheduler_actionable:
            status = "alert"
        else:
            status = "already_current"
    elif reasons:
        status = "blocked"
    elif age_seconds is not None and age_seconds > slo_seconds:
        status = "alert"
    else:
        status = "candidate"

    if status in {"candidate", "alert"}:
        recovery_action = {
            "action": "prepare-intent",
            "eligible": True,
            "requires_authorization": False,
        }
    elif status == "blocked":
        recovery_action = {
            "action": "resolve-reason-codes",
            "eligible": False,
            "reason_codes": list(reasons),
            "requires_authorization": False,
        }
    else:
        recovery_action = {
            "action": "none",
            "eligible": False,
            "requires_authorization": False,
        }

    observation: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": "bureau_runtime_refresh_observation",
        "repository": repository,
        "main_commit": main_commit,
        "pull_request": pull_request,
        "merged_at": merged_at,
        "required_checks": list(required_checks),
        "check_summary": check_summary,
        "deployed_source_commit": deployed,
        "deployed_manifest_sha256": manifest_sha,
        "source_ancestry": source_ancestry,
        "runtime_source_identity": runtime_source_identity,
        "lag_commits": lag_commits,
        "scheduler_target_state": scheduler_target_state,
        "age_seconds": age_seconds,
        "slo_seconds": slo_seconds,
        "status": status,
        "reason_codes": reasons,
        "recovery_action": recovery_action,
        "observed_at": isoformat(observed_at),
        "does_not_establish": [
            "deployment_authority",
            "external_lease_liveness",
            "future_main_stability",
            "runtime_semantic_correctness",
        ],
    }
    if registered_source_ancestry is not None:
        observation["registered_source_ancestry"] = registered_source_ancestry
    if scheduler_readback_evidence is not None:
        observation["scheduler"] = scheduler_readback_evidence
    observation["target_sha256"] = sha256_bytes(canonical_bytes(_target_payload(observation)))
    return bind_digest(observation, "observation_sha256")


def persist_observation(state_root: Path, observation: dict[str, Any]) -> Path:
    verify_digest(observation, "observation_sha256")
    stamp = observation["observed_at"].replace(":", "").replace("-", "")
    path = (
        state_root
        / "observations"
        / f"{stamp}-{observation['main_commit'][:12]}-{observation['observation_sha256'][:12]}.json"
    )
    create_only(path, canonical_bytes(observation))
    atomic_write(state_root / "latest-observation.json", canonical_bytes(observation))
    return path


def persist_source_precondition_observation(
    state_root: Path, *, intent_sha256: str, observation: dict[str, Any]
) -> Path:
    if not _is_sha256(intent_sha256):
        raise RuntimeRefreshError(
            "source-precondition-intent-digest-invalid",
            "runtime-refresh intent digest is invalid for source-precondition evidence",
        )
    verify_digest(observation, "observation_sha256")
    observation_sha256 = observation["observation_sha256"]
    path = (
        state_root
        / "source-precondition-observations"
        / f"{intent_sha256}-{observation_sha256}.json"
    )
    try:
        create_only(path, canonical_bytes(observation))
    except FileExistsError as exc:
        existing = read_json(path)
        verify_digest(existing, "observation_sha256")
        if existing != observation:
            raise RuntimeRefreshError(
                "source-precondition-observation-collision",
                "persisted source-precondition observation differs from current evidence",
            ) from exc
    return path


def launcher_mutation_resource_keys(*, prefix: Path, bin_dir: Path) -> list[str]:
    manifest_path = prefix / "deployment-manifest.json"
    keys: set[str] = set()
    for name, entrypoint in RUNTIME_LAUNCHER_ENTRYPOINTS:
        path = bin_dir / name
        expected = stable_launcher_bytes(manifest_path, entrypoint)
        try:
            valid = (
                not path.is_symlink()
                and path.is_file()
                and bool(path.stat().st_mode & 0o111)
                and path.read_bytes() == expected
            )
        except OSError:
            valid = False
        if not valid:
            keys.add(f"path:{path}")
    return sorted(keys)


def default_runtime_user_unit_dir() -> Path:
    """Return the user manager's environment-selected runtime unit directory."""
    runtime_root = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_root is None:
        base = Path("/run/user") / str(os.getuid())
    else:
        base = Path(runtime_root)
        if not runtime_root or not base.is_absolute():
            raise RuntimeRefreshError(
                "runtime-dir-invalid",
                "XDG_RUNTIME_DIR must be a non-empty absolute path",
                details={"xdg_runtime_dir": runtime_root},
            )
    return (base / "systemd/user").resolve()


def validate_runtime_user_unit_dir(expected: Path) -> Path:
    """Fail closed when systemctl would use a runtime unit tree other than the intent."""
    expected_path = expected.expanduser().resolve()
    observed_path = default_runtime_user_unit_dir()
    if observed_path != expected_path:
        raise RuntimeRefreshError(
            "runtime-user-unit-dir-drift",
            "current user runtime systemd path differs from the runtime-refresh intent",
            details={"expected": str(expected_path), "observed": str(observed_path)},
        )
    return observed_path


def _current_systemd_execution_identity() -> tuple[str | None, str | None]:
    """Return the current systemd service unit and invocation identity, if proven."""
    try:
        cgroup = Path("/proc/self/cgroup").read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeRefreshError(
            "runtime-executor-identity-unobserved",
            "runtime-refresh cannot observe the current process cgroup",
            details={"error": str(exc)},
        ) from exc
    if len(cgroup) > 8192:
        raise RuntimeRefreshError(
            "runtime-executor-identity-unobserved",
            "runtime-refresh process cgroup evidence is unexpectedly large",
        )
    unit = None
    for line in cgroup.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        for component in reversed(parts[2].split("/")):
            if component.endswith(".service"):
                unit = component
                break
        if unit is not None:
            break
    invocation_id = os.environ.get("INVOCATION_ID")
    if invocation_id is not None:
        invocation_id = invocation_id.strip()
        if (
            len(invocation_id) != 32
            or any(character not in "0123456789abcdef" for character in invocation_id)
        ):
            invocation_id = None
    return unit, invocation_id


def _grabowski_task_unit_attempt(unit: str | None) -> int | None:
    """Return the positive attempt number for one canonical Grabowski task unit."""
    if not isinstance(unit, str):
        return None
    prefix = "grabowski-task-"
    suffix = ".service"
    if not unit.startswith(prefix) or not unit.endswith(suffix):
        return None
    body = unit[len(prefix) : -len(suffix)]
    task_id, separator, attempt_text = body.rpartition("-a")
    if not separator or not task_id or not attempt_text.isdecimal():
        return None
    attempt = int(attempt_text)
    if attempt < 1 or attempt > 1_000_000:
        return None
    return attempt


def runtime_prefix_execution_context_preflight(
    *,
    prefix: Path,
    now: datetime | None = None,
    require_grabowski_task_executor: bool = False,
    expected_grabowski_task_unit: str | None = None,
    mutation_roots: dict[str, Path] | None = None,
) -> dict[str, Any]:
    """Prove executor identity and all requested mutation roots before authority use."""
    requested_roots = {"prefix": prefix}
    if mutation_roots is not None:
        requested_roots.update(mutation_roots)
    root_evidence: dict[str, dict[str, Any]] = {}
    for label, raw_path in requested_roots.items():
        resolved = raw_path.expanduser().resolve()
        probe = resolved
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        if not probe.exists():
            raise RuntimeRefreshError(
                "runtime-mutation-root-writability-unobserved",
                "runtime-refresh cannot resolve a filesystem boundary for a mutation root",
                details={"label": label, "path": str(resolved)},
            )
        try:
            filesystem = os.statvfs(probe)
            probe_is_directory = probe.is_dir()
            path_writable = os.access(probe, os.W_OK)
            path_searchable = os.access(probe, os.X_OK)
            path_writable_and_searchable = os.access(probe, os.W_OK | os.X_OK)
        except OSError as exc:
            raise RuntimeRefreshError(
                "runtime-mutation-root-writability-unobserved",
                "runtime-refresh cannot prove a bound mutation root is writable",
                details={
                    "label": label,
                    "path": str(resolved),
                    "probe_path": str(probe),
                    "error": str(exc),
                },
            ) from exc
        filesystem_read_only = bool(filesystem.f_flag & os.ST_RDONLY)
        root_evidence[label] = {
            "path": str(resolved),
            "probe_path": str(probe),
            "target_exists": resolved.exists(),
            "filesystem_flags": int(filesystem.f_flag),
            "filesystem_read_only": filesystem_read_only,
            "probe_is_directory": bool(probe_is_directory),
            "path_writable": bool(path_writable),
            "path_searchable": bool(path_searchable),
            "path_writable_and_searchable": bool(path_writable_and_searchable),
            "writable": (
                bool(probe_is_directory)
                and not filesystem_read_only
                and bool(path_writable_and_searchable)
            ),
        }
    non_directories = sorted(
        label for label, item in root_evidence.items() if item["probe_is_directory"] is not True
    )
    if non_directories:
        raise RuntimeRefreshError(
            "runtime-mutation-root-not-directory",
            "runtime-refresh mutation roots must resolve through searchable directories",
            details={
                "non_directory_mutation_roots": non_directories,
                "mutation_roots": root_evidence,
            },
        )
    prefix_evidence = root_evidence["prefix"]
    unit, invocation_id = _current_systemd_execution_identity()
    task_attempt = _grabowski_task_unit_attempt(unit)
    grabowski_task_executor = task_attempt is not None
    expected_task_attempt = _grabowski_task_unit_attempt(expected_grabowski_task_unit)
    executor_matches_expected_unit = (
        None
        if expected_grabowski_task_unit is None
        else bool(
            grabowski_task_executor
            and expected_task_attempt is not None
            and unit == expected_grabowski_task_unit
        )
    )
    evidence = bind_digest(
        {
            "schema_version": SCHEMA_VERSION,
            "kind": "bureau_runtime_refresh_execution_context_preflight",
            "prefix": prefix_evidence["path"],
            "filesystem_flags": prefix_evidence["filesystem_flags"],
            "filesystem_read_only": prefix_evidence["filesystem_read_only"],
            "path_writable": prefix_evidence["path_writable"],
            "writable": all(item["writable"] for item in root_evidence.values()),
            "mutation_roots": root_evidence,
            "systemd_unit": unit,
            "systemd_invocation_id": invocation_id,
            "grabowski_task_executor": grabowski_task_executor,
            "grabowski_task_attempt": task_attempt,
            "grabowski_task_executor_required": bool(
                require_grabowski_task_executor
            ),
            "expected_grabowski_task_unit": expected_grabowski_task_unit,
            "executor_matches_expected_unit": executor_matches_expected_unit,
            "observed_at": isoformat(now or utc_now()),
        },
        "execution_context_sha256",
    )
    if evidence["writable"] is not True:
        blocked = sorted(
            label for label, item in root_evidence.items() if item["writable"] is not True
        )
        code = (
            "runtime-prefix-read-only"
            if blocked == ["prefix"] and len(root_evidence) == 1
            else "runtime-mutation-root-read-only"
        )
        raise RuntimeRefreshError(
            code,
            "runtime-refresh execution context cannot write every bound mutation root",
            details={
                "blocked_mutation_roots": blocked,
                "execution_context_preflight": evidence,
            },
        )
    if require_grabowski_task_executor and not grabowski_task_executor:
        raise RuntimeRefreshError(
            "runtime-executor-not-grabowski-task",
            "runtime-refresh apply must run in a transient Grabowski systemd task",
            details={"execution_context_preflight": evidence},
        )
    if (
        require_grabowski_task_executor
        and expected_grabowski_task_unit is not None
        and executor_matches_expected_unit is not True
    ):
        raise RuntimeRefreshError(
            "runtime-executor-unit-drift",
            "runtime-refresh executor changed after lease metadata was validated",
            details={"execution_context_preflight": evidence},
        )
    return evidence


def _scheduler_staging_path(path: Path) -> Path:
    """Return the deterministic sibling staging path covered by scheduler leases."""
    return path.parent / f".{path.name}.bureau-runtime-refresh-stage"


def scheduler_resource_keys(
    *,
    user_unit_dir: Path,
    libexec_dir: Path,
    runtime_user_unit_dir: Path | None = None,
) -> list[str]:
    """Return the exact filesystem and systemd-user authority needed by convergence."""
    staged_paths = {
        *(
            user_unit_dir / f"{name}.{kind}"
            for name in RUNTIME_SCHEDULER_NAMES
            for kind in ("service", "timer")
        ),
        *(libexec_dir / name for name in RUNTIME_SCHEDULER_NAMES),
    }
    leased_paths = set(staged_paths)
    if runtime_user_unit_dir is not None:
        leased_paths.update(
            unit_root / "timers.target.wants" / f"{name}.timer"
            for unit_root in (user_unit_dir, runtime_user_unit_dir)
            for name in RUNTIME_SCHEDULER_NAMES
        )
        staged_paths.add(
            user_unit_dir
            / "timers.target.wants"
            / f"{REQUIRED_RUNTIME_TIMER}.timer"
        )
    keys = {
        *(f"path:{path}" for path in leased_paths),
        *(f"path:{_scheduler_staging_path(path)}" for path in staged_paths),
        *(f"service:{name}.service" for name in RUNTIME_SCHEDULER_NAMES),
        *(f"service:{name}.timer" for name in RUNTIME_SCHEDULER_NAMES),
    }
    return sorted(keys)


def forbidden_scheduler_parent_resource_keys(
    *, user_unit_dir: Path, libexec_dir: Path, runtime_user_unit_dir: Path
) -> set[str]:
    """Return broad scheduler paths that must never substitute for exact leases."""
    return {
        f"path:{user_unit_dir}",
        f"path:{libexec_dir}",
        f"path:{runtime_user_unit_dir}",
        f"path:{user_unit_dir / 'timers.target.wants'}",
        f"path:{runtime_user_unit_dir / 'timers.target.wants'}",
    }


def validate_scheduler_runtime_layout(*, prefix: Path, bin_dir: Path) -> None:
    """Require the canonical runtime paths referenced by shipped scheduler artifacts."""
    expected_prefix = Path("~/.local/share/bureau").expanduser().resolve()
    expected_bin_dir = Path("~/.local/bin").expanduser().resolve()
    observed_prefix = prefix.expanduser().resolve()
    observed_bin_dir = bin_dir.expanduser().resolve()
    mismatches = [
        label
        for label, observed, expected in (
            ("prefix", observed_prefix, expected_prefix),
            ("bin_dir", observed_bin_dir, expected_bin_dir),
        )
        if observed != expected
    ]
    if mismatches:
        raise RuntimeRefreshError(
            "scheduler-runtime-layout-noncanonical",
            "scheduler convergence requires the current user's canonical runtime layout",
            details={
                "mismatches": mismatches,
                "prefix": str(observed_prefix),
                "expected_prefix": str(expected_prefix),
                "bin_dir": str(observed_bin_dir),
                "expected_bin_dir": str(expected_bin_dir),
            },
        )


def required_resource_keys(
    *,
    state_root: Path,
    prefix: Path,
    bin_dir: Path,
    workspace: Path,
    user_unit_dir: Path = DEFAULT_USER_SYSTEMD_UNIT_ROOT,
    libexec_dir: Path = DEFAULT_RUNTIME_LIBEXEC_ROOT,
    runtime_user_unit_dir: Path | None = None,
) -> list[str]:
    resolved_runtime_user_unit_dir = (
        default_runtime_user_unit_dir()
        if runtime_user_unit_dir is None
        else runtime_user_unit_dir.expanduser().resolve()
    )
    return sorted(
        {
            # The currently installed renderer may differ from target main.
            # Reserve all three exact launcher paths; the installer still writes
            # only changed files and rejects any mutation outside these leases.
            *(f"path:{bin_dir / name}" for name, _ in RUNTIME_LAUNCHER_ENTRYPOINTS),
            *scheduler_resource_keys(
                user_unit_dir=user_unit_dir,
                libexec_dir=libexec_dir,
                runtime_user_unit_dir=resolved_runtime_user_unit_dir,
            ),
            f"path:{prefix}",
            f"path:{state_root}",
            f"path:{workspace}",
        }
    )


def _scheduler_artifacts(
    *, release: Path, user_unit_dir: Path, libexec_dir: Path
) -> list[dict[str, Any]]:
    release_root = release.expanduser().resolve()
    systemd_root = release_root / "ops/systemd"
    artifacts: list[dict[str, Any]] = []
    for name in RUNTIME_SCHEDULER_NAMES:
        for kind, source, live, mode in (
            (
                "service",
                systemd_root / f"{name}.service",
                user_unit_dir / f"{name}.service",
                0o644,
            ),
            (
                "timer",
                systemd_root / f"{name}.timer",
                user_unit_dir / f"{name}.timer",
                0o644,
            ),
            (
                "libexec",
                systemd_root / "libexec" / name,
                libexec_dir / name,
                0o755,
            ),
        ):
            if source.is_symlink() or not source.is_file():
                raise RuntimeRefreshError(
                    "scheduler-release-artifact-invalid",
                    "immutable scheduler artifact is not a regular file",
                    details={"path": str(source), "name": name, "kind": kind},
                )
            try:
                source.resolve(strict=True).relative_to(release_root)
            except (OSError, ValueError) as exc:
                raise RuntimeRefreshError(
                    "scheduler-release-artifact-invalid",
                    "immutable scheduler artifact escaped its release",
                    details={"path": str(source), "release": str(release_root)},
                ) from exc
            artifacts.append(
                {
                    "name": name,
                    "kind": kind,
                    "source_path": str(source),
                    "source_sha256": sha256_bytes(source.read_bytes()),
                    "live_path": str(live),
                    "mode": f"{mode:04o}",
                }
            )
    return artifacts


def _validate_scheduler_parent(
    path: Path, *, label: str, allow_absent: bool = False
) -> None:
    if not path.is_absolute():
        raise RuntimeRefreshError(
            "scheduler-parent-invalid",
            "scheduler parent must be absolute",
            details={"label": label, "path": str(path)},
        )
    try:
        observed = path.lstat()
    except FileNotFoundError:
        try:
            resolved = path.resolve(strict=False)
        except OSError as exc:
            raise RuntimeRefreshError(
                "scheduler-parent-invalid",
                "scheduler parent is unavailable",
                details={"label": label, "path": str(path)},
            ) from exc
        if resolved != path:
            raise RuntimeRefreshError(
                "scheduler-parent-invalid",
                "scheduler parent contains a symlink or non-canonical component",
                details={"label": label, "path": str(path), "resolved": str(resolved)},
            ) from None
        if allow_absent:
            return
        raise RuntimeRefreshError(
            "scheduler-parent-invalid",
            "scheduler parent must already exist",
            details={"label": label, "path": str(path)},
        ) from None
    if stat.S_ISLNK(observed.st_mode) or not stat.S_ISDIR(observed.st_mode):
        raise RuntimeRefreshError(
            "scheduler-parent-invalid",
            "scheduler parent must be a non-symlink directory",
            details={"label": label, "path": str(path)},
        )
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise RuntimeRefreshError(
            "scheduler-parent-invalid",
            "scheduler parent is unavailable",
            details={"label": label, "path": str(path)},
        ) from exc
    if resolved != path:
        raise RuntimeRefreshError(
            "scheduler-parent-invalid",
            "scheduler parent contains a symlink or non-canonical component",
            details={"label": label, "path": str(path), "resolved": str(resolved)},
        )


def _live_artifact_matches(item: dict[str, Any]) -> bool:
    path = Path(item["live_path"])
    try:
        return (
            not path.is_symlink()
            and path.is_file()
            and sha256_bytes(path.read_bytes()) == item["source_sha256"]
            and stat.S_IMODE(path.stat().st_mode) == int(item["mode"], 8)
        )
    except OSError:
        return False


def _parse_systemctl_show(
    output: str, *, unit: str, properties: tuple[str, ...]
) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in output.splitlines():
        key, separator, value = line.partition("=")
        if not separator or key not in properties or key in values:
            raise RuntimeRefreshError(
                "scheduler-systemd-readback-invalid",
                "systemctl show returned ambiguous properties",
                details={"unit": unit, "line": line},
            )
        values[key] = value
    missing = sorted(set(properties) - values.keys())
    if missing:
        raise RuntimeRefreshError(
            "scheduler-systemd-readback-invalid",
            "systemctl show omitted required properties",
            details={"unit": unit, "missing": missing},
        )
    return values


def _scheduler_systemctl(
    arguments: list[str],
    *,
    command_runner: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> str:
    argv = ["systemctl", "--user", *arguments]
    result = command_runner(argv)
    if result.returncode:
        raise RuntimeRefreshError(
            "scheduler-systemctl-failed",
            "user systemd mutation or readback failed",
            details={
                "argv": argv,
                "returncode": result.returncode,
                "stdout": result.stdout[-4000:],
                "stderr": result.stderr[-4000:],
            },
        )
    return result.stdout.strip()


def _scheduler_unit_state(
    unit: str,
    *,
    kind: str,
    command_runner: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> dict[str, str]:
    properties = (
        SYSTEMD_TIMER_PROPERTIES if kind == "timer" else SYSTEMD_SERVICE_PROPERTIES
    )
    output = _scheduler_systemctl(
        [
            "show",
            unit,
            "--no-pager",
            "--property=" + ",".join(properties),
        ],
        command_runner=command_runner,
    )
    return _parse_systemctl_show(output, unit=unit, properties=properties)


def _timer_intent(state: dict[str, str], *, unit: str) -> str:
    unit_file_state = state["UnitFileState"]
    if state["LoadState"] == "not-found" and unit_file_state in {"", "disabled"}:
        return "absent"
    if unit_file_state in {"enabled", "enabled-runtime"}:
        return unit_file_state
    if unit_file_state == "disabled":
        return "disabled"
    raise RuntimeRefreshError(
        "scheduler-timer-intent-ambiguous",
        "managed timer has no unambiguous enabled or disabled intent",
        details={"unit": unit, "state": state},
    )


def _snapshot_live_artifact(item: dict[str, Any], backup_files: Path) -> dict[str, Any]:
    path = Path(item["live_path"])
    record: dict[str, Any] = {
        "name": item["name"],
        "kind": item["kind"],
        "path": str(path),
    }
    if path.is_symlink():
        record.update({"preimage_kind": "symlink", "target": os.readlink(path)})
        return record
    if not os.path.lexists(path):
        record["preimage_kind"] = "absent"
        return record
    if not path.is_file():
        raise RuntimeRefreshError(
            "scheduler-live-artifact-invalid",
            "live scheduler target is neither a regular file, symlink nor absent",
            details={"path": str(path)},
        )
    content = path.read_bytes()
    relative = f"{item['name']}.{item['kind']}"
    backup_path = backup_files / relative
    mode = stat.S_IMODE(path.stat().st_mode)
    atomic_write(backup_path, content, mode)
    record.update(
        {
            "preimage_kind": "file",
            "mode": f"{mode:04o}",
            "sha256": sha256_bytes(content),
            "backup_path": str(backup_path),
        }
    )
    return record


def _replace_with_symlink(path: Path, target: str) -> None:
    _validate_scheduler_parent(path.parent, label="scheduler symlink parent")
    temporary = _scheduler_staging_path(path)
    temporary_created = False
    try:
        temporary.symlink_to(target)
        temporary_created = True
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        if temporary_created and os.path.lexists(temporary):
            temporary.unlink()


def _restore_artifact(record: dict[str, Any]) -> None:
    path = Path(record["path"])
    kind = record["preimage_kind"]
    if kind == "absent":
        if path.is_dir() and not path.is_symlink():
            raise RuntimeRefreshError(
                "scheduler-rollback-target-invalid",
                "scheduler rollback target became a directory",
                details={"path": str(path)},
            )
        if os.path.lexists(path):
            path.unlink()
            _fsync_directory(path.parent)
        return
    if kind == "symlink":
        _replace_with_symlink(path, record["target"])
        return
    if kind != "file":
        raise RuntimeRefreshError(
            "scheduler-rollback-preimage-invalid",
            "scheduler rollback preimage kind is invalid",
            details={"record": record},
        )
    backup_path = Path(record["backup_path"])
    if backup_path.is_symlink() or not backup_path.is_file():
        raise RuntimeRefreshError(
            "scheduler-rollback-backup-invalid",
            "scheduler rollback backup is unavailable",
            details={"path": str(backup_path)},
        )
    content = backup_path.read_bytes()
    if sha256_bytes(content) != record["sha256"]:
        raise RuntimeRefreshError(
            "scheduler-rollback-backup-invalid",
            "scheduler rollback backup digest differs",
            details={"path": str(backup_path)},
        )
    atomic_write(
        path,
        content,
        int(record["mode"], 8),
        staging_path=_scheduler_staging_path(path),
    )


def _run_scheduler_command(
    arguments: list[str],
    *,
    command_runner: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> None:
    _scheduler_systemctl(arguments, command_runner=command_runner)


def _timer_states(
    *, command_runner: Callable[[list[str]], subprocess.CompletedProcess[str]]
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    timers = {
        name: _scheduler_unit_state(
            f"{name}.timer", kind="timer", command_runner=command_runner
        )
        for name in RUNTIME_SCHEDULER_NAMES
    }
    services = {
        name: _scheduler_unit_state(
            f"{name}.service", kind="service", command_runner=command_runner
        )
        for name in RUNTIME_SCHEDULER_NAMES
    }
    return timers, services


def _restore_scheduler_files(preimage: dict[str, Any]) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    for record in preimage["artifacts"]:
        try:
            _restore_artifact(record)
        except Exception as exc:
            failures.append(
                {"operation": ["restore", record["path"]], "error": repr(exc)}
            )
    for record in preimage["artifacts"]:
        path = Path(record["path"])
        try:
            kind = record["preimage_kind"]
            if kind == "absent":
                matches = not os.path.lexists(path)
            elif kind == "symlink":
                matches = path.is_symlink() and os.readlink(path) == record["target"]
            else:
                matches = not path.is_symlink() and path.is_file()
                if matches:
                    content = path.read_bytes()
                    matches = (
                        sha256_bytes(content) == record["sha256"]
                        and stat.S_IMODE(path.stat().st_mode) == int(record["mode"], 8)
                    )
            if not matches:
                failures.append(
                    {"operation": ["verify-preimage", record["path"]]}
                )
        except Exception as exc:
            failures.append(
                {
                    "operation": ["verify-preimage", record["path"]],
                    "error": repr(exc),
                }
            )
    return failures


def _restore_scheduler_enablement_links(
    preimage: dict[str, Any], *, mutated_paths: set[str]
) -> list[dict[str, Any]]:
    """Restore only leased enablement links this transaction attempted to mutate."""
    failures: list[dict[str, Any]] = []
    records = preimage["enablement_links"]
    for record in records:
        if record["path"] not in mutated_paths:
            continue
        try:
            _restore_artifact(record)
        except Exception as exc:
            failures.append(
                {"operation": ["restore", record["path"]], "error": repr(exc)}
            )
    for record in records:
        path = Path(record["path"])
        try:
            kind = record["preimage_kind"]
            if kind == "absent":
                matches = not os.path.lexists(path)
            elif kind == "symlink":
                matches = path.is_symlink() and os.readlink(path) == record["target"]
            else:
                matches = not path.is_symlink() and path.is_file()
                if matches:
                    content = path.read_bytes()
                    matches = (
                        sha256_bytes(content) == record["sha256"]
                        and stat.S_IMODE(path.stat().st_mode) == int(record["mode"], 8)
                    )
            if not matches:
                failures.append(
                    {"operation": ["verify-preimage", record["path"]]}
                )
        except Exception as exc:
            failures.append(
                {
                    "operation": ["verify-preimage", record["path"]],
                    "error": repr(exc),
                }
            )
    return failures


def _validate_scheduler_candidate(
    *,
    manifest_path: Path,
    release: Path,
    user_unit_dir: Path,
    libexec_dir: Path,
    validation_runner: Callable[[list[str]], subprocess.CompletedProcess[str]],
    cycle_validator: Callable[..., dict[str, Any]] | None,
) -> dict[str, Any]:
    unit_paths = [
        str(user_unit_dir / f"{name}.{kind}")
        for name in RUNTIME_SCHEDULER_NAMES
        for kind in ("service", "timer")
    ]
    argv = ["systemd-analyze", "--user", "verify", *unit_paths]
    verified = validation_runner(argv)
    if verified.returncode:
        raise RuntimeRefreshError(
            "scheduler-candidate-systemd-verify-failed",
            "candidate scheduler units failed systemd-analyze --user verify",
            details={
                "argv": argv,
                "returncode": verified.returncode,
                "stdout": verified.stdout[-4000:],
                "stderr": verified.stderr[-4000:],
            },
        )

    mismatched_artifacts = [
        item["live_path"]
        for item in _scheduler_artifacts(
            release=release,
            user_unit_dir=user_unit_dir,
            libexec_dir=libexec_dir,
        )
        if not _live_artifact_matches(item)
    ]
    if mismatched_artifacts:
        raise RuntimeRefreshError(
            "scheduler-candidate-artifact-drift",
            "candidate scheduler artifacts changed before activation",
            details={"paths": mismatched_artifacts},
        )

    if cycle_validator is None:
        from .cycle_deployment import audit_cycle_deployment

        cycle_validator = audit_cycle_deployment
    module_paths = {
        "bureau.cycle_deployment": release / "src/bureau/cycle_deployment.py",
        "bureau_cycle": release / "src/bureau_cycle/__init__.py",
        "bureau.closure_runner": release / "src/bureau/closure_runner.py",
    }
    try:
        cycle = cycle_validator(
            manifest_path=manifest_path,
            canonical_root=release,
            unit_root=user_unit_dir,
            shim_root=libexec_dir,
            module_paths=module_paths,
        )
    except Exception as exc:
        raise RuntimeRefreshError(
            "scheduler-candidate-cycle-deployment-invalid",
            "candidate-bound read-only cycle-deployment validation failed",
            details={"error": repr(exc)},
        ) from exc
    if (
        not isinstance(cycle, dict)
        or cycle.get("status") != "ok"
        or cycle.get("activatable") is not False
        or cycle.get("read_only") is not True
        or cycle.get("self_heal") is not False
    ):
        raise RuntimeRefreshError(
            "scheduler-candidate-cycle-deployment-drift",
            "candidate-bound read-only cycle-deployment validation found drift",
            details={"audit": cycle},
        )
    return {
        "systemd_analyze": {
            "argv": argv,
            "returncode": verified.returncode,
        },
        "cycle_deployment": cycle,
        "contract_equivalent": "bureau --json cycle-deployment",
        "candidate_bound": True,
        "read_only": True,
    }


def _restore_scheduler_preimage(
    preimage: dict[str, Any],
    *,
    mutated_enablement_paths: set[str],
    command_runner: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []

    def attempt(arguments: list[str]) -> None:
        try:
            _run_scheduler_command(arguments, command_runner=command_runner)
        except Exception as exc:  # every recovery failure must remain explicit
            failures.append({"operation": arguments, "error": repr(exc)})

    timer_units = [f"{name}.timer" for name in RUNTIME_SCHEDULER_NAMES]
    attempt(["stop", *timer_units])
    failures.extend(_restore_scheduler_files(preimage))
    failures.extend(
        _restore_scheduler_enablement_links(
            preimage, mutated_paths=mutated_enablement_paths
        )
    )
    attempt(["daemon-reload"])
    for name in RUNTIME_SCHEDULER_NAMES:
        state = preimage["timers"][name]
        intent = preimage["timer_intent"][name]
        unit = f"{name}.timer"
        if state["ActiveState"] == "active":
            attempt(["start", unit])
        elif state["ActiveState"] == "inactive" and intent != "absent":
            attempt(["stop", unit])
    for name in RUNTIME_SCHEDULER_NAMES:
        state = preimage["services"][name]
        unit = f"{name}.service"
        if state["LoadState"] == "loaded" and state["ActiveState"] == "inactive":
            attempt(["stop", unit])
        if state["LoadState"] == "loaded" and state["Result"] == "success":
            attempt(["reset-failed", unit])

    try:
        timers, services = _timer_states(command_runner=command_runner)
        for kind, expected_group, observed_group in (
            ("timer", preimage["timers"], timers),
            ("service", preimage["services"], services),
        ):
            for name in RUNTIME_SCHEDULER_NAMES:
                expected = expected_group[name]
                observed = observed_group[name]
                if observed != expected:
                    failures.append(
                        {
                            "operation": ["verify-preimage", f"{name}.{kind}"],
                            "expected": expected,
                            "observed": observed,
                        }
                    )
    except Exception as exc:
        failures.append({"operation": ["verify-preimage"], "error": repr(exc)})
    return failures


def _timer_substate_matches(previous: dict[str, str], current: dict[str, str]) -> bool:
    """Ignore only the normal running/waiting tick of an active timer."""
    if previous.get("SubState") == current.get("SubState"):
        return True
    return (
        previous.get("ActiveState") == current.get("ActiveState") == "active"
        and {previous.get("SubState"), current.get("SubState")} == {"running", "waiting"}
    )


def _scheduler_readback(
    *,
    source_commit: str,
    release_id: str,
    release: Path,
    user_unit_dir: Path,
    libexec_dir: Path,
    prior_timers: dict[str, dict[str, str]],
    timer_intent: dict[str, str],
    command_runner: Callable[[list[str]], subprocess.CompletedProcess[str]],
    legacy_supply_persistent: bool = False,
) -> dict[str, Any]:
    artifacts = _scheduler_artifacts(
        release=release,
        user_unit_dir=user_unit_dir,
        libexec_dir=libexec_dir,
    )
    artifact_evidence: list[dict[str, Any]] = []
    for item in artifacts:
        path = Path(item["live_path"])
        if path.is_symlink():
            raise RuntimeRefreshError(
                "scheduler-readback-fragment-replaceable",
                "live scheduler artifact is a replaceable symlink",
                details={"path": str(path), "kind": "symlink"},
            )
        if not os.path.lexists(path):
            raise RuntimeRefreshError(
                "scheduler-readback-fragment-replaceable",
                "live scheduler artifact is absent",
                details={"path": str(path), "kind": "absent"},
            )
        if not path.is_file():
            raise RuntimeRefreshError(
                "scheduler-readback-fragment-unsafe",
                "live scheduler artifact has an unsafe non-file type",
                details={"path": str(path)},
            )
        observed_sha256 = sha256_bytes(path.read_bytes())
        expected_mode = int(item["mode"], 8)
        observed_mode = stat.S_IMODE(path.stat().st_mode)
        if observed_sha256 != item["source_sha256"] or observed_mode != expected_mode:
            raise RuntimeRefreshError(
                "scheduler-readback-fragment-mismatch",
                "live scheduler artifact differs from the immutable release",
                details={
                    "path": str(path),
                    "source_path": item["source_path"],
                    "expected_sha256": item["source_sha256"],
                    "observed_sha256": observed_sha256,
                    "expected_mode": item["mode"],
                    "observed_mode": f"{observed_mode:04o}",
                },
            )
        artifact_evidence.append(
            {**item, "live_sha256": observed_sha256, "matches_release": True}
        )

    timers, services = _timer_states(command_runner=command_runner)
    for name in RUNTIME_SCHEDULER_NAMES:
        timer = timers[name]
        service = services[name]
        expected_timer_path = str(user_unit_dir / f"{name}.timer")
        expected_service_path = str(user_unit_dir / f"{name}.service")
        if (
            timer["LoadState"] != "loaded"
            or timer["FragmentPath"] != expected_timer_path
            or service["LoadState"] != "loaded"
            or service["FragmentPath"] != expected_service_path
        ):
            raise RuntimeRefreshError(
                "scheduler-readback-load-state-invalid",
                "managed scheduler unit is not loaded from its converged fragment",
                details={"name": name, "timer": timer, "service": service},
            )
        if name == REQUIRED_RUNTIME_TIMER and (
            timer_intent[name] in {"enabled", "enabled-runtime"} or legacy_supply_persistent
        ):
            expected_enablement = "enabled" if legacy_supply_persistent else timer_intent[name]
            if (
                timer["UnitFileState"] != expected_enablement
                or timer["ActiveState"] != "active"
                or timer["SubState"] != "waiting"
            ):
                raise RuntimeRefreshError(
                    "scheduler-required-timer-invalid",
                    "explicitly enabled task-supply timer is not enabled and waiting",
                    details={"timer": timer, "service": service},
                )
            if service["ActiveState"] == "failed" or service["Result"] != "success":
                raise RuntimeRefreshError(
                    "scheduler-required-service-invalid",
                    "enabled task-supply service is failed or has a non-success result",
                    details={"timer": timer, "service": service},
                )
            continue
        prior = prior_timers[name]
        intent = timer_intent[name]
        expected_unit_file_state = "disabled" if intent == "absent" else intent
        if (
            timer["UnitFileState"] != expected_unit_file_state
            or timer["ActiveState"] != prior["ActiveState"]
            or not _timer_substate_matches(prior, timer)
        ):
            raise RuntimeRefreshError(
                "scheduler-timer-intent-drift",
                "managed timer intent or active state changed during convergence",
                details={
                    "name": name,
                    "expected_unit_file_state": expected_unit_file_state,
                    "prior": prior,
                    "observed": timer,
                },
            )
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "bureau_runtime_scheduler_readback",
        "source_commit": source_commit,
        "release_id": release_id,
        "immutable_release_path": str(release),
        "user_unit_dir": str(user_unit_dir),
        "libexec_dir": str(libexec_dir),
        "required_timer": f"{REQUIRED_RUNTIME_TIMER}.timer",
        "artifacts": artifact_evidence,
        "prior_timer_intent": timer_intent,
        "pre_convergence_timers": prior_timers,
        "timers": timers,
        "services": services,
        "authoritative": True,
    }


def converge_user_scheduler(
    *,
    source_commit: str,
    release_id: str,
    release: Path,
    user_unit_dir: Path,
    libexec_dir: Path,
    runtime_user_unit_dir: Path,
    rollback_directory: Path,
    manifest_path: Path,
    command_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    validation_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    cycle_validator: Callable[..., dict[str, Any]] | None = None,
    before_validation: Callable[[], None] | None = None,
    after_activation: Callable[[dict[str, Any]], None] | None = None,
    rollback_effect: Callable[[], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Converge immutable scheduler bytes and systemd state as one recoverable effect."""
    runner = command_runner or (lambda argv: _run(argv, timeout=60))
    verifier = validation_runner or (lambda argv: _run(argv, timeout=60))
    _validate_scheduler_parent(user_unit_dir, label="user unit directory")
    _validate_scheduler_parent(libexec_dir, label="libexec directory")
    _validate_scheduler_parent(
        user_unit_dir / "timers.target.wants",
        label="persistent timer enablement directory",
    )
    _validate_scheduler_parent(
        runtime_user_unit_dir,
        label="runtime user unit directory",
        allow_absent=True,
    )
    artifacts = _scheduler_artifacts(
        release=release,
        user_unit_dir=user_unit_dir,
        libexec_dir=libexec_dir,
    )
    changed = [item for item in artifacts if not _live_artifact_matches(item)]
    timers, services = _timer_states(command_runner=runner)
    intents = {
        name: _timer_intent(timers[name], unit=f"{name}.timer")
        for name in RUNTIME_SCHEDULER_NAMES
    }
    rollback_root = rollback_directory / "scheduler"
    if rollback_root.exists():
        raise RuntimeRefreshError(
            "scheduler-rollback-generation-exists",
            "scheduler rollback generation already exists",
            details={"path": str(rollback_root)},
        )
    rollback_root.mkdir(parents=True, exist_ok=False, mode=0o700)
    backup_files = rollback_root / "files"
    backup_files.mkdir(mode=0o700)
    required_timer_unit = user_unit_dir / f"{REQUIRED_RUNTIME_TIMER}.timer"
    required_enablement_links = [
        {
            "name": REQUIRED_RUNTIME_TIMER,
            "kind": "persistent-wants-link",
            "live_path": str(
                user_unit_dir
                / "timers.target.wants"
                / f"{REQUIRED_RUNTIME_TIMER}.timer"
            ),
        },
        {
            "name": REQUIRED_RUNTIME_TIMER,
            "kind": "runtime-wants-link",
            "live_path": str(
                runtime_user_unit_dir
                / "timers.target.wants"
                / f"{REQUIRED_RUNTIME_TIMER}.timer"
            ),
        },
    ]
    preimage = {
        "schema_version": SCHEMA_VERSION,
        "kind": "bureau_runtime_scheduler_preimage",
        "source_commit": source_commit,
        "release_id": release_id,
        "artifacts": [_snapshot_live_artifact(item, backup_files) for item in artifacts],
        "timers": timers,
        "services": services,
        "timer_intent": intents,
        "enablement_links": [
            _snapshot_live_artifact(item, backup_files)
            for item in required_enablement_links
        ],
    }
    preimage_path = rollback_root / "preimage.json"
    atomic_write(preimage_path, canonical_bytes(preimage))

    systemd_mutated = False
    mutated_enablement_paths: set[str] = set()
    try:
        if before_validation is not None:
            before_validation()
        for item in changed:
            source = Path(item["source_path"])
            live_path = Path(item["live_path"])
            atomic_write(
                live_path,
                source.read_bytes(),
                int(item["mode"], 8),
                staging_path=_scheduler_staging_path(live_path),
            )
        validation = _validate_scheduler_candidate(
            manifest_path=manifest_path,
            release=release,
            user_unit_dir=user_unit_dir,
            libexec_dir=libexec_dir,
            validation_runner=verifier,
            cycle_validator=cycle_validator,
        )
        persistent_link = Path(required_enablement_links[0]["live_path"])
        link_matches = False
        try:
            link_matches = (
                persistent_link.is_symlink()
                and persistent_link.resolve(strict=False)
                == required_timer_unit.resolve(strict=False)
            )
        except (OSError, RuntimeError):
            link_matches = False
        if intents[REQUIRED_RUNTIME_TIMER] == "enabled" and not link_matches:
            # Repair persistent enablement only when it was explicitly present.
            mutated_enablement_paths.add(str(persistent_link))
            _replace_with_symlink(
                persistent_link, f"../{REQUIRED_RUNTIME_TIMER}.timer"
            )
        systemd_mutated = True
        _run_scheduler_command(["daemon-reload"], command_runner=runner)
        if intents[REQUIRED_RUNTIME_TIMER] in {"enabled", "enabled-runtime"}:
            _run_scheduler_command(
                ["start", f"{REQUIRED_RUNTIME_TIMER}.timer"],
                command_runner=runner,
            )
        readback = _scheduler_readback(
            source_commit=source_commit,
            release_id=release_id,
            release=release,
            user_unit_dir=user_unit_dir,
            libexec_dir=libexec_dir,
            prior_timers=timers,
            timer_intent=intents,
            command_runner=runner,
        )
        readback["candidate_validation"] = validation
        readback["changed_artifacts"] = [item["live_path"] for item in changed]
        readback["rollback_preimage_path"] = str(preimage_path)
        if after_activation is not None:
            after_activation(readback)
    except Exception as exc:
        rollback_failures = (
            _restore_scheduler_preimage(
                preimage,
                mutated_enablement_paths=mutated_enablement_paths,
                command_runner=runner,
            )
            if systemd_mutated
            else [
                *_restore_scheduler_files(preimage),
                *_restore_scheduler_enablement_links(
                    preimage, mutated_paths=mutated_enablement_paths
                ),
            ]
        )
        if rollback_effect is not None:
            try:
                rollback_failures.extend(rollback_effect())
            except Exception as rollback_exc:
                rollback_failures.append(
                    {"operation": ["restore-install"], "error": repr(rollback_exc)}
                )
        error = exc.as_dict() if isinstance(exc, RuntimeRefreshError) else {
            "code": "scheduler-convergence-unexpected",
            "message": repr(exc),
            "details": {},
        }
        if rollback_failures:
            raise RuntimeRefreshError(
                "scheduler-convergence-recovery-required",
                "scheduler convergence failed and exact preimage recovery is incomplete",
                details={
                    "cause": error,
                    "rollback_failures": rollback_failures,
                    "preimage_path": str(preimage_path),
                    "safe_to_retry": False,
                },
            ) from exc
        raise RuntimeRefreshError(
            "scheduler-convergence-rolled-back",
            "scheduler convergence failed; exact preimage was restored",
            details={
                "cause": error,
                "preimage_path": str(preimage_path),
                "safe_to_retry": False,
            },
        ) from exc
    return readback


def readback_user_scheduler(
    scheduler_receipt: dict[str, Any],
    *,
    expected_commit: str,
    command_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Re-read one result-bound scheduler deployment from live user systemd."""
    if (
        scheduler_receipt.get("kind") != "bureau_runtime_scheduler_readback"
        or scheduler_receipt.get("source_commit") != expected_commit
        or scheduler_receipt.get("authoritative") is not True
    ):
        raise RuntimeRefreshError(
            "scheduler-receipt-invalid",
            "installer scheduler receipt is not bound to the deployed source",
        )
    runner = command_runner or (lambda argv: _run(argv, timeout=60))
    prior_timers = scheduler_receipt.get("pre_convergence_timers")
    timer_intent = scheduler_receipt.get("prior_timer_intent")
    if not isinstance(prior_timers, dict) or not isinstance(timer_intent, dict):
        raise RuntimeRefreshError(
            "scheduler-receipt-invalid", "installer scheduler receipt lacks timer preimage"
        )
    # Old refreshes activated absent timers and promoted runtime-only enablement.
    # Authenticate those immutable receipts without repeating that behavior.
    recorded_timers = scheduler_receipt.get("timers")
    recorded_supply = (
        recorded_timers.get(REQUIRED_RUNTIME_TIMER, {})
        if isinstance(recorded_timers, dict)
        else {}
    )
    legacy_supply_persistent = (
        timer_intent.get(REQUIRED_RUNTIME_TIMER) in {"absent", "enabled-runtime"}
        and isinstance(recorded_supply, dict)
        and recorded_supply.get("UnitFileState") == "enabled"
        and recorded_supply.get("ActiveState") == "active"
    )
    return _scheduler_readback(
        source_commit=expected_commit,
        release_id=str(scheduler_receipt.get("release_id", "")),
        release=Path(str(scheduler_receipt.get("immutable_release_path", ""))),
        user_unit_dir=Path(str(scheduler_receipt.get("user_unit_dir", ""))),
        libexec_dir=Path(str(scheduler_receipt.get("libexec_dir", ""))),
        prior_timers=prior_timers,
        timer_intent=timer_intent,
        command_runner=runner,
        legacy_supply_persistent=legacy_supply_persistent,
    )


def _scheduler_closeout_readbacks_match(
    persisted: dict[str, Any], current: dict[str, Any]
) -> bool:
    """Compare result-bound scheduler invariants while ignoring transient service state."""
    if current == persisted:
        return True
    stable_fields = (
        "schema_version",
        "kind",
        "source_commit",
        "release_id",
        "immutable_release_path",
        "user_unit_dir",
        "libexec_dir",
        "required_timer",
        "artifacts",
        "prior_timer_intent",
        "pre_convergence_timers",
        "authoritative",
    )
    if any(current.get(field) != persisted.get(field) for field in stable_fields):
        return False
    previous_timers = persisted.get("timers")
    current_timers = current.get("timers")
    if previous_timers is None and current_timers is None:
        # Historical already-current/no-effect receipts have services but no timer snapshot.
        previous_timers = current_timers = {}
        expected_names: set[str] = set()
    else:
        expected_names = set(RUNTIME_SCHEDULER_NAMES)
    if (
        not isinstance(previous_timers, dict)
        or not isinstance(current_timers, dict)
        or set(previous_timers) != expected_names
        or set(current_timers) != expected_names
    ):
        return False
    for name in expected_names:
        previous = previous_timers[name]
        observed = current_timers[name]
        if (
            not isinstance(previous, dict)
            or not isinstance(observed, dict)
            or any(
                previous.get(key) != observed.get(key)
                for key in ("LoadState", "UnitFileState", "ActiveState", "FragmentPath")
            )
            or not _timer_substate_matches(previous, observed)
        ):
            return False
    persisted_services = persisted.get("services")
    current_services = current.get("services")
    expected_names = set(RUNTIME_SCHEDULER_NAMES)
    if (
        not isinstance(persisted_services, dict)
        or not isinstance(current_services, dict)
        or set(persisted_services) != expected_names
        or set(current_services) != expected_names
    ):
        return False
    for name in RUNTIME_SCHEDULER_NAMES:
        persisted_state = persisted_services.get(name)
        current_state = current_services.get(name)
        if not isinstance(persisted_state, dict) or not isinstance(current_state, dict):
            return False
        fields = ("LoadState", "FragmentPath")
        if name == REQUIRED_RUNTIME_TIMER:
            fields += ("Result",)
        if any(current_state.get(field) != persisted_state.get(field) for field in fields):
            return False
    return True


def _install_closeout_readbacks_match(
    persisted: dict[str, Any],
    current: dict[str, Any],
    install_receipt: dict[str, Any],
) -> bool:
    """Authenticate immutable install evidence when historical readback omits scheduler state."""
    persisted_base = dict(persisted)
    current_base = dict(current)
    persisted_scheduler = persisted_base.pop("scheduler", None)
    current_scheduler = current_base.pop("scheduler", None)
    if current_base != persisted_base:
        return False
    if persisted_scheduler is None:
        return current_scheduler is None
    if not isinstance(persisted_scheduler, dict):
        return False
    installed_scheduler = install_receipt.get("scheduler")
    if not isinstance(installed_scheduler, dict) or not _scheduler_closeout_readbacks_match(
        persisted_scheduler, installed_scheduler
    ):
        return False
    # Historical install authentication intentionally cannot reproduce live systemd
    # state. The persisted scheduler evidence is already bound by the immutable
    # result and installer receipt. If a reader does provide scheduler state, compare
    # only the invariants that readback_user_scheduler itself validates as stable.
    if current_scheduler is None:
        return True
    if not isinstance(current_scheduler, dict):
        return False
    return _scheduler_closeout_readbacks_match(persisted_scheduler, current_scheduler)


def _is_sha256(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _default_read_only_authority_store() -> Any:
    # Imported lazily because v2 imports this module for state-root validation.
    from .read_only_state import ReadOnlyStateStore

    return ReadOnlyStateStore(DEFAULT_BUREAU_STATE_DB, DEFAULT_BUREAU_STATE_ROOT)


def _default_authority_store() -> Any:
    # Imported lazily because v2 imports this module for state-root validation.
    from .v2 import StateStore

    return StateStore(DEFAULT_BUREAU_STATE_DB, DEFAULT_BUREAU_STATE_ROOT)


def _authority_store_binding(store: Any) -> dict[str, str]:
    path = getattr(store, "path", None)
    root = getattr(store, "state_root", None)
    if not isinstance(path, Path) or not isinstance(root, Path):
        raise RuntimeRefreshError(
            "authority-state-store-invalid",
            "authoritative StateStore has no typed path binding",
        )
    resolved_path = path.expanduser().resolve()
    resolved_root = root.expanduser().resolve()
    if resolved_path.parent != resolved_root:
        raise RuntimeRefreshError(
            "authority-state-store-invalid",
            "authoritative StateStore database is outside its state root",
        )
    return {"state_db": str(resolved_path), "state_root": str(resolved_root)}


def _authority_store_from_intent(intent: dict[str, Any]) -> Any:
    binding = intent.get("authority_state_store")
    if not isinstance(binding, dict) or set(binding) != {"state_db", "state_root"}:
        raise RuntimeRefreshError(
            "authority-state-store-binding-invalid",
            "runtime-refresh intent has no exact authoritative StateStore binding",
        )
    state_db = Path(str(binding.get("state_db", ""))).expanduser().resolve()
    state_root = Path(str(binding.get("state_root", ""))).expanduser().resolve()
    if state_db.parent != state_root:
        raise RuntimeRefreshError(
            "authority-state-store-binding-invalid",
            "intent authoritative StateStore database is outside its state root",
        )
    # Imported lazily because v2 imports this module for state-root validation.
    from .v2 import StateStore

    return StateStore(state_db, state_root)


def _bound_authority_store(intent: dict[str, Any], store: Any | None) -> Any:
    resolved = store or _authority_store_from_intent(intent)
    observed = _authority_store_binding(resolved)
    if observed != intent.get("authority_state_store"):
        raise RuntimeRefreshError(
            "authority-state-store-binding-mismatch",
            "provided StateStore differs from the intent authority binding",
            details={"expected": intent.get("authority_state_store"), "observed": observed},
        )
    return resolved


def _closeout_authority_store(intent: dict[str, Any], store: Any | None) -> Any:
    if "authority_state_store" in intent:
        return _bound_authority_store(intent, store)
    # Historical typed intents predate the StateStore path field. The closeout
    # still resolves exactly one typed store; it does not infer task truth from
    # the installed Registry snapshot.
    resolved = store or _default_authority_store()
    _authority_store_binding(resolved)
    return resolved


def _read_authority_task(store: Any, task_id: str) -> dict[str, Any]:
    try:
        current = store.task_spec(task_id)
    except (legacy.StateError, OSError, sqlite3.Error) as exc:
        raise RuntimeRefreshError(
            "authority-state-store-invalid",
            "authoritative StateStore TaskSpec read failed",
            details={"task_id": task_id, "error": str(exc)},
        ) from exc
    if current is None:
        raise RuntimeRefreshError(
            "authority-task-missing",
            "approval_task_id is absent from the authoritative StateStore",
            details={"task_id": task_id},
        )
    return current


def _read_authority_task_revision(
    store: Any, task_id: str, revision: int
) -> dict[str, Any]:
    from . import task_specs

    try:
        with store.connect() as connection:
            return task_specs.get_revision(connection, task_id, revision)
    except (
        AttributeError,
        legacy.StateError,
        task_specs.TaskSpecError,
        OSError,
        sqlite3.Error,
    ) as exc:
        raise RuntimeRefreshError(
            "authority-state-store-history-invalid",
            "authoritative StateStore TaskSpec history read failed",
            details={
                "task_id": task_id,
                "revision": revision,
                "error": str(exc),
            },
        ) from exc


def _put_authority_task(
    store: Any,
    spec: dict[str, Any],
    *,
    idempotency_key: str,
    expected_revision: int,
    source: str,
    activation_observation: dict[str, Any] | None = None,
    activation_evidence: dict[str, Any] | None = None,
    runtime_state_root: Path | None = None,
    unused_authority_closeout_guard: Any | None = None,
) -> dict[str, Any]:
    try:
        if source == "runtime-refresh-no-run-closeout":
            return store.put_runtime_refresh_no_run_closeout_task_spec(
                spec,
                idempotency_key=idempotency_key,
                expected_revision=expected_revision,
            )
        if source == "runtime-refresh-unused-authority-closeout":
            return store.put_runtime_refresh_unused_authority_closeout_task_spec(
                spec,
                idempotency_key=idempotency_key,
                expected_revision=expected_revision,
                runtime_state_root=runtime_state_root,
                closeout_guard=unused_authority_closeout_guard,
                closeout_execution_capability=(
                    _current_unused_authority_closeout_execution_capability()
                ),
            )
        if source == "runtime-refresh-protected-publication-activation":
            return store.put_runtime_refresh_protected_publication_activation_task_spec(
                spec,
                idempotency_key=idempotency_key,
                expected_revision=expected_revision,
                activation_observation=activation_observation,
                activation_evidence=activation_evidence,
            )
        return store.put_task_spec(
            spec,
            idempotency_key=idempotency_key,
            expected_revision=expected_revision,
            source=source,
        )
    except (legacy.StateError, OSError, sqlite3.Error) as exc:
        raise RuntimeRefreshError(
            "authority-task-cas-failed",
            "authoritative TaskSpec compare-and-swap failed closed",
            details={
                "task_id": spec.get("id"),
                "expected_revision": expected_revision,
                "error": str(exc),
            },
        ) from exc


def _validated_authority_target_binding(value: Any) -> dict[str, Any]:
    fields = {
        "schema_version",
        "kind",
        "task_id",
        "authority_revision",
        "authority_spec_sha256",
        "target_sha256",
        "intent_sha256",
        "bound_at",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise RuntimeRefreshError(
            "authority-target-binding-invalid",
            "runtime-refresh authority target binding is malformed",
        )
    if (
        value.get("schema_version") != RUNTIME_AUTHORITY_SCHEMA_VERSION
        or value.get("kind") != RUNTIME_AUTHORITY_BINDING_KIND
        or not isinstance(value.get("task_id"), str)
        or not isinstance(value.get("authority_revision"), int)
        or isinstance(value.get("authority_revision"), bool)
        or value["authority_revision"] < 1
        or not _is_sha256(value.get("authority_spec_sha256"))
        or not _is_sha256(value.get("target_sha256"))
        or not _is_sha256(value.get("intent_sha256"))
        or not isinstance(value.get("bound_at"), str)
    ):
        raise RuntimeRefreshError(
            "authority-target-binding-invalid",
            "runtime-refresh authority target binding values are invalid",
        )
    parse_time(value["bound_at"])
    return dict(value)


def _validated_authority_consumption(value: Any) -> dict[str, Any]:
    fields = {
        "schema_version",
        "kind",
        "status",
        "task_id",
        "authority_revision",
        "authority_spec_sha256",
        "target_sha256",
        "intent_sha256",
        "result_sha256",
        "consumed_at",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise RuntimeRefreshError(
            "authority-consumption-invalid",
            "runtime-refresh authority consumption is malformed",
        )
    if (
        value.get("schema_version") != RUNTIME_AUTHORITY_SCHEMA_VERSION
        or value.get("kind") != RUNTIME_AUTHORITY_CONSUMPTION_KIND
        or value.get("status") != "consumed"
        or not isinstance(value.get("task_id"), str)
        or not isinstance(value.get("authority_revision"), int)
        or isinstance(value.get("authority_revision"), bool)
        or value["authority_revision"] < 1
        or not _is_sha256(value.get("authority_spec_sha256"))
        or not _is_sha256(value.get("target_sha256"))
        or not _is_sha256(value.get("intent_sha256"))
        or not _is_sha256(value.get("result_sha256"))
        or not isinstance(value.get("consumed_at"), str)
    ):
        raise RuntimeRefreshError(
            "authority-consumption-invalid",
            "runtime-refresh authority consumption values are invalid",
        )
    parse_time(value["consumed_at"])
    return dict(value)


def _runtime_authority_metadata(spec: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    metadata = spec.get("metadata")
    authority = metadata.get("runtime_refresh_authority") if isinstance(metadata, dict) else None
    if not isinstance(metadata, dict) or not isinstance(authority, dict):
        raise RuntimeRefreshError(
            "authority-contract-missing",
            "TaskSpec has no runtime_refresh_authority contract",
        )
    return metadata, authority


def _validated_runtime_source_precondition(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    fields = {
        "schema_version",
        "policy",
        "identity_sources",
        "require_deployment_registry_identity_match",
        "registered_deployed_source_commit",
        "registered_manifest_sha256",
        "registered_registry_source_commit",
        "ancestry_verification",
        "require_target_freshness",
        "required_before",
        "fail_closed",
        "does_not_establish",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise RuntimeRefreshError(
            "authority-source-precondition-contract-invalid",
            "runtime authority source_precondition contract is malformed",
        )
    commit_fields = (
        value.get("registered_deployed_source_commit"),
        value.get("registered_registry_source_commit"),
    )
    if (
        value.get("schema_version") != 1
        or value.get("policy") != "registered-source-or-verified-target-ancestor"
        or value.get("identity_sources")
        != ["deployment-manifest.source_commit", "canonical-registry.source_commit"]
        or value.get("require_deployment_registry_identity_match") is not True
        or value.get("ancestry_verification") != "git-merge-base-is-ancestor"
        or value.get("require_target_freshness") is not True
        or value.get("required_before") != ["prepare-intent", "apply"]
        or value.get("fail_closed") is not True
        or not all(
            isinstance(item, str)
            and len(item) == 40
            and all(character in "0123456789abcdef" for character in item)
            for item in commit_fields
        )
        or commit_fields[0] != commit_fields[1]
        or not _is_sha256(value.get("registered_manifest_sha256"))
        or not isinstance(value.get("does_not_establish"), list)
        or not all(isinstance(item, str) and item for item in value["does_not_establish"])
    ):
        raise RuntimeRefreshError(
            "authority-source-precondition-contract-invalid",
            "runtime authority source_precondition values are invalid",
        )
    return dict(value)


def _validate_candidate_runtime_source_identity(candidate: dict[str, Any]) -> None:
    ancestry = candidate.get("source_ancestry")
    identity = candidate.get("runtime_source_identity")
    deployed = candidate.get("deployed_source_commit")
    main_commit = candidate.get("main_commit")
    if (
        not isinstance(ancestry, dict)
        or ancestry.get("schema_version") != 1
        or ancestry.get("status") != "proven"
        or ancestry.get("deployed_source_commit") != deployed
        or ancestry.get("main_commit") != main_commit
    ):
        raise RuntimeRefreshError(
            "source-ancestry-unproven",
            "runtime refresh source ancestry is not proven for the exact target",
        )
    method = ancestry.get("method")
    if method == "same-commit":
        ancestry_valid = deployed == main_commit
    elif method == "github-compare":
        ancestry_valid = (
            ancestry.get("compare_status") == "ahead"
            and isinstance(ancestry.get("ahead_by"), int)
            and not isinstance(ancestry.get("ahead_by"), bool)
            and ancestry["ahead_by"] > 0
            and ancestry.get("behind_by") == 0
            and ancestry.get("merge_base_commit") == deployed
        )
    elif method == "first-parent-walk":
        ancestry_valid = (
            isinstance(ancestry.get("ahead_by"), int)
            and not isinstance(ancestry.get("ahead_by"), bool)
            and ancestry["ahead_by"] > 0
            and ancestry.get("behind_by") == 0
            and ancestry.get("merge_base_commit") == deployed
        )
    else:
        ancestry_valid = False
    if not ancestry_valid:
        raise RuntimeRefreshError(
            "source-ancestry-unproven",
            "runtime refresh source ancestry evidence is malformed or divergent",
        )
    if (
        not isinstance(identity, dict)
        or identity.get("schema_version") != 1
        or identity.get("status") != "proven"
        or identity.get("deployed_source_commit") != deployed
        or identity.get("registry_source_commit") != deployed
        or identity.get("registry_reasons") != []
    ):
        raise RuntimeRefreshError(
            "runtime-source-identity-unproven",
            "deployment manifest and canonical Registry source identity do not match",
        )


def _registered_source_ancestry_is_proven(
    proof: Any,
    *,
    registered_source_commit: str,
    deployed_source_commit: str,
) -> bool:
    fields = {
        "schema_version",
        "status",
        "method",
        "registered_source_commit",
        "deployed_source_commit",
        "compare_status",
        "ahead_by",
        "behind_by",
        "merge_base_commit",
    }
    if (
        not isinstance(proof, dict)
        or set(proof) != fields
        or proof.get("schema_version") != 1
        or proof.get("status") != "proven"
        or proof.get("registered_source_commit") != registered_source_commit
        or proof.get("deployed_source_commit") != deployed_source_commit
    ):
        return False
    method = proof.get("method")
    if method == "same-commit":
        return (
            registered_source_commit == deployed_source_commit
            and proof.get("compare_status") == "identical"
            and proof.get("ahead_by") == 0
            and proof.get("behind_by") == 0
            and proof.get("merge_base_commit") == registered_source_commit
        )
    if method == "github-compare":
        return (
            proof.get("compare_status") == "ahead"
            and isinstance(proof.get("ahead_by"), int)
            and not isinstance(proof.get("ahead_by"), bool)
            and proof["ahead_by"] > 0
            and proof.get("behind_by") == 0
            and proof.get("merge_base_commit") == registered_source_commit
        )
    if method == "first-parent-walk":
        return (
            isinstance(proof.get("ahead_by"), int)
            and not isinstance(proof.get("ahead_by"), bool)
            and proof["ahead_by"] > 0
            and proof.get("behind_by") == 0
            and proof.get("merge_base_commit") == registered_source_commit
        )
    return False


def _validate_candidate_source_precondition(
    candidate: dict[str, Any], source_precondition: dict[str, Any] | None
) -> None:
    if source_precondition is None:
        return
    _validate_candidate_runtime_source_identity(candidate)
    registered_source_commit = source_precondition["registered_deployed_source_commit"]
    deployed_source_commit = candidate.get("deployed_source_commit")
    proof = candidate.get("registered_source_ancestry")
    if deployed_source_commit == registered_source_commit and proof is None:
        # Exact equality is itself the lower-bound witness. This keeps replay
        # compatible with historical exact-source observations that predate the
        # explicit registered_source_ancestry evidence field.
        return
    if not isinstance(deployed_source_commit, str) or not _registered_source_ancestry_is_proven(
        proof,
        registered_source_commit=registered_source_commit,
        deployed_source_commit=deployed_source_commit,
    ):
        raise RuntimeRefreshError(
            "registered-source-lower-bound-unproven",
            "live runtime source is older than, divergent from, or not proven to "
            "descend from the registered source",
            details={
                "registered_source_commit": registered_source_commit,
                "deployed_source_commit": deployed_source_commit,
            },
        )


def _bootstrap_compatible_activation_observation(
    observation: dict[str, Any],
    source_precondition: dict[str, Any] | None,
) -> dict[str, Any]:
    """Project only redundant exact-source ancestry for an older bootstrap consumer.

    The full current observation is validated before this helper is called. When the
    registered and deployed source commits are identical, exact equality is already the
    source lower-bound witness accepted by historical contracts, so the explicit
    registered_source_ancestry field is redundant. Genuine descendant proofs remain
    explicit and therefore continue to fail closed on consumers that predate them.
    """
    if source_precondition is None or "registered_source_ancestry" not in observation:
        return observation
    registered_source_commit = source_precondition["registered_deployed_source_commit"]
    deployed_source_commit = observation.get("deployed_source_commit")
    if deployed_source_commit != registered_source_commit:
        return observation
    proof = observation.get("registered_source_ancestry")
    if (
        not _registered_source_ancestry_is_proven(
            proof,
            registered_source_commit=registered_source_commit,
            deployed_source_commit=deployed_source_commit,
        )
        or proof.get("method") != "same-commit"
    ):
        raise RuntimeRefreshError(
            "authority-activation-source-precondition-witness-invalid",
            "exact-source bootstrap compatibility requires a proven same-commit witness",
        )
    projected = json.loads(json.dumps(observation))
    projected.pop("registered_source_ancestry", None)
    projected.pop("observation_sha256", None)
    projected = bind_digest(projected, "observation_sha256")
    _validated_protected_publication_activation_observation_contract(projected)
    _validate_candidate_source_precondition(projected, source_precondition)
    if projected.get("target_sha256") != observation.get("target_sha256"):
        raise RuntimeRefreshError(
            "authority-activation-bootstrap-projection-target-drift",
            "bootstrap-compatible activation witness changed target identity",
        )
    return projected

def _validate_runtime_refresh_authority_contract(
    *,
    spec: dict[str, Any],
    approval_task_id: str,
    allow_planned: bool,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    if spec.get("id") != approval_task_id:
        raise RuntimeRefreshError(
            "authority-task-id-mismatch",
            "TaskSpec does not match approval_task_id",
            details={"expected": approval_task_id, "observed": spec.get("id")},
        )
    state = spec.get("state")
    if state in legacy.TERMINAL_TASK_STATES:
        raise RuntimeRefreshError(
            "authority-task-terminal",
            "terminal TaskSpec cannot authorize or bootstrap a runtime refresh",
            details={"task_id": approval_task_id, "state": state},
        )
    metadata, authority = _runtime_authority_metadata(spec)
    required_values = {
        "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
        "single_use": True,
        "required_action_class": "runtime_mutation",
        "required_claim_resource": "component.bureau.runtime",
        "target_binding": RUNTIME_AUTHORITY_TARGET_BINDING,
        "forbid_foreign_task_substitution": True,
        "forbid_historical_target_reuse": True,
        "successor_task_required_after_terminal": True,
    }
    mismatched = {
        key: {"expected": value, "observed": authority.get(key)}
        for key, value in required_values.items()
        if authority.get(key) != value
    }
    if mismatched:
        raise RuntimeRefreshError(
            "authority-contract-invalid",
            "TaskSpec runtime_refresh_authority contract is not structurally valid",
            details={"mismatched": mismatched},
        )
    mode = authority.get("mode")
    if mode not in RUNTIME_AUTHORITY_SUPPORTED_MODES:
        raise RuntimeRefreshError(
            "authority-contract-generation-unsupported",
            "runtime authority contract generation is not supported by this runner",
            details={
                "observed_mode": mode,
                "supported_modes": sorted(RUNTIME_AUTHORITY_SUPPORTED_MODES),
            },
        )
    source_precondition = _validated_runtime_source_precondition(
        authority.get("source_precondition")
    )
    if mode == RUNTIME_AUTHORITY_MODE and source_precondition is not None:
        raise RuntimeRefreshError(
            "authority-contract-generation-invalid",
            "legacy runtime authority mode cannot carry source_precondition",
            details={
                "observed_mode": mode,
                "required_mode": RUNTIME_AUTHORITY_MODE_SOURCE_PRECONDITION,
            },
        )
    if mode == RUNTIME_AUTHORITY_MODE_SOURCE_PRECONDITION and source_precondition is None:
        raise RuntimeRefreshError(
            "authority-contract-generation-invalid",
            "source-precondition authority mode requires source_precondition",
            details={"observed_mode": mode},
        )
    required_states = authority.get("required_task_state")
    if required_states != list(RUNTIME_AUTHORITY_ALLOWED_STATES):
        raise RuntimeRefreshError(
            "authority-state-contract-invalid",
            "runtime authority allowed-state contract is invalid",
            details={"observed": required_states},
        )
    allowed_states = set(required_states)
    if allow_planned:
        allowed_states.add("planned")
    if state not in allowed_states:
        raise RuntimeRefreshError(
            "authority-task-state-invalid",
            "TaskSpec is not in an allowed runtime-authority state",
            details={"task_id": approval_task_id, "state": state},
        )
    claims = spec.get("claims")
    if not isinstance(claims, list) or not any(
        isinstance(claim, dict)
        and claim.get("resource") == "component.bureau.runtime"
        and claim.get("mode") == "write"
        for claim in claims
    ):
        raise RuntimeRefreshError(
            "authority-claim-contract-invalid",
            "TaskSpec does not claim the required Bureau runtime resource",
        )
    return metadata, authority, str(state)


def _validated_post_publication_activation_contract(
    metadata: dict[str, Any],
) -> dict[str, Any] | None:
    value = metadata.get("post_publication_activation")
    if value is None:
        return None
    publication_pr = value.get("publication_pr") if isinstance(value, dict) else None
    required_checks = value.get("required_checks") if isinstance(value, dict) else None
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != RUNTIME_AUTHORITY_SCHEMA_VERSION
        or value.get("initial_state") != "planned"
        or value.get("activation_state") != "ready"
        or (
            publication_pr is not None
            and (
                not isinstance(publication_pr, int)
                or isinstance(publication_pr, bool)
                or publication_pr < 1
            )
        )
        or value.get("required_state_store_transition")
        != "compare-and-swap-current-revision"
        or value.get("required_activation_source")
        != "runtime-refresh-protected-publication-activation"
        or required_checks != list(DEFAULT_AUTHORITY_ADOPTION_REQUIRED_CHECKS)
    ):
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-contract-invalid",
            "post-publication runtime authority activation contract is invalid",
        )
    normalized = json.loads(json.dumps(value))
    normalized["publication_pr"] = publication_pr
    normalized["required_checks"] = list(required_checks)
    return normalized


def _validated_protected_publication_activation_observation_contract(
    value: Any,
    *,
    allow_legacy_requires_authorization: bool = False,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-observation-unproven",
            "protected-publication activation lacks typed runtime observation evidence",
        )
    try:
        verify_digest(value, "observation_sha256")
    except RuntimeRefreshError as exc:
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-observation-unproven",
            "protected-publication activation runtime observation digest is invalid",
            details={"cause_code": exc.code},
        ) from exc

    required_checks = list(DEFAULT_AUTHORITY_ADOPTION_REQUIRED_CHECKS)
    main_commit = value.get("main_commit")
    deployed_source_commit = value.get("deployed_source_commit")
    pull_request = value.get("pull_request")
    check_summary = value.get("check_summary")
    source_ancestry = value.get("source_ancestry")
    runtime_source_identity = value.get("runtime_source_identity")
    recovery_action = value.get("recovery_action")
    reason_codes = value.get("reason_codes")
    if (
        frozenset(value)
        not in (
            RUNTIME_AUTHORITY_ACTIVATION_OBSERVATION_REQUIRED_FIELDS,
            RUNTIME_AUTHORITY_ACTIVATION_OBSERVATION_REQUIRED_FIELDS
            | {"registered_source_ancestry"},
        )
        or value.get("schema_version") != SCHEMA_VERSION
        or value.get("kind") != "bureau_runtime_refresh_observation"
        or value.get("repository") != DEFAULT_REPOSITORY
        or value.get("required_checks") != required_checks
        or value.get("status") not in {"candidate", "alert"}
        or not isinstance(main_commit, str)
        or len(main_commit) != 40
        or any(character not in "0123456789abcdef" for character in main_commit)
        or not isinstance(deployed_source_commit, str)
        or len(deployed_source_commit) != 40
        or any(
            character not in "0123456789abcdef"
            for character in deployed_source_commit
        )
        or not _is_sha256(value.get("deployed_manifest_sha256"))
        or not _is_sha256(value.get("target_sha256"))
        or value.get("target_sha256")
        != sha256_bytes(canonical_bytes(_target_payload(value)))
        or not isinstance(check_summary, dict)
        or not isinstance(source_ancestry, dict)
        or set(source_ancestry)
        != {
            "schema_version",
            "status",
            "method",
            "deployed_source_commit",
            "main_commit",
            "compare_status",
            "ahead_by",
            "behind_by",
            "merge_base_commit",
        }
        or not isinstance(runtime_source_identity, dict)
        or set(runtime_source_identity)
        != {
            "schema_version",
            "status",
            "deployed_source_commit",
            "registry_source_commit",
            "registry_reasons",
        }
        or not isinstance(recovery_action, dict)
        or set(recovery_action) != {
            "action",
            "eligible",
            "requires_authorization",
        }
        or recovery_action.get("action") != "prepare-intent"
        or recovery_action.get("eligible") is not True
        or recovery_action.get("requires_authorization")
        is not bool(allow_legacy_requires_authorization)
        or not isinstance(reason_codes, list)
        or not all(isinstance(item, str) and item for item in reason_codes)
        or value.get("does_not_establish")
        != RUNTIME_AUTHORITY_ACTIVATION_OBSERVATION_DOES_NOT_ESTABLISH
        or (
            "registered_source_ancestry" in value
            and (
                not isinstance(value.get("registered_source_ancestry"), dict)
                or not _registered_source_ancestry_is_proven(
                    value["registered_source_ancestry"],
                    registered_source_commit=str(
                        value["registered_source_ancestry"].get(
                            "registered_source_commit", ""
                        )
                    ),
                    deployed_source_commit=str(deployed_source_commit),
                )
            )
        )
        or not isinstance(value.get("observed_at"), str)
        or not isinstance(value.get("slo_seconds"), int)
        or isinstance(value.get("slo_seconds"), bool)
        or value.get("slo_seconds") <= 0
    ):
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-observation-unproven",
            "protected-publication activation runtime observation is not canonical",
        )
    try:
        parse_time(value["observed_at"])
    except (TypeError, ValueError) as exc:
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-observation-unproven",
            "protected-publication activation runtime observation timestamp is invalid",
        ) from exc

    if deployed_source_commit != main_commit:
        if (
            not isinstance(pull_request, dict)
            or set(pull_request) != {"number", "url", "head_commit", "merge_commit"}
            or not isinstance(pull_request.get("number"), int)
            or isinstance(pull_request.get("number"), bool)
            or pull_request["number"] < 1
            or not isinstance(pull_request.get("head_commit"), str)
            or len(pull_request["head_commit"]) != 40
            or any(
                character not in "0123456789abcdef"
                for character in pull_request["head_commit"]
            )
            or pull_request.get("merge_commit") != main_commit
            or not (
                pull_request.get("url") is None
                or isinstance(pull_request.get("url"), str)
            )
            or not isinstance(value.get("merged_at"), str)
            or set(check_summary) != set(required_checks)
            or any(
                not isinstance(check_summary.get(name), dict)
                or set(check_summary[name]) != {"state", "observed_states"}
                or check_summary[name].get("state") != "success"
                or not isinstance(check_summary[name].get("observed_states"), list)
                or not check_summary[name]["observed_states"]
                or any(
                    state != "success"
                    for state in check_summary[name]["observed_states"]
                )
                for name in required_checks
            )
            or not isinstance(value.get("lag_commits"), int)
            or isinstance(value.get("lag_commits"), bool)
            or value["lag_commits"] <= 0
            or value.get("scheduler_target_state") != "source-not-current"
            or reason_codes != []
        ):
            raise RuntimeRefreshError(
                "authority-preflight-publication-activation-observation-unproven",
                "protected-publication activation runtime observation lacks canonical "
                "publication evidence",
            )
        try:
            parse_time(value["merged_at"])
        except (TypeError, ValueError) as exc:
            raise RuntimeRefreshError(
                "authority-preflight-publication-activation-observation-unproven",
                "protected-publication activation merge timestamp is invalid",
            ) from exc
    elif (
        pull_request is not None
        or value.get("merged_at") is not None
        or check_summary != {}
        or value.get("lag_commits") != 0
        or value.get("status") != "alert"
        or not isinstance(value.get("scheduler_target_state"), str)
        or not (
            value["scheduler_target_state"] == "missing-receipt"
            or value["scheduler_target_state"].startswith("drift:")
        )
        or not reason_codes
    ):
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-observation-unproven",
            "protected-publication activation same-source alert is not canonical",
        )

    try:
        _validate_candidate_runtime_source_identity(value)
    except RuntimeRefreshError as exc:
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-observation-unproven",
            "protected-publication activation runtime source identity is not proven",
            details={"cause_code": exc.code},
        ) from exc
    return json.loads(json.dumps(value))


def _validated_protected_publication_activation_observation(
    value: Any,
    *,
    activation_created_at: str,
    target_main_commit: str,
    expected_target_sha256: str | None = None,
    allow_legacy_requires_authorization: bool = False,
) -> dict[str, Any]:
    observation = _validated_protected_publication_activation_observation_contract(
        value,
        allow_legacy_requires_authorization=allow_legacy_requires_authorization,
    )
    if (
        observation.get("main_commit") != target_main_commit
        or (
            expected_target_sha256 is not None
            and (
                not _is_sha256(expected_target_sha256)
                or observation.get("target_sha256") != expected_target_sha256
            )
        )
    ):
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-observation-unproven",
            "protected-publication activation runtime observation is not deployable "
            "or target-bound",
            details={
                "status": observation.get("status"),
                "observed_main_commit": observation.get("main_commit"),
                "target_main_commit": target_main_commit,
                "observed_target_sha256": observation.get("target_sha256"),
                "expected_target_sha256": expected_target_sha256,
            },
        )
    try:
        activated_at = parse_time(activation_created_at)
        observed_at = parse_time(observation.get("observed_at"))
    except (TypeError, ValueError) as exc:
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-observation-unproven",
            "protected-publication activation runtime observation timestamp is invalid",
        ) from exc
    age_seconds = int((activated_at - observed_at).total_seconds())
    if age_seconds < -30 or age_seconds > 300:
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-observation-unproven",
            "protected-publication activation runtime observation is not fresh "
            "at the activation CAS",
            details={"age_seconds": age_seconds, "max_age_seconds": 300},
        )
    return observation


def _activation_manifest_digest_binding_is_valid(
    observation: Any,
    installed_runtime_validation: Any,
) -> bool:
    if not isinstance(observation, dict) or not isinstance(
        installed_runtime_validation, dict
    ):
        return False
    observed_manifest_sha256 = observation.get("deployed_manifest_sha256")
    installed_manifest_sha256 = installed_runtime_validation.get(
        "deployment_manifest_sha256"
    )
    return (
        _is_sha256(observed_manifest_sha256)
        and _is_sha256(installed_manifest_sha256)
        and installed_manifest_sha256 == observed_manifest_sha256
    )


def _protected_publication_activation_evidence(
    *,
    approval_task_id: str,
    adoption_revision: int,
    adoption_spec_sha256: str,
    activation_spec_sha256: str,
    idempotency_key: str,
    publication_pr: int,
    publication_merge_commit: str,
    target_main_commit: str,
    task_file_sha256: str,
    observation: dict[str, Any],
    installed_runtime_validation: dict[str, Any],
) -> dict[str, Any]:
    verify_digest(observation, "observation_sha256")
    verify_digest(installed_runtime_validation, "validation_sha256")
    if (
        not isinstance(adoption_revision, int)
        or isinstance(adoption_revision, bool)
        or adoption_revision < 1
        or not _is_sha256(adoption_spec_sha256)
        or not _is_sha256(activation_spec_sha256)
        or not isinstance(publication_pr, int)
        or isinstance(publication_pr, bool)
        or publication_pr < 1
        or not isinstance(publication_merge_commit, str)
        or len(publication_merge_commit) != 40
        or any(c not in "0123456789abcdef" for c in publication_merge_commit)
        or not isinstance(target_main_commit, str)
        or len(target_main_commit) != 40
        or any(c not in "0123456789abcdef" for c in target_main_commit)
        or not _is_sha256(task_file_sha256)
        or not _is_sha256(observation.get("target_sha256"))
        or installed_runtime_validation.get("kind")
        != "bureau_runtime_refresh_installed_activation_candidate_validation"
        or installed_runtime_validation.get("task_id") != approval_task_id
        or installed_runtime_validation.get("candidate_spec_sha256")
        != activation_spec_sha256
        or installed_runtime_validation.get("installed_source_commit")
        != observation.get("deployed_source_commit")
        or not _activation_manifest_digest_binding_is_valid(
            observation, installed_runtime_validation
        )
        or not _is_sha256(installed_runtime_validation.get("validation_sha256"))
    ):
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-evidence-invalid",
            "protected-publication activation evidence bindings are invalid",
        )
    material = {
        "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
        "kind": RUNTIME_AUTHORITY_ACTIVATION_EVIDENCE_KIND,
        "task_id": approval_task_id,
        "adoption_revision": adoption_revision,
        "adoption_spec_sha256": adoption_spec_sha256,
        "activation_spec_sha256": activation_spec_sha256,
        "idempotency_key": idempotency_key,
        "publication_pr": publication_pr,
        "publication_merge_commit": publication_merge_commit,
        "target_main_commit": target_main_commit,
        "task_file_sha256": task_file_sha256,
        "target_sha256": observation["target_sha256"],
        "observation_sha256": observation["observation_sha256"],
        "observation": json.loads(json.dumps(observation)),
        "installed_runtime_validation_sha256": installed_runtime_validation[
            "validation_sha256"
        ],
        "installed_runtime_validation": json.loads(
            json.dumps(installed_runtime_validation)
        ),
    }
    return bind_digest(material, "evidence_sha256")


def _validated_protected_publication_activation_evidence(
    value: Any,
    *,
    approval_task_id: str,
    adoption_revision: int,
    adoption_spec_sha256: str,
    activation_spec_sha256: str,
    idempotency_key: str,
    publication_pr: int,
    publication_merge_commit: str,
    target_main_commit: str,
    target_sha256: str | None,
    expected_task_file_sha256: str | None,
    activation_created_at: str,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-evidence-invalid",
            "protected-publication activation evidence is not an object",
        )
    try:
        verify_digest(value, "evidence_sha256")
    except RuntimeRefreshError as exc:
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-evidence-invalid",
            "protected-publication activation evidence digest is invalid",
            details={"cause_code": exc.code},
        ) from exc
    if (
        set(value) != RUNTIME_AUTHORITY_ACTIVATION_EVIDENCE_REQUIRED_FIELDS
        or value.get("schema_version") != RUNTIME_AUTHORITY_SCHEMA_VERSION
        or value.get("kind") != RUNTIME_AUTHORITY_ACTIVATION_EVIDENCE_KIND
        or value.get("task_id") != approval_task_id
        or value.get("adoption_revision") != adoption_revision
        or value.get("adoption_spec_sha256") != adoption_spec_sha256
        or value.get("activation_spec_sha256") != activation_spec_sha256
        or value.get("idempotency_key") != idempotency_key
        or value.get("publication_pr") != publication_pr
        or value.get("publication_merge_commit") != publication_merge_commit
        or not isinstance(value.get("target_main_commit"), str)
        or len(value["target_main_commit"]) != 40
        or any(c not in "0123456789abcdef" for c in value["target_main_commit"])
        or not _is_sha256(value.get("task_file_sha256"))
        or (
            expected_task_file_sha256 is not None
            and (
                not _is_sha256(expected_task_file_sha256)
                or value.get("task_file_sha256") != expected_task_file_sha256
            )
        )
        or not _is_sha256(value.get("target_sha256"))
        or not _is_sha256(value.get("observation_sha256"))
        or not isinstance(value.get("observation"), dict)
        or value["observation"].get("observation_sha256")
        != value.get("observation_sha256")
        or value["observation"].get("main_commit")
        != value.get("target_main_commit")
        or value["observation"].get("target_sha256") != value.get("target_sha256")
        or not isinstance(value.get("installed_runtime_validation"), dict)
        or value.get("installed_runtime_validation_sha256")
        != value["installed_runtime_validation"].get("validation_sha256")
        or value["installed_runtime_validation"].get("task_id") != approval_task_id
        or value["installed_runtime_validation"].get("candidate_spec_sha256")
        != activation_spec_sha256
        or value["installed_runtime_validation"].get("installed_source_commit")
        != value["observation"].get("deployed_source_commit")
        or not _activation_manifest_digest_binding_is_valid(
            value["observation"], value["installed_runtime_validation"]
        )
    ):
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-evidence-invalid",
            "protected-publication activation evidence does not match the exact CAS",
        )
    try:
        verify_digest(value["installed_runtime_validation"], "validation_sha256")
    except RuntimeRefreshError as exc:
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-evidence-invalid",
            "installed runtime validation receipt digest is invalid",
            details={"cause_code": exc.code},
        ) from exc
    legacy_requires_authorization = (
        value["observation"].get("recovery_action", {}).get("requires_authorization")
        is True
    )
    if legacy_requires_authorization and (
        value["installed_runtime_validation"].get("package_tree_sha256")
        not in RUNTIME_AUTHORITY_LEGACY_AUTHORIZATION_PACKAGE_TREE_SHA256S
    ):
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-observation-unproven",
            "legacy authorization observation is not bound to a known pre-policy runtime",
        )
    validated_observation = _validated_protected_publication_activation_observation(
        value["observation"],
        activation_created_at=activation_created_at,
        target_main_commit=target_main_commit,
        expected_target_sha256=(
            target_sha256 if target_sha256 is not None else value["target_sha256"]
        ),
        allow_legacy_requires_authorization=legacy_requires_authorization,
    )
    validated_evidence = json.loads(json.dumps(value))
    validated_evidence["observation"] = validated_observation
    return validated_evidence


def _historical_protected_publication_bootstrap(
    *, store: Any, approval_task_id: str
) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
    historical = _read_authority_task_revision(store, approval_task_id, 1)
    historical_spec = historical.get("spec")
    if not isinstance(historical_spec, dict):
        raise RuntimeRefreshError(
            "authority-closeout-protected-publication-adoption-unproven",
            "historical TaskSpec bootstrap payload is invalid",
        )
    metadata = historical_spec.get("metadata")
    publication_path = (
        metadata.get("publication_path") if isinstance(metadata, dict) else None
    )
    if not isinstance(publication_path, dict) or publication_path.get("kind") != (
        "normal-protected-pull-request"
    ):
        return None
    activation = _validated_post_publication_activation_contract(metadata)
    if activation is None:
        created_at = historical.get("created_at")
        try:
            created_at_time = parse_time(created_at) if isinstance(created_at, str) else None
        except (TypeError, ValueError):
            created_at_time = None
        if (
            created_at_time is None
            or created_at_time
            >= RUNTIME_AUTHORITY_POST_PUBLICATION_ACTIVATION_LEGACY_CUTOFF
        ):
            raise RuntimeRefreshError(
                "authority-preflight-protected-publication-activation-invalid",
                "markerless protected-publication bootstrap is not grandfathered by "
                "the immutable activation cutoff",
                details={
                    "task_id": approval_task_id,
                    "revision": historical.get("revision"),
                    "created_at": created_at,
                    "cutoff": isoformat(
                        RUNTIME_AUTHORITY_POST_PUBLICATION_ACTIVATION_LEGACY_CUTOFF
                    ),
                },
            )
        return historical, None
    relative = _runtime_authority_task_path(approval_task_id).as_posix()
    if (
        publication_path.get("state_store_transition")
        != "seed-missing-preserve-state-store"
        or publication_path.get("scope") != f"exactly {relative}"
        or publication_path.get("initial_state") != "planned"
    ):
        raise RuntimeRefreshError(
            "authority-closeout-protected-publication-adoption-unproven",
            "historical TaskSpec protected-publication bootstrap contract is invalid",
        )
    return historical, activation


def _validate_protected_publication_adoption_bootstrap(
    *, historical_spec: dict[str, Any], publication_pr: int
) -> None:
    metadata = historical_spec.get("metadata")
    if not isinstance(metadata, dict):
        raise RuntimeRefreshError(
            "authority-closeout-protected-publication-adoption-unproven",
            "historical protected-publication TaskSpec metadata is invalid",
        )
    activation = _validated_post_publication_activation_contract(metadata)
    if activation is None:
        return
    authority = metadata.get("runtime_refresh_authority")
    declared_publication_pr = activation["publication_pr"]
    if (
        historical_spec.get("state") != "planned"
        or metadata.get("protected_publication_adoption") is not None
        or metadata.get(RUNTIME_AUTHORITY_ACTIVATION_OBSERVATION_FIELD) is not None
        or metadata.get("runtime_closeout") is not None
        or not isinstance(authority, dict)
        or authority.get("target_binding_receipt") is not None
        or authority.get("consumption") is not None
        or (
            declared_publication_pr is not None
            and declared_publication_pr != publication_pr
        )
    ):
        raise RuntimeRefreshError(
            "authority-closeout-protected-publication-adoption-unproven",
            "historical protected-publication TaskSpec is not the declared planned "
            "unactivated bootstrap",
        )


def _protected_publication_activation_acceptance(
    approval_task_id: str,
) -> dict[str, Any]:
    return {
        "id": RUNTIME_AUTHORITY_PROTECTED_PUBLICATION_ACCEPTANCE_ID,
        "assertion": (
            "The exact protected publication PR and real merge commit plus the exact "
            "missing-only StateStore adoption receipt are proven before any runtime effect."
        ),
        "evidence_type": "object",
        "verifier": "manual_observation",
        "verifier_config": {
            "observation_scope": (
                f"bureau:runtime-refresh:{approval_task_id}:protected-publication-adoption"
            )
        },
    }


def _expected_protected_publication_activation_spec(
    *,
    historical_spec: dict[str, Any],
    publication: dict[str, Any],
    approval_task_id: str,
) -> dict[str, Any]:
    metadata, authority, state = _validate_runtime_refresh_authority_contract(
        spec=historical_spec,
        approval_task_id=approval_task_id,
        allow_planned=True,
    )
    if state != "planned":
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-delta-invalid",
            "protected-publication activation baseline is not planned",
        )
    if metadata.get("protected_publication_adoption") is not None:
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-delta-invalid",
            "planned protected-publication baseline already contains adoption evidence",
        )
    acceptance = historical_spec.get("acceptance")
    if not isinstance(acceptance, list):
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-delta-invalid",
            "planned protected-publication baseline acceptance is invalid",
        )
    existing_ids = {
        item.get("id")
        for item in acceptance
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    if RUNTIME_AUTHORITY_PROTECTED_PUBLICATION_ACCEPTANCE_ID in existing_ids:
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-delta-invalid",
            "planned bootstrap already contains activation-only acceptance",
        )
    no_run = authority.get("no_run_closeout_acceptance")
    criteria = no_run.get("criteria") if isinstance(no_run, dict) else None
    if (
        not isinstance(criteria, dict)
        or RUNTIME_AUTHORITY_PROTECTED_PUBLICATION_ACCEPTANCE_ID in criteria
    ):
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-delta-invalid",
            "planned bootstrap no-run contract already contains activation-only evidence",
        )

    candidate = json.loads(json.dumps(historical_spec))
    candidate["state"] = "ready"
    candidate_metadata, candidate_authority = _runtime_authority_metadata(candidate)
    candidate_metadata["protected_publication_adoption"] = json.loads(
        json.dumps(publication)
    )
    candidate["acceptance"].append(
        _protected_publication_activation_acceptance(approval_task_id)
    )
    candidate_authority["no_run_closeout_acceptance"]["criteria"][
        RUNTIME_AUTHORITY_PROTECTED_PUBLICATION_ACCEPTANCE_ID
    ] = {
        "verifier": RUNTIME_AUTHORITY_NO_RUN_ACCEPTANCE_VERIFIER,
        "required_evidence": ["protected-publication-adoption"],
    }
    return candidate


def _validate_protected_publication_activation_receipt(
    *,
    store: Any,
    current: dict[str, Any],
    authority: dict[str, Any],
    activation: dict[str, Any],
    publication: dict[str, Any],
    adoption_proof: dict[str, Any],
    historical_spec: dict[str, Any],
    approval_task_id: str,
    target_main_commit: str,
    target_sha256: str | None = None,
) -> dict[str, Any] | None:
    adoption_revision = adoption_proof.get("adoption_revision")
    adoption_spec_sha256 = adoption_proof.get("task_spec_sha256")
    adoption_task_file_sha256 = adoption_proof.get("task_file_sha256")
    publication_pr = publication.get("publication_pr")
    publication_merge_commit = publication.get("publication_merge_commit")
    if (
        not isinstance(adoption_revision, int)
        or isinstance(adoption_revision, bool)
        or adoption_revision < 1
        or not _is_sha256(adoption_spec_sha256)
        or (
            adoption_task_file_sha256 is not None
            and not _is_sha256(adoption_task_file_sha256)
        )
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
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-receipt-unproven",
            "protected-publication adoption proof cannot identify the activation CAS baseline",
        )

    binding_value = authority.get("target_binding_receipt")
    consumption_value = authority.get("consumption")
    if binding_value is not None:
        binding = _validated_authority_target_binding(binding_value)
        if binding.get("task_id") != approval_task_id:
            raise RuntimeRefreshError(
                "authority-preflight-publication-activation-receipt-unproven",
                "target binding is not derived from this protected-publication authority",
            )
        activation_revision = binding["authority_revision"]
        activation_spec_sha256 = binding["authority_spec_sha256"]
    else:
        if consumption_value is not None:
            raise RuntimeRefreshError(
                "authority-preflight-publication-activation-receipt-unproven",
                "consumed protected-publication authority is missing its target binding",
            )
        activation_revision = current.get("revision")
        activation_spec_sha256 = current.get("spec_sha256")

    if (
        activation_revision != adoption_revision + 1
        or not _is_sha256(activation_spec_sha256)
    ):
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-receipt-unproven",
            "ready protected-publication authority is not the direct adoption successor",
            details={
                "adoption_revision": adoption_revision,
                "activation_revision": activation_revision,
            },
        )

    idempotency_key = (
        f"{activation['required_activation_source']}:{approval_task_id}:"
        f"{publication_merge_commit}:{adoption_spec_sha256}"
    )
    try:
        receipt = store.task_spec_mutation_receipt(idempotency_key)
    except (legacy.StateError, OSError, sqlite3.Error) as exc:
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-receipt-unproven",
            "cannot read the protected-publication activation mutation receipt",
            details={"error": str(exc)},
        ) from exc
    resulting = receipt.get("resulting_task_spec") if isinstance(receipt, dict) else None
    resulting_spec = resulting.get("spec") if isinstance(resulting, dict) else None
    activation_record = _read_authority_task_revision(
        store, approval_task_id, activation_revision
    )
    activation_record_spec = activation_record.get("spec")
    activation_created_at = activation_record.get("created_at")
    if (
        not isinstance(activation_record_spec, dict)
        or activation_record.get("spec_sha256") != activation_spec_sha256
        or not isinstance(activation_created_at, str)
    ):
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-receipt-unproven",
            "protected-publication activation revision cannot be reconstructed exactly",
        )
    expected_activation_spec = _expected_protected_publication_activation_spec(
        historical_spec=historical_spec,
        publication=publication,
        approval_task_id=approval_task_id,
    )
    if (
        not isinstance(receipt, dict)
        or receipt.get("task_id") != approval_task_id
        or receipt.get("expected_revision") != adoption_revision
        or receipt.get("requested_sha256") != activation_spec_sha256
        or receipt.get("resulting_revision") != activation_revision
        or not isinstance(resulting, dict)
        or resulting.get("task_id") != approval_task_id
        or resulting.get("revision") != activation_revision
        or resulting.get("parent_revision") != adoption_revision
        or resulting.get("spec_sha256") != activation_spec_sha256
        or resulting.get("source") != activation["required_activation_source"]
        or not isinstance(resulting_spec, dict)
        or resulting_spec.get("id") != approval_task_id
        or resulting_spec.get("state") != "ready"
        or resulting_spec != expected_activation_spec
        or activation_record_spec != expected_activation_spec
    ):
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-receipt-unproven",
            "StateStore does not contain the exact protected-publication activation CAS receipt",
        )

    activation_evidence = (
        receipt.get("activation_evidence") if isinstance(receipt, dict) else None
    )
    if activation_evidence is None:
        try:
            activation_time = parse_time(activation_created_at)
        except (TypeError, ValueError) as exc:
            raise RuntimeRefreshError(
                "authority-preflight-publication-activation-evidence-invalid",
                "legacy activation timestamp is invalid",
            ) from exc
        if activation_time >= RUNTIME_AUTHORITY_ACTIVATION_EVIDENCE_LEGACY_CUTOFF:
            raise RuntimeRefreshError(
                "authority-preflight-publication-activation-observation-unproven",
                "post-cutoff protected-publication activation lacks immutable observation evidence",
                details={
                    "activation_created_at": activation_created_at,
                    "cutoff": isoformat(
                        RUNTIME_AUTHORITY_ACTIVATION_EVIDENCE_LEGACY_CUTOFF
                    ),
                },
            )
        return None
    return _validated_protected_publication_activation_evidence(
        activation_evidence,
        approval_task_id=approval_task_id,
        adoption_revision=adoption_revision,
        adoption_spec_sha256=adoption_spec_sha256,
        activation_spec_sha256=activation_spec_sha256,
        idempotency_key=idempotency_key,
        publication_pr=publication_pr,
        publication_merge_commit=publication_merge_commit,
        target_main_commit=target_main_commit,
        target_sha256=target_sha256,
        expected_task_file_sha256=adoption_task_file_sha256,
        activation_created_at=activation_created_at,
    )

def _validate_pre_effect_protected_publication_activation(
    *,
    store: Any,
    current: dict[str, Any],
    spec: dict[str, Any],
    metadata: dict[str, Any],
    authority: dict[str, Any],
    approval_task_id: str,
    target_main_commit: str | None,
    target_sha256: str,
    require_remote_adoption_proof: bool,
) -> None:
    historical_bootstrap = _historical_protected_publication_bootstrap(
        store=store, approval_task_id=approval_task_id
    )
    activation = _validated_post_publication_activation_contract(metadata)
    if historical_bootstrap is None:
        if activation is not None:
            raise RuntimeRefreshError(
                "authority-preflight-protected-publication-activation-invalid",
                "current TaskSpec claims protected activation absent from the immutable bootstrap",
            )
        return
    historical, historical_activation = historical_bootstrap
    if historical_activation is None:
        if activation is not None:
            raise RuntimeRefreshError(
                "authority-preflight-protected-publication-activation-invalid",
                "current TaskSpec claims protected activation absent from the immutable bootstrap",
            )
        return
    if activation is None or activation != historical_activation:
        raise RuntimeRefreshError(
            "authority-preflight-protected-publication-activation-invalid",
            "current TaskSpec does not preserve the immutable protected activation declaration",
        )
    revision = current.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 2:
        raise RuntimeRefreshError(
            "authority-preflight-publication-activation-revision-invalid",
            "activated protected-publication authority must follow the adopted bootstrap revision",
        )
    if (
        not isinstance(target_main_commit, str)
        or len(target_main_commit) != 40
        or any(character not in "0123456789abcdef" for character in target_main_commit)
    ):
        raise RuntimeRefreshError(
            "authority-preflight-publication-target-invalid",
            "activated protected-publication authority requires an exact target main commit",
        )
    try:
        publication = _validated_protected_publication_adoption_contract(spec)
        acceptance_contract = _validated_no_run_acceptance_contract(
            spec=spec, authority=authority
        )
    except RuntimeRefreshError as exc:
        raise RuntimeRefreshError(
            "authority-preflight-protected-publication-activation-invalid",
            "activated runtime authority lacks the structured publication/adoption contract",
            details={"cause_code": exc.code},
        ) from exc
    if publication is None:
        raise RuntimeRefreshError(
            "authority-preflight-protected-publication-activation-invalid",
            "activated runtime authority has no protected publication/adoption evidence",
        )
    _validate_protected_publication_adoption_bootstrap(
        historical_spec=historical["spec"],
        publication_pr=publication["publication_pr"],
    )
    criterion = acceptance_contract["criteria"].get(
        "protected-publication-and-missing-only-adoption"
    )
    activation_publication_pr = activation["publication_pr"]
    if (
        (
            activation_publication_pr is not None
            and publication.get("publication_pr") != activation_publication_pr
        )
        or publication.get("required_checks") != activation["required_checks"]
        or not isinstance(criterion, dict)
        or "protected-publication-adoption" not in criterion.get("required_evidence", [])
    ):
        raise RuntimeRefreshError(
            "authority-preflight-protected-publication-activation-invalid",
            "activated runtime authority is not bound to its protected "
            "publication/adoption acceptance",
        )
    if require_remote_adoption_proof:
        try:
            adoption_proof = _prove_protected_publication_adoption(
                store=store,
                spec=spec,
                approval_task_id=approval_task_id,
                target_main_commit=target_main_commit,
            )
        except RuntimeRefreshError as exc:
            raise RuntimeRefreshError(
                "authority-preflight-protected-publication-adoption-unproven",
                "protected publication and missing-only adoption are not proven "
                "before runtime effect",
                details={"cause_code": exc.code},
            ) from exc
    else:
        adoption_proof = {
            "adoption_revision": historical["revision"],
            "task_spec_sha256": historical["spec_sha256"],
        }
    _validate_protected_publication_activation_receipt(
        store=store,
        current=current,
        authority=authority,
        activation=activation,
        publication=publication,
        adoption_proof=adoption_proof,
        historical_spec=historical["spec"],
        approval_task_id=approval_task_id,
        target_main_commit=target_main_commit,
        target_sha256=target_sha256,
    )


def _validate_authoritative_runtime_refresh_task(
    *,
    store: Any,
    approval_task_id: str,
    target_sha256: str,
    expected_revision: int | None = None,
    expected_spec_sha256: str | None = None,
    expected_intent_sha256: str | None = None,
    allow_bound_intent: bool = False,
    expected_consumption: dict[str, Any] | None = None,
    target_main_commit: str | None = None,
    require_remote_adoption_proof: bool,
) -> dict[str, Any]:
    """Read and validate the current StateStore TaskSpec as runtime authority."""
    if not approval_task_id or not _is_sha256(target_sha256):
        raise RuntimeRefreshError(
            "authority-preflight-input-invalid",
            "runtime authority preflight requires an exact task and target digest",
        )
    current = _read_authority_task(store, approval_task_id)
    spec = current.get("spec")
    if not isinstance(spec, dict):
        raise RuntimeRefreshError(
            "authority-task-invalid", "authoritative TaskSpec payload is invalid"
        )
    if current.get("task_id") != approval_task_id or spec.get("id") != approval_task_id:
        raise RuntimeRefreshError(
            "authority-task-id-mismatch",
            "authoritative TaskSpec does not match approval_task_id",
            details={
                "expected": approval_task_id,
                "record_task_id": current.get("task_id"),
                "spec_task_id": spec.get("id"),
            },
        )
    revision = current.get("revision")
    digest = current.get("spec_sha256")
    if (
        not isinstance(revision, int)
        or isinstance(revision, bool)
        or revision < 1
        or not _is_sha256(digest)
    ):
        raise RuntimeRefreshError(
            "authority-task-invalid", "authoritative TaskSpec revision binding is invalid"
        )
    if expected_revision is not None and (
        revision != expected_revision or digest != expected_spec_sha256
    ):
        raise RuntimeRefreshError(
            "authority-task-drift",
            "authoritative TaskSpec changed after the expected preflight",
            details={
                "task_id": approval_task_id,
                "expected_revision": expected_revision,
                "observed_revision": revision,
                "expected_spec_sha256": expected_spec_sha256,
                "observed_spec_sha256": digest,
            },
        )
    metadata, authority, state = _validate_runtime_refresh_authority_contract(
        spec=spec,
        approval_task_id=approval_task_id,
        allow_planned=False,
    )
    _validate_pre_effect_protected_publication_activation(
        store=store,
        current=current,
        spec=spec,
        metadata=metadata,
        authority=authority,
        approval_task_id=approval_task_id,
        target_main_commit=target_main_commit,
        target_sha256=target_sha256,
        require_remote_adoption_proof=require_remote_adoption_proof,
    )
    consumption_value = authority.get("consumption")
    consumption = (
        _validated_authority_consumption(consumption_value)
        if consumption_value is not None
        else None
    )
    if consumption is not None:
        comparable = dict(expected_consumption or {})
        if comparable:
            comparable["consumed_at"] = consumption["consumed_at"]
        if not comparable or consumption != comparable:
            raise RuntimeRefreshError(
                "authority-already-consumed",
                "single-use runtime authority is already consumed",
                details={"consumption": consumption},
            )
    if metadata.get("runtime_closeout") is not None:
        raise RuntimeRefreshError(
            "authority-already-consumed",
            "runtime authority already has closeout evidence",
        )
    binding_value = authority.get("target_binding_receipt")
    binding = (
        _validated_authority_target_binding(binding_value) if binding_value is not None else None
    )
    if binding is not None:
        if binding["task_id"] != approval_task_id or binding["target_sha256"] != target_sha256:
            raise RuntimeRefreshError(
                "authority-wrong-target",
                "single-use runtime authority is bound to another target",
                details={
                    "expected_target_sha256": target_sha256,
                    "bound_target_sha256": binding["target_sha256"],
                },
            )
        if not allow_bound_intent or binding["intent_sha256"] != expected_intent_sha256:
            raise RuntimeRefreshError(
                "authority-target-already-bound",
                "single-use runtime authority is already bound to an apply intent",
                details={
                    "target_sha256": binding["target_sha256"],
                    "intent_sha256": binding["intent_sha256"],
                },
            )
    return {
        "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
        "task_id": approval_task_id,
        "revision": revision,
        "spec_sha256": digest,
        "state": state,
        "contract_mode": authority["mode"],
        "target_sha256": target_sha256,
        "target_binding_receipt": binding,
    }


def validate_authoritative_runtime_refresh_task(
    *,
    store: Any,
    approval_task_id: str,
    target_sha256: str,
    expected_revision: int | None = None,
    expected_spec_sha256: str | None = None,
    expected_intent_sha256: str | None = None,
    allow_bound_intent: bool = False,
    expected_consumption: dict[str, Any] | None = None,
    target_main_commit: str | None = None,
) -> dict[str, Any]:
    return _validate_authoritative_runtime_refresh_task(
        store=store,
        approval_task_id=approval_task_id,
        target_sha256=target_sha256,
        expected_revision=expected_revision,
        expected_spec_sha256=expected_spec_sha256,
        expected_intent_sha256=expected_intent_sha256,
        allow_bound_intent=allow_bound_intent,
        expected_consumption=expected_consumption,
        target_main_commit=target_main_commit,
        require_remote_adoption_proof=True,
    )


def _validate_runtime_refresh_authority_adoption_spec(
    *,
    spec: dict[str, Any],
    approval_task_id: str,
) -> dict[str, Any]:
    metadata, authority, state = _validate_runtime_refresh_authority_contract(
        spec=spec,
        approval_task_id=approval_task_id,
        allow_planned=True,
    )
    publication = metadata.get("publication_path")
    if not isinstance(publication, dict) or (
        publication.get("kind") != "normal-protected-pull-request"
        or publication.get("state_store_transition")
        != "seed-missing-preserve-state-store"
    ):
        raise RuntimeRefreshError(
            "authority-adoption-publication-contract-invalid",
            "runtime authority is not marked for protected missing-only StateStore adoption",
        )
    if (
        authority.get("consumption") is not None
        or authority.get("target_binding_receipt") is not None
        or metadata.get("runtime_closeout") is not None
    ):
        raise RuntimeRefreshError(
            "authority-adoption-already-used",
            "runtime authority already contains target, consumption or closeout evidence",
        )
    return {
        "state": state,
        "publication_path": dict(publication),
    }


def _runtime_authority_task_path(approval_task_id: str) -> Path:
    if (
        not isinstance(approval_task_id, str)
        or not approval_task_id
        or "/" in approval_task_id
        or "\\" in approval_task_id
        or ".." in approval_task_id
    ):
        raise RuntimeRefreshError(
            "authority-adoption-task-id-invalid",
            "approval_task_id is unsafe for exact Registry lookup",
        )
    return Path("registry/tasks") / f"{approval_task_id}.json"


def _git_stdout(registry_root: Path, arguments: list[str]) -> str:
    argv = ["git", "-C", str(registry_root), *arguments]
    return _require_command(_run(argv), argv)


def verify_runtime_refresh_authority_publication(
    *,
    registry_root: Path,
    repository: str,
    approval_task_id: str,
    publication_pr: int,
    publication_merge_commit: str,
    expected_main_commit: str,
    expected_task_file_sha256: str,
    required_checks: tuple[str, ...] = DEFAULT_AUTHORITY_ADOPTION_REQUIRED_CHECKS,
    github: Callable[[list[str]], Any] = gh_preflight_json,
    registry: Any | None = None,
) -> tuple[Any, dict[str, Any]]:
    root = registry_root.expanduser().resolve()
    relative = _runtime_authority_task_path(approval_task_id)
    task_path = root / relative
    if root.is_symlink() or not root.is_dir():
        raise RuntimeRefreshError(
            "authority-adoption-registry-root-invalid",
            "Registry root is not a regular directory",
        )
    if task_path.is_symlink() or not task_path.is_file():
        raise RuntimeRefreshError(
            "authority-adoption-task-file-missing",
            "exact runtime authority TaskSpec file is absent",
            details={"path": str(relative)},
        )
    if not _is_sha256(expected_task_file_sha256):
        raise RuntimeRefreshError(
            "authority-adoption-file-digest-invalid",
            "expected TaskSpec file digest is invalid",
        )
    observed_file_sha256 = sha256_bytes(task_path.read_bytes())
    if observed_file_sha256 != expected_task_file_sha256:
        raise RuntimeRefreshError(
            "authority-adoption-file-digest-mismatch",
            "runtime authority TaskSpec file digest changed",
            details={
                "expected": expected_task_file_sha256,
                "observed": observed_file_sha256,
            },
        )
    try:
        raw_spec = json.loads(task_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeRefreshError(
            "authority-adoption-task-file-invalid",
            "runtime authority TaskSpec file is not valid JSON",
        ) from exc
    if not isinstance(raw_spec, dict):
        raise RuntimeRefreshError(
            "authority-adoption-task-file-invalid",
            "runtime authority TaskSpec payload is not an object",
        )
    adoption_contract = _validate_runtime_refresh_authority_adoption_spec(
        spec=raw_spec,
        approval_task_id=approval_task_id,
    )

    if (
        not isinstance(publication_pr, int)
        or isinstance(publication_pr, bool)
        or publication_pr < 1
        or not isinstance(publication_merge_commit, str)
        or len(publication_merge_commit) != 40
        or not isinstance(expected_main_commit, str)
        or len(expected_main_commit) != 40
    ):
        raise RuntimeRefreshError(
            "authority-adoption-publication-binding-invalid",
            "publication PR/main/merge binding is invalid",
        )

    observed_head = _git_stdout(root, ["rev-parse", "HEAD"])
    if observed_head != expected_main_commit:
        raise RuntimeRefreshError(
            "authority-adoption-checkout-head-mismatch",
            "Registry checkout is not bound to expected current main",
            details={"expected": expected_main_commit, "observed": observed_head},
        )
    status = _git_stdout(root, ["status", "--porcelain", "--untracked-files=no"])
    if status:
        raise RuntimeRefreshError(
            "authority-adoption-checkout-dirty",
            "Registry checkout has tracked local changes",
        )

    protection = github(["api", f"repos/{repository}/branches/main/protection"])
    protected_status = (
        protection.get("required_status_checks")
        if isinstance(protection, dict)
        else None
    )
    protected_contexts = (
        protected_status.get("contexts") if isinstance(protected_status, dict) else None
    )
    force_pushes = protection.get("allow_force_pushes") if isinstance(protection, dict) else None
    deletions = protection.get("allow_deletions") if isinstance(protection, dict) else None
    if (
        not isinstance(protected_status, dict)
        or protected_status.get("strict") is not True
        or not isinstance(protected_contexts, list)
        or any(
            not isinstance(context, str) or not context for context in protected_contexts
        )
        or not set(required_checks).issubset(set(protected_contexts))
        or not isinstance(force_pushes, dict)
        or force_pushes.get("enabled") is not False
        or not isinstance(deletions, dict)
        or deletions.get("enabled") is not False
    ):
        raise RuntimeRefreshError(
            "authority-adoption-main-protection-invalid",
            "GitHub main protection does not preserve the required publication gates",
            details={
                "required_checks": list(required_checks),
                "protected_contexts": protected_contexts,
            },
        )

    first_main = github(["api", f"repos/{repository}/commits/main"])
    if not isinstance(first_main, dict) or first_main.get("sha") != expected_main_commit:
        raise RuntimeRefreshError(
            "authority-adoption-main-drift",
            "GitHub main differs from the adoption checkout",
        )
    detail = github(
        [
            "pr",
            "view",
            str(publication_pr),
            "--repo",
            repository,
            "--json",
            "number,state,isDraft,mergedAt,mergeCommit,headRefOid,baseRefName,statusCheckRollup,url,files",
        ]
    )
    merge = detail.get("mergeCommit") if isinstance(detail, dict) else None
    merge_oid = merge.get("oid") if isinstance(merge, dict) else None
    files = detail.get("files") if isinstance(detail, dict) else None
    file_paths = (
        [
            item["path"]
            for item in files
            if isinstance(item, dict) and isinstance(item.get("path"), str)
        ]
        if isinstance(files, list)
        else []
    )
    if (
        not isinstance(detail, dict)
        or detail.get("number") != publication_pr
        or detail.get("state") != "MERGED"
        or detail.get("isDraft") is True
        or detail.get("baseRefName") != "main"
        or merge_oid != publication_merge_commit
        or not isinstance(detail.get("headRefOid"), str)
        or not detail.get("mergedAt")
    ):
        raise RuntimeRefreshError(
            "authority-adoption-publication-pr-invalid",
            "publication PR is not the exact protected merged PR",
        )
    if file_paths != [relative.as_posix()]:
        raise RuntimeRefreshError(
            "authority-adoption-publication-scope-invalid",
            "publication PR changed files outside the exact authority TaskSpec",
            details={"observed_files": file_paths},
        )
    check_summary = summarize_required_checks(detail.get("statusCheckRollup"), required_checks)
    bad_checks = [name for name, item in check_summary.items() if item["state"] != "success"]
    if bad_checks:
        raise RuntimeRefreshError(
            "authority-adoption-required-ci-not-green",
            "publication PR required checks are not green",
            details={"checks": check_summary},
        )

    publication_parent = _git_stdout(root, ["rev-parse", f"{publication_merge_commit}^1"])
    prior_task_path = _git_stdout(
        root,
        ["ls-tree", "--name-only", publication_parent, "--", relative.as_posix()],
    )
    if prior_task_path:
        if prior_task_path != relative.as_posix():
            raise RuntimeRefreshError(
                "authority-adoption-prior-task-read-invalid",
                "prior TaskSpec path observation is ambiguous",
                details={"observed": prior_task_path},
            )
        raise RuntimeRefreshError(
            "authority-adoption-task-not-introduced",
            "publication PR did not introduce a new runtime authority TaskSpec",
        )

    ancestry = _run(
        [
            "git",
            "-C",
            str(root),
            "merge-base",
            "--is-ancestor",
            publication_merge_commit,
            expected_main_commit,
        ]
    )
    if ancestry.returncode != 0:
        raise RuntimeRefreshError(
            "authority-adoption-publication-not-ancestor",
            "publication merge is not an ancestor of current main",
        )
    merge_blob = _git_stdout(
        root, ["rev-parse", f"{publication_merge_commit}:{relative.as_posix()}"]
    )
    main_blob = _git_stdout(
        root, ["rev-parse", f"{expected_main_commit}:{relative.as_posix()}"]
    )
    if merge_blob != main_blob:
        raise RuntimeRefreshError(
            "authority-adoption-task-file-drift",
            "runtime authority TaskSpec changed after its publication merge",
        )
    second_main = github(["api", f"repos/{repository}/commits/main"])
    if not isinstance(second_main, dict) or second_main.get("sha") != expected_main_commit:
        raise RuntimeRefreshError(
            "authority-adoption-main-drift",
            "GitHub main changed during authority adoption preflight",
        )

    if registry is None:
        from .v2 import Registry
        try:
            registry = Registry.load(root)
        except (legacy.ValidationError, OSError) as exc:
            raise RuntimeRefreshError(
                "authority-adoption-registry-invalid",
                "Registry validation failed during authority adoption",
                details={"error": str(exc)},
            ) from exc
    task = getattr(registry, "tasks", {}).get(approval_task_id)
    task_raw = getattr(task, "raw", None)
    if task_raw != raw_spec:
        raise RuntimeRefreshError(
            "authority-adoption-registry-task-mismatch",
            "validated Registry TaskSpec differs from the exact task file",
        )
    return registry, {
        "repository": repository,
        "main_commit": expected_main_commit,
        "publication_pr": publication_pr,
        "publication_merge_commit": publication_merge_commit,
        "task_path": relative.as_posix(),
        "task_file_sha256": observed_file_sha256,
        "check_summary": check_summary,
        "task_state": adoption_contract["state"],
    }


def adopt_runtime_refresh_authority(
    *,
    registry_root: Path,
    repository: str,
    approval_task_id: str,
    publication_pr: int,
    publication_merge_commit: str,
    expected_main_commit: str,
    expected_task_file_sha256: str,
    required_checks: tuple[str, ...] = DEFAULT_AUTHORITY_ADOPTION_REQUIRED_CHECKS,
    authority_store: Any | None = None,
    github: Callable[[list[str]], Any] = gh_preflight_json,
    registry: Any | None = None,
) -> dict[str, Any]:
    store = authority_store or _default_authority_store()
    state_store_binding = _authority_store_binding(store)
    validated_registry, publication = verify_runtime_refresh_authority_publication(
        registry_root=registry_root,
        repository=repository,
        approval_task_id=approval_task_id,
        publication_pr=publication_pr,
        publication_merge_commit=publication_merge_commit,
        expected_main_commit=expected_main_commit,
        expected_task_file_sha256=expected_task_file_sha256,
        required_checks=required_checks,
        github=github,
        registry=registry,
    )
    try:
        result = store.seed_missing_registry_task_spec(validated_registry, approval_task_id)
    except (legacy.StateError, OSError, sqlite3.Error) as exc:
        raise RuntimeRefreshError(
            "authority-adoption-state-store-failed",
            "exact runtime authority StateStore adoption failed closed",
            details={"task_id": approval_task_id, "error": str(exc)},
        ) from exc
    current = _read_authority_task(store, approval_task_id)
    spec = current.get("spec")
    if not isinstance(spec, dict):
        raise RuntimeRefreshError(
            "authority-adoption-readback-invalid",
            "adopted runtime authority readback is invalid",
        )
    adoption = _validate_runtime_refresh_authority_adoption_spec(
        spec=spec,
        approval_task_id=approval_task_id,
    )
    if (
        current.get("revision") != result.get("revision")
        or current.get("spec_sha256") != result.get("spec_sha256")
    ):
        raise RuntimeRefreshError(
            "authority-adoption-readback-drift",
            "adopted runtime authority differs from the exact mutation receipt",
        )
    return {
        "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
        "kind": "bureau_runtime_refresh_authority_adoption",
        "status": "adopted" if result.get("changed") else "already_present",
        "task_id": approval_task_id,
        "revision": current["revision"],
        "spec_sha256": current["spec_sha256"],
        "state": adoption["state"],
        "state_store": state_store_binding,
        "task_spec_root_sha256": result.get("task_spec_root_sha256"),
        "authoritative_root_sha256": result.get("authoritative_root_sha256"),
        "publication": publication,
        "does_not_establish": [
            "runtime mutation authority while task state is not ready or active",
            "queue mutation",
            "claim or dispatch authority",
            "adoption authority for any other Registry task",
        ],
    }


def _local_protected_publication_adoption_proof(
    *,
    store: Any,
    approval_task_id: str,
    historical_spec: dict[str, Any],
    publication: dict[str, Any],
    target_main_commit: str,
    task_file_sha256: str,
) -> dict[str, Any]:
    from . import task_specs

    historical_spec_sha256 = task_specs.task_spec_digest(historical_spec)
    idempotency_key = f"legacy-seed-exact:{approval_task_id}:{historical_spec_sha256}"
    try:
        receipt = store.task_spec_mutation_receipt(idempotency_key)
    except (legacy.StateError, OSError, sqlite3.Error) as exc:
        raise RuntimeRefreshError(
            "authority-activation-adoption-receipt-unproven",
            "cannot read the exact missing-only adoption receipt before activation",
            details={"error": str(exc)},
        ) from exc
    resulting = receipt.get("resulting_task_spec") if isinstance(receipt, dict) else None
    if (
        not isinstance(receipt, dict)
        or receipt.get("task_id") != approval_task_id
        or receipt.get("expected_revision") is not None
        or receipt.get("requested_sha256") != historical_spec_sha256
        or receipt.get("resulting_revision") != 1
        or not isinstance(resulting, dict)
        or resulting.get("task_id") != approval_task_id
        or resulting.get("revision") != 1
        or resulting.get("spec_sha256") != historical_spec_sha256
        or resulting.get("source") != "legacy-git-exact-seed"
        or resulting.get("spec") != historical_spec
    ):
        raise RuntimeRefreshError(
            "authority-activation-adoption-receipt-unproven",
            "StateStore does not contain the exact missing-only adoption baseline",
        )
    if not _is_sha256(task_file_sha256):
        raise RuntimeRefreshError(
            "authority-activation-task-file-digest-invalid",
            "protected publication TaskSpec file digest is invalid",
        )
    evidence = {
        "schema_version": 1,
        "kind": "bureau_runtime_refresh_protected_publication_adoption_evidence",
        "task_id": approval_task_id,
        "publication_pr": publication["publication_pr"],
        "publication_merge_commit": publication["publication_merge_commit"],
        "target_main_commit": target_main_commit,
        "task_path": _runtime_authority_task_path(approval_task_id).as_posix(),
        "task_file_sha256": task_file_sha256,
        "task_spec_sha256": historical_spec_sha256,
        "adoption_idempotency_key": idempotency_key,
        "adoption_revision": 1,
    }
    return bind_digest(evidence, "evidence_sha256")


def activate_runtime_refresh_authority(
    *,
    registry_root: Path,
    manifest_path: Path,
    repository: str,
    approval_task_id: str,
    publication_pr: int,
    publication_merge_commit: str,
    expected_main_commit: str,
    expected_task_file_sha256: str,
    required_checks: tuple[str, ...] = DEFAULT_AUTHORITY_ADOPTION_REQUIRED_CHECKS,
    authority_store: Any | None = None,
    github: Callable[[list[str]], Any] = gh_preflight_json,
    registry: Any | None = None,
    observer: Callable[..., dict[str, Any]] = observe_runtime_refresh,
    now: datetime | None = None,
    installed_candidate_validator: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if repository != DEFAULT_REPOSITORY:
        raise RuntimeRefreshError(
            "authority-activation-repository-invalid",
            "protected runtime authority activation is bound to the canonical Bureau repository",
            details={"observed_repository": repository},
        )
    if list(required_checks) != list(DEFAULT_AUTHORITY_ADOPTION_REQUIRED_CHECKS):
        raise RuntimeRefreshError(
            "authority-activation-required-checks-invalid",
            "protected runtime authority activation requires the canonical publication checks",
            details={"observed_required_checks": list(required_checks)},
        )
    store = authority_store or _default_authority_store()
    state_store_binding = _authority_store_binding(store)
    current = _read_authority_task(store, approval_task_id)
    spec = current.get("spec")
    if not isinstance(spec, dict):
        raise RuntimeRefreshError(
            "authority-activation-task-invalid",
            "runtime authority TaskSpec readback is invalid before activation",
        )
    metadata, authority, state = _validate_runtime_refresh_authority_contract(
        spec=spec, approval_task_id=approval_task_id, allow_planned=True
    )
    activation = _validated_post_publication_activation_contract(metadata)
    if activation is None:
        raise RuntimeRefreshError(
            "authority-activation-contract-missing",
            "runtime authority has no protected post-publication activation contract",
        )
    if (
        activation.get("publication_pr") is not None
        and activation["publication_pr"] != publication_pr
    ):
        raise RuntimeRefreshError(
            "authority-activation-publication-mismatch",
            "activation request does not match the TaskSpec publication PR",
        )
    publication_contract = {
        "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
        "repository": repository,
        "publication_pr": publication_pr,
        "publication_merge_commit": publication_merge_commit,
        "required_checks": list(required_checks),
    }

    if state == "ready":
        publication = _validated_protected_publication_adoption_contract(spec)
        if publication != publication_contract:
            raise RuntimeRefreshError(
                "authority-activation-replay-publication-mismatch",
                "ready authority publication binding differs from the activation request",
            )
        historical = _read_authority_task_revision(store, approval_task_id, 1)
        historical_spec = historical.get("spec")
        if not isinstance(historical_spec, dict):
            raise RuntimeRefreshError(
                "authority-activation-replay-history-invalid",
                "ready authority activation baseline cannot be reconstructed",
            )
        adoption_proof = _local_protected_publication_adoption_proof(
            store=store,
            approval_task_id=approval_task_id,
            historical_spec=historical_spec,
            publication=publication_contract,
            target_main_commit=expected_main_commit,
            task_file_sha256=expected_task_file_sha256,
        )
        activation_evidence = _validate_protected_publication_activation_receipt(
            store=store,
            current=current,
            authority=authority,
            activation=_validated_post_publication_activation_contract(
                historical_spec["metadata"]
            ),
            publication=publication_contract,
            adoption_proof=adoption_proof,
            historical_spec=historical_spec,
            approval_task_id=approval_task_id,
            target_main_commit=expected_main_commit,
        )
        if activation_evidence is None:
            raise RuntimeRefreshError(
                "authority-activation-replay-legacy-evidence-unavailable",
                "legacy ready authority has no replayable activation observation witness",
            )
        observation = activation_evidence["observation"]
        return {
            "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
            "kind": "bureau_runtime_refresh_authority_activation",
            "status": "already_ready",
            "task_id": approval_task_id,
            "revision": current["revision"],
            "spec_sha256": current["spec_sha256"],
            "target_main_commit": expected_main_commit,
            "target_sha256": observation["target_sha256"],
            "observation_sha256": observation["observation_sha256"],
            "state_store": state_store_binding,
            "idempotent_replay": True,
        }
    if state != "planned":
        raise RuntimeRefreshError(
            "authority-activation-state-invalid",
            "only an exact planned protected authority can be activated",
            details={"state": state},
        )

    validated_registry, publication = verify_runtime_refresh_authority_publication(
        registry_root=registry_root,
        repository=repository,
        approval_task_id=approval_task_id,
        publication_pr=publication_pr,
        publication_merge_commit=publication_merge_commit,
        expected_main_commit=expected_main_commit,
        expected_task_file_sha256=expected_task_file_sha256,
        required_checks=required_checks,
        github=github,
        registry=registry,
    )
    task = getattr(validated_registry, "tasks", {}).get(approval_task_id)
    if (
        current.get("revision") != 1
        or current.get("spec_sha256") is None
        or getattr(task, "raw", None) != spec
        or publication.get("task_state") != "planned"
    ):
        raise RuntimeRefreshError(
            "authority-activation-adoption-drift",
            "planned StateStore authority differs from the exact protected publication",
        )
    adoption_proof = _local_protected_publication_adoption_proof(
        store=store,
        approval_task_id=approval_task_id,
        historical_spec=spec,
        publication=publication_contract,
        target_main_commit=expected_main_commit,
        task_file_sha256=expected_task_file_sha256,
    )
    source_precondition = _validated_runtime_source_precondition(
        authority.get("source_precondition")
    )
    observation_started_at = now or utc_now()
    observer_arguments: dict[str, Any] = {
        "repository": repository,
        "manifest_path": _resolve_manifest_parent_preserving_leaf(manifest_path),
        "required_checks": required_checks,
        "now": observation_started_at,
        "github": github,
    }
    if source_precondition is not None:
        observer_arguments["registered_source_commit"] = source_precondition[
            "registered_deployed_source_commit"
        ]
    observation = observer(**observer_arguments)
    verify_digest(observation, "observation_sha256")
    if observation.get("status") not in {"candidate", "alert"}:
        raise RuntimeRefreshError(
            "authority-activation-observation-not-deployable",
            "fresh runtime observation does not justify planned-to-ready activation",
            details={
                "status": observation.get("status"),
                "reason_codes": observation.get("reason_codes"),
            },
        )
    if observation.get("main_commit") != expected_main_commit:
        raise RuntimeRefreshError(
            "authority-activation-main-drift",
            "fresh runtime observation differs from the reviewed activation target",
            details={
                "expected_main_commit": expected_main_commit,
                "observed_main_commit": observation.get("main_commit"),
            },
        )
    observation_validated_at = utc_now()
    observation = _validated_protected_publication_activation_observation(
        observation,
        activation_created_at=isoformat(observation_validated_at),
        target_main_commit=expected_main_commit,
        expected_target_sha256=observation["target_sha256"],
    )
    _validate_candidate_runtime_source_identity(observation)
    _validate_candidate_source_precondition(observation, source_precondition)
    observation = _bootstrap_compatible_activation_observation(
        observation, source_precondition
    )

    reread = _read_authority_task(store, approval_task_id)
    if (
        reread.get("revision") != current.get("revision")
        or reread.get("spec_sha256") != current.get("spec_sha256")
        or reread.get("spec") != spec
    ):
        raise RuntimeRefreshError(
            "authority-activation-task-drift",
            "planned authority changed during activation preflight",
        )
    ready = _expected_protected_publication_activation_spec(
        historical_spec=spec,
        publication=publication_contract,
        approval_task_id=approval_task_id,
    )
    validator = installed_candidate_validator or _validate_installed_runtime_activation_candidate
    installed_validation = validator(
        manifest_path=_resolve_manifest_parent_preserving_leaf(manifest_path),
        expected_deployed_source_commit=str(observation["deployed_source_commit"]),
        approval_task_id=approval_task_id,
        candidate=ready,
    )
    from . import task_specs

    try:
        verify_digest(installed_validation, "validation_sha256")
    except RuntimeRefreshError as exc:
        raise RuntimeRefreshError(
            "authority-activation-installed-runtime-validation-unproven",
            "installed runtime pre-CAS validation receipt digest is invalid",
            details={"cause_code": exc.code},
        ) from exc
    if (
        not isinstance(installed_validation, dict)
        or installed_validation.get("kind")
        != "bureau_runtime_refresh_installed_activation_candidate_validation"
        or installed_validation.get("candidate_spec_sha256")
        != task_specs.task_spec_digest(ready)
        or installed_validation.get("installed_source_commit")
        != observation.get("deployed_source_commit")
        or installed_validation.get("deployment_manifest_sha256")
        != observation.get("deployed_manifest_sha256")
    ):
        raise RuntimeRefreshError(
            "authority-activation-installed-runtime-validation-unproven",
            "installed runtime pre-CAS candidate validation is not bound to this activation",
        )
    idempotency_key = (
        f"{activation['required_activation_source']}:{approval_task_id}:"
        f"{publication_merge_commit}:{current['spec_sha256']}"
    )
    activation_spec_sha256 = task_specs.task_spec_digest(ready)
    activation_evidence = _protected_publication_activation_evidence(
        approval_task_id=approval_task_id,
        adoption_revision=current["revision"],
        adoption_spec_sha256=current["spec_sha256"],
        activation_spec_sha256=activation_spec_sha256,
        idempotency_key=idempotency_key,
        publication_pr=publication_pr,
        publication_merge_commit=publication_merge_commit,
        target_main_commit=expected_main_commit,
        task_file_sha256=adoption_proof["task_file_sha256"],
        observation=observation,
        installed_runtime_validation=installed_validation,
    )
    changed = _put_authority_task(
        store,
        ready,
        idempotency_key=idempotency_key,
        expected_revision=current["revision"],
        source=activation["required_activation_source"],
        activation_observation=observation,
        activation_evidence=activation_evidence,
    )
    readback = _read_authority_task(store, approval_task_id)
    if (
        readback.get("revision") != changed.get("revision")
        or readback.get("spec_sha256") != changed.get("spec_sha256")
        or readback.get("spec") != ready
    ):
        raise RuntimeRefreshError(
            "authority-activation-readback-failed",
            "activated TaskSpec readback differs from the exact CAS result",
        )
    validated_evidence = _validate_protected_publication_activation_receipt(
        store=store,
        current=readback,
        authority=readback["spec"]["metadata"]["runtime_refresh_authority"],
        activation=activation,
        publication=publication_contract,
        adoption_proof=adoption_proof,
        historical_spec=spec,
        approval_task_id=approval_task_id,
        target_main_commit=expected_main_commit,
        target_sha256=observation["target_sha256"],
    )
    if validated_evidence != activation_evidence:
        raise RuntimeRefreshError(
            "authority-activation-evidence-readback-failed",
            "activation evidence readback differs from the exact CAS input",
        )
    return {
        "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
        "kind": "bureau_runtime_refresh_authority_activation",
        "status": "ready",
        "task_id": approval_task_id,
        "revision": readback["revision"],
        "spec_sha256": readback["spec_sha256"],
        "target_main_commit": expected_main_commit,
        "target_sha256": observation["target_sha256"],
        "observation_sha256": observation["observation_sha256"],
        "activation_evidence_sha256": activation_evidence["evidence_sha256"],
        "state_store": state_store_binding,
        "publication": publication_contract,
        "idempotent_replay": False,
        "does_not_establish": [
            "runtime mutation permission without prepare-intent approval",
            "future main stability",
            "future runtime drift absence",
        ],
    }


def _intent_authority_record(intent: dict[str, Any]) -> dict[str, Any]:
    value = intent.get("authority_task_spec")
    required = {
        "schema_version",
        "task_id",
        "revision",
        "spec_sha256",
        "state",
        "target_sha256",
        "target_binding_receipt",
    }
    optional = {"contract_mode"}
    observed_fields = set(value) if isinstance(value, dict) else set()
    if (
        not isinstance(value, dict)
        or not required <= observed_fields
        or observed_fields - required - optional
        or value.get("schema_version") != RUNTIME_AUTHORITY_SCHEMA_VERSION
        or value.get("task_id") != intent.get("approval_task_id")
        or not isinstance(value.get("revision"), int)
        or isinstance(value.get("revision"), bool)
        or value["revision"] < 1
        or not _is_sha256(value.get("spec_sha256"))
        or value.get("target_sha256") != intent.get("target_sha256")
        or value.get("target_binding_receipt") is not None
        or (
            "contract_mode" in value
            and value.get("contract_mode") not in RUNTIME_AUTHORITY_SUPPORTED_MODES
        )
    ):
        raise RuntimeRefreshError(
            "authority-intent-binding-invalid",
            "runtime-refresh intent authoritative TaskSpec binding is invalid",
        )
    return dict(value)


def _validate_intent_authority_contract_generation(
    *, expected_authority: dict[str, Any], authority: dict[str, Any]
) -> str:
    current_contract_mode = authority.get("mode")
    intent_contract_mode = expected_authority.get("contract_mode")
    if intent_contract_mode is None:
        if current_contract_mode != RUNTIME_AUTHORITY_MODE:
            raise RuntimeRefreshError(
                "authority-runner-contract-generation-missing",
                "runtime-refresh intent predates the current authority contract generation",
                details={"authority_mode": current_contract_mode},
            )
        return RUNTIME_AUTHORITY_MODE
    if intent_contract_mode != current_contract_mode:
        raise RuntimeRefreshError(
            "authority-runner-contract-generation-drift",
            "runtime-refresh intent contract generation differs from current authority",
            details={
                "intent_mode": intent_contract_mode,
                "authority_mode": current_contract_mode,
            },
        )
    return intent_contract_mode


def bind_runtime_refresh_authority(
    *, store: Any, intent: dict[str, Any], now: datetime
) -> dict[str, Any]:
    expected = _intent_authority_record(intent)
    validate_authoritative_runtime_refresh_task(
        store=store,
        approval_task_id=expected["task_id"],
        target_sha256=expected["target_sha256"],
        expected_revision=expected["revision"],
        expected_spec_sha256=expected["spec_sha256"],
        target_main_commit=intent["main_commit"],
    )
    current = _read_authority_task(store, expected["task_id"])
    spec = json.loads(json.dumps(current["spec"]))
    metadata, authority = _runtime_authority_metadata(spec)
    _validate_intent_authority_contract_generation(
        expected_authority=expected, authority=authority
    )
    binding = {
        "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
        "kind": RUNTIME_AUTHORITY_BINDING_KIND,
        "task_id": expected["task_id"],
        "authority_revision": expected["revision"],
        "authority_spec_sha256": expected["spec_sha256"],
        "target_sha256": expected["target_sha256"],
        "intent_sha256": intent["intent_sha256"],
        "bound_at": isoformat(now),
    }
    authority["target_binding_receipt"] = binding
    metadata["runtime_refresh_authority"] = authority
    changed = _put_authority_task(
        store,
        spec,
        idempotency_key=f"runtime-refresh-bind:{expected['task_id']}:{intent['intent_sha256']}",
        expected_revision=expected["revision"],
        source="runtime-refresh-authority-target-binding",
    )
    readback = _read_authority_task(store, expected["task_id"])
    if readback.get("revision") != changed.get("revision") or readback.get(
        "spec_sha256"
    ) != changed.get("spec_sha256"):
        raise RuntimeRefreshError(
            "authority-target-binding-readback-failed",
            "target-bound TaskSpec readback differs from the CAS result",
        )
    _validated_authority_target_binding(
        readback["spec"]["metadata"]["runtime_refresh_authority"].get("target_binding_receipt")
    )
    return {
        "task_id": expected["task_id"],
        "revision": readback["revision"],
        "spec_sha256": readback["spec_sha256"],
        "authority_revision": expected["revision"],
        "authority_spec_sha256": expected["spec_sha256"],
        "target_binding_receipt": binding,
    }


def _validate_source_precondition_result_evidence(
    result: dict[str, Any], intent: dict[str, Any]
) -> None:
    source_precondition = _validated_runtime_source_precondition(
        intent.get("source_precondition")
    )
    if source_precondition is None:
        return
    evidence = result.get("source_precondition_evidence")
    expected_fields = {
        "observation_sha256",
        "observation_path",
        "source_ancestry",
        "runtime_source_identity",
    }
    observation_sha256 = (
        evidence.get("observation_sha256") if isinstance(evidence, dict) else None
    )
    state_root_value = intent.get("state_root")
    if (
        not isinstance(evidence, dict)
        or set(evidence) != expected_fields
        or not _is_sha256(observation_sha256)
        or not isinstance(evidence.get("observation_path"), str)
        or not isinstance(state_root_value, str)
        or not state_root_value
    ):
        raise RuntimeRefreshError(
            "source-precondition-result-evidence-invalid",
            "runtime-refresh result has malformed source-precondition evidence",
        )
    state_root = Path(state_root_value).expanduser().resolve()
    expected_path = (
        state_root
        / "source-precondition-observations"
        / f"{intent['intent_sha256']}-{observation_sha256}.json"
    )
    if evidence["observation_path"] != str(expected_path):
        raise RuntimeRefreshError(
            "source-precondition-result-evidence-invalid",
            "runtime-refresh result source-precondition observation path is not intent-bound",
        )
    try:
        observation = read_json(expected_path)
        verify_digest(observation, "observation_sha256")
    except RuntimeRefreshError as exc:
        raise RuntimeRefreshError(
            "source-precondition-result-evidence-invalid",
            "runtime-refresh result source-precondition observation is unavailable or invalid",
            details={"cause": exc.code},
        ) from exc
    if (
        observation.get("schema_version") != SCHEMA_VERSION
        or observation.get("kind") != "bureau_runtime_refresh_observation"
        or observation.get("repository") != intent.get("repository")
        or observation.get("main_commit") != intent.get("main_commit")
        or observation.get("observation_sha256") != observation_sha256
        or observation.get("source_ancestry") != evidence.get("source_ancestry")
        or observation.get("runtime_source_identity")
        != evidence.get("runtime_source_identity")
    ):
        raise RuntimeRefreshError(
            "source-precondition-result-evidence-invalid",
            "persisted source-precondition observation does not match the result and intent",
        )
    _validate_candidate_source_precondition(observation, source_precondition)
    if result.get("status") == "already_current":
        if (
            observation.get("status") != "already_current"
            or result.get("observed_target_sha256") != observation.get("target_sha256")
        ):
            raise RuntimeRefreshError(
                "source-precondition-result-evidence-invalid",
                "already-current result is not bound to its persisted live observation",
            )
    elif observation.get("target_sha256") != intent.get("target_sha256"):
        raise RuntimeRefreshError(
            "source-precondition-result-evidence-invalid",
            "runtime-refresh result source proof targets a different deployment",
        )


def _validate_result_for_intent(result: dict[str, Any], intent: dict[str, Any]) -> dict[str, Any]:
    verify_digest(result, "result_sha256")
    if (
        result.get("schema_version") != SCHEMA_VERSION
        or result.get("kind") != "bureau_runtime_refresh_result"
        or result.get("intent_sha256") != intent.get("intent_sha256")
        or result.get("target_sha256") != intent.get("target_sha256")
        or result.get("main_commit") != intent.get("main_commit")
    ):
        raise RuntimeRefreshError(
            "result-intent-binding-invalid",
            "runtime-refresh result does not match the exact persisted intent",
        )
    _validate_source_precondition_result_evidence(result, intent)
    return result


def _validate_executor_execution_context(
    evidence: Any,
    *,
    missing_code: str,
    invalid_code: str,
    subject: str,
) -> dict[str, Any]:
    if not isinstance(evidence, dict):
        raise RuntimeRefreshError(
            missing_code,
            f"{subject} lacks executor preflight evidence",
        )
    verify_digest(evidence, "execution_context_sha256")
    roots = evidence.get("mutation_roots")
    prefix = roots.get("prefix") if isinstance(roots, dict) else None
    expected_unit = evidence.get("expected_grabowski_task_unit")
    if (
        evidence.get("schema_version") != SCHEMA_VERSION
        or evidence.get("kind") != "bureau_runtime_refresh_execution_context_preflight"
        or evidence.get("writable") is not True
        or evidence.get("grabowski_task_executor") is not True
        or evidence.get("grabowski_task_executor_required") is not True
        or evidence.get("executor_matches_expected_unit") is not True
        or not isinstance(expected_unit, str)
        or _grabowski_task_unit_attempt(expected_unit) is None
        or evidence.get("systemd_unit") != expected_unit
        or not isinstance(prefix, dict)
        or prefix.get("writable") is not True
    ):
        raise RuntimeRefreshError(
            invalid_code,
            f"{subject} has invalid executor preflight evidence",
        )
    return evidence


def _validate_no_effect_execution_context(result: dict[str, Any]) -> dict[str, Any]:
    return _validate_executor_execution_context(
        result.get("execution_context_preflight"),
        missing_code="authority-consumption-execution-context-missing",
        invalid_code="authority-consumption-execution-context-invalid",
        subject="an unconsumed no-effect result",
    )


def _validate_live_consumption_execution_context(guard: Any) -> dict[str, Any]:
    evidence = (
        guard.get("execution_context_preflight")
        if isinstance(guard, dict)
        else None
    )
    return _validate_executor_execution_context(
        evidence,
        missing_code="authority-consumption-live-execution-context-missing",
        invalid_code="authority-consumption-live-execution-context-invalid",
        subject="the live authority-consumption guard",
    )


def consume_runtime_refresh_authority(
    *,
    store: Any,
    intent: dict[str, Any],
    result: dict[str, Any],
    now: datetime,
    before_initial_consumption: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """CAS-bind a successful immutable result to its single-use TaskSpec authority."""
    expected = _intent_authority_record(intent)
    _validate_result_for_intent(result, intent)
    if result.get("status") not in {"deployed", "already_current"}:
        raise RuntimeRefreshError(
            "authority-consumption-result-invalid",
            "only a successful terminal result can consume runtime authority",
            details={"status": result.get("status")},
        )
    expected_consumption = {
        "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
        "kind": RUNTIME_AUTHORITY_CONSUMPTION_KIND,
        "status": "consumed",
        "task_id": expected["task_id"],
        "authority_revision": expected["revision"],
        "authority_spec_sha256": expected["spec_sha256"],
        "target_sha256": intent["target_sha256"],
        "intent_sha256": intent["intent_sha256"],
        "result_sha256": result["result_sha256"],
        "consumed_at": isoformat(now),
    }
    def consumed_replay(
        current_task: dict[str, Any], current_authority: dict[str, Any]
    ) -> dict[str, Any] | None:
        existing_value = current_authority.get("consumption")
        if existing_value is None:
            return None
        existing = _validated_authority_consumption(existing_value)
        comparable = dict(expected_consumption)
        comparable["consumed_at"] = existing["consumed_at"]
        if existing != comparable:
            raise RuntimeRefreshError(
                "authority-consumption-mismatch",
                "single-use runtime authority was consumed by another result or target",
                details={"expected": comparable, "observed": existing},
            )
        return {
            "task_id": expected["task_id"],
            "revision": current_task["revision"],
            "spec_sha256": current_task["spec_sha256"],
            "consumption": existing,
            "idempotent_replay": True,
        }

    current = _read_authority_task(store, expected["task_id"])
    spec = current["spec"]
    _metadata, authority = _runtime_authority_metadata(spec)
    replay = consumed_replay(current, authority)
    if replay is not None:
        return replay
    cached_execution_context = None
    if result.get("status") == "already_current":
        cached_execution_context = _validate_no_effect_execution_context(result)
    if before_initial_consumption is not None:
        live_guard = before_initial_consumption()
        # The guard may be non-trivial. Re-read the TaskSpec afterwards so a
        # concurrent exact consumption becomes a safe replay rather than stale-CAS noise.
        current = _read_authority_task(store, expected["task_id"])
        spec = current["spec"]
        _metadata, authority = _runtime_authority_metadata(spec)
        replay = consumed_replay(current, authority)
        if replay is not None:
            return replay
        if cached_execution_context is not None:
            live_execution_context = _validate_live_consumption_execution_context(
                live_guard
            )
            identity_fields = ("systemd_unit", "expected_grabowski_task_unit")
            mismatched = {
                field: {
                    "cached": cached_execution_context.get(field),
                    "live": live_execution_context.get(field),
                }
                for field in identity_fields
                if cached_execution_context.get(field)
                != live_execution_context.get(field)
            }
            if mismatched:
                raise RuntimeRefreshError(
                    "authority-consumption-execution-context-drift",
                    "cached no-effect result executor differs from the live "
                    "authority-consumption executor",
                    details={"mismatched": mismatched},
                )
    _validate_intent_authority_contract_generation(
        expected_authority=expected, authority=authority
    )
    bound_authority = result.get("authority_task_spec")
    if not isinstance(bound_authority, dict):
        raise RuntimeRefreshError(
            "authority-consumption-binding-invalid",
            "successful result has no post-binding TaskSpec authority record",
        )
    bound_binding = _validated_authority_target_binding(
        bound_authority.get("target_binding_receipt")
    )
    if (
        bound_authority.get("task_id") != expected["task_id"]
        or not isinstance(bound_authority.get("revision"), int)
        or isinstance(bound_authority.get("revision"), bool)
        or bound_authority["revision"] < 1
        or not _is_sha256(bound_authority.get("spec_sha256"))
        or bound_authority.get("authority_revision") != expected["revision"]
        or bound_authority.get("authority_spec_sha256") != expected["spec_sha256"]
        or bound_binding["task_id"] != expected["task_id"]
        or bound_binding["target_sha256"] != intent["target_sha256"]
        or bound_binding["intent_sha256"] != intent["intent_sha256"]
    ):
        raise RuntimeRefreshError(
            "authority-consumption-binding-invalid",
            "successful result TaskSpec binding differs from the original authority intent",
        )
    if (
        current.get("revision") != bound_authority["revision"]
        or current.get("spec_sha256") != bound_authority["spec_sha256"]
    ):
        raise RuntimeRefreshError(
            "authority-task-drift-after-effect",
            "authoritative TaskSpec changed after target binding and before consumption",
            details={
                "expected_revision": bound_authority["revision"],
                "observed_revision": current.get("revision"),
                "expected_spec_sha256": bound_authority["spec_sha256"],
                "observed_spec_sha256": current.get("spec_sha256"),
            },
        )
    _validate_authoritative_runtime_refresh_task(
        store=store,
        approval_task_id=expected["task_id"],
        target_sha256=intent["target_sha256"],
        expected_revision=bound_authority["revision"],
        expected_spec_sha256=bound_authority["spec_sha256"],
        expected_intent_sha256=intent["intent_sha256"],
        allow_bound_intent=True,
        target_main_commit=intent["main_commit"],
        require_remote_adoption_proof=False,
    )
    binding = _validated_authority_target_binding(authority.get("target_binding_receipt"))
    if (
        binding["task_id"] != expected["task_id"]
        or binding["authority_revision"] != expected["revision"]
        or binding["authority_spec_sha256"] != expected["spec_sha256"]
        or binding["target_sha256"] != intent["target_sha256"]
        or binding["intent_sha256"] != intent["intent_sha256"]
    ):
        raise RuntimeRefreshError(
            "authority-target-binding-mismatch",
            "TaskSpec target binding differs from the successful result",
        )
    mutated = json.loads(json.dumps(spec))
    mutated_authority = mutated["metadata"]["runtime_refresh_authority"]
    mutated_authority["consumption"] = expected_consumption
    changed = _put_authority_task(
        store,
        mutated,
        idempotency_key=(
            f"runtime-refresh-consume:{expected['task_id']}:{result['result_sha256']}"
        ),
        expected_revision=current["revision"],
        source="runtime-refresh-authority-consumption",
    )
    readback = _read_authority_task(store, expected["task_id"])
    observed = _validated_authority_consumption(
        readback["spec"]["metadata"]["runtime_refresh_authority"].get("consumption")
    )
    if (
        readback.get("revision") != changed.get("revision")
        or readback.get("spec_sha256") != changed.get("spec_sha256")
        or observed != expected_consumption
    ):
        raise RuntimeRefreshError(
            "authority-consumption-readback-failed",
            "consumed TaskSpec readback differs from the CAS result",
        )
    return {
        "task_id": expected["task_id"],
        "revision": readback["revision"],
        "spec_sha256": readback["spec_sha256"],
        "consumption": observed,
        "idempotent_replay": False,
    }


_RUNTIME_AUTHORITY_INTENT_CLOSEOUT_LOCK = ".runtime-authority-intent-closeout.lock"
_RUNTIME_AUTHORITY_INTENT_CLOSEOUT_LOCKED_ROOTS: contextvars.ContextVar[tuple[str, ...]] = (
    contextvars.ContextVar("runtime_authority_intent_closeout_locked_roots", default=())
)
_UNUSED_AUTHORITY_RESOURCE_BARRIERS: contextvars.ContextVar[
    tuple[tuple[int, str, tuple[str, ...]], ...]
] = contextvars.ContextVar("unused_authority_resource_barriers", default=())
_UNUSED_AUTHORITY_CLOSEOUT_GUARD_TOKEN = object()


@contextlib.contextmanager
def _runtime_authority_intent_closeout_lock(state_root: Path):
    root = state_root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not hasattr(os, "O_NOFOLLOW"):
        raise RuntimeRefreshError(
            "authority-intent-closeout-lock-unavailable",
            "runtime authority intent/closeout lock requires O_NOFOLLOW",
        )
    lock_path = root / _RUNTIME_AUTHORITY_INTENT_CLOSEOUT_LOCK
    flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        descriptor = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise RuntimeRefreshError(
            "authority-intent-closeout-lock-unavailable",
            "runtime authority intent/closeout lock could not be opened",
            details={"error": str(exc)},
        ) from exc
    try:
        opened = os.fstat(descriptor)
        linked = os.stat(lock_path, follow_symlinks=False)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_dev != linked.st_dev
            or opened.st_ino != linked.st_ino
            or opened.st_uid != os.geteuid()
            or opened.st_nlink < 1
            or stat.S_IMODE(opened.st_mode) & 0o077
        ):
            raise RuntimeRefreshError(
                "authority-intent-closeout-lock-invalid",
                "runtime authority intent/closeout lock identity is unsafe",
            )
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        root_key = str(root)
        locked_roots = _RUNTIME_AUTHORITY_INTENT_CLOSEOUT_LOCKED_ROOTS.get()
        lock_token = _RUNTIME_AUTHORITY_INTENT_CLOSEOUT_LOCKED_ROOTS.set(
            (*locked_roots, root_key)
        )
        try:
            yield
        finally:
            _RUNTIME_AUTHORITY_INTENT_CLOSEOUT_LOCKED_ROOTS.reset(lock_token)
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _serialize_runtime_authority_intent_closeout(function):
    def wrapped(*args, **kwargs):
        state_root = kwargs.get("state_root")
        if not isinstance(state_root, Path):
            raise RuntimeRefreshError(
                "authority-intent-closeout-lock-invalid",
                "runtime authority intent/closeout serialization requires state_root",
            )
        with _runtime_authority_intent_closeout_lock(state_root):
            return function(*args, **kwargs)

    wrapped.__name__ = function.__name__
    wrapped.__doc__ = function.__doc__
    return wrapped


def _build_unused_authority_closeout_execution_boundary():
    active: contextvars.ContextVar[object | None] = contextvars.ContextVar(
        "unused_authority_closeout_execution_capability", default=None
    )
    marker = object()

    def authorize(function):
        @functools.wraps(function)
        def wrapped(*args, **kwargs):
            token = active.set(marker)
            try:
                return function(*args, **kwargs)
            finally:
                active.reset(token)

        return wrapped

    def current() -> object | None:
        return marker if active.get() is marker else None

    def is_active(value: Any) -> bool:
        return value is marker and active.get() is marker

    return authorize, current, is_active


(
    _authorize_unused_authority_closeout_execution,
    _current_unused_authority_closeout_execution_capability,
    _unused_authority_closeout_execution_capability_is_active,
) = _build_unused_authority_closeout_execution_boundary()


def _reserved_executor_intent(intent: dict[str, Any]) -> bool:
    """Distinguish routine protected-main refreshes from historical TaskSpec intents."""
    if "authority_mode" not in intent:
        return False
    if intent["authority_mode"] != RESERVED_EXECUTOR_AUTHORITY_MODE or any(
        field in intent for field in (
            "approval_task_id", "authority_task_spec", "authority_state_store",
            "source_precondition", "runtime_approval",
        )
    ):
        raise RuntimeRefreshError(
            "runtime-authority-mode-invalid",
            "reserved executor intent must not contain a second authority binding",
        )
    return True


def _reserved_executor_paths(main_commit: str) -> dict[str, Path]:
    home = Path.home()
    state = home / ".local/state/bureau/runtime-refresh"
    return {
        "state_root": state,
        "prefix": home / ".local/share/bureau",
        "bin_dir": home / ".local/bin",
        "libexec_dir": home / ".local/libexec",
        "user_unit_dir": home / ".config/systemd/user",
        "runtime_user_unit_dir": Path("/run/user") / str(os.getuid()) / "systemd/user",
        "workspace": state / "workspaces" / main_commit,
    }


def _validate_reserved_executor_scope(
    intent: dict[str, Any], *, manifest_path: Path | None = None,
    resource_db: Path | None = None,
) -> None:
    """Routine authority covers only the canonical installed Bureau and protected main."""
    main_commit = intent.get("main_commit")
    if (
        intent.get("schema_version") != SCHEMA_VERSION
        or intent.get("repository") != DEFAULT_REPOSITORY
        or intent.get("remote_url") != DEFAULT_REMOTE_URL
        or intent.get("required_checks") != list(DEFAULT_REQUIRED_CHECKS)
        or not isinstance(main_commit, str)
        or len(main_commit) != 40
        or any(c not in "0123456789abcdef" for c in main_commit)
        or not _is_sha256(intent.get("target_sha256"))
        or not _is_sha256(intent.get("expected_manifest_sha256"))
    ):
        raise RuntimeRefreshError(
            "runtime-reserved-executor-scope-invalid",
            "routine refresh requires the canonical repository and protected-main CI policy",
        )
    paths = _reserved_executor_paths(main_commit)
    if any(intent.get(key) != str(path) or path.resolve() != path for key, path in paths.items()):
        raise RuntimeRefreshError(
            "runtime-reserved-executor-scope-invalid",
            "routine refresh cannot select alternate runtime or workspace paths",
        )
    if manifest_path is not None and manifest_path != paths["prefix"] / "deployment-manifest.json":
        raise RuntimeRefreshError(
            "runtime-reserved-executor-scope-invalid", "routine manifest path is noncanonical"
        )
    if resource_db is not None and resource_db != DEFAULT_GRABOWSKI_RESOURCE_DB:
        raise RuntimeRefreshError(
            "runtime-reserved-executor-scope-invalid", "routine resource database is noncanonical"
        )
    if intent.get("required_resource_keys") != required_resource_keys(**paths):
        raise RuntimeRefreshError(
            "runtime-reserved-executor-scope-invalid", "routine resource scope is not exact"
        )


def _execution_lease_metadata(
    intent: dict[str, Any], binding: dict[str, Any], executor_unit: str,
) -> dict[str, str]:
    if not isinstance(executor_unit, str) or not executor_unit:
        raise RuntimeRefreshError(
            "runtime-install-executor-binding-missing",
            "routine or historical refresh requires an exact executor unit",
        )
    metadata = {"executor_unit": executor_unit}
    if _reserved_executor_intent(intent):
        task_id = executor_unit.removeprefix("grabowski-task-").rsplit("-a", 1)[0]
        if (
            _grabowski_task_unit_attempt(executor_unit) is None
            or len(task_id) != 24
            or any(c not in "0123456789abcdef" for c in task_id)
            or binding.get("task_id") != task_id
            or binding.get("owner_id") != f"runtime-refresh:{intent['intent_sha256'][:16]}"
        ):
            raise RuntimeRefreshError(
                "runtime-reserved-executor-lease-identity-invalid",
                "routine refresh leases must identify the actual executor task and exact intent",
            )
        metadata["intent_sha256"] = intent["intent_sha256"]
    return metadata


@_serialize_runtime_authority_intent_closeout
def prepare_intent(
    *,
    candidate: dict[str, Any],
    state_root: Path,
    prefix: Path,
    bin_dir: Path,
    user_unit_dir: Path = DEFAULT_USER_SYSTEMD_UNIT_ROOT,
    libexec_dir: Path = DEFAULT_RUNTIME_LIBEXEC_ROOT,
    runtime_user_unit_dir: Path | None = None,
    remote_url: str,
    authorized_by: str = "",
    authorization: str = "",
    break_glass: bool = False,
    approval_reference: str = "",
    approval_task_id: str = "",
    ttl_seconds: int = DEFAULT_INTENT_TTL_SECONDS,
    now: datetime | None = None,
    authority_store: Any | None = None,
    manifest_path: Path | None = None,
    observer: Callable[..., dict[str, Any]] = observe_runtime_refresh,
) -> tuple[dict[str, Any], Path]:
    verify_digest(candidate, "observation_sha256")
    if candidate.get("status") not in {"candidate", "alert"}:
        raise RuntimeRefreshError(
            "candidate-not-deployable", f"candidate status is {candidate.get('status')!r}"
        )
    # The reserved operator capability, exact target and live executor leases
    # authorize routine protected-main releases. Explicit legacy task bindings
    # remain available for the transitional and exceptional onboarding contracts.
    routine = not approval_task_id.strip()
    if routine and (authorized_by or authorization or break_glass or approval_reference):
        raise RuntimeRefreshError(
            "runtime-authority-binding-missing",
            "historical approval arguments do not authorize a routine refresh",
        )
    if ttl_seconds <= 0 or ttl_seconds > 3600:
        raise RuntimeRefreshError(
            "intent-ttl-invalid", "intent TTL must be between 1 and 3600 seconds"
        )
    current = now or utc_now()
    resolved_user_unit_dir = user_unit_dir.expanduser().resolve()
    resolved_libexec_dir = libexec_dir.expanduser().resolve()
    resolved_runtime_user_unit_dir = (
        default_runtime_user_unit_dir()
        if runtime_user_unit_dir is None
        else runtime_user_unit_dir.expanduser().resolve()
    )
    source_precondition = None
    if routine:
        authority_fields: dict[str, Any] = {"authority_mode": RESERVED_EXECUTOR_AUTHORITY_MODE}
    else:
        store = authority_store or _default_read_only_authority_store()
        authority_task_spec = validate_authoritative_runtime_refresh_task(
            store=store,
            approval_task_id=approval_task_id.strip(),
            target_sha256=candidate["target_sha256"],
            target_main_commit=candidate["main_commit"],
        )
        current_authority = _read_authority_task(store, approval_task_id.strip())
        _metadata, authority_contract = _runtime_authority_metadata(current_authority["spec"])
        source_precondition = _validated_runtime_source_precondition(
            authority_contract.get("source_precondition")
        )
        if source_precondition is not None:
            observer_arguments: dict[str, Any] = {
                "repository": candidate["repository"],
                "manifest_path": (
                    manifest_path.expanduser().resolve()
                    if manifest_path is not None
                    else prefix.expanduser().resolve() / "deployment-manifest.json"
                ),
                "required_checks": tuple(candidate["required_checks"]),
                "now": current,
                "registered_source_commit": source_precondition[
                    "registered_deployed_source_commit"
                ],
            }
            fresh_candidate = observer(**observer_arguments)
            verify_digest(fresh_candidate, "observation_sha256")
            if fresh_candidate.get("status") not in {"candidate", "alert"}:
                raise RuntimeRefreshError(
                    "source-precondition-fresh-candidate-blocked",
                    "fresh runtime-refresh observation is not deployable before intent creation",
                    details={
                        "status": fresh_candidate.get("status"),
                        "reason_codes": fresh_candidate.get("reason_codes"),
                    },
                )
            _validate_candidate_source_precondition(fresh_candidate, source_precondition)
            if (
                fresh_candidate.get("main_commit") != candidate.get("main_commit")
                or fresh_candidate.get("target_sha256") != candidate.get("target_sha256")
            ):
                raise RuntimeRefreshError(
                    "source-precondition-target-drift",
                    "fresh source-precondition observation differs from the reviewed "
                    "deployment target",
                    details={
                        "candidate_main_commit": candidate.get("main_commit"),
                        "fresh_main_commit": fresh_candidate.get("main_commit"),
                        "candidate_target_sha256": candidate.get("target_sha256"),
                        "fresh_target_sha256": fresh_candidate.get("target_sha256"),
                    },
                )
            candidate = fresh_candidate
        authority_state_store = _authority_store_binding(store)
        authority_fields = {
            "approval_task_id": approval_task_id.strip(),
            "authority_state_store": authority_state_store,
            "authority_task_spec": authority_task_spec,
        }
    workspace = state_root / "workspaces" / candidate["main_commit"]
    intent: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": "bureau_runtime_refresh_intent",
        "repository": candidate["repository"],
        "remote_url": remote_url,
        "main_commit": candidate["main_commit"],
        "pull_request": candidate["pull_request"],
        "merged_at": candidate["merged_at"],
        "required_checks": candidate["required_checks"],
        "target_sha256": candidate["target_sha256"],
        "observation_sha256": candidate["observation_sha256"],
        "expected_deployed_source_commit": candidate["deployed_source_commit"],
        "expected_manifest_sha256": candidate["deployed_manifest_sha256"],
        "state_root": str(state_root),
        "prefix": str(prefix),
        "bin_dir": str(bin_dir),
        "user_unit_dir": str(resolved_user_unit_dir),
        "libexec_dir": str(resolved_libexec_dir),
        "runtime_user_unit_dir": str(resolved_runtime_user_unit_dir),
        "workspace": str(workspace),
        "required_resource_keys": required_resource_keys(
            state_root=state_root,
            prefix=prefix,
            bin_dir=bin_dir,
            workspace=workspace,
            user_unit_dir=resolved_user_unit_dir,
            libexec_dir=resolved_libexec_dir,
            runtime_user_unit_dir=resolved_runtime_user_unit_dir,
        ),
        **authority_fields,
        "created_at": isoformat(current),
        "expires_at": isoformat(current + timedelta(seconds=ttl_seconds)),
        "nonce": uuid.uuid4().hex,
        "does_not_establish": [
            "external_lease_liveness",
            "merge_authority",
            "automatic_retry_authority",
        ],
    }
    if source_precondition is not None:
        intent["source_precondition"] = source_precondition
    if routine:
        _validate_reserved_executor_scope(intent, manifest_path=manifest_path)
    intent = bind_digest(intent, "intent_sha256")
    path = state_root / "intents" / f"{intent['intent_sha256']}.json"
    try:
        create_only(path, canonical_bytes(intent))
    except FileExistsError as exc:
        existing = read_json(path)
        if existing != intent:
            raise RuntimeRefreshError(
                "intent-collision", "intent digest path contains other content"
            ) from exc
    return intent, path


def validate_runtime_refresh_intent(
    intent_path: Path,
    *,
    expected_source_commit: str | None = None,
    now: datetime | None = None,
    minimum_remaining_seconds: int = 0,
) -> dict[str, Any]:
    """Re-evaluate the immutable, time-bounded runtime-refresh intent before effects."""
    current = now or utc_now()
    intent = read_json(intent_path)
    verify_digest(intent, "intent_sha256")
    if intent.get("kind") != "bureau_runtime_refresh_intent":
        raise RuntimeRefreshError("intent-kind-invalid", "runtime-refresh intent kind is invalid")
    expires_at = intent.get("expires_at")
    if not isinstance(expires_at, str):
        raise RuntimeRefreshError(
            "intent-expiry-missing",
            "runtime-refresh intent has no expiry binding",
        )
    try:
        expires = parse_time(expires_at)
    except (TypeError, ValueError) as exc:
        raise RuntimeRefreshError(
            "intent-expiry-invalid",
            "runtime-refresh intent expiry is invalid",
        ) from exc
    if expires <= current:
        raise RuntimeRefreshError("intent-expired", "runtime-refresh intent has expired")
    if (
        not isinstance(minimum_remaining_seconds, int)
        or isinstance(minimum_remaining_seconds, bool)
        or minimum_remaining_seconds < 0
    ):
        raise RuntimeRefreshError(
            "runtime-approval-minimum-invalid",
            "minimum runtime intent lifetime must be a non-negative integer",
        )
    remaining_seconds = int((expires - current).total_seconds())
    if remaining_seconds < minimum_remaining_seconds:
        raise RuntimeRefreshError(
            "runtime-approval-validity-too-short",
            "runtime intent expires too soon to start a deployment attempt",
            details={
                "remaining_seconds": remaining_seconds,
                "minimum_remaining_seconds": minimum_remaining_seconds,
            },
        )
    if expected_source_commit is not None and intent.get("main_commit") != expected_source_commit:
        raise RuntimeRefreshError(
            "approval-source-commit-mismatch",
            "runtime intent is bound to another source commit",
        )
    if _reserved_executor_intent(intent):
        _validate_reserved_executor_scope(intent)
    return intent


def validate_runtime_approval_intent(
    intent_path: Path,
    *,
    expected_source_commit: str | None = None,
    now: datetime | None = None,
    minimum_remaining_seconds: int = 0,
) -> dict[str, Any]:
    """Compatibility alias; human approval is no longer part of runtime-refresh authority."""
    return validate_runtime_refresh_intent(
        intent_path,
        expected_source_commit=expected_source_commit,
        now=now,
        minimum_remaining_seconds=minimum_remaining_seconds,
    )

def validate_runtime_install_authority(
    intent_path: Path,
    *,
    expected_source_commit: str,
    prefix: Path,
    bin_dir: Path,
    user_unit_dir: Path,
    libexec_dir: Path,
    runtime_user_unit_dir: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Revalidate the exact controller authority at the installer boundary."""
    current = now or utc_now()
    intent = validate_runtime_refresh_intent(
        intent_path,
        expected_source_commit=expected_source_commit,
        now=current,
        minimum_remaining_seconds=0,
    )
    raw_state_root = intent.get("state_root")
    if not isinstance(raw_state_root, str) or not raw_state_root:
        raise RuntimeRefreshError(
            "runtime-install-intent-path-binding-invalid",
            "runtime-refresh intent has no state-root binding",
        )
    resolved_state_root = Path(raw_state_root).expanduser().resolve()
    resolved_prefix = prefix.expanduser().resolve()
    resolved_bin_dir = bin_dir.expanduser().resolve()
    resolved_user_unit_dir = user_unit_dir.expanduser().resolve()
    resolved_libexec_dir = libexec_dir.expanduser().resolve()
    intent_runtime_user_unit = intent.get("runtime_user_unit_dir")
    if not isinstance(intent_runtime_user_unit, str) or not intent_runtime_user_unit:
        raise RuntimeRefreshError(
            "runtime-install-intent-path-binding-invalid",
            "runtime-refresh intent has no runtime user-unit path binding",
        )
    resolved_runtime_user_unit_dir = (
        Path(intent_runtime_user_unit).expanduser().resolve()
        if runtime_user_unit_dir is None
        else runtime_user_unit_dir.expanduser().resolve()
    )
    expected_paths = {
        "prefix": resolved_prefix,
        "bin_dir": resolved_bin_dir,
        "user_unit_dir": resolved_user_unit_dir,
        "libexec_dir": resolved_libexec_dir,
        "runtime_user_unit_dir": resolved_runtime_user_unit_dir,
    }
    mismatches: dict[str, dict[str, str | None]] = {}
    for field, expected in expected_paths.items():
        raw = intent.get(field)
        observed = str(Path(raw).expanduser().resolve()) if isinstance(raw, str) and raw else None
        if observed != str(expected):
            mismatches[field] = {"expected": str(expected), "observed": observed}
    if mismatches:
        raise RuntimeRefreshError(
            "runtime-install-intent-path-binding-mismatch",
            "installer mutation paths differ from the runtime-refresh intent",
            details={"mismatches": mismatches},
        )

    routine = _reserved_executor_intent(intent)
    started_path = resolved_state_root / "attempts" / intent["target_sha256"] / "started.json"
    if started_path.is_symlink() or not started_path.is_file():
        raise RuntimeRefreshError(
            "runtime-install-attempt-start-missing",
            "installer requires the exact attempt-start record before effects",
            details={"path": str(started_path)},
        )
    started = read_json(started_path)
    verify_digest(started, "start_sha256")
    if (
        started.get("kind") != "bureau_runtime_refresh_attempt_start"
        or started.get("intent_sha256") != intent["intent_sha256"]
        or started.get("target_sha256") != intent["target_sha256"]
        or started.get("main_commit") != intent["main_commit"]
        or started.get("effect_started") is not False
    ):
        raise RuntimeRefreshError(
            "runtime-install-attempt-start-invalid",
            "installer attempt-start record is not bound to the exact intent",
        )

    if routine:
        if "authority_task_spec" in started:
            raise RuntimeRefreshError(
                "runtime-install-authority-binding-invalid",
                "routine attempt contains a TaskSpec authority binding",
            )
    else:
        expected_authority = _intent_authority_record(intent)
        store = _bound_authority_store(intent, None)
        bound_authority = started.get("authority_task_spec")
        if not isinstance(bound_authority, dict):
            raise RuntimeRefreshError(
                "runtime-install-authority-binding-missing",
                "installer attempt has no target-bound TaskSpec authority",
            )
        if (
            bound_authority.get("task_id") != expected_authority["task_id"]
            or bound_authority.get("authority_revision") != expected_authority["revision"]
            or bound_authority.get("authority_spec_sha256") != expected_authority["spec_sha256"]
        ):
            raise RuntimeRefreshError(
                "runtime-install-authority-baseline-mismatch",
                "installer attempt authority differs from the immutable intent baseline",
            )
        live_authority = validate_authoritative_runtime_refresh_task(
            store=store,
            approval_task_id=expected_authority["task_id"],
            target_sha256=expected_authority["target_sha256"],
            expected_intent_sha256=intent["intent_sha256"],
            allow_bound_intent=True,
            target_main_commit=intent["main_commit"],
        )
        for field in ("revision", "spec_sha256", "target_binding_receipt"):
            if bound_authority.get(field) != live_authority.get(field):
                raise RuntimeRefreshError(
                    "runtime-install-authority-drift",
                    "installer TaskSpec authority changed after controller binding",
                    details={"field": field},
                )

    execution_preflight = started.get("execution_context_preflight")
    executor_unit = (
        execution_preflight.get("systemd_unit")
        if isinstance(execution_preflight, dict)
        else None
    )
    if not isinstance(executor_unit, str) or not executor_unit:
        raise RuntimeRefreshError(
            "runtime-install-executor-binding-missing",
            "installer attempt has no concrete Grabowski executor binding",
        )
    runtime_prefix_execution_context_preflight(
        prefix=resolved_prefix,
        now=current,
        require_grabowski_task_executor=True,
        expected_grabowski_task_unit=executor_unit,
        mutation_roots={
            "bin_dir": resolved_bin_dir,
            "user_unit_dir": resolved_user_unit_dir,
            "libexec_dir": resolved_libexec_dir,
            "runtime_user_unit_dir": resolved_runtime_user_unit_dir,
        },
    )

    stored_binding = started.get("lease_binding")
    if not isinstance(stored_binding, dict):
        raise RuntimeRefreshError(
            "runtime-install-lease-binding-missing",
            "installer attempt has no live-lease binding",
        )
    owner_id = stored_binding.get("owner_id")
    task_id = stored_binding.get("task_id")
    stored_resource_db = stored_binding.get("resource_db")
    if (
        not isinstance(owner_id, str)
        or not isinstance(task_id, str)
        or not isinstance(stored_resource_db, str)
        or not stored_resource_db
    ):
        raise RuntimeRefreshError(
            "runtime-install-lease-binding-invalid",
            "installer attempt lease identity is invalid",
        )
    if routine:
        _validate_reserved_executor_scope(intent, resource_db=Path(stored_resource_db))
    binding_identity = {"owner_id": owner_id, "task_id": task_id}
    live_binding = validate_live_lease_binding(
        intent,
        binding_identity,
        resource_db=Path(stored_resource_db),
        now=current,
        min_remaining_seconds=30,
        required_metadata=_execution_lease_metadata(intent, binding_identity, executor_unit),
    )
    if (
        stored_binding.get("owner_id") != live_binding["owner_id"]
        or stored_binding.get("task_id") != live_binding["task_id"]
        or stored_binding.get("resource_db") != live_binding["resource_db"]
        or stored_binding.get("resource_keys") != live_binding["resource_keys"]
        or stored_binding.get("required_metadata_sha256")
        != live_binding["required_metadata_sha256"]
    ):
        raise RuntimeRefreshError(
            "runtime-install-lease-binding-drift",
            "installer live leases differ from the attempt binding",
        )
    stored_snapshots = stored_binding.get("lease_snapshots")
    live_snapshots = live_binding.get("lease_snapshots")
    if (
        not isinstance(stored_snapshots, list)
        or not isinstance(live_snapshots, list)
        or not all(isinstance(item, dict) for item in stored_snapshots)
        or not all(isinstance(item, dict) for item in live_snapshots)
    ):
        raise RuntimeRefreshError(
            "runtime-install-lease-binding-invalid",
            "installer lease snapshots are invalid",
        )
    stored_by_key = {item.get("resource_key"): item for item in stored_snapshots}
    live_by_key = {item.get("resource_key"): item for item in live_snapshots}
    if set(stored_by_key) != set(live_by_key):
        raise RuntimeRefreshError(
            "runtime-install-lease-binding-drift",
            "installer live lease set differs from the attempt",
        )
    same_lineage = all(
        stored_by_key[key].get("owner_id") == live_by_key[key].get("owner_id")
        and stored_by_key[key].get("acquired_at_unix") == live_by_key[key].get("acquired_at_unix")
        and stored_by_key[key].get("metadata_sha256") == live_by_key[key].get("metadata_sha256")
        and isinstance(stored_by_key[key].get("expires_at_unix"), int)
        and isinstance(live_by_key[key].get("expires_at_unix"), int)
        and live_by_key[key]["expires_at_unix"] >= stored_by_key[key]["expires_at_unix"]
        for key in stored_by_key
    )
    if not same_lineage:
        raise RuntimeRefreshError(
            "runtime-install-lease-binding-drift",
            "installer live lease lineage differs from the attempt",
        )
    return intent


def _validate_binding_identity(binding: dict[str, Any]) -> tuple[str, str]:
    owner = binding.get("owner_id")
    task_id = binding.get("task_id")
    if not isinstance(owner, str) or not owner.strip():
        raise RuntimeRefreshError("lease-owner-missing", "Grabowski lease owner is required")
    if not isinstance(task_id, str) or not task_id.strip():
        raise RuntimeRefreshError("lease-task-missing", "Grabowski task id is required")
    return owner.strip(), task_id.strip()


def _validate_resource_database_path(resource_db: Path) -> Path:
    raw = resource_db.expanduser()
    if raw.is_symlink():
        raise RuntimeRefreshError(
            "lease-database-symlink",
            "Grabowski resource database may not be a symlink",
        )
    current = raw.parent
    while current != current.parent:
        if current.is_symlink():
            raise RuntimeRefreshError(
                "lease-database-parent-symlink",
                "Grabowski resource state path may not contain a symlink",
                details={"path": str(current)},
            )
        current = current.parent
    path = raw.resolve(strict=False)
    if not path.is_file():
        raise RuntimeRefreshError(
            "lease-database-invalid", f"Grabowski resource database is invalid: {path}"
        )
    stat_result = path.stat()
    if stat_result.st_uid != os.getuid():
        raise RuntimeRefreshError(
            "lease-database-owner-invalid", "Grabowski resource database owner differs"
        )
    if stat_result.st_mode & 0o077:
        raise RuntimeRefreshError(
            "lease-database-mode-invalid", "Grabowski resource database is not private"
        )
    return path


def validate_live_lease_binding(
    intent: dict[str, Any],
    binding: dict[str, Any],
    *,
    resource_db: Path = DEFAULT_GRABOWSKI_RESOURCE_DB,
    now: datetime | None = None,
    min_remaining_seconds: int = DEFAULT_MIN_LEASE_REMAINING_SECONDS,
    required_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    owner, task_id = _validate_binding_identity(binding)
    if not isinstance(min_remaining_seconds, int) or min_remaining_seconds < 30:
        raise RuntimeRefreshError(
            "lease-minimum-invalid", "minimum lease lifetime must be at least 30 seconds"
        )
    if required_metadata is not None:
        if not isinstance(required_metadata, dict):
            raise RuntimeRefreshError(
                "lease-required-metadata-invalid",
                "required lease metadata must be an object",
            )
        try:
            required_metadata_bytes = json.dumps(
                required_metadata,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise RuntimeRefreshError(
                "lease-required-metadata-invalid",
                "required lease metadata is not canonical JSON",
            ) from exc
        if len(required_metadata_bytes) > 16_384:
            raise RuntimeRefreshError(
                "lease-required-metadata-invalid",
                "required lease metadata is too large",
            )
    else:
        required_metadata_bytes = None
    required = intent.get("required_resource_keys")
    if (
        not isinstance(required, list)
        or not required
        or not all(isinstance(item, str) for item in required)
    ):
        raise RuntimeRefreshError(
            "intent-lease-resources-invalid", "intent resource keys are invalid"
        )
    keys = sorted(set(required))
    if keys != required:
        raise RuntimeRefreshError(
            "intent-lease-resources-invalid", "intent resource keys are not canonical"
        )
    path = _validate_resource_database_path(resource_db)
    current_unix = int((now or utc_now()).timestamp())
    threshold = current_unix + min_remaining_seconds
    uri = f"file:{path}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        metadata_rows = connection.execute(
            "SELECT key, value FROM metadata WHERE key IN ('schema_version', ?) ORDER BY key",
            (GRABOWSKI_RESOURCE_LEASE_CONTRACT_METADATA_KEY,),
        ).fetchall()
        aggregate_rows = [row for row in metadata_rows if row["key"] == "schema_version"]
        contract_rows = [
            row
            for row in metadata_rows
            if row["key"] == GRABOWSKI_RESOURCE_LEASE_CONTRACT_METADATA_KEY
        ]
        if len(aggregate_rows) != 1:
            raise RuntimeRefreshError(
                (
                    "lease-database-schema-metadata-missing"
                    if not aggregate_rows
                    else "lease-database-schema-metadata-ambiguous"
                ),
                "Grabowski aggregate resource schema metadata is missing or ambiguous",
                details={
                    "observed_rows": len(aggregate_rows),
                    "recovery": (
                        "Keep the resource store unchanged and restore one valid "
                        "aggregate schema metadata row before retrying."
                    ),
                },
            )
        observed_schema = aggregate_rows[0]["value"]
        if (
            not isinstance(observed_schema, str)
            or not observed_schema
            or len(observed_schema.encode("utf-8")) > 32
            or not observed_schema.isdecimal()
        ):
            raise RuntimeRefreshError(
                "lease-database-schema-version-malformed",
                "Grabowski aggregate resource schema version is malformed",
                details={
                    "recovery": (
                        "Keep the resource store unchanged and restore valid aggregate "
                        "schema metadata before retrying."
                    ),
                },
            )
        if len(contract_rows) != 1:
            raise RuntimeRefreshError(
                (
                    "lease-contract-metadata-missing"
                    if not contract_rows
                    else "lease-contract-metadata-ambiguous"
                ),
                "Grabowski resource lease contract metadata is missing or ambiguous",
                details={
                    "metadata_key": GRABOWSKI_RESOURCE_LEASE_CONTRACT_METADATA_KEY,
                    "observed_rows": len(contract_rows),
                    "aggregate_schema": observed_schema,
                    "recovery": (
                        "Open the resource store once with a Grabowski runtime that "
                        "publishes the supported lease contract, then retry with new "
                        "exact leases."
                    ),
                },
            )
        observed_contract = contract_rows[0]["value"]
        if (
            not isinstance(observed_contract, str)
            or not observed_contract
            or len(observed_contract.encode("utf-8")) > 32
            or not observed_contract.isdecimal()
        ):
            raise RuntimeRefreshError(
                "lease-contract-version-malformed",
                "Grabowski resource lease contract version is malformed",
                details={
                    "metadata_key": GRABOWSKI_RESOURCE_LEASE_CONTRACT_METADATA_KEY,
                    "aggregate_schema": observed_schema,
                    "recovery": (
                        "Keep the resource store unchanged and restore verified "
                        "contract metadata or deploy a compatible Grabowski runtime."
                    ),
                },
            )
        if observed_contract not in SUPPORTED_GRABOWSKI_RESOURCE_LEASE_CONTRACTS:
            raise RuntimeRefreshError(
                "lease-contract-version-unsupported",
                "Grabowski resource lease contract version is unsupported",
                details={
                    "observed": observed_contract,
                    "supported": sorted(SUPPORTED_GRABOWSKI_RESOURCE_LEASE_CONTRACTS),
                    "aggregate_schema": observed_schema,
                    "recovery": (
                        "Keep the resource store and runtime unchanged; deploy a "
                        "Bureau runtime that explicitly supports this lease contract."
                    ),
                },
            )
        placeholders = ",".join("?" for _ in keys)
        rows = connection.execute(
            f"SELECT resource_key, owner_id, acquired_at_unix, updated_at_unix, "
            f"expires_at_unix, metadata_sha256, metadata_json FROM leases "
            f"WHERE resource_key IN ({placeholders}) ORDER BY resource_key",
            keys,
        ).fetchall()
        connection.commit()
    except RuntimeRefreshError:
        raise
    except sqlite3.Error as exc:
        raise RuntimeRefreshError(
            "lease-database-read-failed",
            "Grabowski resource database could not be read",
            details={"error": str(exc)},
        ) from exc
    finally:
        if "connection" in locals():
            connection.close()
    raw_snapshots = [dict(row) for row in rows]
    observed_keys = [item["resource_key"] for item in raw_snapshots]
    if observed_keys != keys:
        raise RuntimeRefreshError(
            "lease-resources-missing",
            "required live Grabowski leases are missing",
            details={"missing": sorted(set(keys) - set(observed_keys))},
        )
    snapshots: list[dict[str, Any]] = []
    for item in raw_snapshots:
        if item["owner_id"] != owner:
            raise RuntimeRefreshError(
                "lease-owner-mismatch",
                "a required Grabowski lease has another owner",
                details={
                    "resource_key": item["resource_key"],
                    "expected_owner": owner,
                    "observed_owner": item["owner_id"],
                },
            )
        acquired = item["acquired_at_unix"]
        updated = item["updated_at_unix"]
        expires = item["expires_at_unix"]
        if not all(isinstance(value, int) for value in (acquired, updated, expires)):
            raise RuntimeRefreshError(
                "lease-time-invalid", "a required Grabowski lease has invalid times"
            )
        if not acquired <= updated < expires or expires <= threshold:
            raise RuntimeRefreshError(
                "lease-expired",
                "a required Grabowski lease is expired or too short for deployment",
                details={
                    "resource_key": item["resource_key"],
                    "expires_at_unix": expires,
                    "required_after_unix": threshold,
                },
            )
        digest = item["metadata_sha256"]
        metadata_json = item.get("metadata_json")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
            or not isinstance(metadata_json, str)
        ):
            raise RuntimeRefreshError(
                "lease-metadata-invalid",
                "a required Grabowski lease has invalid metadata evidence",
            )
        try:
            metadata = json.loads(metadata_json)
        except json.JSONDecodeError as exc:
            raise RuntimeRefreshError(
                "lease-metadata-invalid",
                "a required Grabowski lease has malformed metadata JSON",
            ) from exc
        if not isinstance(metadata, dict):
            raise RuntimeRefreshError(
                "lease-metadata-invalid",
                "a required Grabowski lease metadata value is not an object",
            )
        canonical_metadata = json.dumps(
            metadata,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        if hashlib.sha256(canonical_metadata).hexdigest() != digest:
            raise RuntimeRefreshError(
                "lease-metadata-digest-mismatch",
                "a required Grabowski lease metadata hash does not match its JSON",
                details={"resource_key": item["resource_key"]},
            )
        if required_metadata is not None:
            mismatched = {
                key: {"expected": value, "observed": metadata.get(key)}
                for key, value in required_metadata.items()
                if metadata.get(key) != value
            }
            if mismatched:
                raise RuntimeRefreshError(
                    "lease-metadata-binding-mismatch",
                    "a required Grabowski lease is not bound to the requested effect",
                    details={
                        "resource_key": item["resource_key"],
                        "mismatched": mismatched,
                    },
                )
        snapshots.append({key: value for key, value in item.items() if key != "metadata_json"})
    normalized = {
        "owner_id": owner,
        "task_id": task_id,
        "resource_db": str(path),
        "resource_db_schema_version": observed_schema,
        "resource_lease_contract_version": observed_contract,
        "resource_keys": keys,
        "min_expires_at_unix": min(item["expires_at_unix"] for item in snapshots),
        "lease_snapshots": snapshots,
        "observed_at_unix": current_unix,
        "minimum_remaining_seconds": min_remaining_seconds,
        "required_metadata_sha256": (
            hashlib.sha256(required_metadata_bytes).hexdigest()
            if required_metadata_bytes is not None
            else None
        ),
    }
    normalized["lease_binding_sha256"] = sha256_bytes(canonical_bytes(normalized))
    return normalized


def validate_legacy_runtime_refresh_bootstrap(
    *,
    state_root: Path,
    resource_db: Path,
    expected_source_commit: str,
    prefix: Path,
    bin_dir: Path,
    manifest_path: Path,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Authorize only the one-time cutover from the pre-approval refresh runner.

    The previous immutable runner cannot pass the new approval-intent argument.
    Compatibility is therefore limited to one still-live legacy intent whose
    durable attempt start, installed preimage and exact Grabowski leases all agree.
    Typed intents are never accepted through this path.
    """
    current = now or utc_now()
    raw_root = state_root.expanduser()
    if raw_root.is_symlink():
        raise RuntimeRefreshError(
            "legacy-cutover-state-symlink",
            "legacy runtime-refresh state root may not be a symlink",
        )
    root = raw_root.resolve()
    resolved_prefix = _historical_nonsymlink_path(prefix, label="runtime prefix")
    resolved_bin_dir = _historical_nonsymlink_path(bin_dir, label="runtime bin directory")
    intents_root = root / "intents"
    if root.is_symlink() or not intents_root.is_dir() or intents_root.is_symlink():
        raise RuntimeRefreshError(
            "legacy-cutover-state-unavailable",
            "legacy runtime-refresh state is unavailable",
        )
    entries = sorted(intents_root.iterdir())
    if len(entries) > 1024:
        raise RuntimeRefreshError(
            "legacy-cutover-intent-set-too-large",
            "legacy runtime-refresh intent set exceeds the bounded cutover scan",
        )
    deployed_manifest, deployed_manifest_sha = load_manifest(manifest_path)
    matches: list[dict[str, Any]] = []
    for intent_path in entries:
        if intent_path.is_symlink() or not intent_path.is_file():
            continue
        try:
            intent = read_json(intent_path)
            verify_digest(intent, "intent_sha256")
        except RuntimeRefreshError:
            continue
        expires_at = intent.get("expires_at")
        if not isinstance(expires_at, str):
            continue
        try:
            expires = parse_time(expires_at)
        except RuntimeRefreshError:
            continue
        if intent_path.stem != intent.get("intent_sha256"):
            continue
        if any(
            field in intent for field in ("runtime_approval", "approval_task_id", "authority_mode")
        ):
            continue
        if intent.get("kind") != "bureau_runtime_refresh_intent":
            continue
        if intent.get("main_commit") != expected_source_commit:
            continue
        if expires <= current + timedelta(seconds=DEFAULT_MIN_LEGACY_CUTOVER_REMAINING_SECONDS):
            continue
        if (
            not isinstance(intent.get("authorized_by"), str)
            or not intent["authorized_by"].strip()
            or not isinstance(intent.get("authorization"), str)
            or len(intent["authorization"].strip()) < 8
        ):
            continue
        raw_state_root = intent.get("state_root")
        raw_prefix = intent.get("prefix")
        raw_bin_dir = intent.get("bin_dir")
        raw_paths = (raw_state_root, raw_prefix, raw_bin_dir)
        if not all(isinstance(item, str) and item for item in raw_paths):
            continue
        if Path(raw_state_root).expanduser().resolve() != root:
            continue
        if Path(raw_prefix).expanduser().resolve() != resolved_prefix:
            continue
        if Path(raw_bin_dir).expanduser().resolve() != resolved_bin_dir:
            continue
        if (
            intent.get("expected_deployed_source_commit") != deployed_manifest.get("source_commit")
            or intent.get("expected_manifest_sha256") != deployed_manifest_sha
        ):
            continue
        target_sha = intent.get("target_sha256")
        if (
            not isinstance(target_sha, str)
            or len(target_sha) != 64
            or any(char not in "0123456789abcdef" for char in target_sha)
        ):
            continue
        attempt_root = root / "attempts" / target_sha
        started_path = attempt_root / "started.json"
        result_path = attempt_root / "result.json"
        if result_path.exists() or not started_path.is_file() or started_path.is_symlink():
            continue
        try:
            started = read_json(started_path)
            verify_digest(started, "start_sha256")
        except RuntimeRefreshError:
            continue
        if (
            started.get("intent_sha256") != intent.get("intent_sha256")
            or started.get("target_sha256") != target_sha
            or started.get("main_commit") != expected_source_commit
            or started.get("effect_started") is not False
        ):
            continue
        stored_binding = started.get("lease_binding")
        if not isinstance(stored_binding, dict):
            continue
        owner_id = stored_binding.get("owner_id")
        task_id = stored_binding.get("task_id")
        if (
            not isinstance(owner_id, str)
            or not owner_id.strip()
            or not isinstance(task_id, str)
            or not task_id.strip()
        ):
            continue
        try:
            live_binding = validate_live_lease_binding(
                intent,
                {"owner_id": owner_id, "task_id": task_id},
                resource_db=resource_db,
                now=current,
            )
        except RuntimeRefreshError:
            continue
        if (
            stored_binding.get("owner_id") != live_binding["owner_id"]
            or stored_binding.get("task_id") != live_binding["task_id"]
            or stored_binding.get("resource_keys") != live_binding["resource_keys"]
            or stored_binding.get("required_metadata_sha256")
            != live_binding["required_metadata_sha256"]
        ):
            continue
        stored_snapshots = stored_binding.get("lease_snapshots")
        live_snapshots = live_binding.get("lease_snapshots")
        if (
            not isinstance(stored_snapshots, list)
            or not isinstance(live_snapshots, list)
            or not all(isinstance(item, dict) for item in stored_snapshots)
            or not all(isinstance(item, dict) for item in live_snapshots)
        ):
            continue
        stored_by_key = {item.get("resource_key"): item for item in stored_snapshots}
        live_by_key = {item.get("resource_key"): item for item in live_snapshots}
        if set(stored_by_key) != set(live_by_key):
            continue
        same_lease_lineage = all(
            stored_by_key[key].get("owner_id") == live_by_key[key].get("owner_id")
            and stored_by_key[key].get("acquired_at_unix")
            == live_by_key[key].get("acquired_at_unix")
            and stored_by_key[key].get("metadata_sha256") == live_by_key[key].get("metadata_sha256")
            and isinstance(stored_by_key[key].get("expires_at_unix"), int)
            and isinstance(live_by_key[key].get("expires_at_unix"), int)
            and live_by_key[key]["expires_at_unix"] >= stored_by_key[key]["expires_at_unix"]
            for key in stored_by_key
        )
        if not same_lease_lineage:
            continue
        matches.append(
            {
                "intent": intent,
                "started": started,
                "live_binding": live_binding,
            }
        )
    if not matches:
        raise RuntimeRefreshError(
            "runtime-approval-missing",
            "no active legacy runtime-refresh cutover satisfies the operator gate",
        )
    if len(matches) != 1:
        raise RuntimeRefreshError(
            "legacy-cutover-ambiguous",
            "more than one active legacy runtime-refresh cutover matches the target",
            details={"match_count": len(matches)},
        )
    match = matches[0]
    intent = match["intent"]
    started = match["started"]
    live_binding = match["live_binding"]
    return {
        "schema_version": SCHEMA_VERSION,
        "action_class": "runtime_mutation",
        "action_classes": ["runtime_mutation"],
        "required": True,
        "required_level": "legacy_runtime_operator_gate",
        "allowed": True,
        "reason": "approved by an active legacy refresh attempt and exact live leases",
        "expected_reference": intent["target_sha256"],
        "expected_task_id": live_binding["task_id"],
        "evidence": {
            "source": "legacy-runtime-refresh-cutover",
            "level": "legacy_runtime_operator_gate",
            "approved": True,
            "reviewer": intent["authorized_by"],
            "reference": intent["target_sha256"],
            "task_id": live_binding["task_id"],
            "scope": ["runtime_mutation"],
            "note": "one-time compatibility path for the pre-approval immutable runner",
        },
        "legacy_cutover": {
            "intent_sha256": intent["intent_sha256"],
            "start_sha256": started["start_sha256"],
            "lease_binding_sha256": live_binding["lease_binding_sha256"],
            "expected_source_commit": expected_source_commit,
        },
    }


def _git(source: Path, *arguments: str) -> str:
    argv = ["git", "-C", str(source), *arguments]
    return _require_command(_run(argv, timeout=120), argv)


def validate_source_checkout(source: Path, expected_commit: str, remote_url: str) -> dict[str, Any]:
    if source.is_symlink() or not source.is_dir():
        raise RuntimeRefreshError("source-invalid", f"source checkout is invalid: {source}")
    head = _git(source, "rev-parse", "HEAD")
    origin_main = _git(source, "rev-parse", "origin/main")
    status = _git(source, "status", "--porcelain=v1", "--untracked-files=normal")
    branch = _git(source, "branch", "--show-current")
    observed_remote = _git(source, "remote", "get-url", "origin")
    if head != expected_commit or origin_main != expected_commit:
        raise RuntimeRefreshError(
            "source-head-drift",
            "source HEAD or origin/main differs from intent",
            details={"head": head, "origin_main": origin_main, "expected": expected_commit},
        )
    if status:
        raise RuntimeRefreshError("source-dirty", "isolated source checkout is dirty")
    if branch:
        raise RuntimeRefreshError("source-not-detached", "isolated source checkout is not detached")
    if observed_remote != remote_url:
        raise RuntimeRefreshError(
            "source-remote-mismatch",
            "isolated source remote differs from intent",
            details={"expected": remote_url, "observed": observed_remote},
        )
    return {
        "root": str(source),
        "head": head,
        "origin_main": origin_main,
        "dirty": False,
        "detached": True,
        "remote_url": observed_remote,
    }


def prepare_source_checkout(
    *, remote_url: str, workspace: Path, expected_commit: str, workspaces_root: Path
) -> dict[str, Any]:
    resolved_root = workspaces_root.expanduser().resolve()
    resolved_workspace = workspace.expanduser().resolve()
    if not resolved_workspace.is_relative_to(resolved_root):
        raise RuntimeRefreshError(
            "workspace-outside-root", "workspace escaped the runtime-refresh root"
        )
    if os.path.lexists(resolved_workspace):
        raise RuntimeRefreshError("workspace-exists", "runtime-refresh workspace already exists")
    resolved_workspace.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    argv = [
        "git",
        "clone",
        "--no-checkout",
        "--single-branch",
        "--branch",
        "main",
        "--origin",
        "origin",
        "--",
        remote_url,
        str(resolved_workspace),
    ]
    _require_command(_run(argv, timeout=300), argv)
    origin_main = _git(resolved_workspace, "rev-parse", "origin/main")
    if origin_main != expected_commit:
        raise RuntimeRefreshError(
            "origin-main-drift",
            "origin/main changed after intent creation",
            details={"expected": expected_commit, "observed": origin_main},
        )
    argv = ["git", "-C", str(resolved_workspace), "checkout", "--detach", expected_commit]
    _require_command(_run(argv, timeout=120), argv)
    return validate_source_checkout(resolved_workspace, expected_commit, remote_url)


def run_installer(
    *,
    source: Path,
    prefix: Path,
    bin_dir: Path,
    user_unit_dir: Path,
    libexec_dir: Path,
    runtime_user_unit_dir: Path,
    approval_intent: Path,
    allowed_launcher_paths: Iterable[Path] = (),
    timeout: float = 300,
) -> dict[str, Any]:
    validate_scheduler_runtime_layout(prefix=prefix, bin_dir=bin_dir)
    validate_runtime_user_unit_dir(runtime_user_unit_dir)
    argv = [
        sys.executable,
        str(source / "ops/install-bureau-runtime.py"),
        "--source",
        str(source),
        "--prefix",
        str(prefix),
        "--bin-dir",
        str(bin_dir),
        "--user-unit-dir",
        str(user_unit_dir),
        "--libexec-dir",
        str(libexec_dir),
        "--runtime-user-unit-dir",
        str(runtime_user_unit_dir),
        "--approval-intent",
        str(approval_intent),
        "--replace-existing",
        "--enforce-launcher-allowlist",
        "--converge-user-systemd",
    ]
    for path in sorted({str(item) for item in allowed_launcher_paths}):
        argv.extend(["--allowed-launcher-path", path])
    result = _run(argv, cwd=source, timeout=timeout)
    if result.returncode:
        try:
            structured_error = json.loads(result.stderr.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError):
            structured_error = None
        if (
            isinstance(structured_error, dict)
            and structured_error.get("kind") == "bureau_runtime_install_error"
            and isinstance(structured_error.get("error"), dict)
        ):
            error = structured_error["error"]
            if isinstance(error.get("code"), str) and isinstance(error.get("message"), str):
                raise RuntimeRefreshError(
                    error["code"],
                    error["message"],
                    details=error.get("details")
                    if isinstance(error.get("details"), dict)
                    else {},
                )
        raise RuntimeRefreshError(
            "installer-returned-nonzero",
            "Bureau installer returned non-zero after effect start",
            details={
                "returncode": result.returncode,
                "stdout": result.stdout[-4000:],
                "stderr": result.stderr[-4000:],
            },
        )
    try:
        payload = json.loads(result.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        raise RuntimeRefreshError(
            "installer-receipt-invalid", "Bureau installer did not return a valid receipt"
        ) from exc
    if not isinstance(payload, dict):
        raise RuntimeRefreshError("installer-receipt-invalid", "installer receipt is not an object")
    return payload


def _extract_result(value: dict[str, Any]) -> dict[str, Any]:
    result = value.get("result")
    return result if isinstance(result, dict) else value


def _extract_runtime_identity(value: dict[str, Any]) -> dict[str, Any]:
    identity = value.get("runtime_identity")
    if not isinstance(identity, dict):
        raise RuntimeRefreshError(
            "readback-runtime-identity-invalid",
            "bureau runtime-identity response has no runtime_identity object",
        )
    return identity


def run_json_command(argv: list[str], *, timeout: float = 120) -> dict[str, Any]:
    output = _require_command(_run(argv, timeout=timeout), argv)
    try:
        value = json.loads(output)
    except json.JSONDecodeError as exc:
        raise RuntimeRefreshError("readback-json-invalid", f"invalid JSON from {argv[0]}") from exc
    if not isinstance(value, dict):
        raise RuntimeRefreshError("readback-json-invalid", f"JSON from {argv[0]} is not an object")
    return value


def readback_install(
    *, expected_commit: str, prefix: Path, bin_dir: Path, install_receipt: dict[str, Any]
) -> dict[str, Any]:
    manifest_path = prefix / "deployment-manifest.json"
    manifest, manifest_sha = load_manifest(manifest_path)
    if manifest["source_commit"] != expected_commit:
        raise RuntimeRefreshError("readback-source-mismatch", "deployed source differs from intent")
    if install_receipt.get("manifest_sha256") != manifest_sha:
        raise RuntimeRefreshError(
            "readback-manifest-mismatch", "installer receipt manifest hash mismatch"
        )
    scheduler_receipt = install_receipt.get("scheduler")
    if (
        not isinstance(scheduler_receipt, dict)
        or manifest.get("scheduler") != scheduler_receipt
    ):
        raise RuntimeRefreshError(
            "scheduler-manifest-receipt-mismatch",
            "scheduler deployment is missing, malformed, or differs between manifest "
            "and installer receipt",
        )
    bureau_launcher = bin_dir / "bureau"
    refresh_launcher = bin_dir / "bureau-runtime-refresh"
    status_capsule_launcher = bin_dir / "bureau-status-capsule"
    for path, receipt_field in (
        (bureau_launcher, "launcher_sha256"),
        (refresh_launcher, "runtime_refresh_launcher_sha256"),
        (status_capsule_launcher, "status_capsule_launcher_sha256"),
    ):
        if path.is_symlink() or not path.is_file():
            raise RuntimeRefreshError("readback-launcher-invalid", f"launcher is invalid: {path}")
        digest = sha256_bytes(path.read_bytes())
        if install_receipt.get(receipt_field) != digest:
            raise RuntimeRefreshError(
                "readback-launcher-mismatch",
                f"launcher hash mismatch: {path}",
                details={"expected": install_receipt.get(receipt_field), "observed": digest},
            )
    check = _extract_result(run_json_command([str(bureau_launcher), "--json", "check"]))
    identity = _extract_runtime_identity(
        run_json_command([str(bureau_launcher), "--json", "runtime-identity"])
    )
    if check.get("valid") is not True:
        raise RuntimeRefreshError(
            "readback-check-failed", "installed bureau --json check is not valid"
        )
    manifest_identity = (
        identity.get("manifest") if isinstance(identity.get("manifest"), dict) else {}
    )
    registry_identity = (
        manifest_identity.get("canonical_registry")
        if isinstance(manifest_identity.get("canonical_registry"), dict)
        else {}
    )
    if manifest_identity.get("valid") is not True or registry_identity.get("valid") is not True:
        raise RuntimeRefreshError(
            "readback-identity-invalid", "installed runtime identity is invalid"
        )
    if manifest_identity.get("source_commit") != expected_commit:
        raise RuntimeRefreshError(
            "readback-identity-source-mismatch", "runtime identity source differs"
        )
    if manifest_identity.get("observed_package_tree_sha256") != manifest.get("package_tree_sha256"):
        raise RuntimeRefreshError("readback-package-mismatch", "package tree readback mismatch")
    if registry_identity.get("observed_tree_sha256") != manifest.get(
        "canonical_registry_tree_sha256"
    ):
        raise RuntimeRefreshError(
            "readback-snapshot-mismatch", "Registry snapshot readback mismatch"
        )
    scheduler_readback = readback_user_scheduler(
        scheduler_receipt,
        expected_commit=expected_commit,
    )
    return {
        "manifest_path": str(manifest_path),
        "manifest_sha256": manifest_sha,
        "source_commit": expected_commit,
        "release_id": manifest.get("release_id"),
        "package_tree_sha256": manifest.get("package_tree_sha256"),
        "registry_snapshot_tree_sha256": manifest.get("canonical_registry_tree_sha256"),
        "bureau_launcher_sha256": sha256_bytes(bureau_launcher.read_bytes()),
        "runtime_refresh_launcher_sha256": sha256_bytes(refresh_launcher.read_bytes()),
        "status_capsule_launcher_sha256": sha256_bytes(status_capsule_launcher.read_bytes()),
        "check_valid": True,
        "runtime_identity_valid": True,
        "scheduler": scheduler_readback,
        "rollback": install_receipt.get("rollback"),
    }


def _historical_nonsymlink_path(path: Path, *, label: str) -> Path:
    """Normalize one absolute historical path while rejecting symlink components."""
    raw = path.expanduser()
    normalized = Path(os.path.abspath(raw))
    current = normalized
    while True:
        if current.is_symlink():
            raise RuntimeRefreshError(
                "historical-runtime-path-symlink",
                f"historical runtime {label} path may not contain a symlink",
                details={"path": str(current)},
            )
        if current == current.parent:
            break
        current = current.parent
    return normalized


def _historical_artifact_sha256(path: Path, *, label: str) -> str | None:
    """Hash one bounded regular historical artifact without following symlinks."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > MAX_HISTORICAL_RUNTIME_ARTIFACT_BYTES:
            raise RuntimeRefreshError(
                "historical-runtime-artifact-too-large",
                f"historical runtime {label} exceeds the bounded read limit",
                details={"path": str(path), "limit": MAX_HISTORICAL_RUNTIME_ARTIFACT_BYTES},
            )
        return sha256_bytes(path.read_bytes())
    except RuntimeRefreshError:
        raise
    except OSError as exc:
        raise RuntimeRefreshError(
            "historical-runtime-artifact-unreadable",
            f"cannot read historical runtime {label}",
            details={"path": str(path), "error": str(exc)},
        ) from exc


def _validate_historical_install_receipt(
    *, prefix: Path, install_receipt: dict[str, Any]
) -> dict[str, Any]:
    if (
        install_receipt.get("schema_version") != SCHEMA_VERSION
        or install_receipt.get("kind") != "bureau_runtime_install_receipt"
    ):
        raise RuntimeRefreshError(
            "historical-install-receipt-invalid",
            "historical runtime result has no supported installer receipt",
        )
    receipt_path_value = install_receipt.get("receipt_path")
    release_id = install_receipt.get("release_id")
    manifest_sha256 = install_receipt.get("manifest_sha256")
    if (
        not isinstance(receipt_path_value, str)
        or not isinstance(release_id, str)
        or not release_id
        or not isinstance(manifest_sha256, str)
        or not _is_sha256(manifest_sha256)
    ):
        raise RuntimeRefreshError(
            "historical-install-receipt-invalid",
            "historical installer receipt identity is incomplete",
        )
    receipts_root = _historical_nonsymlink_path(prefix / "receipts", label="receipt root")
    receipt_path = _historical_nonsymlink_path(
        Path(receipt_path_value), label="install receipt"
    )
    try:
        receipt_path.relative_to(receipts_root)
    except ValueError as exc:
        raise RuntimeRefreshError(
            "historical-install-receipt-path-invalid",
            "historical installer receipt escaped the runtime receipt root",
            details={"path": str(receipt_path), "root": str(receipts_root)},
        ) from exc
    expected_name = f"{release_id}-{manifest_sha256[:12]}.json"
    if receipt_path.name != expected_name:
        raise RuntimeRefreshError(
            "historical-install-receipt-path-invalid",
            "historical installer receipt filename does not match its bound identity",
            details={"expected": expected_name, "observed": receipt_path.name},
        )
    persisted = read_json(receipt_path)
    expected = dict(install_receipt)
    expected.pop("receipt_path", None)
    if persisted != expected or receipt_path.read_bytes() != canonical_bytes(persisted):
        raise RuntimeRefreshError(
            "historical-install-receipt-mismatch",
            "persisted installer receipt differs from the result-bound receipt",
            details={"path": str(receipt_path)},
        )
    return persisted


def _historical_runtime_snapshot(
    *, prefix: Path, bin_dir: Path, install_receipt: dict[str, Any]
) -> tuple[Path, tuple[Path, Path, Path]]:
    expected_manifest_sha256 = install_receipt.get("manifest_sha256")
    launcher_contract = (
        ("bureau", "launcher_sha256"),
        ("bureau-runtime-refresh", "runtime_refresh_launcher_sha256"),
        ("bureau-status-capsule", "status_capsule_launcher_sha256"),
    )
    if not isinstance(expected_manifest_sha256, str) or not _is_sha256(expected_manifest_sha256):
        raise RuntimeRefreshError(
            "historical-install-receipt-invalid",
            "historical installer receipt manifest digest is invalid",
        )
    for _, field in launcher_contract:
        value = install_receipt.get(field)
        if not isinstance(value, str) or not _is_sha256(value):
            raise RuntimeRefreshError(
                "historical-install-receipt-invalid",
                f"historical installer receipt {field} is invalid",
            )

    manifest_matches = 0

    def matches(
        manifest_path: Path, launcher_paths: tuple[Path, Path, Path]
    ) -> bool:
        nonlocal manifest_matches
        if (
            _historical_artifact_sha256(manifest_path, label="manifest")
            != expected_manifest_sha256
        ):
            return False
        manifest_matches += 1
        return all(
            _historical_artifact_sha256(path, label=name) == install_receipt[field]
            for (name, field), path in zip(launcher_contract, launcher_paths, strict=True)
        )

    current_manifest = prefix / "deployment-manifest.json"
    current_launchers = tuple(bin_dir / name for name, _ in launcher_contract)
    if matches(current_manifest, current_launchers):
        return current_manifest, current_launchers

    backups_root = prefix / "backups"
    backup_directories: list[Path] = []
    if backups_root.exists():
        if backups_root.is_symlink() or not backups_root.is_dir():
            raise RuntimeRefreshError(
                "historical-runtime-backup-root-invalid",
                "historical runtime backup root is not a regular directory",
                details={"path": str(backups_root)},
            )
        try:
            backup_directories = sorted(
                path
                for path in backups_root.iterdir()
                if path.is_dir() and not path.is_symlink()
            )
        except OSError as exc:
            raise RuntimeRefreshError(
                "historical-runtime-backup-root-unreadable",
                "historical runtime backup root cannot be listed",
                details={"path": str(backups_root), "error": str(exc)},
            ) from exc
        if len(backup_directories) > MAX_RUNTIME_BACKUP_ARTIFACT_DIRS:
            raise RuntimeRefreshError(
                "historical-runtime-backup-scan-too-large",
                "historical runtime backup scan exceeds the bounded limit",
                details={
                    "count": len(backup_directories),
                    "limit": MAX_RUNTIME_BACKUP_ARTIFACT_DIRS,
                },
            )
    for directory in backup_directories:
        manifest_path = directory / "deployment-manifest.json"
        launcher_paths = tuple(directory / name for name, _ in launcher_contract)
        if matches(manifest_path, launcher_paths):
            return manifest_path, launcher_paths
    if manifest_matches:
        raise RuntimeRefreshError(
            "historical-runtime-launcher-evidence-unavailable",
            "historical manifest exists but matching launcher evidence is unavailable",
            details={"manifest_sha256": expected_manifest_sha256},
        )
    raise RuntimeRefreshError(
        "historical-runtime-manifest-evidence-unavailable",
        "result-bound historical deployment manifest is unavailable",
        details={"manifest_sha256": expected_manifest_sha256},
    )


def _historical_package_tree_constants(
    release: Path,
) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """Parse package-tree constants from an immutable release without executing it."""
    module = release / "src/bureau/runtime_identity.py"
    try:
        if module.is_symlink() or not module.is_file():
            return None
        if module.stat().st_size > MAX_HISTORICAL_RUNTIME_ARTIFACT_BYTES:
            return None
        source = module.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(module))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return None

    values: dict[str, tuple[str, ...]] = {}
    required = {"MANAGED_PACKAGES", "SCHEDULER_NAMES"}
    for statement in tree.body:
        target: ast.expr | None = None
        value_node: ast.expr | None = None
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target = statement.targets[0]
            value_node = statement.value
        elif isinstance(statement, ast.AnnAssign):
            target = statement.target
            value_node = statement.value
        if not isinstance(target, ast.Name) or target.id not in required or value_node is None:
            continue
        if target.id in values:
            return None
        if not isinstance(value_node, ast.Tuple):
            return None
        value_items: list[str] = []
        for item in value_node.elts:
            if (
                not isinstance(item, ast.Constant)
                or not isinstance(item.value, str)
                or not item.value
            ):
                return None
            value_items.append(item.value)
        value = tuple(value_items)
        if not value or len(set(value)) != len(value):
            return None
        values[target.id] = value

    if set(values) != required:
        return None
    packages = values["MANAGED_PACKAGES"]
    scheduler_names = values["SCHEDULER_NAMES"]
    if "bureau" not in packages or not all(name.isidentifier() for name in packages):
        return None
    if not all(
        name not in {".", ".."}
        and len(name) <= 128
        and all(
            character.isascii() and (character.isalnum() or character in "-_.@")
            for character in name
        )
        for name in scheduler_names
    ):
        return None
    return packages, scheduler_names


def _historical_package_tree_sha256(release: Path) -> str | None:
    """Rebuild the legacy package-tree digest from release-bound data only."""
    constants = _historical_package_tree_constants(release)
    if constants is None:
        return None
    managed_packages, scheduler_names = constants
    pyproject = release / "pyproject.toml"
    packages = [release / "src" / name for name in managed_packages]
    schemas = release / "schemas"
    systemd = release / "ops/systemd"
    schema_paths = sorted(schemas.glob("*.json")) if schemas.is_dir() else []
    if (
        pyproject.is_symlink()
        or not pyproject.is_file()
        or schemas.is_symlink()
        or not schemas.is_dir()
        or not schema_paths
        or systemd.is_symlink()
        or not systemd.is_dir()
        or any(package.is_symlink() or not package.is_dir() for package in packages)
    ):
        return None
    paths = [
        pyproject,
        *schema_paths,
        *(path for package in packages for path in sorted(package.rglob("*.py"))),
        *(systemd / f"{name}.service" for name in scheduler_names),
        *(systemd / f"{name}.timer" for name in scheduler_names),
        *(systemd / "libexec" / name for name in scheduler_names),
    ]
    digest = hashlib.sha256()
    try:
        for path in paths:
            if path.is_symlink() or not path.is_file():
                return None
            relative = path.relative_to(release).as_posix().encode()
            content = path.read_bytes()
            digest.update(len(relative).to_bytes(4, "big"))
            digest.update(relative)
            digest.update(b"x" if path.stat().st_mode & 0o111 else b"-")
            digest.update(len(content).to_bytes(8, "big"))
            digest.update(content)
    except (OSError, ValueError):
        return None
    return digest.hexdigest()


def readback_historical_install(
    *, expected_commit: str, prefix: Path, bin_dir: Path, install_receipt: dict[str, Any]
) -> dict[str, Any]:
    """Authenticate one result-bound historical install without consulting the current pointer."""
    resolved_prefix = prefix.expanduser().resolve()
    resolved_bin_dir = bin_dir.expanduser().resolve()
    persisted_receipt = _validate_historical_install_receipt(
        prefix=resolved_prefix, install_receipt=install_receipt
    )
    expected_manifest_path = _historical_nonsymlink_path(
        resolved_prefix / "deployment-manifest.json", label="manifest pointer"
    )
    expected_launcher_paths = {
        "launcher_path": _historical_nonsymlink_path(
            resolved_bin_dir / "bureau", label="bureau launcher pointer"
        ),
        "runtime_refresh_launcher_path": _historical_nonsymlink_path(
            resolved_bin_dir / "bureau-runtime-refresh",
            label="runtime refresh launcher pointer",
        ),
        "status_capsule_launcher_path": _historical_nonsymlink_path(
            resolved_bin_dir / "bureau-status-capsule",
            label="status capsule launcher pointer",
        ),
    }
    persisted_manifest_path = _historical_nonsymlink_path(
        Path(str(persisted_receipt.get("manifest_path", ""))),
        label="receipt manifest pointer",
    )
    if persisted_manifest_path != expected_manifest_path:
        raise RuntimeRefreshError(
            "historical-install-receipt-path-invalid",
            "historical installer receipt manifest path differs from the intent prefix",
        )
    for field, expected_path in expected_launcher_paths.items():
        observed_path = _historical_nonsymlink_path(
            Path(str(persisted_receipt.get(field, ""))), label=f"receipt {field}"
        )
        if observed_path != expected_path:
            raise RuntimeRefreshError(
                "historical-install-receipt-path-invalid",
                f"historical installer receipt {field} differs from the intent bin directory",
            )

    archived_manifest_path, archived_launchers = _historical_runtime_snapshot(
        prefix=resolved_prefix,
        bin_dir=resolved_bin_dir,
        install_receipt=install_receipt,
    )
    manifest, manifest_sha256 = load_manifest(archived_manifest_path)
    if manifest_sha256 != install_receipt["manifest_sha256"]:
        raise RuntimeRefreshError(
            "historical-runtime-manifest-mismatch",
            "historical deployment manifest digest differs from installer receipt",
        )
    if manifest.get("source_commit") != expected_commit:
        raise RuntimeRefreshError(
            "historical-runtime-source-mismatch",
            "historical deployment manifest source differs from the authority intent",
        )
    receipt_manifest_bindings = (
        ("release_id", "release_id"),
        ("package_tree_sha256", "package_tree_sha256"),
        ("canonical_registry_root", "canonical_registry_root"),
        ("canonical_registry_tree_sha256", "canonical_registry_tree_sha256"),
        ("launcher_path", "launcher_path"),
        ("runtime_refresh_launcher_path", "runtime_refresh_launcher_path"),
        ("status_capsule_launcher_path", "status_capsule_launcher_path"),
        ("installed_at", "installed_at"),
        ("runtime_approval", "runtime_approval"),
        ("rollback", "rollback"),
        ("scheduler", "scheduler"),
    )
    for manifest_field, receipt_field in receipt_manifest_bindings:
        if manifest.get(manifest_field) != persisted_receipt.get(receipt_field):
            raise RuntimeRefreshError(
                "historical-runtime-manifest-receipt-mismatch",
                "historical deployment manifest differs from installer receipt",
                details={"field": manifest_field},
            )

    release_id = manifest.get("release_id")
    if not isinstance(release_id, str) or not release_id:
        raise RuntimeRefreshError(
            "historical-runtime-release-invalid", "historical release id is invalid"
        )
    expected_release = _historical_nonsymlink_path(
        resolved_prefix / "releases" / release_id, label="expected immutable release"
    )
    release = _historical_nonsymlink_path(
        Path(str(manifest.get("immutable_release_path", ""))),
        label="immutable release",
    )
    if release != expected_release or not release.is_dir():
        raise RuntimeRefreshError(
            "historical-runtime-release-invalid",
            "historical immutable release path is invalid",
            details={"expected": str(expected_release), "observed": str(release)},
        )
    observed_package_sha256 = _historical_package_tree_sha256(release)
    if observed_package_sha256 != manifest.get("package_tree_sha256"):
        raise RuntimeRefreshError(
            "historical-runtime-package-mismatch",
            "historical immutable package tree digest mismatch",
            details={
                "expected": manifest.get("package_tree_sha256"),
                "observed": observed_package_sha256,
            },
        )
    module = _historical_nonsymlink_path(
        Path(str(manifest.get("module_path", ""))), label="runtime module"
    )
    try:
        module.relative_to(release)
    except ValueError as exc:
        raise RuntimeRefreshError(
            "historical-runtime-module-invalid",
            "historical runtime module escaped the immutable release",
        ) from exc
    observed_module_sha256 = _historical_artifact_sha256(module, label="runtime module")
    if observed_module_sha256 != manifest.get("module_sha256"):
        raise RuntimeRefreshError(
            "historical-runtime-module-mismatch",
            "historical runtime module digest mismatch",
        )
    _historical_nonsymlink_path(
        Path(str(manifest.get("canonical_registry_root", ""))),
        label="canonical Registry root",
    )
    _historical_nonsymlink_path(
        Path(str(manifest.get("canonical_registry_inventory_path", ""))),
        label="canonical Registry inventory",
    )
    registry_identity = registry_snapshot.canonical_registry_identity(manifest)
    if registry_identity.get("valid") is not True:
        raise RuntimeRefreshError(
            "historical-runtime-registry-snapshot-invalid",
            "historical canonical Registry snapshot failed immutable readback",
            details={"reasons": registry_identity.get("reasons", [])},
        )
    if registry_identity.get("source_commit") != expected_commit:
        raise RuntimeRefreshError(
            "historical-runtime-registry-source-mismatch",
            "historical Registry snapshot source differs from the authority intent",
        )

    launcher_fields = (
        "launcher_sha256",
        "runtime_refresh_launcher_sha256",
        "status_capsule_launcher_sha256",
    )
    launcher_sha256s = tuple(
        _historical_artifact_sha256(path, label=field)
        for path, field in zip(archived_launchers, launcher_fields, strict=True)
    )
    if launcher_sha256s != tuple(install_receipt[field] for field in launcher_fields):
        raise RuntimeRefreshError(
            "historical-runtime-launcher-mismatch",
            "historical launcher snapshot differs from installer receipt",
        )
    return {
        "manifest_path": str(expected_manifest_path),
        "manifest_sha256": manifest_sha256,
        "source_commit": expected_commit,
        "release_id": release_id,
        "package_tree_sha256": manifest.get("package_tree_sha256"),
        "registry_snapshot_tree_sha256": manifest.get("canonical_registry_tree_sha256"),
        "bureau_launcher_sha256": launcher_sha256s[0],
        "runtime_refresh_launcher_sha256": launcher_sha256s[1],
        "status_capsule_launcher_sha256": launcher_sha256s[2],
        "check_valid": True,
        "runtime_identity_valid": True,
        "rollback": install_receipt.get("rollback"),
    }


def _write_attempt_result(path: Path, value: dict[str, Any]) -> dict[str, Any]:
    result = bind_digest(value, "result_sha256")
    create_only(path, canonical_bytes(result))
    return result


def validate_released_lease_binding(
    *,
    intent: dict[str, Any],
    result: dict[str, Any],
    resource_db: Path = DEFAULT_GRABOWSKI_RESOURCE_DB,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Prove that no result-bound Grabowski lease remains in the live store."""
    binding = result.get("lease_binding")
    if not isinstance(binding, dict):
        raise RuntimeRefreshError(
            "authority-closeout-lease-binding-invalid",
            "deployed result has no canonical lease binding",
        )
    binding_digest = binding.get("lease_binding_sha256")
    material = dict(binding)
    material.pop("lease_binding_sha256", None)
    if not _is_sha256(binding_digest) or sha256_bytes(canonical_bytes(material)) != binding_digest:
        raise RuntimeRefreshError(
            "authority-closeout-lease-binding-invalid",
            "deployed result lease binding digest is invalid",
        )
    keys = binding.get("resource_keys")
    required = intent.get("required_resource_keys")
    if (
        not isinstance(keys, list)
        or keys != required
        or keys != sorted(set(keys))
        or not all(isinstance(item, str) for item in keys)
    ):
        raise RuntimeRefreshError(
            "authority-closeout-lease-binding-invalid",
            "result leases do not match the exact intent resources",
        )
    path = _validate_resource_database_path(resource_db)
    if binding.get("resource_db") != str(path):
        raise RuntimeRefreshError(
            "authority-closeout-lease-store-mismatch",
            "live Grabowski store differs from the result-bound lease store",
        )
    placeholders = ",".join("?" for _ in keys)
    try:
        connection = sqlite3.connect(
            f"file:{path}?mode=ro", uri=True, timeout=5, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        metadata_rows = connection.execute(
            "SELECT key,value FROM metadata WHERE key IN ('schema_version',?) ORDER BY key",
            (GRABOWSKI_RESOURCE_LEASE_CONTRACT_METADATA_KEY,),
        ).fetchall()
        rows = connection.execute(
            f"SELECT resource_key,owner_id FROM leases "
            f"WHERE resource_key IN ({placeholders}) ORDER BY resource_key",
            keys,
        ).fetchall()
        connection.commit()
    except sqlite3.Error as exc:
        raise RuntimeRefreshError(
            "authority-closeout-lease-read-failed",
            "Grabowski lease-release readback failed",
            details={"error": str(exc)},
        ) from exc
    finally:
        if "connection" in locals():
            connection.close()
    metadata = {str(row["key"]): str(row["value"]) for row in metadata_rows}
    if (
        len(metadata_rows) != 2
        or metadata.get(GRABOWSKI_RESOURCE_LEASE_CONTRACT_METADATA_KEY)
        not in SUPPORTED_GRABOWSKI_RESOURCE_LEASE_CONTRACTS
    ):
        raise RuntimeRefreshError(
            "authority-closeout-lease-contract-invalid",
            "Grabowski lease store does not expose the supported release-readback contract",
            details={"metadata": metadata},
        )
    if metadata.get("schema_version") != binding.get("resource_db_schema_version") or metadata.get(
        GRABOWSKI_RESOURCE_LEASE_CONTRACT_METADATA_KEY
    ) != binding.get("resource_lease_contract_version"):
        raise RuntimeRefreshError(
            "authority-closeout-lease-contract-drift",
            "Grabowski lease store contract drifted after the runtime result",
            details={
                "expected_schema": binding.get("resource_db_schema_version"),
                "observed_schema": metadata.get("schema_version"),
                "expected_contract": binding.get("resource_lease_contract_version"),
                "observed_contract": metadata.get(GRABOWSKI_RESOURCE_LEASE_CONTRACT_METADATA_KEY),
            },
        )
    if rows:
        raise RuntimeRefreshError(
            "authority-closeout-leases-not-released",
            "result-bound Grabowski leases are still present",
            details={"leases": [dict(row) for row in rows]},
        )
    evidence = {
        "schema_version": 1,
        "kind": "bureau_runtime_refresh_lease_release_readback",
        "lease_binding_sha256": binding_digest,
        "resource_keys": keys,
        "resource_db": str(path),
        "resource_db_schema_version": metadata.get("schema_version"),
        "resource_lease_contract_version": metadata.get(
            GRABOWSKI_RESOURCE_LEASE_CONTRACT_METADATA_KEY
        ),
        "observed_at": isoformat(now or utc_now()),
        "released": True,
    }
    evidence["lease_release_sha256"] = sha256_bytes(canonical_bytes(evidence))
    return evidence


def _runtime_authority_acceptance_ids(spec: dict[str, Any]) -> list[str]:
    acceptance = spec.get("acceptance")
    if not isinstance(acceptance, list) or not acceptance:
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-contract-invalid",
            "runtime authority has no frozen acceptance contract",
        )
    criterion_ids: list[str] = []
    for criterion in acceptance:
        criterion_id = criterion.get("id") if isinstance(criterion, dict) else None
        if not isinstance(criterion_id, str) or not criterion_id or criterion_id in criterion_ids:
            raise RuntimeRefreshError(
                "authority-closeout-acceptance-contract-invalid",
                "runtime authority acceptance criterion identities are invalid",
            )
        criterion_ids.append(criterion_id)
    return criterion_ids



def _validated_protected_publication_adoption_contract(
    spec: dict[str, Any],
) -> dict[str, Any] | None:
    metadata = spec.get("metadata")
    value = (
        metadata.get("protected_publication_adoption")
        if isinstance(metadata, dict)
        else None
    )
    if value is None:
        return None
    fields = {
        "schema_version",
        "repository",
        "publication_pr",
        "publication_merge_commit",
        "required_checks",
    }
    required_checks = value.get("required_checks") if isinstance(value, dict) else None
    merge_commit = value.get("publication_merge_commit") if isinstance(value, dict) else None
    if (
        not isinstance(value, dict)
        or set(value) != fields
        or value.get("schema_version") != RUNTIME_AUTHORITY_SCHEMA_VERSION
        or value.get("repository") != DEFAULT_REPOSITORY
        or not isinstance(value.get("publication_pr"), int)
        or isinstance(value.get("publication_pr"), bool)
        or value["publication_pr"] < 1
        or not isinstance(merge_commit, str)
        or len(merge_commit) != 40
        or any(character not in "0123456789abcdef" for character in merge_commit)
        or required_checks != list(DEFAULT_AUTHORITY_ADOPTION_REQUIRED_CHECKS)
    ):
        raise RuntimeRefreshError(
            "authority-closeout-publication-adoption-contract-invalid",
            "protected publication/adoption evidence contract is invalid",
        )
    return json.loads(json.dumps(value))


def _validated_registry_resource_intake_contract(
    spec: dict[str, Any],
) -> dict[str, Any] | None:
    metadata = spec.get("metadata")
    value = (
        metadata.get("no_run_closeout_registry_resource_intake")
        if isinstance(metadata, dict)
        else None
    )
    if value is None:
        return None
    fields = {"schema_version", "candidate_id", "resource"}
    resource_fields = {"id", "type", "path", "github_slug", "grabowski_key"}
    resource = value.get("resource") if isinstance(value, dict) else None
    if (
        not isinstance(value, dict)
        or set(value) != fields
        or value.get("schema_version") != RUNTIME_AUTHORITY_SCHEMA_VERSION
        or not isinstance(value.get("candidate_id"), str)
        or not value["candidate_id"]
        or not isinstance(resource, dict)
        or set(resource) != resource_fields
        or not all(
            isinstance(resource.get(field), str) and resource[field]
            for field in resource_fields
        )
        or resource.get("type") != "git-repository"
        or not os.path.isabs(resource["path"])
        or resource.get("grabowski_key")
        != f"repo:{os.path.normpath(resource['path'])}"
    ):
        raise RuntimeRefreshError(
            "authority-closeout-registry-resource-intake-contract-invalid",
            "Registry resource/intake evidence contract is invalid",
        )
    return json.loads(json.dumps(value))


def _prove_protected_publication_adoption(
    *,
    store: Any,
    spec: dict[str, Any],
    approval_task_id: str,
    target_main_commit: str,
    github: Callable[[list[str]], Any] = gh_preflight_json,
) -> dict[str, Any]:
    contract = _validated_protected_publication_adoption_contract(spec)
    if contract is None:
        raise RuntimeRefreshError(
            "authority-closeout-protected-publication-adoption-unproven",
            "protected publication/adoption contract is missing",
        )
    repository = contract["repository"]
    publication_pr = contract["publication_pr"]
    publication_merge_commit = contract["publication_merge_commit"]
    required_checks = tuple(contract["required_checks"])
    relative = _runtime_authority_task_path(approval_task_id).as_posix()

    protection = github(["api", f"repos/{repository}/branches/main/protection"])
    required_status = (
        protection.get("required_status_checks") if isinstance(protection, dict) else None
    )
    contexts = required_status.get("contexts") if isinstance(required_status, dict) else None
    force_pushes = protection.get("allow_force_pushes") if isinstance(protection, dict) else None
    deletions = protection.get("allow_deletions") if isinstance(protection, dict) else None
    if (
        not isinstance(required_status, dict)
        or required_status.get("strict") is not True
        or not isinstance(contexts, list)
        or not set(required_checks).issubset(set(contexts))
        or not isinstance(force_pushes, dict)
        or force_pushes.get("enabled") is not False
        or not isinstance(deletions, dict)
        or deletions.get("enabled") is not False
    ):
        raise RuntimeRefreshError(
            "authority-closeout-protected-publication-adoption-unproven",
            "main protection no longer proves the protected publication contract",
        )

    detail = github(
        [
            "pr",
            "view",
            str(publication_pr),
            "--repo",
            repository,
            "--json",
            "number,state,isDraft,mergedAt,mergeCommit,baseRefName,statusCheckRollup,files",
        ]
    )
    merge = detail.get("mergeCommit") if isinstance(detail, dict) else None
    merge_oid = merge.get("oid") if isinstance(merge, dict) else None
    files = detail.get("files") if isinstance(detail, dict) else None
    file_paths = (
        [item.get("path") for item in files if isinstance(item, dict)]
        if isinstance(files, list)
        else []
    )
    if (
        not isinstance(detail, dict)
        or detail.get("number") != publication_pr
        or detail.get("state") != "MERGED"
        or detail.get("isDraft") is True
        or detail.get("baseRefName") != "main"
        or not detail.get("mergedAt")
        or merge_oid != publication_merge_commit
        or file_paths != [relative]
    ):
        raise RuntimeRefreshError(
            "authority-closeout-protected-publication-adoption-unproven",
            "historical publication PR is not the exact create-only protected authority merge",
        )
    check_summary = summarize_required_checks(detail.get("statusCheckRollup"), required_checks)
    bad_checks = [name for name, item in check_summary.items() if item["state"] != "success"]
    if bad_checks:
        raise RuntimeRefreshError(
            "authority-closeout-protected-publication-adoption-unproven",
            "historical publication PR required checks are not green",
            details={"checks": check_summary},
        )

    historical_file = github(
        [
            "api",
            f"repos/{repository}/contents/{relative}?ref={publication_merge_commit}",
        ]
    )
    encoded = historical_file.get("content") if isinstance(historical_file, dict) else None
    if (
        not isinstance(historical_file, dict)
        or historical_file.get("type") != "file"
        or historical_file.get("path") != relative
        or historical_file.get("encoding") != "base64"
        or not isinstance(encoded, str)
    ):
        raise RuntimeRefreshError(
            "authority-closeout-protected-publication-adoption-unproven",
            "historical publication TaskSpec blob is unavailable",
        )
    try:
        raw = base64.b64decode("".join(encoded.splitlines()), validate=True)
        historical_spec = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeRefreshError(
            "authority-closeout-protected-publication-adoption-unproven",
            "historical publication TaskSpec blob is invalid",
        ) from exc
    if not isinstance(historical_spec, dict) or historical_spec.get("id") != approval_task_id:
        raise RuntimeRefreshError(
            "authority-closeout-protected-publication-adoption-unproven",
            "historical publication TaskSpec identity is invalid",
        )
    historical_metadata = historical_spec.get("metadata")
    publication_path = (
        historical_metadata.get("publication_path")
        if isinstance(historical_metadata, dict)
        else None
    )
    if (
        not isinstance(publication_path, dict)
        or publication_path.get("kind") != "normal-protected-pull-request"
        or publication_path.get("state_store_transition")
        != "seed-missing-preserve-state-store"
        or publication_path.get("scope") != f"exactly {relative}"
    ):
        raise RuntimeRefreshError(
            "authority-closeout-protected-publication-adoption-unproven",
            "historical TaskSpec did not declare protected missing-only adoption",
        )

    _validate_protected_publication_adoption_bootstrap(
        historical_spec=historical_spec, publication_pr=publication_pr
    )

    from . import task_specs

    historical_spec_sha256 = task_specs.task_spec_digest(historical_spec)
    idempotency_key = f"legacy-seed-exact:{approval_task_id}:{historical_spec_sha256}"
    try:
        receipt = store.task_spec_mutation_receipt(idempotency_key)
    except (legacy.StateError, OSError, sqlite3.Error) as exc:
        raise RuntimeRefreshError(
            "authority-closeout-protected-publication-adoption-unproven",
            "cannot read the missing-only adoption mutation receipt",
            details={"error": str(exc)},
        ) from exc
    resulting = receipt.get("resulting_task_spec") if isinstance(receipt, dict) else None
    if (
        not isinstance(receipt, dict)
        or receipt.get("task_id") != approval_task_id
        or receipt.get("expected_revision") is not None
        or receipt.get("requested_sha256") != historical_spec_sha256
        or receipt.get("resulting_revision") != 1
        or not isinstance(resulting, dict)
        or resulting.get("revision") != 1
        or resulting.get("spec_sha256") != historical_spec_sha256
        or resulting.get("source") != "legacy-git-exact-seed"
        or resulting.get("spec") != historical_spec
    ):
        raise RuntimeRefreshError(
            "authority-closeout-protected-publication-adoption-unproven",
            "StateStore does not contain the exact missing-only adoption receipt",
        )

    if target_main_commit == publication_merge_commit:
        ancestry_ok = True
    else:
        compare = github(
            [
                "api",
                f"repos/{repository}/compare/{publication_merge_commit}...{target_main_commit}",
            ]
        )
        merge_base = compare.get("merge_base_commit") if isinstance(compare, dict) else None
        ancestry_ok = (
            isinstance(compare, dict)
            and compare.get("status") == "ahead"
            and compare.get("behind_by") == 0
            and isinstance(merge_base, dict)
            and merge_base.get("sha") == publication_merge_commit
        )
    if not ancestry_ok:
        raise RuntimeRefreshError(
            "authority-closeout-protected-publication-adoption-unproven",
            "publication merge is not an ancestor of the runtime target",
        )
    evidence = {
        "schema_version": 1,
        "kind": "bureau_runtime_refresh_protected_publication_adoption_evidence",
        "task_id": approval_task_id,
        "publication_pr": publication_pr,
        "publication_merge_commit": publication_merge_commit,
        "target_main_commit": target_main_commit,
        "task_path": relative,
        "task_file_sha256": sha256_bytes(raw),
        "task_spec_sha256": historical_spec_sha256,
        "adoption_idempotency_key": idempotency_key,
        "adoption_revision": 1,
    }
    return bind_digest(evidence, "evidence_sha256")


def _prove_registry_resource_intake(
    *,
    store: Any,
    spec: dict[str, Any],
    registry_root: Path,
) -> dict[str, Any]:
    contract = _validated_registry_resource_intake_contract(spec)
    if contract is None:
        raise RuntimeRefreshError(
            "authority-closeout-registry-resource-intake-unproven",
            "Registry resource/intake contract is missing",
        )
    raw_root = registry_root.expanduser()
    if raw_root.is_symlink() or not raw_root.is_dir():
        raise RuntimeRefreshError(
            "authority-closeout-registry-resource-intake-unproven",
            "result-bound canonical Registry root is not an immutable directory",
            details={"registry_root": str(raw_root)},
        )
    root = raw_root.resolve()
    try:
        registry = legacy.Registry.load(root)
    except (legacy.ValidationError, OSError) as exc:
        raise RuntimeRefreshError(
            "authority-closeout-registry-resource-intake-unproven",
            "result-bound canonical Registry cannot be loaded",
            details={"error": str(exc)},
        ) from exc
    expected = contract["resource"]
    resource = registry.resources.get(expected["id"])
    observed = (
        {
            "id": resource.id,
            "type": resource.type,
            "path": resource.path,
            "github_slug": resource.github_slug,
            "grabowski_key": resource.grabowski_key,
        }
        if resource is not None
        else None
    )
    if observed != expected:
        raise RuntimeRefreshError(
            "authority-closeout-registry-resource-intake-unproven",
            "result-bound canonical Registry lacks the exact required repository resource",
            details={"expected": expected, "observed": observed},
        )
    from . import operator_intake

    try:
        assessment = operator_intake._candidate_assess(
            registry,
            store,
            candidate_id=contract["candidate_id"],
        )
    except (operator_intake.OperatorIntakeError, legacy.StateError, OSError) as exc:
        raise RuntimeRefreshError(
            "authority-closeout-registry-resource-intake-unproven",
            "typed candidate-intake assessment failed against the result-bound Registry",
            details={"error": str(exc)},
        ) from exc
    target = assessment.get("target") if isinstance(assessment, dict) else None
    claims = target.get("claims") if isinstance(target, dict) else None
    expected_claims = [
        {"resource": expected["id"], "mode": "write", "isolation": "worktree"}
    ]
    if (
        not isinstance(assessment, dict)
        or assessment.get("kind") != "bureau_candidate_assessment"
        or assessment.get("status") != "assessed"
        or assessment.get("candidate_id") != contract["candidate_id"]
        or claims != expected_claims
        or "repo" in assessment.get("missing_fields", [])
    ):
        raise RuntimeRefreshError(
            "authority-closeout-registry-resource-intake-unproven",
            (
                "typed candidate intake does not bind the candidate to the installed "
                "repository resource"
            ),
        )
    evidence = {
        "schema_version": 1,
        "kind": "bureau_runtime_refresh_registry_resource_intake_evidence",
        "candidate_id": contract["candidate_id"],
        "resource": observed,
        "registry_root": str(root),
        "candidate_decision": assessment.get("decision"),
        "candidate_event_id": assessment.get("event_id"),
    }
    return bind_digest(evidence, "evidence_sha256")


def _validated_no_run_acceptance_contract(
    *, spec: dict[str, Any], authority: dict[str, Any]
) -> dict[str, Any]:
    criterion_ids = _runtime_authority_acceptance_ids(spec)
    value = authority.get("no_run_closeout_acceptance")
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "kind", "criteria"}
        or value.get("schema_version") != RUNTIME_AUTHORITY_SCHEMA_VERSION
        or value.get("kind") != RUNTIME_AUTHORITY_NO_RUN_ACCEPTANCE_KIND
        or not isinstance(value.get("criteria"), dict)
    ):
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-contract-missing",
            "no-run closeout requires an explicit criterion-specific acceptance contract",
        )
    criteria = value["criteria"]
    if set(criteria) != set(criterion_ids):
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-contract-incomplete",
            "no-run acceptance contract does not cover the frozen TaskSpec acceptance",
            details={
                "expected_criteria": sorted(criterion_ids),
                "observed_criteria": sorted(str(item) for item in criteria),
            },
        )
    normalized: dict[str, Any] = {}
    for criterion_id in criterion_ids:
        item = criteria[criterion_id]
        if (
            not isinstance(item, dict)
            or set(item) != {"verifier", "required_evidence"}
            or item.get("verifier") != RUNTIME_AUTHORITY_NO_RUN_ACCEPTANCE_VERIFIER
            or not isinstance(item.get("required_evidence"), list)
            or not item["required_evidence"]
            or any(not isinstance(entry, str) for entry in item["required_evidence"])
            or len(set(item["required_evidence"])) != len(item["required_evidence"])
            or set(item["required_evidence"]) - RUNTIME_AUTHORITY_NO_RUN_EVIDENCE_CLASSES
        ):
            raise RuntimeRefreshError(
                "authority-closeout-acceptance-contract-invalid",
                "no-run acceptance criterion verifier contract is invalid",
                details={"criterion_id": criterion_id},
            )
        normalized[criterion_id] = {
            "verifier": RUNTIME_AUTHORITY_NO_RUN_ACCEPTANCE_VERIFIER,
            "required_evidence": sorted(item["required_evidence"]),
        }
    source_precondition = _validated_runtime_source_precondition(
        authority.get("source_precondition")
    )
    if source_precondition is not None and not any(
        "source-precondition" in item["required_evidence"]
        for item in normalized.values()
    ):
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-contract-incomplete",
            "source-precondition authority has no criterion bound to source-precondition evidence",
        )
    required_evidence_classes = {
        evidence_class
        for item in normalized.values()
        for evidence_class in item["required_evidence"]
    }
    publication_adoption = _validated_protected_publication_adoption_contract(spec)
    registry_resource_intake = _validated_registry_resource_intake_contract(spec)
    if ("protected-publication-adoption" in required_evidence_classes) != (
        publication_adoption is not None
    ):
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-contract-invalid",
            (
                "protected-publication-adoption evidence and its typed contract must "
                "be declared together"
            ),
        )
    if ("registry-resource-intake" in required_evidence_classes) != (
        registry_resource_intake is not None
    ):
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-contract-invalid",
            "registry-resource-intake evidence and its typed contract must be declared together",
        )
    contract = {
        "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
        "kind": RUNTIME_AUTHORITY_NO_RUN_ACCEPTANCE_KIND,
        "criteria": normalized,
        "frozen_acceptance": json.loads(json.dumps(spec["acceptance"])),
        "source_precondition": source_precondition,
    }
    if publication_adoption is not None:
        contract["protected_publication_adoption"] = publication_adoption
    if registry_resource_intake is not None:
        contract["registry_resource_intake"] = registry_resource_intake
    return contract


def _validated_no_run_acceptance_evidence(value: Any) -> dict[str, Any]:
    fields = {
        "schema_version",
        "kind",
        "task_id",
        "task_spec_sha256",
        "contract_sha256",
        "criterion_ids",
        "available_evidence",
        "runtime_result_sha256",
        "readback_sha256",
        "lease_release_sha256",
        "effect_history_sha256",
        "state_store_root_sha256",
        "run_evidence_sha256",
        "evidence_sha256",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-evidence-invalid",
            "no-run acceptance evidence record is malformed",
        )
    digest_fields = {
        "task_spec_sha256",
        "contract_sha256",
        "runtime_result_sha256",
        "readback_sha256",
        "lease_release_sha256",
        "effect_history_sha256",
        "state_store_root_sha256",
        "run_evidence_sha256",
        "evidence_sha256",
    }
    criterion_ids = value.get("criterion_ids")
    available_evidence = value.get("available_evidence")
    if (
        value.get("schema_version") != RUNTIME_AUTHORITY_SCHEMA_VERSION
        or value.get("kind") != RUNTIME_AUTHORITY_NO_RUN_ACCEPTANCE_EVIDENCE_KIND
        or not isinstance(value.get("task_id"), str)
        or not value["task_id"]
        or any(not _is_sha256(value.get(field)) for field in digest_fields)
        or not isinstance(criterion_ids, list)
        or not criterion_ids
        or any(not isinstance(item, str) or not item for item in criterion_ids)
        or len(set(criterion_ids)) != len(criterion_ids)
        or criterion_ids != sorted(criterion_ids)
        or not isinstance(available_evidence, list)
        or any(not isinstance(item, str) for item in available_evidence)
        or len(set(available_evidence)) != len(available_evidence)
        or available_evidence != sorted(available_evidence)
        or set(available_evidence) - RUNTIME_AUTHORITY_NO_RUN_EVIDENCE_CLASSES
    ):
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-evidence-invalid",
            "no-run acceptance evidence values are invalid",
        )
    unsigned = {key: item for key, item in value.items() if key != "evidence_sha256"}
    if value["evidence_sha256"] != sha256_bytes(canonical_bytes(unsigned)):
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-evidence-invalid",
            "no-run acceptance evidence digest is invalid",
        )
    return dict(value)


def _build_no_run_acceptance_evidence(
    *,
    spec: dict[str, Any],
    authority: dict[str, Any],
    task_id: str,
    task_spec_sha256: str,
    available_evidence: set[str],
    runtime_result_sha256: str,
    readback_sha256: str,
    lease_release_sha256: str,
    effect_history: list[dict[str, Any]],
    state_store_health: dict[str, Any],
    terminal_run: dict[str, Any] | None,
) -> dict[str, Any]:
    contract = _validated_no_run_acceptance_contract(spec=spec, authority=authority)
    missing = {
        criterion_id: sorted(set(item["required_evidence"]) - available_evidence)
        for criterion_id, item in contract["criteria"].items()
        if set(item["required_evidence"]) - available_evidence
    }
    if missing:
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-incomplete",
            "no-run closeout lacks evidence required by frozen acceptance criteria",
            details={"missing": missing},
        )
    state_store_root_sha256 = state_store_health.get("authoritative_root_sha256")
    if not _is_sha256(state_store_root_sha256):
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-evidence-invalid",
            "StateStore health evidence has no authoritative root digest",
        )
    run_evidence = terminal_run or {"status": "no-run"}
    evidence = {
        "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
        "kind": RUNTIME_AUTHORITY_NO_RUN_ACCEPTANCE_EVIDENCE_KIND,
        "task_id": task_id,
        "task_spec_sha256": task_spec_sha256,
        "contract_sha256": sha256_bytes(canonical_bytes(contract)),
        "criterion_ids": sorted(contract["criteria"]),
        "available_evidence": sorted(available_evidence),
        "runtime_result_sha256": runtime_result_sha256,
        "readback_sha256": readback_sha256,
        "lease_release_sha256": lease_release_sha256,
        "effect_history_sha256": sha256_bytes(canonical_bytes(effect_history)),
        "state_store_root_sha256": state_store_root_sha256,
        "run_evidence_sha256": sha256_bytes(canonical_bytes(run_evidence)),
    }
    return bind_digest(evidence, "evidence_sha256")


def _historical_no_run_closeout_acceptance_evidence(
    *,
    store: Any,
    closeout: dict[str, Any],
) -> dict[str, Any]:
    idempotency_key = (
        f"runtime-refresh-no-run-closeout:{closeout['task_id']}:"
        f"{closeout['runtime_result_sha256']}"
    )
    try:
        receipt = store.task_spec_mutation_receipt(idempotency_key)
    except (legacy.StateError, OSError, sqlite3.Error) as exc:
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-history-invalid",
            "cannot authenticate the immutable no-run closeout mutation receipt",
            details={"error": str(exc)},
        ) from exc
    if receipt is None or receipt.get("task_id") != closeout["task_id"]:
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-history-invalid",
            "no-run closeout has no matching immutable mutation receipt",
            details={"idempotency_key": idempotency_key},
        )
    historical_task_spec = receipt.get("resulting_task_spec")
    if (
        not isinstance(historical_task_spec, dict)
        or historical_task_spec.get("revision") != receipt.get("resulting_revision")
        or historical_task_spec.get("spec_sha256") != receipt.get("requested_sha256")
        or historical_task_spec.get("source") != "runtime-refresh-no-run-closeout"
    ):
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-history-invalid",
            "no-run closeout mutation receipt does not authenticate its TaskSpec revision",
            details={"idempotency_key": idempotency_key},
        )
    historical_spec = historical_task_spec.get("spec")
    historical_metadata = (
        historical_spec.get("metadata") if isinstance(historical_spec, dict) else None
    )
    historical_closeout_value = (
        historical_metadata.get("runtime_closeout")
        if isinstance(historical_metadata, dict)
        else None
    )
    try:
        historical_closeout = _validated_runtime_closeout(historical_closeout_value)
    except RuntimeRefreshError as exc:
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-history-invalid",
            "receipt-bound no-run closeout revision contains invalid closeout evidence",
            details={
                "revision": historical_task_spec.get("revision"),
                "error": str(exc),
            },
        ) from exc
    stable_closeout = {
        key: value for key, value in closeout.items() if key != "acceptance_evidence"
    }
    historical_stable = {
        key: value
        for key, value in historical_closeout.items()
        if key != "acceptance_evidence"
    }
    if historical_stable != stable_closeout:
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-history-invalid",
            "no-run closeout no longer matches its receipt-bound immutable revision",
            details={"revision": historical_task_spec["revision"]},
        )
    historical_acceptance_evidence = historical_closeout.get("acceptance_evidence")
    if historical_acceptance_evidence is None:
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-history-invalid",
            "typed no-run acceptance evidence has no receipt-bound historical origin",
            details={"revision": historical_task_spec["revision"]},
        )
    return historical_acceptance_evidence


def _validate_no_run_acceptance_replay_binding(
    *,
    store: Any,
    current: dict[str, Any],
    spec: dict[str, Any],
    authority: dict[str, Any],
    closeout: dict[str, Any],
) -> None:
    if (_required_post_refresh_verifier_contract(spec)
            and closeout.get("live_verifier_evidence") is None):
        raise RuntimeRefreshError(
            "authority-closeout-live-verifier-evidence-missing",
            "opted-in live verifier closeout cannot replay without typed evidence",
        )
    acceptance_evidence = closeout.get("acceptance_evidence")
    if acceptance_evidence is None:
        try:
            bound_task_spec = store.task_spec_by_digest(
                closeout["task_id"], closeout["authority_spec_sha256"]
            )
        except (legacy.StateError, OSError, sqlite3.Error) as exc:
            raise RuntimeRefreshError(
                "authority-closeout-acceptance-task-spec-binding-invalid",
                "cannot classify an evidence-free closeout against its bound TaskSpec history",
                details={"error": str(exc)},
            ) from exc
        if bound_task_spec is None:
            raise RuntimeRefreshError(
                "authority-closeout-acceptance-task-spec-binding-invalid",
                "evidence-free closeout is not bound to a historical revision of this TaskSpec",
                details={
                    "task_id": closeout["task_id"],
                    "task_spec_sha256": closeout["authority_spec_sha256"],
                },
            )
        bound_spec = bound_task_spec.get("spec")
        if not isinstance(bound_spec, dict):
            raise RuntimeRefreshError(
                "authority-closeout-acceptance-task-spec-binding-invalid",
                "evidence-free closeout is bound to malformed TaskSpec history",
                details={"revision": bound_task_spec.get("revision")},
            )
        _, bound_authority = _runtime_authority_metadata(bound_spec)
        if bound_authority.get("no_run_closeout_acceptance") is not None:
            raise RuntimeRefreshError(
                "authority-closeout-acceptance-evidence-missing",
                "typed no-run closeout lost its criterion-specific acceptance evidence capsule",
                details={
                    "revision": bound_task_spec["revision"],
                    "task_spec_sha256": closeout["authority_spec_sha256"],
                },
            )
        closeout_material = json.loads(json.dumps(spec))
        authority_material = json.loads(json.dumps(bound_spec))
        for candidate in (closeout_material, authority_material):
            candidate.pop("state", None)
            metadata = candidate.get("metadata")
            if not isinstance(metadata, dict):
                continue
            metadata.pop("verification", None)
            metadata.pop("runtime_closeout", None)
            runtime_authority = metadata.get("runtime_refresh_authority")
            if isinstance(runtime_authority, dict):
                runtime_authority.pop("target_binding_receipt", None)
                runtime_authority.pop("consumption", None)
        if closeout_material != authority_material:
            raise RuntimeRefreshError(
                "authority-closeout-task-spec-drift",
                "evidence-free closeout changed task material after its bound authority revision",
                details={
                    "authority_revision": bound_task_spec["revision"],
                    "authority_spec_sha256": closeout["authority_spec_sha256"],
                },
            )
        return
    current_contract = _validated_no_run_acceptance_contract(
        spec=spec, authority=authority
    )
    expected_current_bindings = {
        "contract_sha256": sha256_bytes(canonical_bytes(current_contract)),
        "criterion_ids": sorted(current_contract["criteria"]),
    }
    current_mismatched = {
        key: {
            "current": expected,
            "acceptance_evidence": acceptance_evidence.get(key),
        }
        for key, expected in expected_current_bindings.items()
        if acceptance_evidence.get(key) != expected
    }
    if current_mismatched:
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-contract-drift",
            (
                "stored no-run acceptance evidence no longer matches "
                "the current frozen acceptance contract"
            ),
            details={
                "current_revision": current["revision"],
                "current_spec_sha256": current["spec_sha256"],
                "evidence_task_spec_sha256": acceptance_evidence["task_spec_sha256"],
                "mismatched": current_mismatched,
            },
        )
    available_evidence = set(acceptance_evidence["available_evidence"])
    missing_evidence = {
        criterion_id: sorted(
            set(item["required_evidence"]) - available_evidence
        )
        for criterion_id, item in current_contract["criteria"].items()
        if set(item["required_evidence"]) - available_evidence
    }
    if missing_evidence:
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-evidence-incomplete",
            "stored no-run acceptance evidence no longer covers every frozen criterion",
            details={"missing": missing_evidence},
        )
    try:
        historical_task_spec = store.task_spec_by_digest(
            closeout["task_id"], acceptance_evidence["task_spec_sha256"]
        )
    except (legacy.StateError, OSError, sqlite3.Error) as exc:
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-task-spec-binding-invalid",
            "cannot prove the no-run acceptance evidence against StateStore TaskSpec history",
            details={"error": str(exc)},
        ) from exc
    if historical_task_spec is None:
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-task-spec-binding-invalid",
            "no-run acceptance evidence is not bound to a historical revision of this TaskSpec",
            details={
                "task_id": closeout["task_id"],
                "task_spec_sha256": acceptance_evidence["task_spec_sha256"],
            },
        )
    try:
        historical_spec = historical_task_spec["spec"]
        _, historical_authority = _runtime_authority_metadata(historical_spec)
        historical_contract = _validated_no_run_acceptance_contract(
            spec=historical_spec, authority=historical_authority
        )
    except RuntimeRefreshError as exc:
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-task-spec-binding-invalid",
            "historical TaskSpec acceptance evidence binding is invalid",
            details={
                "revision": historical_task_spec["revision"],
                "task_spec_sha256": acceptance_evidence["task_spec_sha256"],
                "error": str(exc),
            },
        ) from exc
    expected_historical_bindings = {
        "contract_sha256": sha256_bytes(canonical_bytes(historical_contract)),
        "criterion_ids": sorted(historical_contract["criteria"]),
    }
    historical_mismatched = {
        key: {
            "historical": expected,
            "acceptance_evidence": acceptance_evidence.get(key),
        }
        for key, expected in expected_historical_bindings.items()
        if acceptance_evidence.get(key) != expected
    }
    if historical_mismatched:
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-task-spec-binding-invalid",
            "no-run acceptance evidence does not match its bound historical TaskSpec contract",
            details={
                "revision": historical_task_spec["revision"],
                "mismatched": historical_mismatched,
            },
        )

    historical_acceptance_evidence = _historical_no_run_closeout_acceptance_evidence(
        store=store,
        closeout=closeout,
    )
    history_mismatched = {
        key: {
            "historical": historical_acceptance_evidence.get(key),
            "acceptance_evidence": acceptance_evidence.get(key),
        }
        for key in sorted(
            set(historical_acceptance_evidence) | set(acceptance_evidence)
        )
        if historical_acceptance_evidence.get(key) != acceptance_evidence.get(key)
    }
    if history_mismatched:
        raise RuntimeRefreshError(
            "authority-closeout-acceptance-evidence-history-drift",
            (
                "stored no-run acceptance evidence no longer matches its immutable "
                "closeout revision"
            ),
            details={"mismatched": history_mismatched},
        )



POST_REFRESH_LIVE_VERIFIER_CONTRACT = {
    "schema_version": 1,
    "kind": "bureau_runtime_refresh_live_verifier_closeout",
    "service": "bureau-verifier-control.service",
    "require_post_install_execution": True,
}


def _required_post_refresh_verifier_contract(spec: dict[str, Any]) -> bool:
    """Opt-in proof contract: old bootstrap runtimes may read the planned TaskSpec."""
    metadata = spec.get("metadata")
    raw = metadata.get("post_refresh_live_verifier") if isinstance(metadata, dict) else None
    if raw is None:
        return False
    if raw != POST_REFRESH_LIVE_VERIFIER_CONTRACT:
        raise RuntimeRefreshError(
            "authority-closeout-live-verifier-contract-invalid",
            "post-refresh verifier contract is not the supported exact service proof",
        )
    return True


def _live_verifier_closeout_evidence(
    *,
    intent: dict[str, Any],
    result: dict[str, Any],
    live_readback: Callable[..., dict[str, Any]] = readback_install,
    status_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    latest_path: Path | None = None,
    observed_unix: float | None = None,
    observed_monotonic_usec: int | None = None,
) -> dict[str, Any]:
    """Prove current target installation AND one real post-install verifier unit run.

    This runs before the terminal StateStore CAS. Historical install backups alone
    cannot satisfy the opted-in verifier criterion.
    """
    install_receipt = result.get("install_receipt")
    persisted_readback = result.get("readback")
    if (
        result.get("status") != "deployed"
        or result.get("effect_started") is not True
        or not isinstance(install_receipt, dict)
        or not isinstance(persisted_readback, dict)
    ):
        raise RuntimeRefreshError(
            "authority-closeout-live-verifier-result-required",
            "live verifier closeout requires a real deployed runtime result",
        )
    installed_at = parse_time(str(install_receipt.get("installed_at", "")))
    prefix = Path(intent["prefix"]).expanduser().resolve()
    bin_dir = Path(intent["bin_dir"]).expanduser().resolve()
    current_readback = live_readback(
        expected_commit=intent["main_commit"],
        prefix=prefix,
        bin_dir=bin_dir,
        install_receipt=install_receipt,
    )
    if not _install_closeout_readbacks_match(
        persisted_readback, current_readback, install_receipt
    ):
        raise RuntimeRefreshError(
            "authority-closeout-live-runtime-drift",
            "current installation, Registry or scheduler differs from the target result",
        )

    receipt_path = latest_path or Path(
        "~/.local/state/bureau-verifier/latest.json"
    ).expanduser()
    if receipt_path.is_symlink() or not receipt_path.is_file():
        raise RuntimeRefreshError(
            "authority-closeout-live-verifier-missing",
            "a real current verifier receipt is required",
        )
    try:
        latest_bytes = receipt_path.read_bytes()
        receipt = json.loads(latest_bytes)
    except (OSError, ValueError) as exc:
        raise RuntimeRefreshError(
            "authority-closeout-live-verifier-invalid",
            "live verifier receipt is unreadable or malformed",
        ) from exc
    from bureau_cycle.cycle_contract import validate_receipt

    validation_errors = validate_receipt(receipt, expected_stage="verifier")
    if validation_errors:
        raise RuntimeRefreshError(
            "authority-closeout-live-verifier-invalid",
            "the verifier receipt failed its native typed contract",
            details={"errors": validation_errors[:8]},
        )
    launch_identity = receipt.get("runtime_launch_identity")
    if (
        not isinstance(launch_identity, dict)
        or launch_identity != {
            "schema_version": 1,
            "kind": "bureau_runtime_launch_identity_at_verifier_entry",
            "source_commit": intent["main_commit"],
            "manifest_sha256": install_receipt["manifest_sha256"],
        }
    ):
        raise RuntimeRefreshError(
            "authority-closeout-live-verifier-source-unbound",
            "verifier invocation was not launched from the installed target source",
        )
    run_path = Path(str(receipt.get("receipt_path", "")))
    if (
        run_path.parent != receipt_path.parent / "runs"
        or run_path.is_symlink()
        or not run_path.is_file()
        or run_path.read_bytes() != latest_bytes
    ):
        raise RuntimeRefreshError(
            "authority-closeout-live-verifier-run-unbound",
            "latest verifier receipt is not identical to its durable run artifact",
        )
    started_at = parse_time(receipt["started_at"])
    finished_at = parse_time(receipt["finished_at"])
    if (
        started_at < installed_at
        or finished_at < started_at
        or receipt.get("result") not in ("completed", "partial")
        or receipt.get("critical") is True
        or (
            isinstance(receipt.get("circuit_breaker"), dict)
            and receipt["circuit_breaker"].get("active") is True
        )
    ):
        raise RuntimeRefreshError(
            "authority-closeout-live-verifier-unhealthy",
            "the verifier has no noncritical, terminal execution after target installation",
        )

    argv = [
        "systemctl", "--user", "show", "bureau-verifier-control.service",
        "--no-pager", "--property=LoadState", "--property=ActiveState",
        "--property=Result", "--property=ExecMainCode",
        "--property=ExecMainStatus", "--property=ExecMainStartTimestampMonotonic",
    ]
    process = (status_runner or (lambda command: _run(command, timeout=30)))(argv)
    if process.returncode != 0:
        raise RuntimeRefreshError(
            "authority-closeout-live-verifier-systemd-failed",
            "current user systemd verifier state is unavailable",
        )
    props = dict(
        line.split("=", 1)
        for line in process.stdout.splitlines()
        if "=" in line
    )
    if any(props.get(key) != value for key, value in {
        "LoadState": "loaded",
        "ActiveState": "inactive",
        "Result": "success",
        "ExecMainCode": "1",
        "ExecMainStatus": "0",
    }.items()):
        raise RuntimeRefreshError(
            "authority-closeout-live-verifier-systemd-unhealthy",
            "the verifier service did not exit successfully from a loaded unit",
            details={"service_state": props},
        )
    try:
        start_monotonic_usec = int(props["ExecMainStartTimestampMonotonic"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeRefreshError(
            "authority-closeout-live-verifier-systemd-time-invalid",
            "verifier service has no reliable execution start timestamp",
        ) from exc
    monotonic_usec = (
        time.monotonic_ns() // 1000
        if observed_monotonic_usec is None
        else observed_monotonic_usec
    )
    unix_now = time.time() if observed_unix is None else observed_unix
    if not 0 < start_monotonic_usec <= monotonic_usec:
        raise RuntimeRefreshError(
            "authority-closeout-live-verifier-systemd-time-invalid",
            "systemd verifier start is not in the current boot",
        )
    service_started_unix = unix_now - (
        monotonic_usec - start_monotonic_usec
    ) / 1_000_000
    if (
        service_started_unix < installed_at.timestamp() - 2
        or abs(service_started_unix - started_at.timestamp()) > 120
    ):
        raise RuntimeRefreshError(
            "authority-closeout-live-verifier-systemd-stale",
            "successful systemd execution does not match the post-install verifier receipt",
        )
    evidence = {
        "schema_version": 1,
        "kind": "bureau_runtime_refresh_live_verifier_closeout_evidence",
        "source_commit": intent["main_commit"],
        "manifest_sha256": install_receipt["manifest_sha256"],
        "verifier_run_id": receipt["run_id"],
        "verifier_result": receipt["result"],
        "verifier_degraded": receipt["degraded"],
        "verifier_started_at": receipt["started_at"],
        "verifier_finished_at": receipt["finished_at"],
        "verifier_receipt_sha256": sha256_bytes(latest_bytes),
        "service_unit": "bureau-verifier-control.service",
        "service_start_monotonic_usec": start_monotonic_usec,
        "observed_at": isoformat(utc_now()),
    }
    return bind_digest(evidence, "evidence_sha256")


def _validate_live_verifier_closeout_evidence(
    evidence: Any, *, source_commit: str, manifest_sha256: str
) -> None:
    fields = {
        "schema_version", "kind", "source_commit", "manifest_sha256",
        "verifier_run_id", "verifier_result", "verifier_degraded",
        "verifier_started_at", "verifier_finished_at", "verifier_receipt_sha256",
        "service_unit", "service_start_monotonic_usec", "observed_at",
        "evidence_sha256",
    }
    if (
        not isinstance(evidence, dict)
        or set(evidence) != fields
        or evidence.get("schema_version") != 1
        or evidence.get("kind") != "bureau_runtime_refresh_live_verifier_closeout_evidence"
        or evidence.get("source_commit") != source_commit
        or evidence.get("manifest_sha256") != manifest_sha256
        or not _is_sha256(evidence.get("verifier_receipt_sha256"))
        or not isinstance(evidence.get("verifier_run_id"), str)
        or not evidence["verifier_run_id"]
        or evidence.get("verifier_result") not in ("completed", "partial")
        or not isinstance(evidence.get("verifier_degraded"), bool)
        or evidence.get("service_unit") != "bureau-verifier-control.service"
        or not isinstance(evidence.get("service_start_monotonic_usec"), int)
        or evidence["service_start_monotonic_usec"] <= 0
    ):
        raise RuntimeRefreshError(
            "authority-closeout-live-verifier-evidence-invalid",
            "recorded live verifier closeout evidence has an invalid typed binding",
        )
    for name in ("verifier_started_at", "verifier_finished_at", "observed_at"):
        parse_time(evidence[name])
    verify_digest(evidence, "evidence_sha256")



def _validated_runtime_closeout(value: Any) -> dict[str, Any]:
    fields = {
        "schema_version",
        "kind",
        "status",
        "task_id",
        "authority_revision",
        "authority_spec_sha256",
        "target_sha256",
        "intent_sha256",
        "runtime_result_sha256",
        "source_commit",
        "manifest_sha256",
        "readback_sha256",
        "lease_binding_sha256",
        "lease_release_sha256",
        "closed_at",
        "does_not_establish",
    }
    if (
        not isinstance(value, dict)
        or not fields <= set(value)
        or set(value) - fields - {"acceptance_evidence", "live_verifier_evidence"}
    ):
        raise RuntimeRefreshError(
            "authority-closeout-record-invalid",
            "runtime authority closeout record is malformed",
        )
    digests = (
        "authority_spec_sha256",
        "target_sha256",
        "intent_sha256",
        "runtime_result_sha256",
        "manifest_sha256",
        "readback_sha256",
        "lease_binding_sha256",
        "lease_release_sha256",
    )
    if (
        value.get("schema_version") != RUNTIME_AUTHORITY_SCHEMA_VERSION
        or value.get("kind") != RUNTIME_AUTHORITY_CLOSEOUT_KIND
        or value.get("status") != "verified"
        or not isinstance(value.get("task_id"), str)
        or not isinstance(value.get("authority_revision"), int)
        or isinstance(value.get("authority_revision"), bool)
        or value["authority_revision"] < 1
        or any(not _is_sha256(value.get(field)) for field in digests)
        or not isinstance(value.get("source_commit"), str)
        or len(value["source_commit"]) != 40
        or not isinstance(value.get("closed_at"), str)
        or not isinstance(value.get("does_not_establish"), list)
        or not all(isinstance(item, str) for item in value["does_not_establish"])
    ):
        raise RuntimeRefreshError(
            "authority-closeout-record-invalid",
            "runtime authority closeout record values are invalid",
        )
    parse_time(value["closed_at"])
    if "live_verifier_evidence" in value:
        _validate_live_verifier_closeout_evidence(
            value["live_verifier_evidence"],
            source_commit=value["source_commit"],
            manifest_sha256=value["manifest_sha256"],
        )
    if "acceptance_evidence" in value:
        acceptance_evidence = _validated_no_run_acceptance_evidence(
            value["acceptance_evidence"]
        )
        expected_acceptance_bindings = {
            "task_id": value["task_id"],
            "runtime_result_sha256": value["runtime_result_sha256"],
            "readback_sha256": value["readback_sha256"],
            "lease_release_sha256": value["lease_release_sha256"],
        }
        mismatched_acceptance_bindings = {
            key: {
                "closeout": expected,
                "acceptance_evidence": acceptance_evidence.get(key),
            }
            for key, expected in expected_acceptance_bindings.items()
            if acceptance_evidence.get(key) != expected
        }
        if mismatched_acceptance_bindings:
            raise RuntimeRefreshError(
                "authority-closeout-acceptance-evidence-binding-invalid",
                "no-run acceptance evidence does not match its enclosing runtime closeout",
                details={"mismatched": mismatched_acceptance_bindings},
            )
    return dict(value)


def _runtime_incident_provenance_receipts(
    authority: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    consumption_value = authority.get("consumption")
    consumption = (
        _validated_authority_consumption(consumption_value)
        if consumption_value is not None
        else None
    )
    binding_value = authority.get("target_binding_receipt")
    binding = (
        _validated_authority_target_binding(binding_value)
        if binding_value is not None
        else None
    )
    receipts = {
        "consumption": consumption,
        "target_binding_receipt": binding,
    }
    return receipts, sha256_bytes(canonical_bytes(receipts))


def _validated_runtime_incident_closeout(value: Any) -> dict[str, Any]:
    fields = {
        "schema_version",
        "kind",
        "status",
        "task_id",
        "authority_revision",
        "authority_spec_sha256",
        "target_sha256",
        "intent_sha256",
        "runtime_result_sha256",
        "source_commit",
        "manifest_sha256",
        "readback_sha256",
        "lease_binding_sha256",
        "lease_release_sha256",
        "provenance_receipts_sha256",
        "effect_history_sha256",
        "effect_count",
        "conflicting_effect_count",
        "closed_at",
        "does_not_establish",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise RuntimeRefreshError(
            "authority-incident-closeout-record-invalid",
            "runtime authority incident closeout record is malformed",
        )
    digest_fields = {
        "authority_spec_sha256",
        "target_sha256",
        "intent_sha256",
        "runtime_result_sha256",
        "manifest_sha256",
        "readback_sha256",
        "lease_binding_sha256",
        "lease_release_sha256",
        "provenance_receipts_sha256",
        "effect_history_sha256",
    }
    if (
        value.get("schema_version") != RUNTIME_AUTHORITY_SCHEMA_VERSION
        or value.get("kind") != RUNTIME_AUTHORITY_INCIDENT_CLOSEOUT_KIND
        or value.get("status") != "superseded"
        or not isinstance(value.get("task_id"), str)
        or not value["task_id"]
        or not isinstance(value.get("authority_revision"), int)
        or isinstance(value.get("authority_revision"), bool)
        or value["authority_revision"] < 1
        or any(not _is_sha256(value.get(field)) for field in digest_fields)
        or not isinstance(value.get("source_commit"), str)
        or len(value["source_commit"]) != 40
        or not isinstance(value.get("effect_count"), int)
        or isinstance(value.get("effect_count"), bool)
        or value["effect_count"] < 2
        or not isinstance(value.get("conflicting_effect_count"), int)
        or isinstance(value.get("conflicting_effect_count"), bool)
        or value["conflicting_effect_count"] < 1
        or value["conflicting_effect_count"] >= value["effect_count"]
        or not isinstance(value.get("closed_at"), str)
        or not isinstance(value.get("does_not_establish"), list)
        or not all(isinstance(item, str) for item in value["does_not_establish"])
    ):
        raise RuntimeRefreshError(
            "authority-incident-closeout-record-invalid",
            "runtime authority incident closeout record values are invalid",
        )
    parse_time(value["closed_at"])
    return dict(value)


def _validate_state_store_health(store: Any) -> dict[str, Any]:
    try:
        integrity = store.integrity()
        replay = store.replay_projection()
    except (legacy.StateError, OSError, sqlite3.Error) as exc:
        raise RuntimeRefreshError(
            "authority-closeout-state-store-invalid",
            "authoritative StateStore integrity/readback failed",
            details={"error": str(exc)},
        ) from exc
    if (
        integrity.get("integrity") != "ok"
        or integrity.get("foreign_key_errors")
        or replay.get("matches_current") is not True
    ):
        raise RuntimeRefreshError(
            "authority-closeout-state-store-invalid",
            "authoritative StateStore integrity or event replay is invalid",
            details={"integrity": integrity, "replay": replay},
        )
    return {
        "integrity": integrity,
        "authoritative_root_sha256": replay.get("authoritative_root_sha256"),
    }


def _runtime_authority_effect_history(
    state_root: Path, approval_task_id: str
) -> list[dict[str, Any]]:
    """Return bounded, digest-verified effects attributed to one approval TaskSpec."""
    intents_root = state_root / "intents"
    if not intents_root.exists():
        return []
    if intents_root.is_symlink() or not intents_root.is_dir():
        raise RuntimeRefreshError(
            "authority-history-root-invalid",
            "runtime-refresh intent history root is not a regular directory",
        )
    try:
        entries = sorted(intents_root.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        raise RuntimeRefreshError(
            "authority-history-read-failed",
            "runtime-refresh intent history cannot be listed",
            details={"error": str(exc)},
        ) from exc
    if len(entries) > MAX_RUNTIME_AUTHORITY_HISTORY_INTENTS:
        raise RuntimeRefreshError(
            "authority-history-too-large",
            "runtime-refresh intent history exceeds the bounded closeout scan",
            details={
                "limit": MAX_RUNTIME_AUTHORITY_HISTORY_INTENTS,
                "observed": len(entries),
            },
        )
    effects: list[dict[str, Any]] = []
    for path in entries:
        if path.suffix != ".json":
            continue
        intent = read_json(path)
        verify_digest(intent, "intent_sha256")
        intent_sha256 = intent.get("intent_sha256")
        if path.name != f"{intent_sha256}.json":
            raise RuntimeRefreshError(
                "authority-history-intent-path-mismatch",
                "persisted runtime-refresh intent filename differs from its digest",
                details={"path": str(path)},
            )
        if intent.get("approval_task_id") != approval_task_id:
            continue
        target_sha256 = intent.get("target_sha256")
        if not _is_sha256(target_sha256):
            raise RuntimeRefreshError(
                "authority-history-intent-invalid",
                "runtime-refresh authority history contains an invalid target digest",
                details={"intent_sha256": intent_sha256},
            )
        result_path = state_root / "attempts" / target_sha256 / "result.json"
        if not result_path.exists():
            continue
        raw_result = read_json(result_path)
        # Multiple intents for one target intentionally share one attempt ledger.
        # Attribute the effect only to the intent that actually produced the result.
        if raw_result.get("intent_sha256") != intent_sha256:
            continue
        result = _validate_result_for_intent(raw_result, intent)
        if result.get("effect_started") is not True:
            continue
        effects.append(
            {
                "intent_sha256": intent_sha256,
                "target_sha256": target_sha256,
                "result_sha256": result["result_sha256"],
                "status": result.get("status"),
                "main_commit": intent.get("main_commit"),
            }
        )
    return effects



def _validated_unused_runtime_authority_closeout(value: Any) -> dict[str, Any]:
    fields = {
        "schema_version",
        "kind",
        "status",
        "task_id",
        "authority_revision",
        "authority_spec_sha256",
        "target_sha256",
        "intended_main_commit",
        "unused_intent_history_sha256",
        "unused_intent_sha256s",
        "selected_unused_intent_sha256",
        "fulfilled_by_task_id",
        "fulfilled_by_authority_revision",
        "fulfilled_by_authority_spec_sha256",
        "fulfilled_by_intent_sha256",
        "fulfilled_by_result_sha256",
        "fulfilled_by_consumption_sha256",
        "fulfilled_by_readback_sha256",
        "historical_manifest_sha256",
        "current_runtime_source_commit",
        "current_runtime_manifest_sha256",
        "current_registry_tree_sha256",
        "closed_at",
        "does_not_establish",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise RuntimeRefreshError(
            "authority-unused-closeout-record-invalid",
            "unused runtime authority closeout record is malformed",
        )
    digest_fields = {
        "authority_spec_sha256",
        "target_sha256",
        "unused_intent_history_sha256",
        "selected_unused_intent_sha256",
        "fulfilled_by_authority_spec_sha256",
        "fulfilled_by_intent_sha256",
        "fulfilled_by_result_sha256",
        "fulfilled_by_consumption_sha256",
        "fulfilled_by_readback_sha256",
        "historical_manifest_sha256",
        "current_runtime_manifest_sha256",
        "current_registry_tree_sha256",
    }
    commit_fields = {"intended_main_commit", "current_runtime_source_commit"}
    intent_sha256s = value.get("unused_intent_sha256s")
    if (
        value.get("schema_version") != RUNTIME_AUTHORITY_SCHEMA_VERSION
        or value.get("kind") != RUNTIME_AUTHORITY_UNUSED_CLOSEOUT_KIND
        or value.get("status") != "superseded"
        or not isinstance(value.get("task_id"), str)
        or not value["task_id"]
        or not isinstance(value.get("fulfilled_by_task_id"), str)
        or not value["fulfilled_by_task_id"]
        or value["fulfilled_by_task_id"] == value["task_id"]
        or not isinstance(value.get("authority_revision"), int)
        or isinstance(value.get("authority_revision"), bool)
        or value["authority_revision"] < 1
        or not isinstance(value.get("fulfilled_by_authority_revision"), int)
        or isinstance(value.get("fulfilled_by_authority_revision"), bool)
        or value["fulfilled_by_authority_revision"] < 1
        or any(not _is_sha256(value.get(field)) for field in digest_fields)
        or any(
            not isinstance(value.get(field), str)
            or len(value[field]) != 40
            or any(character not in "0123456789abcdef" for character in value[field])
            for field in commit_fields
        )
        or not isinstance(intent_sha256s, list)
        or not intent_sha256s
        or intent_sha256s != sorted(set(intent_sha256s))
        or any(not _is_sha256(item) for item in intent_sha256s)
        or not isinstance(value.get("closed_at"), str)
        or not isinstance(value.get("does_not_establish"), list)
        or not all(isinstance(item, str) and item for item in value["does_not_establish"])
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-record-invalid",
            "unused runtime authority closeout record values are invalid",
        )
    parse_time(value["closed_at"])
    return dict(value)


def _unused_runtime_authority_history(
    state_root: Path,
    approval_task_id: str,
    *,
    expected_revision: int,
    expected_spec_sha256: str,
    now: datetime,
) -> dict[str, Any]:
    intents_root = state_root / "intents"
    if not intents_root.exists() or intents_root.is_symlink() or not intents_root.is_dir():
        raise RuntimeRefreshError(
            "authority-unused-closeout-history-root-invalid",
            "runtime-refresh intent history root is unavailable or unsafe",
        )
    try:
        entries = sorted(intents_root.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        raise RuntimeRefreshError(
            "authority-unused-closeout-history-read-failed",
            "runtime-refresh intent history cannot be listed",
            details={"error": str(exc)},
        ) from exc
    if len(entries) > MAX_RUNTIME_AUTHORITY_HISTORY_INTENTS:
        raise RuntimeRefreshError(
            "authority-history-too-large",
            "runtime-refresh intent history exceeds the bounded closeout scan",
            details={
                "limit": MAX_RUNTIME_AUTHORITY_HISTORY_INTENTS,
                "observed": len(entries),
            },
        )
    history: list[dict[str, Any]] = []
    all_resource_keys: set[str] = set()
    for path in entries:
        if path.suffix != ".json":
            continue
        intent = read_json(path)
        verify_digest(intent, "intent_sha256")
        intent_sha256 = intent.get("intent_sha256")
        if path.name != f"{intent_sha256}.json":
            raise RuntimeRefreshError(
                "authority-history-intent-path-mismatch",
                "persisted runtime-refresh intent filename differs from its digest",
                details={"path": str(path)},
            )
        if intent.get("approval_task_id") != approval_task_id:
            continue
        if intent.get("kind") != "bureau_runtime_refresh_intent":
            raise RuntimeRefreshError(
                "authority-unused-closeout-intent-invalid",
                "unused authority history contains an invalid intent kind",
            )
        intent_state_root = intent.get("state_root")
        if (
            not isinstance(intent_state_root, str)
            or not intent_state_root
            or Path(intent_state_root).expanduser().resolve()
            != state_root.expanduser().resolve()
        ):
            raise RuntimeRefreshError(
                "authority-unused-closeout-intent-state-root-mismatch",
                "unused authority intent is bound to another runtime-refresh state root",
                details={"intent_sha256": intent_sha256},
            )
        intent_authority = _intent_authority_record(intent)
        if (
            intent_authority.get("revision") != expected_revision
            or intent_authority.get("spec_sha256") != expected_spec_sha256
        ):
            raise RuntimeRefreshError(
                "authority-unused-closeout-intent-authority-mismatch",
                "unused authority intent is bound to another TaskSpec revision",
                details={
                    "intent_sha256": intent_sha256,
                    "expected_revision": expected_revision,
                    "observed_revision": intent_authority.get("revision"),
                    "expected_spec_sha256": expected_spec_sha256,
                    "observed_spec_sha256": intent_authority.get("spec_sha256"),
                },
            )
        created_at = intent.get("created_at")
        expires_at = intent.get("expires_at")
        target_sha256 = intent.get("target_sha256")
        main_commit = intent.get("main_commit")
        required_resources = intent.get("required_resource_keys")
        if (
            not isinstance(created_at, str)
            or not isinstance(expires_at, str)
            or not _is_sha256(target_sha256)
            or not isinstance(main_commit, str)
            or len(main_commit) != 40
            or any(character not in "0123456789abcdef" for character in main_commit)
            or not isinstance(required_resources, list)
            or not required_resources
            or required_resources != sorted(set(required_resources))
            or not all(isinstance(item, str) and item for item in required_resources)
        ):
            raise RuntimeRefreshError(
                "authority-unused-closeout-intent-invalid",
                "unused authority history contains malformed target or resource bindings",
            )
        created = parse_time(created_at)
        expires = parse_time(expires_at)
        validate_runtime_refresh_intent(path, now=created)
        if expires > now:
            raise RuntimeRefreshError(
                "authority-unused-closeout-intent-live",
                "unused runtime authority still has a live approval intent",
                details={"intent_sha256": intent_sha256, "expires_at": expires_at},
            )
        attempt_dir = state_root / "attempts" / target_sha256
        started_path = attempt_dir / "started.json"
        result_path = attempt_dir / "result.json"
        no_effect_path = state_root / "no-effect-results" / f"{intent_sha256}.json"
        if started_path.exists():
            started = read_json(started_path)
            verify_digest(started, "start_sha256")
            started_intent = started.get("intent_sha256")
            if not _is_sha256(started_intent):
                raise RuntimeRefreshError(
                    "authority-unused-closeout-attempt-ambiguous",
                    "shared attempt start has no valid intent binding",
                )
            if started_intent == intent_sha256:
                raise RuntimeRefreshError(
                    "authority-unused-closeout-own-attempt",
                    "unused authority has its own persisted attempt start",
                    details={"intent_sha256": intent_sha256},
                )
        if result_path.exists():
            result = read_json(result_path)
            verify_digest(result, "result_sha256")
            result_intent = result.get("intent_sha256")
            if not _is_sha256(result_intent):
                raise RuntimeRefreshError(
                    "authority-unused-closeout-result-ambiguous",
                    "shared attempt result has no valid intent binding",
                )
            if result_intent == intent_sha256:
                raise RuntimeRefreshError(
                    "authority-unused-closeout-own-result",
                    "unused authority has its own persisted terminal result",
                    details={"intent_sha256": intent_sha256},
                )
        if no_effect_path.exists():
            result = read_json(no_effect_path)
            verify_digest(result, "result_sha256")
            raise RuntimeRefreshError(
                "authority-unused-closeout-own-result",
                "unused authority has its own persisted no-effect terminal result",
                details={"intent_sha256": intent_sha256},
            )
        history.append(
            {
                "intent_sha256": intent_sha256,
                "target_sha256": target_sha256,
                "main_commit": main_commit,
                "created_at": created_at,
                "expires_at": expires_at,
                "required_resource_keys_sha256": sha256_bytes(
                    canonical_bytes(required_resources)
                ),
            }
        )
        all_resource_keys.update(required_resources)
    if not history:
        raise RuntimeRefreshError(
            "authority-unused-closeout-history-missing",
            "unused runtime authority has no persisted approval intent history",
        )
    ordered = sorted(
        history,
        key=lambda item: (parse_time(item["created_at"]), item["intent_sha256"]),
    )
    selected = ordered[-1]
    return {
        "intents": ordered,
        "intent_sha256s": sorted(item["intent_sha256"] for item in ordered),
        "history_sha256": sha256_bytes(canonical_bytes(ordered)),
        "selected_intent_sha256": selected["intent_sha256"],
        "target_sha256": selected["target_sha256"],
        "main_commit": selected["main_commit"],
        "required_resource_keys": sorted(all_resource_keys),
    }


def _live_leases_for_resource_keys(
    resource_db: Path,
    resource_keys: list[str],
    *,
    now: datetime,
) -> list[dict[str, Any]]:
    path = _validate_resource_database_path(resource_db)
    keys = sorted(set(resource_keys))
    if not keys:
        return []
    placeholders = ",".join("?" for _ in keys)
    uri = f"file:{path}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        rows = connection.execute(
            f"SELECT resource_key,owner_id,expires_at_unix FROM leases "
            f"WHERE resource_key IN ({placeholders}) AND expires_at_unix>? "
            f"ORDER BY resource_key",
            [*keys, int(now.timestamp())],
        ).fetchall()
    except sqlite3.Error as exc:
        raise RuntimeRefreshError(
            "authority-unused-closeout-lease-read-failed",
            "Grabowski resource lease state could not be read",
            details={"error": str(exc)},
        ) from exc
    finally:
        if "connection" in locals():
            connection.close()
    return [dict(row) for row in rows]


def _acquire_unused_authority_resource_barrier(
    resource_db: Path,
    required_resource_keys: list[str],
    *,
    now: datetime,
) -> sqlite3.Connection:
    """Freeze Grabowski lease mutations across the final closeout CAS window."""
    path = _validate_resource_database_path(resource_db)
    keys = sorted(set(required_resource_keys))
    effective_now = min(now, utc_now())
    if not keys:
        raise RuntimeRefreshError(
            "authority-unused-closeout-resource-scope-invalid",
            "unused authority closeout has no runtime resource scope",
        )
    connection = sqlite3.connect(path, timeout=5, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN IMMEDIATE")
        placeholders = ",".join("?" for _ in keys)
        rows = connection.execute(
            f"SELECT resource_key,owner_id,expires_at_unix FROM leases "
            f"WHERE resource_key IN ({placeholders}) AND expires_at_unix>? "
            f"ORDER BY resource_key",
            [*keys, int(effective_now.timestamp())],
        ).fetchall()
    except sqlite3.Error as exc:
        with contextlib.suppress(sqlite3.Error):
            connection.execute("ROLLBACK")
        connection.close()
        raise RuntimeRefreshError(
            "authority-unused-closeout-lease-guard-failed",
            "Grabowski resource lease state could not be exclusively guarded",
            details={"error": str(exc)},
        ) from exc
    if rows:
        leases = [dict(row) for row in rows]
        connection.execute("ROLLBACK")
        connection.close()
        raise RuntimeRefreshError(
            "authority-unused-closeout-live-leases",
            "runtime authority resources still have live Grabowski leases",
            details={"leases": leases},
        )
    active_barriers = _UNUSED_AUTHORITY_RESOURCE_BARRIERS.get()
    barrier_binding = (id(connection), str(path), tuple(keys))
    _UNUSED_AUTHORITY_RESOURCE_BARRIERS.set((*active_barriers, barrier_binding))
    return connection


def _release_unused_authority_resource_barrier(connection: sqlite3.Connection) -> None:
    active_barriers = _UNUSED_AUTHORITY_RESOURCE_BARRIERS.get()
    _UNUSED_AUTHORITY_RESOURCE_BARRIERS.set(
        tuple(item for item in active_barriers if item[0] != id(connection))
    )
    try:
        connection.execute("ROLLBACK")
    finally:
        connection.close()


def _unused_authority_closeout_cas_guard(
    *,
    state_root: Path,
    resource_db: Path,
    required_resource_keys: list[str],
    resource_barrier: sqlite3.Connection,
) -> dict[str, Any]:
    root = state_root.expanduser().resolve()
    path = _validate_resource_database_path(resource_db)
    keys = tuple(sorted(set(required_resource_keys)))
    if not keys:
        raise RuntimeRefreshError(
            "authority-unused-closeout-guard-invalid",
            "unused-authority closeout CAS guard has no runtime resource scope",
        )
    if str(root) not in _RUNTIME_AUTHORITY_INTENT_CLOSEOUT_LOCKED_ROOTS.get():
        raise RuntimeRefreshError(
            "authority-unused-closeout-guard-invalid",
            "unused-authority closeout CAS requires the state-root intent lock",
        )
    barrier_binding = (id(resource_barrier), str(path), keys)
    if barrier_binding not in _UNUSED_AUTHORITY_RESOURCE_BARRIERS.get():
        raise RuntimeRefreshError(
            "authority-unused-closeout-guard-invalid",
            "unused-authority closeout CAS requires the exact Grabowski resource barrier",
        )
    try:
        in_transaction = resource_barrier.in_transaction
        databases = resource_barrier.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error as exc:
        raise RuntimeRefreshError(
            "authority-unused-closeout-guard-invalid",
            "unused-authority closeout CAS resource barrier is unavailable",
            details={"error": str(exc)},
        ) from exc
    main_paths = [
        Path(str(row["file"])).expanduser().resolve()
        for row in databases
        if row["name"] == "main" and row["file"]
    ]
    if not in_transaction or main_paths != [path]:
        raise RuntimeRefreshError(
            "authority-unused-closeout-guard-invalid",
            "unused-authority closeout CAS resource barrier is not bound to the required database",
        )
    return {
        "token": _UNUSED_AUTHORITY_CLOSEOUT_GUARD_TOKEN,
        "state_root": str(root),
        "resource_db": str(path),
        "required_resource_keys": keys,
        "resource_barrier": resource_barrier,
    }


def _validate_unused_authority_closeout_cas_guard(
    value: Any,
    *,
    state_root: Path,
    required_resource_keys: list[str] | None = None,
) -> dict[str, Any]:
    root = state_root.expanduser().resolve()
    if (
        not isinstance(value, dict)
        or value.get("token") is not _UNUSED_AUTHORITY_CLOSEOUT_GUARD_TOKEN
        or value.get("state_root") != str(root)
        or str(root) not in _RUNTIME_AUTHORITY_INTENT_CLOSEOUT_LOCKED_ROOTS.get()
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-guard-invalid",
            "unused-authority closeout CAS lacks the protected intent/lease guard",
        )
    barrier = value.get("resource_barrier")
    resource_db_value = value.get("resource_db")
    guard_keys = value.get("required_resource_keys")
    if (
        not isinstance(barrier, sqlite3.Connection)
        or not isinstance(resource_db_value, str)
        or not resource_db_value
        or not isinstance(guard_keys, tuple)
        or not guard_keys
        or not all(isinstance(item, str) and item for item in guard_keys)
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-guard-invalid",
            "unused-authority closeout CAS resource barrier binding is malformed",
        )
    resource_db = _validate_resource_database_path(Path(resource_db_value))
    barrier_binding = (id(barrier), str(resource_db), guard_keys)
    if barrier_binding not in _UNUSED_AUTHORITY_RESOURCE_BARRIERS.get():
        raise RuntimeRefreshError(
            "authority-unused-closeout-guard-invalid",
            "unused-authority closeout CAS resource barrier is not the active exact binding",
        )
    try:
        in_transaction = barrier.in_transaction
        databases = barrier.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error as exc:
        raise RuntimeRefreshError(
            "authority-unused-closeout-guard-invalid",
            "unused-authority closeout CAS resource barrier is unavailable",
            details={"error": str(exc)},
        ) from exc
    main_paths = [
        Path(str(row["file"])).expanduser().resolve()
        for row in databases
        if row["name"] == "main" and row["file"]
    ]
    if not in_transaction or main_paths != [resource_db]:
        raise RuntimeRefreshError(
            "authority-unused-closeout-guard-invalid",
            "unused-authority closeout CAS resource barrier is not active on the bound database",
        )
    expected_keys = (
        tuple(sorted(set(required_resource_keys)))
        if required_resource_keys is not None
        else None
    )
    if expected_keys is not None and expected_keys != value.get("required_resource_keys"):
        raise RuntimeRefreshError(
            "authority-unused-closeout-guard-invalid",
            "unused-authority closeout CAS resource scope differs from the authenticated history",
        )
    return value


def _guard_unused_authority_foreign_activity(
    *,
    store: Any,
    resource_db: Path,
    required_resource_keys: list[str],
    now: datetime,
) -> None:
    live_leases = _live_leases_for_resource_keys(
        resource_db, required_resource_keys, now=now
    )
    if live_leases:
        raise RuntimeRefreshError(
            "authority-unused-closeout-live-leases",
            "runtime authority resources still have live Grabowski leases",
            details={"leases": live_leases},
        )
    try:
        with store.connect() as connection:
            reservations = store.reservations(connection)
    except (legacy.StateError, OSError, sqlite3.Error, AttributeError) as exc:
        raise RuntimeRefreshError(
            "authority-unused-closeout-run-read-failed",
            "Bureau active reservation state could not be read before unused authority closeout",
            details={"error": str(exc)},
        ) from exc
    active_runtime_reservations = [
        {
            "run_id": reservation.run_id,
            "mode": reservation.mode,
            "amount": reservation.amount,
        }
        for reservation in reservations
        if reservation.resource == "component.bureau.runtime"
    ]
    if active_runtime_reservations:
        raise RuntimeRefreshError(
            "authority-unused-closeout-runtime-reservations-live",
            "another live Bureau run still reserves the runtime resource",
            details={"reservations": active_runtime_reservations},
        )


def _authenticated_result_lease_store(
    *, intent: dict[str, Any], result: dict[str, Any]
) -> Path:
    binding = result.get("lease_binding")
    resource_db = binding.get("resource_db") if isinstance(binding, dict) else None
    if not isinstance(resource_db, str) or not resource_db:
        raise RuntimeRefreshError(
            "authority-unused-closeout-equivalent-lease-binding-invalid",
            "equivalent deployed result has no bound Grabowski resource database",
        )
    path = _validate_resource_database_path(Path(resource_db))
    if str(path) != resource_db:
        raise RuntimeRefreshError(
            "authority-unused-closeout-equivalent-lease-binding-invalid",
            "equivalent deployed result Grabowski lease store is not canonical",
        )
    validate_released_lease_binding(
        intent=intent,
        result=result,
        resource_db=path,
    )
    return path


def _runtime_deployment_scope_identity(intent: dict[str, Any]) -> dict[str, Any]:
    path_fields = (
        "state_root",
        "prefix",
        "bin_dir",
        "user_unit_dir",
        "libexec_dir",
        "runtime_user_unit_dir",
        "workspace",
    )
    required_resource_keys = intent.get("required_resource_keys")
    if (
        any(
            not isinstance(intent.get(field), str) or not intent[field]
            for field in path_fields
        )
        or not isinstance(required_resource_keys, list)
        or not required_resource_keys
        or not all(isinstance(item, str) and item for item in required_resource_keys)
        or required_resource_keys != sorted(set(required_resource_keys))
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-deployment-scope-invalid",
            "runtime-refresh intent deployment scope is malformed",
        )
    return {
        **{field: intent[field] for field in path_fields},
        "required_resource_keys": required_resource_keys,
    }


def _equivalent_runtime_success_provenance(
    *,
    state_root: Path,
    store: Any,
    unused_task_id: str,
    unused_intent_sha256: str,
    target_sha256: str,
    main_commit: str,
    equivalent_intent_sha256: str,
    equivalent_result_sha256: str,
    historical_readback: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    if not all(
        _is_sha256(value)
        for value in (
            unused_intent_sha256,
            equivalent_intent_sha256,
            equivalent_result_sha256,
        )
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-equivalent-binding-invalid",
            "equivalent success requires exact unused intent, replacement intent, "
            "and result digests",
        )
    unused_intent_path = state_root / "intents" / f"{unused_intent_sha256}.json"
    unused_intent = read_json(unused_intent_path)
    verify_digest(unused_intent, "intent_sha256")
    if (
        unused_intent.get("intent_sha256") != unused_intent_sha256
        or unused_intent.get("kind") != "bureau_runtime_refresh_intent"
        or unused_intent.get("approval_task_id") != unused_task_id
        or unused_intent.get("target_sha256") != target_sha256
        or unused_intent.get("main_commit") != main_commit
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-unused-intent-mismatch",
            "selected unused authority intent does not match its authenticated history",
        )
    unused_scope = _runtime_deployment_scope_identity(unused_intent)
    intent_path = state_root / "intents" / f"{equivalent_intent_sha256}.json"
    intent = read_json(intent_path)
    verify_digest(intent, "intent_sha256")
    equivalent_task_id = intent.get("approval_task_id")
    if (
        intent.get("intent_sha256") != equivalent_intent_sha256
        or intent.get("kind") != "bureau_runtime_refresh_intent"
        or not isinstance(equivalent_task_id, str)
        or not equivalent_task_id
        or equivalent_task_id == unused_task_id
        or intent.get("target_sha256") != target_sha256
        or intent.get("main_commit") != main_commit
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-equivalent-intent-mismatch",
            "equivalent success intent does not match the unused authority target",
        )
    equivalent_scope = _runtime_deployment_scope_identity(intent)
    if equivalent_scope != unused_scope:
        raise RuntimeRefreshError(
            "authority-unused-closeout-deployment-scope-mismatch",
            "equivalent success intent is bound to another runtime deployment scope",
            details={
                "differing_fields": sorted(
                    field
                    for field in unused_scope
                    if unused_scope[field] != equivalent_scope[field]
                )
            },
        )
    created_at = intent.get("created_at")
    if not isinstance(created_at, str):
        raise RuntimeRefreshError(
            "authority-unused-closeout-equivalent-intent-invalid",
            "equivalent success intent creation time is invalid",
        )
    validate_runtime_refresh_intent(intent_path, now=parse_time(created_at))
    result_path = state_root / "attempts" / target_sha256 / "result.json"
    result = _validate_result_for_intent(read_json(result_path), intent)
    authenticated_resource_db = _authenticated_result_lease_store(
        intent=intent, result=result
    )
    if (
        result.get("result_sha256") != equivalent_result_sha256
        or result.get("status") != "deployed"
        or result.get("effect_started") is not True
        or result.get("main_commit") != main_commit
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-equivalent-result-invalid",
            "equivalent authority did not produce the exact successful deployed result",
        )
    result_authority = result.get("authority_task_spec")
    if not isinstance(result_authority, dict):
        raise RuntimeRefreshError(
            "authority-unused-closeout-equivalent-authority-invalid",
            "equivalent result lacks its authority TaskSpec binding",
        )
    authority_revision = result_authority.get("authority_revision")
    authority_spec_sha256 = result_authority.get("authority_spec_sha256")
    binding = _validated_authority_target_binding(
        result_authority.get("target_binding_receipt")
    )
    if (
        result_authority.get("task_id") != equivalent_task_id
        or not isinstance(authority_revision, int)
        or isinstance(authority_revision, bool)
        or authority_revision < 1
        or not _is_sha256(authority_spec_sha256)
        or binding.get("task_id") != equivalent_task_id
        or binding.get("authority_revision") != authority_revision
        or binding.get("authority_spec_sha256") != authority_spec_sha256
        or binding.get("target_sha256") != target_sha256
        or binding.get("intent_sha256") != equivalent_intent_sha256
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-equivalent-authority-invalid",
            "equivalent result authority binding is inconsistent",
        )
    try:
        historical_authority = store.task_spec_by_digest(
            equivalent_task_id, authority_spec_sha256
        )
    except (legacy.StateError, OSError, sqlite3.Error, AttributeError) as exc:
        raise RuntimeRefreshError(
            "authority-unused-closeout-equivalent-authority-history-invalid",
            "equivalent authority TaskSpec history could not be read",
            details={"error": str(exc)},
        ) from exc
    if (
        not isinstance(historical_authority, dict)
        or historical_authority.get("revision") != authority_revision
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-equivalent-authority-history-invalid",
            "equivalent authority revision/digest is not StateStore history truth",
        )
    current_equivalent = _read_authority_task(store, equivalent_task_id)
    equivalent_metadata, equivalent_authority = _runtime_authority_metadata(
        current_equivalent["spec"]
    )
    consumption = _validated_authority_consumption(
        equivalent_authority.get("consumption")
    )
    expected_consumption = {
        "task_id": equivalent_task_id,
        "authority_revision": authority_revision,
        "authority_spec_sha256": authority_spec_sha256,
        "target_sha256": target_sha256,
        "intent_sha256": equivalent_intent_sha256,
        "result_sha256": equivalent_result_sha256,
    }
    if any(consumption.get(key) != value for key, value in expected_consumption.items()):
        raise RuntimeRefreshError(
            "authority-unused-closeout-equivalent-consumption-mismatch",
            "equivalent authority consumption differs from the successful result",
        )
    if current_equivalent["spec"].get("state") != "verified":
        raise RuntimeRefreshError(
            "authority-unused-closeout-equivalent-authority-not-verified",
            "equivalent successful authority is not verified",
            details={"state": current_equivalent["spec"].get("state")},
        )
    runtime_closeout = equivalent_metadata.get("runtime_closeout")
    if runtime_closeout is not None:
        validated_runtime_closeout = _validated_runtime_closeout(runtime_closeout)
        if (
            validated_runtime_closeout.get("runtime_result_sha256")
            != equivalent_result_sha256
        ):
            raise RuntimeRefreshError(
                "authority-unused-closeout-equivalent-closeout-mismatch",
                "equivalent authority terminal closeout is bound to another result",
            )
    install_receipt = result.get("install_receipt")
    persisted_readback = result.get("readback")
    if not isinstance(install_receipt, dict) or not isinstance(persisted_readback, dict):
        raise RuntimeRefreshError(
            "authority-unused-closeout-equivalent-result-invalid",
            "equivalent successful result lacks immutable installer/readback evidence",
        )
    authenticated_readback = historical_readback(
        expected_commit=main_commit,
        prefix=Path(intent["prefix"]).expanduser().resolve(),
        bin_dir=Path(intent["bin_dir"]).expanduser().resolve(),
        install_receipt=install_receipt,
    )
    if not _install_closeout_readbacks_match(
        persisted_readback, authenticated_readback, install_receipt
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-equivalent-readback-mismatch",
            "equivalent authority historical immutable readback differs from its result",
        )
    return {
        "task_id": equivalent_task_id,
        "authority_revision": authority_revision,
        "authority_spec_sha256": authority_spec_sha256,
        "intent_sha256": equivalent_intent_sha256,
        "result_sha256": equivalent_result_sha256,
        "consumption_sha256": sha256_bytes(canonical_bytes(consumption)),
        "readback_sha256": sha256_bytes(canonical_bytes(authenticated_readback)),
        "manifest_sha256": install_receipt.get("manifest_sha256"),
        "prefix": str(Path(intent["prefix"]).expanduser().resolve()),
        "resource_db": str(authenticated_resource_db),
    }



def _prove_source_ancestry(
    *,
    ancestor: str,
    descendant: str,
    source_repository: Path | None,
    error_code: str,
    message: str,
) -> None:
    if ancestor == descendant:
        return
    if source_repository is None:
        raise RuntimeRefreshError(
            error_code,
            f"{message}: a source repository is required",
        )
    repo = source_repository.expanduser()
    if repo.is_symlink():
        raise RuntimeRefreshError(
            error_code,
            f"{message}: source repository may not be a symlink",
        )
    repo = repo.resolve()
    if not repo.is_dir():
        raise RuntimeRefreshError(
            error_code,
            f"{message}: source repository is unavailable",
        )
    ancestry = _run(
        [
            "git",
            "-C",
            str(repo),
            "merge-base",
            "--is-ancestor",
            ancestor,
            descendant,
        ]
    )
    ancestry_ok = ancestry.returncode == 0
    if not ancestry_ok:
        raise RuntimeRefreshError(
            error_code,
            message,
            details={"ancestor": ancestor, "descendant": descendant},
        )


def _validate_unused_authority_intent_ratchet(
    history: dict[str, Any],
    *,
    source_repository: Path | None,
) -> None:
    selected_main_commit = history["main_commit"]
    historical_main_commits = sorted(
        {
            item["main_commit"]
            for item in history["intents"]
            if item["main_commit"] != selected_main_commit
        }
    )
    for historical_main_commit in historical_main_commits:
        _prove_source_ancestry(
            ancestor=historical_main_commit,
            descendant=selected_main_commit,
            source_repository=source_repository,
            error_code="authority-unused-closeout-history-diverged",
            message="older unused authority target is not a proven ancestor of the latest target",
        )

def _current_runtime_continuity(
    *,
    prefix: Path,
    intended_main_commit: str,
    source_repository: Path | None,
) -> dict[str, Any]:
    manifest_path = prefix / "deployment-manifest.json"
    manifest, manifest_sha256 = load_manifest(manifest_path)
    current_source = manifest.get("source_commit")
    registry_identity = registry_snapshot.canonical_registry_identity(manifest)
    if (
        registry_identity.get("valid") is not True
        or registry_identity.get("source_commit") != current_source
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-current-runtime-invalid",
            "current runtime and canonical Registry identity are not valid and equal",
            details={"reasons": registry_identity.get("reasons", [])},
        )
    _prove_source_ancestry(
        ancestor=intended_main_commit,
        descendant=current_source,
        source_repository=source_repository,
        error_code="authority-unused-closeout-current-runtime-ancestry-unproven",
        message="current runtime is not a proven descendant of the fulfilled target",
    )
    registry_tree_sha256 = manifest.get("canonical_registry_tree_sha256")
    if not _is_sha256(registry_tree_sha256):
        raise RuntimeRefreshError(
            "authority-unused-closeout-current-runtime-invalid",
            "current runtime manifest has no valid Registry tree digest",
        )
    canonical_registry_root = Path(str(manifest.get("canonical_registry_root", ""))).resolve()
    return {
        "source_commit": current_source,
        "manifest_sha256": manifest_sha256,
        "registry_tree_sha256": registry_tree_sha256,
        "canonical_registry_root": str(canonical_registry_root),
    }


def _runtime_conflicting_resource_ids(registry_root: Path) -> list[str]:
    resources_root = registry_root / "registry" / "resources"
    if (
        not resources_root.is_dir()
        or resources_root.is_symlink()
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-runtime-resources-invalid",
            "canonical Registry has no safe runtime resource catalog",
        )
    resources: dict[str, legacy.Resource] = {}
    for path in sorted(resources_root.glob("*.json")):
        raw = read_json(path)
        resource_id = raw.get("id")
        if not isinstance(resource_id, str) or not resource_id or resource_id in resources:
            raise RuntimeRefreshError(
                "authority-unused-closeout-runtime-resources-invalid",
                "canonical Registry runtime resource catalog is ambiguous",
            )
        resources[resource_id] = legacy.Resource(
            id=resource_id,
            type=str(raw.get("type", "")),
            parent=raw.get("parent") if isinstance(raw.get("parent"), str) else None,
            capacity=raw.get("capacity") if isinstance(raw.get("capacity"), int) else None,
            path=raw.get("path") if isinstance(raw.get("path"), str) else None,
            github_slug=(
                raw.get("github_slug") if isinstance(raw.get("github_slug"), str) else None
            ),
            grabowski_key=(
                raw.get("grabowski_key")
                if isinstance(raw.get("grabowski_key"), str)
                else None
            ),
            criticality=(
                raw.get("criticality") if isinstance(raw.get("criticality"), str) else None
            ),
        )
    runtime_resource = "component.bureau.runtime"
    if runtime_resource not in resources:
        raise RuntimeRefreshError(
            "authority-unused-closeout-runtime-resources-invalid",
            "canonical Registry lacks component.bureau.runtime",
        )
    return sorted(
        resource_id
        for resource_id in resources
        if legacy.overlaps(runtime_resource, resource_id, resources)
    )


def _validate_unused_authority_closeout_cas_contract(
    *,
    state_root: Path,
    store: Any,
    current: dict[str, Any],
    candidate: dict[str, Any],
    closeout: dict[str, Any],
) -> dict[str, Any]:
    validated = _validated_unused_runtime_authority_closeout(closeout)
    task_id = validated["task_id"]
    expected_revision = validated["authority_revision"]
    expected_spec_sha256 = validated["authority_spec_sha256"]
    current_spec = current.get("spec") if isinstance(current, dict) else None
    if (
        not isinstance(current, dict)
        or not isinstance(current_spec, dict)
        or current.get("task_id") != task_id
        or current.get("revision") != expected_revision
        or current.get("spec_sha256") != expected_spec_sha256
        or current_spec.get("state") != "ready"
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-cas-preimage-invalid",
            "unused-authority closeout CAS preimage does not match the declared ready authority",
        )
    metadata, authority = _runtime_authority_metadata(current_spec)
    _validate_runtime_refresh_authority_contract(
        spec=current_spec, approval_task_id=task_id, allow_planned=False
    )
    if (
        metadata.get("runtime_unused_authority_closeout") is not None
        or authority.get("target_binding_receipt") is not None
        or authority.get("consumption") is not None
        or metadata.get("runtime_closeout") is not None
        or metadata.get("runtime_incident_closeout") is not None
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-cas-preimage-invalid",
            "unused-authority closeout CAS preimage is already used or terminal",
        )
    closed_at = parse_time(validated["closed_at"])
    actual_cas_time = utc_now()
    if closed_at > actual_cas_time:
        raise RuntimeRefreshError(
            "authority-unused-closeout-cas-time-invalid",
            "unused-authority closeout closed_at may not be later than the actual CAS time",
            details={
                "closed_at": isoformat(closed_at),
                "actual_cas_time": isoformat(actual_cas_time),
            },
        )
    root = state_root.expanduser().resolve()
    history = _unused_runtime_authority_history(
        root,
        task_id,
        expected_revision=expected_revision,
        expected_spec_sha256=expected_spec_sha256,
        now=closed_at,
    )
    expected_history = {
        "target_sha256": history["target_sha256"],
        "intended_main_commit": history["main_commit"],
        "unused_intent_history_sha256": history["history_sha256"],
        "unused_intent_sha256s": history["intent_sha256s"],
        "selected_unused_intent_sha256": history["selected_intent_sha256"],
    }
    if any(validated.get(key) != value for key, value in expected_history.items()):
        raise RuntimeRefreshError(
            "authority-unused-closeout-cas-history-invalid",
            "unused-authority closeout CAS history differs from authenticated intent history",
        )
    equivalent = _equivalent_runtime_success_provenance(
        state_root=root,
        store=store,
        unused_task_id=task_id,
        unused_intent_sha256=history["selected_intent_sha256"],
        target_sha256=history["target_sha256"],
        main_commit=history["main_commit"],
        equivalent_intent_sha256=validated["fulfilled_by_intent_sha256"],
        equivalent_result_sha256=validated["fulfilled_by_result_sha256"],
        historical_readback=readback_historical_install,
    )
    expected_equivalent = {
        "fulfilled_by_task_id": equivalent["task_id"],
        "fulfilled_by_authority_revision": equivalent["authority_revision"],
        "fulfilled_by_authority_spec_sha256": equivalent["authority_spec_sha256"],
        "fulfilled_by_consumption_sha256": equivalent["consumption_sha256"],
        "fulfilled_by_readback_sha256": equivalent["readback_sha256"],
        "historical_manifest_sha256": equivalent["manifest_sha256"],
    }
    if any(validated.get(key) != value for key, value in expected_equivalent.items()):
        raise RuntimeRefreshError(
            "authority-unused-closeout-cas-equivalent-evidence-invalid",
            "unused-authority closeout CAS equivalent success evidence is not authentic",
        )
    expected_candidate = json.loads(json.dumps(current_spec))
    expected_candidate["state"] = "superseded"
    expected_candidate["metadata"]["runtime_unused_authority_closeout"] = validated
    if candidate != expected_candidate:
        raise RuntimeRefreshError(
            "authority-unused-closeout-cas-delta-invalid",
            "unused-authority closeout candidate differs from the declared terminal delta",
        )
    return {"history": history, "equivalent": equivalent}


def _authenticated_runtime_conflicting_resource_ids(
    *, state_root: Path, closeout: dict[str, Any]
) -> list[str]:
    validated = _validated_unused_runtime_authority_closeout(closeout)
    root = state_root.expanduser().resolve()
    fulfilled_intent_sha256 = validated["fulfilled_by_intent_sha256"]
    intent_path = root / "intents" / f"{fulfilled_intent_sha256}.json"
    intent = read_json(intent_path)
    verify_digest(intent, "intent_sha256")
    intent_state_root = intent.get("state_root")
    prefix = intent.get("prefix")
    if (
        intent.get("intent_sha256") != fulfilled_intent_sha256
        or intent.get("approval_task_id") != validated["fulfilled_by_task_id"]
        or intent.get("target_sha256") != validated["target_sha256"]
        or intent.get("main_commit") != validated["intended_main_commit"]
        or not isinstance(intent_state_root, str)
        or Path(intent_state_root).expanduser().resolve() != root
        or not isinstance(prefix, str)
        or not prefix
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-runtime-conflict-evidence-invalid",
            "unused-authority closeout runtime conflict evidence is not intent-bound",
        )
    manifest, manifest_sha256 = load_manifest(
        Path(prefix).expanduser().resolve() / "deployment-manifest.json"
    )
    identity = registry_snapshot.canonical_registry_identity(manifest)
    if (
        manifest_sha256 != validated["current_runtime_manifest_sha256"]
        or manifest.get("source_commit") != validated["current_runtime_source_commit"]
        or identity.get("valid") is not True
        or identity.get("tree_sha256") != validated["current_registry_tree_sha256"]
        or not isinstance(identity.get("root"), str)
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-runtime-conflict-evidence-invalid",
            "unused-authority closeout runtime conflict evidence differs from the "
            "authenticated Registry snapshot",
            details={"registry_reasons": identity.get("reasons", [])},
        )
    return _runtime_conflicting_resource_ids(Path(identity["root"]))


@_serialize_runtime_authority_intent_closeout
@_authorize_unused_authority_closeout_execution
def closeout_unused_runtime_refresh_authority(
    *,
    state_root: Path,
    approval_task_id: str,
    expected_revision: int,
    expected_spec_sha256: str,
    equivalent_intent_sha256: str,
    equivalent_result_sha256: str,
    source_repository: Path,
    resource_db: Path = DEFAULT_GRABOWSKI_RESOURCE_DB,
    now: datetime | None = None,
    authority_store: Any | None = None,
    historical_readback: Callable[..., dict[str, Any]] = readback_historical_install,
) -> dict[str, Any]:
    """Supersede one never-used single-use authority after exact equivalent success."""
    actual_time = utc_now()
    current_time = actual_time if now is None else min(now, actual_time)
    if (
        not isinstance(expected_revision, int)
        or isinstance(expected_revision, bool)
        or expected_revision < 1
        or not _is_sha256(expected_spec_sha256)
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-binding-invalid",
            "unused authority closeout requires an exact TaskSpec revision and digest",
        )
    resolved_state_root = state_root.expanduser().resolve()
    history = _unused_runtime_authority_history(
        resolved_state_root,
        approval_task_id,
        expected_revision=expected_revision,
        expected_spec_sha256=expected_spec_sha256,
        now=current_time,
    )
    binding_intent_path = (
        resolved_state_root
        / "intents"
        / f"{history['selected_intent_sha256']}.json"
    )
    binding_intent = read_json(binding_intent_path)
    store = _closeout_authority_store(binding_intent, authority_store)
    current = _read_authority_task(store, approval_task_id)
    spec = current["spec"]
    metadata, authority = _runtime_authority_metadata(spec)
    existing_value = metadata.get("runtime_unused_authority_closeout")
    if existing_value is not None:
        existing = _validated_unused_runtime_authority_closeout(existing_value)
        if (
            spec.get("state") != "superseded"
            or existing.get("authority_revision") != expected_revision
            or existing.get("authority_spec_sha256") != expected_spec_sha256
            or existing.get("fulfilled_by_intent_sha256") != equivalent_intent_sha256
            or existing.get("fulfilled_by_result_sha256") != equivalent_result_sha256
        ):
            raise RuntimeRefreshError(
                "authority-unused-closeout-replay-mismatch",
                "terminal unused-authority closeout is bound to other evidence",
            )
        replay_key = (
            f"runtime-refresh-unused-authority-closeout:{approval_task_id}:"
            f"{equivalent_result_sha256}"
        )
        try:
            replay_receipt = store.task_spec_mutation_receipt(replay_key)
        except (legacy.StateError, OSError, sqlite3.Error, AttributeError) as exc:
            raise RuntimeRefreshError(
                "authority-unused-closeout-replay-unproven",
                "terminal unused-authority closeout mutation receipt could not be read",
                details={"error": str(exc)},
            ) from exc
        resulting = (
            replay_receipt.get("resulting_task_spec")
            if isinstance(replay_receipt, dict)
            else None
        )
        if (
            not isinstance(replay_receipt, dict)
            or replay_receipt.get("task_id") != approval_task_id
            or replay_receipt.get("expected_revision") != expected_revision
            or replay_receipt.get("requested_sha256") != current.get("spec_sha256")
            or replay_receipt.get("resulting_revision") != current.get("revision")
            or not isinstance(resulting, dict)
            or resulting.get("revision") != current.get("revision")
            or resulting.get("spec_sha256") != current.get("spec_sha256")
            or resulting.get("source") != "runtime-refresh-unused-authority-closeout"
        ):
            raise RuntimeRefreshError(
                "authority-unused-closeout-replay-unproven",
                "terminal unused-authority closeout is not authenticated by its "
                "reserved mutation receipt",
            )
        if (
            existing["target_sha256"] != history["target_sha256"]
            or existing["intended_main_commit"] != history["main_commit"]
            or existing["unused_intent_history_sha256"] != history["history_sha256"]
            or existing["unused_intent_sha256s"] != history["intent_sha256s"]
            or existing["selected_unused_intent_sha256"]
            != history["selected_intent_sha256"]
        ):
            raise RuntimeRefreshError(
                "authority-unused-closeout-history-drift",
                "unused authority history changed after terminal closeout",
            )
        _validate_unused_authority_intent_ratchet(
            history,
            source_repository=source_repository,
        )
        equivalent = _equivalent_runtime_success_provenance(
            state_root=resolved_state_root,
            store=store,
            unused_task_id=approval_task_id,
            unused_intent_sha256=history["selected_intent_sha256"],
            target_sha256=history["target_sha256"],
            main_commit=history["main_commit"],
            equivalent_intent_sha256=equivalent_intent_sha256,
            equivalent_result_sha256=equivalent_result_sha256,
            historical_readback=historical_readback,
        )
        expected_equivalent = {
            "fulfilled_by_task_id": equivalent["task_id"],
            "fulfilled_by_authority_revision": equivalent["authority_revision"],
            "fulfilled_by_authority_spec_sha256": equivalent["authority_spec_sha256"],
            "fulfilled_by_consumption_sha256": equivalent["consumption_sha256"],
            "fulfilled_by_readback_sha256": equivalent["readback_sha256"],
            "historical_manifest_sha256": equivalent["manifest_sha256"],
        }
        if any(existing.get(key) != value for key, value in expected_equivalent.items()):
            raise RuntimeRefreshError(
                "authority-unused-closeout-equivalent-evidence-drift",
                "equivalent success provenance changed after terminal closeout",
            )
        _current_runtime_continuity(
            prefix=Path(equivalent["prefix"]),
            intended_main_commit=history["main_commit"],
            source_repository=source_repository,
        )
        _validate_state_store_health(store)
        return {
            "task_id": approval_task_id,
            "revision": current["revision"],
            "spec_sha256": current["spec_sha256"],
            "closeout": existing,
            "idempotent_replay": True,
        }
    if (
        current.get("revision") != expected_revision
        or current.get("spec_sha256") != expected_spec_sha256
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-task-spec-drift",
            "unused authority TaskSpec changed after the exact preflight",
            details={
                "expected_revision": expected_revision,
                "observed_revision": current.get("revision"),
                "expected_spec_sha256": expected_spec_sha256,
                "observed_spec_sha256": current.get("spec_sha256"),
            },
        )
    if spec.get("state") != "ready":
        raise RuntimeRefreshError(
            "authority-unused-closeout-state-invalid",
            "unused authority must still be ready before supersession",
            details={"state": spec.get("state")},
        )
    _validate_runtime_refresh_authority_contract(
        spec=spec, approval_task_id=approval_task_id, allow_planned=False
    )
    if (
        authority.get("target_binding_receipt") is not None
        or authority.get("consumption") is not None
        or metadata.get("runtime_closeout") is not None
        or metadata.get("runtime_incident_closeout") is not None
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-authority-used",
            "authority has target, consumption or terminal runtime evidence and is not unused",
        )
    _guard_unused_authority_foreign_activity(
        store=store,
        resource_db=resource_db,
        required_resource_keys=history["required_resource_keys"],
        now=current_time,
    )
    _validate_unused_authority_intent_ratchet(
        history,
        source_repository=source_repository,
    )
    equivalent = _equivalent_runtime_success_provenance(
        state_root=resolved_state_root,
        store=store,
        unused_task_id=approval_task_id,
        unused_intent_sha256=history["selected_intent_sha256"],
        target_sha256=history["target_sha256"],
        main_commit=history["main_commit"],
        equivalent_intent_sha256=equivalent_intent_sha256,
        equivalent_result_sha256=equivalent_result_sha256,
        historical_readback=historical_readback,
    )
    resolved_resource_db = _validate_resource_database_path(resource_db)
    if str(resolved_resource_db) != equivalent["resource_db"]:
        raise RuntimeRefreshError(
            "authority-unused-closeout-lease-store-mismatch",
            "unused-authority closeout resource database differs from the fulfilled result binding",
            details={
                "expected_resource_db": equivalent["resource_db"],
                "observed_resource_db": str(resolved_resource_db),
            },
        )
    current_runtime = _current_runtime_continuity(
        prefix=Path(equivalent["prefix"]),
        intended_main_commit=history["main_commit"],
        source_repository=source_repository,
    )
    _validate_state_store_health(store)
    closeout = {
        "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
        "kind": RUNTIME_AUTHORITY_UNUSED_CLOSEOUT_KIND,
        "status": "superseded",
        "task_id": approval_task_id,
        "authority_revision": expected_revision,
        "authority_spec_sha256": expected_spec_sha256,
        "target_sha256": history["target_sha256"],
        "intended_main_commit": history["main_commit"],
        "unused_intent_history_sha256": history["history_sha256"],
        "unused_intent_sha256s": history["intent_sha256s"],
        "selected_unused_intent_sha256": history["selected_intent_sha256"],
        "fulfilled_by_task_id": equivalent["task_id"],
        "fulfilled_by_authority_revision": equivalent["authority_revision"],
        "fulfilled_by_authority_spec_sha256": equivalent["authority_spec_sha256"],
        "fulfilled_by_intent_sha256": equivalent_intent_sha256,
        "fulfilled_by_result_sha256": equivalent_result_sha256,
        "fulfilled_by_consumption_sha256": equivalent["consumption_sha256"],
        "fulfilled_by_readback_sha256": equivalent["readback_sha256"],
        "historical_manifest_sha256": equivalent["manifest_sha256"],
        "current_runtime_source_commit": current_runtime["source_commit"],
        "current_runtime_manifest_sha256": current_runtime["manifest_sha256"],
        "current_registry_tree_sha256": current_runtime["registry_tree_sha256"],
        "closed_at": isoformat(current_time),
        "does_not_establish": [
            "runtime_effect_by_unused_authority",
            "authority_consumption_by_unused_authority",
            "synthetic_runtime_result",
            "permission_to_release_foreign_leases",
            "runtime_authority_for_later_targets",
            "future_runtime_health",
        ],
    }
    _validated_unused_runtime_authority_closeout(closeout)
    mutated = json.loads(json.dumps(spec))
    mutated["state"] = "superseded"
    mutated["metadata"]["runtime_unused_authority_closeout"] = closeout
    idempotency_key = (
        f"runtime-refresh-unused-authority-closeout:{approval_task_id}:"
        f"{equivalent_result_sha256}"
    )
    resource_barrier = _acquire_unused_authority_resource_barrier(
        resolved_resource_db,
        history["required_resource_keys"],
        now=current_time,
    )
    closeout_guard = _unused_authority_closeout_cas_guard(
        state_root=resolved_state_root,
        resource_db=resolved_resource_db,
        required_resource_keys=history["required_resource_keys"],
        resource_barrier=resource_barrier,
    )
    try:
        _guard_unused_authority_foreign_activity(
            store=store,
            resource_db=resolved_resource_db,
            required_resource_keys=history["required_resource_keys"],
            now=current_time,
        )
        final_equivalent = _equivalent_runtime_success_provenance(
            state_root=resolved_state_root,
            store=store,
            unused_task_id=approval_task_id,
            unused_intent_sha256=history["selected_intent_sha256"],
            target_sha256=history["target_sha256"],
            main_commit=history["main_commit"],
            equivalent_intent_sha256=equivalent_intent_sha256,
            equivalent_result_sha256=equivalent_result_sha256,
            historical_readback=historical_readback,
        )
        final_runtime = _current_runtime_continuity(
            prefix=Path(final_equivalent["prefix"]),
            intended_main_commit=history["main_commit"],
            source_repository=source_repository,
        )
        if final_equivalent != equivalent or final_runtime != current_runtime:
            raise RuntimeRefreshError(
                "authority-unused-closeout-final-evidence-drift",
                "unused-authority closeout evidence changed inside the protected CAS window",
            )
        changed = _put_authority_task(
            store,
            mutated,
            idempotency_key=idempotency_key,
            expected_revision=expected_revision,
            source="runtime-refresh-unused-authority-closeout",
            runtime_state_root=resolved_state_root,
            unused_authority_closeout_guard=closeout_guard,
        )
    finally:
        _release_unused_authority_resource_barrier(resource_barrier)
    readback_task = _read_authority_task(store, approval_task_id)
    observed = _validated_unused_runtime_authority_closeout(
        readback_task["spec"]["metadata"].get("runtime_unused_authority_closeout")
    )
    if (
        readback_task.get("revision") != changed.get("revision")
        or readback_task.get("spec_sha256") != changed.get("spec_sha256")
        or readback_task["spec"].get("state") != "superseded"
        or observed != closeout
    ):
        raise RuntimeRefreshError(
            "authority-unused-closeout-readback-failed",
            "terminal unused-authority TaskSpec readback differs from the closeout CAS result",
        )
    _validate_state_store_health(store)
    return {
        "task_id": approval_task_id,
        "revision": readback_task["revision"],
        "spec_sha256": readback_task["spec_sha256"],
        "closeout": observed,
        "idempotent_replay": False,
    }

del _authorize_unused_authority_closeout_execution


def _validated_terminal_authority_run(
    *, store: Any, approval_task_id: str, task_runs: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Allow only one fully authenticated succeeded run to coexist with authority closeout."""
    if not task_runs:
        return None
    run_ids = [run.get("run_id") for run in task_runs]
    if len(task_runs) != 1:
        raise RuntimeRefreshError(
            "authority-closeout-run-count-invalid",
            "historical runtime authority closeout requires zero or exactly one succeeded run",
            details={"run_ids": run_ids},
        )
    run_id = task_runs[0].get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise RuntimeRefreshError(
            "authority-closeout-run-invalid", "Bureau run identity is invalid"
        )
    try:
        run = store.run(run_id)
        receipt = store.receipt(run_id)
        envelope_path = store.envelope_path(run_id)
    except (legacy.StateError, OSError, sqlite3.Error, AttributeError) as exc:
        raise RuntimeRefreshError(
            "authority-closeout-run-read-failed",
            "Bureau terminal run evidence could not be read",
            details={"run_id": run_id, "error": str(exc)},
        ) from exc
    if run.get("task_id") != approval_task_id or run.get("state") != "succeeded":
        raise RuntimeRefreshError(
            "authority-closeout-run-not-succeeded",
            "only one task-bound succeeded run may coexist with historical authority closeout",
            details={"run_id": run_id, "state": run.get("state")},
        )
    reservations = run.get("reservations")
    if not isinstance(reservations, list) or reservations:
        raise RuntimeRefreshError(
            "authority-closeout-run-reservations-present",
            "succeeded authority run still has reservations",
            details={"run_id": run_id, "reservations": reservations},
        )
    if not isinstance(receipt, dict):
        raise RuntimeRefreshError(
            "authority-closeout-run-receipt-missing",
            "succeeded authority run has no canonical receipt",
            details={"run_id": run_id},
        )
    unsigned_receipt = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
    if receipt.get("receipt_sha256") != legacy.sha256_json(unsigned_receipt):
        raise RuntimeRefreshError(
            "authority-closeout-run-receipt-digest-mismatch",
            "succeeded authority run receipt digest is invalid",
            details={"run_id": run_id},
        )
    bindings = {
        "run_id": run_id,
        "task_id": approval_task_id,
        "task_sha256": run.get("task_sha256"),
        "plan_sha256": run.get("plan_sha256"),
        "envelope_sha256": run.get("envelope_sha256"),
    }
    if any(receipt.get(key) != value for key, value in bindings.items()):
        raise RuntimeRefreshError(
            "authority-closeout-run-receipt-binding-mismatch",
            "succeeded authority run receipt does not match the frozen run revision",
            details={"run_id": run_id},
        )
    if receipt.get("schema_version") != 1 or not isinstance(receipt.get("verified_at"), str):
        raise RuntimeRefreshError(
            "authority-closeout-run-receipt-invalid",
            "succeeded authority run receipt contract is invalid",
            details={"run_id": run_id},
        )
    try:
        parse_time(receipt["verified_at"])
    except RuntimeRefreshError as exc:
        raise RuntimeRefreshError(
            "authority-closeout-run-receipt-invalid",
            "succeeded authority run receipt verification timestamp is invalid",
            details={"run_id": run_id},
        ) from exc
    try:
        envelope = read_json(Path(envelope_path))
    except RuntimeRefreshError as exc:
        raise RuntimeRefreshError(
            "authority-closeout-run-envelope-invalid",
            "succeeded authority run envelope could not be authenticated",
            details={"run_id": run_id, "reason": exc.code},
        ) from exc
    if envelope.get("schema_version") != 1:
        raise RuntimeRefreshError(
            "authority-closeout-run-envelope-invalid",
            "succeeded authority run envelope contract is invalid",
            details={"run_id": run_id},
        )
    if legacy.sha256_json(envelope) != run.get("envelope_sha256"):
        raise RuntimeRefreshError(
            "authority-closeout-run-envelope-digest-mismatch",
            "succeeded authority run envelope digest is invalid",
            details={"run_id": run_id},
        )
    if any(
        envelope.get(key) != value
        for key, value in bindings.items()
        if key != "envelope_sha256"
    ):
        raise RuntimeRefreshError(
            "authority-closeout-run-envelope-binding-mismatch",
            "succeeded authority run envelope does not match the frozen run revision",
            details={"run_id": run_id},
        )
    task = envelope.get("task")
    acceptance = task.get("acceptance") if isinstance(task, dict) else None
    if not isinstance(acceptance, list) or not acceptance:
        raise RuntimeRefreshError(
            "authority-closeout-run-envelope-acceptance-invalid",
            "succeeded authority run envelope has no acceptance contract",
            details={"run_id": run_id},
        )
    criterion_ids = [item.get("id") for item in acceptance if isinstance(item, dict)]
    if (
        len(criterion_ids) != len(acceptance)
        or any(not isinstance(value, str) or not value for value in criterion_ids)
        or len(set(criterion_ids)) != len(criterion_ids)
    ):
        raise RuntimeRefreshError(
            "authority-closeout-run-envelope-acceptance-invalid",
            "succeeded authority run acceptance criterion identities are invalid",
            details={"run_id": run_id},
        )
    evidence = receipt.get("evidence")
    if not isinstance(evidence, dict) or set(evidence) != set(criterion_ids):
        raise RuntimeRefreshError(
            "authority-closeout-run-receipt-acceptance-incomplete",
            "succeeded authority run receipt does not cover the frozen acceptance contract",
            details={"run_id": run_id},
        )
    for criterion_id in criterion_ids:
        item = evidence.get(criterion_id)
        authentication = item.get("_source_authentication") if isinstance(item, dict) else None
        unsigned_evidence = (
            {key: value for key, value in item.items() if key != "_source_authentication"}
            if isinstance(item, dict)
            else {}
        )
        if (
            not isinstance(item, dict)
            or item.get("schema_version") != 1
            or item.get("kind") != "bureau.acceptance_evidence"
            or item.get("criterion_id") != criterion_id
            or not isinstance(authentication, dict)
            or authentication.get("schema_version") != 1
            or authentication.get("kind") != "bureau.acceptance_source_authentication"
            or authentication.get("criterion_id") != criterion_id
            or authentication.get("run_id") != run_id
            or authentication.get("task_id") != approval_task_id
            or authentication.get("task_sha256") != run.get("task_sha256")
            or authentication.get("plan_sha256") != run.get("plan_sha256")
            or authentication.get("envelope_sha256") != run.get("envelope_sha256")
            or authentication.get("evidence_sha256") != legacy.sha256_json(unsigned_evidence)
        ):
            raise RuntimeRefreshError(
                "authority-closeout-run-receipt-authentication-invalid",
                "succeeded authority run contains unauthenticated acceptance evidence",
                details={"run_id": run_id, "criterion_id": criterion_id},
            )
    return {
        "run_id": run_id,
        "receipt_sha256": receipt["receipt_sha256"],
        "task_sha256": run.get("task_sha256"),
        "plan_sha256": run.get("plan_sha256"),
        "envelope_sha256": run.get("envelope_sha256"),
    }


def _replace_task_id(value: Any, old: str, new: str) -> Any:
    if isinstance(value, str):
        return value.replace(old, new)
    if isinstance(value, list):
        return [_replace_task_id(item, old, new) for item in value]
    if isinstance(value, dict):
        return {key: _replace_task_id(item, old, new) for key, item in value.items()}
    return value


def _standby_acceptance_supported(authority: dict[str, Any]) -> bool:
    """Whether every no-run acceptance criterion needs only producible evidence."""
    acceptance_contract = authority.get("no_run_closeout_acceptance")
    criteria = (
        acceptance_contract.get("criteria") if isinstance(acceptance_contract, dict) else None
    )
    return (
        isinstance(criteria, dict)
        and bool(criteria)
        and all(
            isinstance(item, dict)
            and set(item.get("required_evidence", ()))
            <= RUNTIME_AUTHORITY_STANDBY_EVIDENCE_CLASSES
            for item in criteria.values()
        )
    )


def _standby_successor_spec(
    *,
    predecessor: dict[str, Any],
    authority: dict[str, Any],
    closeout: dict[str, Any],
    manifest_sha256: str,
    registry_tree_sha256: str,
) -> dict[str, Any]:
    """Build the deterministic, unbound, unconsumed next-release standby TaskSpec."""
    source_commit = closeout["source_commit"]
    successor_id = f"{RUNTIME_AUTHORITY_STANDBY_ID_PREFIX}{source_commit[:12].upper()}"
    if successor_id == predecessor["id"]:
        raise RuntimeRefreshError(
            "authority-successor-identity-invalid",
            "standby successor must not reuse the predecessor TaskSpec id",
        )
    successor_authority = {
        key: json.loads(json.dumps(authority[key]))
        for key in RUNTIME_AUTHORITY_STANDBY_AUTHORITY_FIELDS
        if key in authority
    }
    precondition = successor_authority["source_precondition"]
    precondition["registered_deployed_source_commit"] = source_commit
    precondition["registered_registry_source_commit"] = source_commit
    precondition["registered_manifest_sha256"] = manifest_sha256
    _validated_runtime_source_precondition(precondition)
    if not _standby_acceptance_supported(successor_authority):
        raise RuntimeRefreshError(
            "authority-successor-acceptance-unsupported",
            "standby successor can only retain evidence classes it can itself produce",
        )
    spec = {
        key: _replace_task_id(
            json.loads(json.dumps(predecessor[key])), predecessor["id"], successor_id
        )
        for key in (
            "schema_version",
            "initiative",
            "priority",
            "depends_on",
            "required_capabilities",
            "claims",
            "execution",
            "acceptance",
            "rollback",
        )
        if key in predecessor
    }
    spec["id"] = successor_id
    spec["state"] = "ready"
    spec["title"] = f"Single-use Bureau runtime refresh standby after {source_commit[:12]}"
    spec["goal"] = (
        "Authorize exactly one target-bound Bureau runtime refresh from the deployed "
        f"source {source_commit} to the next CI-green protected main descendant. "
        "Grants no queue, claim, dispatch or foreign-work authority."
    )
    spec["metadata"] = {
        "runtime_refresh_authority": successor_authority,
        "runtime_execution_context": json.loads(
            json.dumps(predecessor["metadata"]["runtime_execution_context"])
        ),
        "runtime_standby_successor": {
            "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
            "kind": RUNTIME_AUTHORITY_STANDBY_KIND,
            "predecessor_task_id": predecessor["id"],
            "predecessor_target_sha256": closeout["target_sha256"],
            "predecessor_intent_sha256": closeout["intent_sha256"],
            "predecessor_result_sha256": closeout["runtime_result_sha256"],
            "source_commit": source_commit,
            "manifest_sha256": manifest_sha256,
            "registry_tree_sha256": registry_tree_sha256,
            "does_not_establish": [
                "runtime effect or deployment of any later target",
                "permission to bypass observation, intent, lease or readback gates",
                "unattended end-to-end operation",
            ],
        },
    }
    return spec


def _ensure_standby_successor(
    *,
    store: Any,
    predecessor: dict[str, Any],
    closeout: dict[str, Any],
    intent: dict[str, Any],
    result: dict[str, Any],
    manifest_loader: Callable[[Path], tuple[dict[str, Any], str]],
) -> dict[str, Any]:
    """Idempotently register the single next standby after a verified closeout.

    Only called after closeout, lease release and readback were validated on
    this very invocation (fresh close or replay of a verified predecessor).
    """
    from . import task_specs

    _, authority = _runtime_authority_metadata(predecessor)
    if (
        authority.get("mode") != RUNTIME_AUTHORITY_MODE_SOURCE_PRECONDITION
        or authority.get("source_precondition") is None
    ):
        return {"status": "not_applicable", "reason": "predecessor-not-source-precondition"}
    if (
        closeout.get("kind") != RUNTIME_AUTHORITY_CLOSEOUT_KIND
        or closeout.get("status") != "verified"
        or predecessor.get("state") != "verified"
        or closeout.get("task_id") != predecessor.get("id")
        or closeout.get("source_commit") != intent.get("main_commit")
        or closeout.get("runtime_result_sha256") != result.get("result_sha256")
        or closeout.get("lease_binding_sha256")
        != result["lease_binding"]["lease_binding_sha256"]
    ):
        raise RuntimeRefreshError(
            "authority-successor-closeout-mismatch",
            "standby successor requires a verified closeout bound to this result and lease",
        )
    manifest, manifest_sha256 = manifest_loader(
        Path(intent["prefix"]).expanduser().resolve() / "deployment-manifest.json"
    )
    registry = registry_snapshot.canonical_registry_identity(manifest)
    if (
        manifest_sha256 != closeout["manifest_sha256"]
        or manifest.get("source_commit") != closeout["source_commit"]
        or registry.get("valid") is not True
        or registry.get("source_commit") != closeout["source_commit"]
        or not _is_sha256(registry.get("tree_sha256"))
    ):
        raise RuntimeRefreshError(
            "authority-successor-identity-mismatch",
            "deployed manifest or canonical Registry does not match the verified closeout",
        )
    if not _standby_acceptance_supported(authority):
        # One-off historical contract: verified closeout stays durable and valid.
        return {"status": "not_applicable", "reason": "unsupported-evidence-classes"}
    execution_context = (predecessor.get("metadata") or {}).get("runtime_execution_context")
    if not isinstance(execution_context, dict) or not execution_context:
        # Never fabricate executor authority: without it the standby is unusable.
        return {"status": "not_applicable", "reason": "missing-execution-context"}
    spec = _standby_successor_spec(
        predecessor=predecessor,
        authority=authority,
        closeout=closeout,
        manifest_sha256=manifest_sha256,
        registry_tree_sha256=registry["tree_sha256"],
    )
    successor_id = spec["id"]
    expected_sha256 = task_specs.task_spec_digest(spec)
    try:
        existing = store.task_spec(successor_id)
    except (legacy.StateError, OSError, sqlite3.Error) as exc:
        raise RuntimeRefreshError(
            "authority-state-store-invalid",
            "authoritative StateStore TaskSpec read failed",
            details={"task_id": successor_id, "error": str(exc)},
        ) from exc
    if existing is not None:
        # Later progression (bound, consumed, closed) is legitimate; only the
        # genesis revision must be exactly the deterministic standby.
        genesis = _read_authority_task_revision(store, successor_id, 1)
        if genesis.get("spec_sha256") != expected_sha256:
            raise RuntimeRefreshError(
                "authority-successor-drift",
                "existing standby successor differs from the deterministic genesis spec",
                details={"task_id": successor_id},
            )
        return {
            "status": "already_present",
            "task_id": successor_id,
            "revision": existing["revision"],
            "spec_sha256": existing["spec_sha256"],
            "state": existing["spec"].get("state"),
        }
    changed = _put_authority_task(
        store,
        spec,
        idempotency_key=f"{RUNTIME_AUTHORITY_STANDBY_IDEMPOTENCY_PREFIX}{successor_id}",
        expected_revision=None,
        source=RUNTIME_AUTHORITY_STANDBY_SOURCE,
    )
    readback = _read_authority_task(store, successor_id)
    if (
        readback.get("spec_sha256") != expected_sha256
        or readback.get("revision") != changed.get("revision")
    ):
        raise RuntimeRefreshError(
            "authority-successor-readback-failed",
            "standby successor readback differs from the CAS result",
        )
    return {
        "status": "created",
        "task_id": successor_id,
        "revision": readback["revision"],
        "spec_sha256": readback["spec_sha256"],
        "state": "ready",
    }


def _closeout_runtime_refresh_authority(
    *,
    historical_multi_use_incident: bool,
    state_root: Path,
    approval_task_id: str,
    target_sha256: str,
    intent_sha256: str,
    result_sha256: str,
    resource_db: Path = DEFAULT_GRABOWSKI_RESOURCE_DB,
    now: datetime | None = None,
    authority_store: Any | None = None,
    readback: Callable[..., dict[str, Any]] = readback_historical_install,
    scheduler_readback: Callable[..., dict[str, Any]] = readback_user_scheduler,
    create_successor_standby: bool = False,
    successor_manifest_loader: Callable[[Path], tuple[dict[str, Any], str]] = load_manifest,
) -> dict[str, Any]:
    """CAS-close a successful single-use authority that intentionally has no run."""
    current_time = now or utc_now()
    if not all(_is_sha256(value) for value in (target_sha256, intent_sha256, result_sha256)):
        raise RuntimeRefreshError(
            "authority-closeout-binding-invalid",
            "no-run closeout requires exact target, intent, and result digests",
        )
    resolved_state_root = state_root.expanduser().resolve()
    intent_path = resolved_state_root / "intents" / f"{intent_sha256}.json"
    started_path = resolved_state_root / "attempts" / target_sha256 / "started.json"
    effect_result_path = resolved_state_root / "attempts" / target_sha256 / "result.json"
    no_effect_result_path = (
        resolved_state_root / "no-effect-results" / f"{intent_sha256}.json"
    )
    result_path = (
        effect_result_path if effect_result_path.exists() else no_effect_result_path
    )
    intent = read_json(intent_path)
    verify_digest(intent, "intent_sha256")
    if (
        intent.get("intent_sha256") != intent_sha256
        or intent.get("approval_task_id") != approval_task_id
        or intent.get("target_sha256") != target_sha256
        or Path(str(intent.get("state_root", ""))).expanduser().resolve() != resolved_state_root
    ):
        raise RuntimeRefreshError(
            "authority-closeout-intent-mismatch",
            "persisted intent does not match the no-run closeout bindings",
        )
    created_at = intent.get("created_at")
    if not isinstance(created_at, str):
        raise RuntimeRefreshError(
            "authority-closeout-intent-invalid", "persisted intent creation time is invalid"
        )
    # Re-evaluate the immutable intent at its issuance time. Closeout may
    # legitimately happen after the short deployment intent has expired.
    validate_runtime_refresh_intent(intent_path, now=parse_time(created_at))
    result = _validate_result_for_intent(read_json(result_path), intent)
    if result.get("result_sha256") != result_sha256:
        raise RuntimeRefreshError(
            "authority-closeout-result-mismatch",
            "persisted result digest differs from the requested closeout",
        )
    deployed_success = (
        result.get("status") == "deployed" and result.get("effect_started") is True
    )
    no_effect_success = (
        result.get("status") == "already_current"
        and result.get("effect_started") is False
    )
    if not (deployed_success or no_effect_success):
        raise RuntimeRefreshError(
            "authority-closeout-result-not-successful",
            "no-run closeout requires deployed/effect-started or already-current/no-effect success",
            details={
                "status": result.get("status"),
                "effect_started": result.get("effect_started"),
            },
        )
    effect_history = _runtime_authority_effect_history(resolved_state_root, approval_task_id)
    requested_effect = {
        "intent_sha256": intent_sha256,
        "target_sha256": target_sha256,
        "result_sha256": result_sha256,
    }
    matching_effects = [
        item
        for item in effect_history
        if all(item.get(key) == value for key, value in requested_effect.items())
    ]
    conflicting_effects = [
        item
        for item in effect_history
        if not all(item.get(key) == value for key, value in requested_effect.items())
    ]
    if deployed_success:
        if len(matching_effects) != 1:
            raise RuntimeRefreshError(
                "authority-closeout-history-mismatch",
                "requested deployed result is not uniquely represented in authority history",
                details={"requested": requested_effect, "effects": effect_history},
            )
        if conflicting_effects and not historical_multi_use_incident:
            raise RuntimeRefreshError(
                "authority-closeout-historical-multi-use",
                (
                    "single-use runtime authority has other effect-started attempts and "
                    "cannot be verified by one no-run closeout"
                ),
                details={"requested": requested_effect, "conflicts": conflicting_effects},
            )
        if historical_multi_use_incident and not conflicting_effects:
            raise RuntimeRefreshError(
                "authority-incident-closeout-multi-use-required",
                "incident closeout requires at least two distinct effect-started attempts",
                details={"requested": requested_effect, "effects": effect_history},
            )
    elif historical_multi_use_incident:
        raise RuntimeRefreshError(
            "authority-incident-closeout-effect-required",
            "incident closeout requires a deployed effect-started result",
        )
    elif effect_history:
        raise RuntimeRefreshError(
            "authority-closeout-no-effect-history-conflict",
            "already-current no-effect closeout cannot coexist with effect-started history",
            details={"effects": effect_history},
        )
    if deployed_success:
        started = read_json(started_path)
        verify_digest(started, "start_sha256")
        if (
            started.get("schema_version") != SCHEMA_VERSION
            or started.get("kind") != "bureau_runtime_refresh_attempt_start"
            or started.get("intent_sha256") != intent_sha256
            or started.get("target_sha256") != target_sha256
            or started.get("main_commit") != intent.get("main_commit")
            or started.get("lease_binding") != result.get("lease_binding")
        ):
            raise RuntimeRefreshError(
                "authority-closeout-start-mismatch",
                "attempt start receipt does not match the deployed result",
            )
    elif started_path.exists():
        raise RuntimeRefreshError(
            "authority-closeout-no-effect-start-conflict",
            "already-current no-effect result must not occupy the effect-attempt ledger",
        )
    if deployed_success:
        install_receipt = result.get("install_receipt")
        persisted_readback = result.get("readback")
        if not isinstance(install_receipt, dict) or not isinstance(persisted_readback, dict):
            raise RuntimeRefreshError(
                "authority-closeout-result-invalid",
                "deployed result lacks installer or immutable readback evidence",
            )
        current_readback = readback(
            expected_commit=intent["main_commit"],
            prefix=Path(intent["prefix"]).expanduser().resolve(),
            bin_dir=Path(intent["bin_dir"]).expanduser().resolve(),
            install_receipt=install_receipt,
        )
        closeout_manifest_sha256 = persisted_readback.get("manifest_sha256")
    else:
        persisted_readback = result.get("scheduler")
        closeout_manifest_sha256 = result.get("manifest_sha256")
        if (
            not isinstance(persisted_readback, dict)
            or not _is_sha256(closeout_manifest_sha256)
        ):
            raise RuntimeRefreshError(
                "authority-closeout-result-invalid",
                "already-current result lacks scheduler or manifest evidence",
            )
        current_readback = scheduler_readback(
            persisted_readback, expected_commit=intent["main_commit"]
        )
    readback_matches = (
        _install_closeout_readbacks_match(
            persisted_readback, current_readback, install_receipt
        )
        if deployed_success
        else _scheduler_closeout_readbacks_match(persisted_readback, current_readback)
    )
    if not readback_matches:
        raise RuntimeRefreshError(
            "authority-closeout-readback-drift",
            "current runtime readback differs from the successful result",
        )
    current_readback_sha256 = sha256_bytes(canonical_bytes(current_readback))
    store = _closeout_authority_store(intent, authority_store)
    try:
        task_runs = [run for run in store.list_runs() if run.get("task_id") == approval_task_id]
    except (legacy.StateError, OSError, sqlite3.Error) as exc:
        raise RuntimeRefreshError(
            "authority-closeout-run-read-failed",
            "Bureau run readback failed closed",
            details={"error": str(exc)},
        ) from exc
    terminal_run = _validated_terminal_authority_run(
        store=store, approval_task_id=approval_task_id, task_runs=task_runs
    )
    state_store_health = _validate_state_store_health(store)
    release = validate_released_lease_binding(
        intent=intent,
        result=result,
        resource_db=resource_db,
        now=current_time,
    )
    current = _read_authority_task(store, approval_task_id)
    spec = current["spec"]
    metadata, authority = _runtime_authority_metadata(spec)
    existing_incident_value = metadata.get("runtime_incident_closeout")
    if existing_incident_value is not None:
        existing_incident = _validated_runtime_incident_closeout(existing_incident_value)
        try:
            incident_authority_spec = store.task_spec_by_digest(
                approval_task_id, existing_incident["authority_spec_sha256"]
            )
        except (legacy.StateError, OSError, sqlite3.Error) as exc:
            raise RuntimeRefreshError(
                "authority-incident-closeout-authority-binding-invalid",
                "cannot prove incident closeout against StateStore TaskSpec history",
                details={"error": str(exc)},
            ) from exc
        if (
            incident_authority_spec is None
            or incident_authority_spec.get("revision")
            != existing_incident["authority_revision"]
        ):
            raise RuntimeRefreshError(
                "authority-incident-closeout-authority-binding-invalid",
                "incident closeout authority revision/digest is not historical TaskSpec truth",
                details={
                    "authority_revision": existing_incident["authority_revision"],
                    "authority_spec_sha256": existing_incident["authority_spec_sha256"],
                    "historical_revision": (
                        incident_authority_spec.get("revision")
                        if isinstance(incident_authority_spec, dict)
                        else None
                    ),
                },
            )
        historical_release = {
            key: value for key, value in release.items() if key != "lease_release_sha256"
        }
        historical_release["observed_at"] = existing_incident["closed_at"]
        historical_release_sha256 = sha256_bytes(canonical_bytes(historical_release))
        expected_pairs = {
            "task_id": approval_task_id,
            "target_sha256": target_sha256,
            "intent_sha256": intent_sha256,
            "runtime_result_sha256": result_sha256,
            "source_commit": intent["main_commit"],
            "manifest_sha256": closeout_manifest_sha256,
            "readback_sha256": current_readback_sha256,
            "lease_binding_sha256": result["lease_binding"]["lease_binding_sha256"],
            "lease_release_sha256": historical_release_sha256,
        }
        mismatched_incident_bindings = {
            key: {"expected": value, "incident_closeout": existing_incident.get(key)}
            for key, value in expected_pairs.items()
            if existing_incident.get(key) != value
        }
        if mismatched_incident_bindings:
            raise RuntimeRefreshError(
                "authority-incident-closeout-replay-mismatch",
                "incident closeout is bound to other evidence",
                details={"mismatched": mismatched_incident_bindings},
            )
        incident_provenance, incident_provenance_sha256 = (
            _runtime_incident_provenance_receipts(authority)
        )
        incident_consumption = incident_provenance["consumption"]
        incident_binding = incident_provenance["target_binding_receipt"]
        result_authority = result.get("authority_task_spec")
        if result_authority is not None:
            if not isinstance(result_authority, dict):
                raise RuntimeRefreshError(
                    "authority-incident-closeout-provenance-drift",
                    "modern incident result authority binding is malformed",
                )
            result_binding = _validated_authority_target_binding(
                result_authority.get("target_binding_receipt")
            )
            expected_result_authority = {
                "task_id": approval_task_id,
                "authority_revision": existing_incident["authority_revision"],
                "authority_spec_sha256": existing_incident["authority_spec_sha256"],
            }
            mismatched_result_authority = {
                key: {"expected": value, "result_authority": result_authority.get(key)}
                for key, value in expected_result_authority.items()
                if result_authority.get(key) != value
            }
            if mismatched_result_authority:
                raise RuntimeRefreshError(
                    "authority-incident-closeout-provenance-drift",
                    "modern incident result authority differs from closeout authority",
                    details={"mismatched": mismatched_result_authority},
                )
            if incident_binding != result_binding or incident_consumption is None:
                raise RuntimeRefreshError(
                    "authority-incident-closeout-provenance-drift",
                    "modern incident replay lost its result-bound operational provenance",
                    details={
                        "target_binding_present": incident_binding is not None,
                        "consumption_present": incident_consumption is not None,
                    },
                )
        if incident_consumption is not None:
            expected_incident_consumption = {
                "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
                "kind": RUNTIME_AUTHORITY_CONSUMPTION_KIND,
                "status": "consumed",
                "task_id": approval_task_id,
                "authority_revision": existing_incident["authority_revision"],
                "authority_spec_sha256": existing_incident["authority_spec_sha256"],
                "target_sha256": target_sha256,
                "intent_sha256": intent_sha256,
                "result_sha256": result_sha256,
                "consumed_at": incident_consumption["consumed_at"],
            }
            if incident_consumption != expected_incident_consumption:
                raise RuntimeRefreshError(
                    "authority-consumption-mismatch",
                    "retained incident consumption differs from canonical closeout evidence",
                    details={
                        "expected": expected_incident_consumption,
                        "observed": incident_consumption,
                    },
                )
        if incident_binding is not None:
            expected_incident_binding = {
                "task_id": approval_task_id,
                "authority_revision": existing_incident["authority_revision"],
                "authority_spec_sha256": existing_incident["authority_spec_sha256"],
                "target_sha256": target_sha256,
                "intent_sha256": intent_sha256,
            }
            mismatched_incident_receipt = {
                key: {"expected": value, "target_binding_receipt": incident_binding.get(key)}
                for key, value in expected_incident_binding.items()
                if incident_binding.get(key) != value
            }
            if mismatched_incident_receipt:
                raise RuntimeRefreshError(
                    "authority-target-binding-mismatch",
                    "retained incident target binding differs from canonical closeout evidence",
                    details={"mismatched": mismatched_incident_receipt},
                )
        if (
            existing_incident["provenance_receipts_sha256"]
            != incident_provenance_sha256
        ):
            raise RuntimeRefreshError(
                "authority-incident-closeout-provenance-drift",
                "incident closeout provenance receipt presence or content changed",
                details={
                    "stored_provenance_receipts_sha256": existing_incident[
                        "provenance_receipts_sha256"
                    ],
                    "current_provenance_receipts_sha256": incident_provenance_sha256,
                },
            )
        current_effect_history_sha256 = sha256_bytes(canonical_bytes(effect_history))
        if (
            existing_incident["effect_history_sha256"] != current_effect_history_sha256
            or existing_incident["effect_count"] != len(effect_history)
            or existing_incident["conflicting_effect_count"] != len(conflicting_effects)
        ):
            raise RuntimeRefreshError(
                "authority-incident-closeout-history-drift",
                "incident closeout no longer matches the complete historical effect ledger",
                details={
                    "stored_effect_history_sha256": existing_incident[
                        "effect_history_sha256"
                    ],
                    "current_effect_history_sha256": current_effect_history_sha256,
                    "stored_effect_count": existing_incident["effect_count"],
                    "current_effect_count": len(effect_history),
                    "stored_conflicting_effect_count": existing_incident[
                        "conflicting_effect_count"
                    ],
                    "current_conflicting_effect_count": len(conflicting_effects),
                },
            )
        if spec.get("state") != "superseded":
            raise RuntimeRefreshError(
                "authority-incident-closeout-state-conflict",
                "incident closeout evidence exists on a non-superseded TaskSpec",
            )
        if not historical_multi_use_incident:
            raise RuntimeRefreshError(
                "authority-closeout-historical-multi-use-superseded",
                "multi-use authority was terminalized as an incident, not verified",
            )
        return {
            "task_id": approval_task_id,
            "revision": current["revision"],
            "spec_sha256": current["spec_sha256"],
            "closeout": existing_incident,
            "idempotent_replay": True,
        }
    existing_closeout_value = metadata.get("runtime_closeout")
    if existing_closeout_value is not None:
        if historical_multi_use_incident:
            raise RuntimeRefreshError(
                "authority-incident-closeout-already-verified",
                "verified authority cannot be reclassified as a multi-use incident",
            )
        existing_closeout = _validated_runtime_closeout(existing_closeout_value)
        _validate_no_run_acceptance_replay_binding(
            store=store,
            current=current,
            spec=spec,
            authority=authority,
            closeout=existing_closeout,
        )
        expected_pairs = {
            "task_id": approval_task_id,
            "target_sha256": target_sha256,
            "intent_sha256": intent_sha256,
            "runtime_result_sha256": result_sha256,
            "lease_binding_sha256": result["lease_binding"]["lease_binding_sha256"],
        }
        if any(existing_closeout.get(key) != value for key, value in expected_pairs.items()):
            raise RuntimeRefreshError(
                "authority-closeout-replay-mismatch",
                "terminal TaskSpec closeout is bound to other evidence",
            )
        if spec.get("state") != "verified":
            raise RuntimeRefreshError(
                "authority-closeout-state-conflict",
                "closeout evidence exists on a non-verified TaskSpec",
            )
        replayed = {
            "task_id": approval_task_id,
            "revision": current["revision"],
            "spec_sha256": current["spec_sha256"],
            "closeout": existing_closeout,
            "idempotent_replay": True,
        }
        if create_successor_standby:
            replayed["successor_standby"] = _ensure_standby_successor(
                store=store,
                predecessor=spec,
                closeout=existing_closeout,
                intent=intent,
                result=result,
                manifest_loader=successor_manifest_loader,
            )
        return replayed
    if spec.get("state") in legacy.TERMINAL_TASK_STATES:
        raise RuntimeRefreshError(
            "authority-task-terminal",
            "terminal TaskSpec has no matching canonical runtime closeout",
            details={"state": spec.get("state")},
        )
    intent_authority = intent.get("authority_task_spec")
    if isinstance(intent_authority, dict):
        baseline = _intent_authority_record(intent)
    else:
        baseline = {
            "task_id": approval_task_id,
            "revision": current["revision"],
            "spec_sha256": current["spec_sha256"],
            "target_sha256": target_sha256,
        }
    expected_consumption = {
        "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
        "kind": RUNTIME_AUTHORITY_CONSUMPTION_KIND,
        "status": "consumed",
        "task_id": approval_task_id,
        "authority_revision": baseline["revision"],
        "authority_spec_sha256": baseline["spec_sha256"],
        "target_sha256": target_sha256,
        "intent_sha256": intent_sha256,
        "result_sha256": result_sha256,
        "consumed_at": isoformat(current_time),
    }
    existing_consumption_value = authority.get("consumption")
    if existing_consumption_value is not None:
        existing_consumption = _validated_authority_consumption(existing_consumption_value)
        comparable = dict(expected_consumption)
        comparable["consumed_at"] = existing_consumption["consumed_at"]
        if existing_consumption != comparable:
            raise RuntimeRefreshError(
                "authority-consumption-mismatch",
                "TaskSpec consumption differs from no-run closeout evidence",
            )
        expected_consumption = existing_consumption
    elif historical_multi_use_incident:
        expected_consumption = None
    else:
        authority["consumption"] = expected_consumption
    binding_value = authority.get("target_binding_receipt")
    if binding_value is not None:
        binding_record = _validated_authority_target_binding(binding_value)
        if (
            binding_record["task_id"] != approval_task_id
            or binding_record["target_sha256"] != target_sha256
            or binding_record["intent_sha256"] != intent_sha256
        ):
            raise RuntimeRefreshError(
                "authority-target-binding-mismatch",
                "TaskSpec target binding differs from no-run closeout evidence",
            )
    elif not historical_multi_use_incident:
        authority["target_binding_receipt"] = {
            "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
            "kind": RUNTIME_AUTHORITY_BINDING_KIND,
            "task_id": approval_task_id,
            "authority_revision": baseline["revision"],
            "authority_spec_sha256": baseline["spec_sha256"],
            "target_sha256": target_sha256,
            "intent_sha256": intent_sha256,
            "bound_at": isoformat(current_time),
        }
    validate_authoritative_runtime_refresh_task(
        store=store,
        approval_task_id=approval_task_id,
        target_sha256=target_sha256,
        expected_intent_sha256=intent_sha256,
        allow_bound_intent=True,
        expected_consumption=expected_consumption,
        target_main_commit=intent["main_commit"],
    )
    live_verifier_evidence = (
        _live_verifier_closeout_evidence(intent=intent, result=result)
        if not historical_multi_use_incident and _required_post_refresh_verifier_contract(spec)
        else None
    )
    if historical_multi_use_incident:
        _, provenance_receipts_sha256 = _runtime_incident_provenance_receipts(authority)
        closeout = {
            "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
            "kind": RUNTIME_AUTHORITY_INCIDENT_CLOSEOUT_KIND,
            "status": "superseded",
            "task_id": approval_task_id,
            "authority_revision": baseline["revision"],
            "authority_spec_sha256": baseline["spec_sha256"],
            "target_sha256": target_sha256,
            "intent_sha256": intent_sha256,
            "runtime_result_sha256": result_sha256,
            "source_commit": intent["main_commit"],
            "manifest_sha256": closeout_manifest_sha256,
            "readback_sha256": current_readback_sha256,
            "lease_binding_sha256": result["lease_binding"]["lease_binding_sha256"],
            "lease_release_sha256": release["lease_release_sha256"],
            "provenance_receipts_sha256": provenance_receipts_sha256,
            "effect_history_sha256": sha256_bytes(canonical_bytes(effect_history)),
            "effect_count": len(effect_history),
            "conflicting_effect_count": len(conflicting_effects),
            "closed_at": isoformat(current_time),
            "does_not_establish": [
                "legitimate_single_use_verification",
                "retroactive_effect_legitimation",
                "runtime_replay_authority",
                "synthetic_run_authority",
                "future_runtime_health",
            ],
        }
    else:
        available_acceptance_evidence = {
            "approval-intent",
            "runtime-result",
            "single-use-history",
            "immutable-readback",
            "state-store-integrity",
            "lease-release",
            "run-lifecycle",
        }
        current_source_precondition = _validated_runtime_source_precondition(
            authority.get("source_precondition")
        )
        if current_source_precondition is not None:
            if intent.get("source_precondition") != current_source_precondition:
                raise RuntimeRefreshError(
                    "authority-closeout-source-precondition-unproven",
                    "historical intent did not bind the current source-precondition contract",
                )
            _validate_source_precondition_result_evidence(result, intent)
            available_acceptance_evidence.add("source-precondition")
        publication_adoption = _validated_protected_publication_adoption_contract(spec)
        if publication_adoption is not None:
            _prove_protected_publication_adoption(
                store=store,
                spec=spec,
                approval_task_id=approval_task_id,
                target_main_commit=intent["main_commit"],
            )
            available_acceptance_evidence.add("protected-publication-adoption")
        registry_resource_intake = _validated_registry_resource_intake_contract(spec)
        if registry_resource_intake is not None:
            if deployed_success:
                resource_install_receipt = result.get("install_receipt")
                if not isinstance(resource_install_receipt, dict):
                    raise RuntimeRefreshError(
                        "authority-closeout-registry-resource-intake-unproven",
                        "deployed result lacks the Registry root needed for typed intake evidence",
                    )
                registry_root = Path(
                    str(resource_install_receipt.get("canonical_registry_root", ""))
                )
            else:
                current_manifest, current_manifest_sha256 = load_manifest(
                    Path(intent["prefix"]).expanduser().resolve()
                    / "deployment-manifest.json"
                )
                if (
                    current_manifest_sha256 != closeout_manifest_sha256
                    or current_manifest.get("source_commit") != intent["main_commit"]
                ):
                    raise RuntimeRefreshError(
                        "authority-closeout-registry-resource-intake-unproven",
                        "already-current manifest does not bind the runtime target Registry",
                    )
                registry_root = Path(
                    str(current_manifest.get("canonical_registry_root", ""))
                )
            _prove_registry_resource_intake(
                store=store,
                spec=spec,
                registry_root=registry_root,
            )
            available_acceptance_evidence.add("registry-resource-intake")
        acceptance_evidence = _build_no_run_acceptance_evidence(
            spec=spec,
            authority=authority,
            task_id=approval_task_id,
            task_spec_sha256=current["spec_sha256"],
            available_evidence=available_acceptance_evidence,
            runtime_result_sha256=result_sha256,
            readback_sha256=current_readback_sha256,
            lease_release_sha256=release["lease_release_sha256"],
            effect_history=effect_history,
            state_store_health=state_store_health,
            terminal_run=terminal_run,
        )
        closeout = {
            "schema_version": RUNTIME_AUTHORITY_SCHEMA_VERSION,
            "kind": RUNTIME_AUTHORITY_CLOSEOUT_KIND,
            "status": "verified",
            "task_id": approval_task_id,
            "authority_revision": baseline["revision"],
            "authority_spec_sha256": baseline["spec_sha256"],
            "target_sha256": target_sha256,
            "intent_sha256": intent_sha256,
            "runtime_result_sha256": result_sha256,
            "source_commit": intent["main_commit"],
            "manifest_sha256": closeout_manifest_sha256,
            "readback_sha256": current_readback_sha256,
            "lease_binding_sha256": result["lease_binding"]["lease_binding_sha256"],
            "lease_release_sha256": release["lease_release_sha256"],
            "acceptance_evidence": acceptance_evidence,
            "closed_at": isoformat(current_time),
            "does_not_establish": [
                "retroactive_claim_authority",
                "synthetic_run_authority",
                "runtime_authority_for_later_targets",
                "future_runtime_health",
            ],
        }
        if live_verifier_evidence is not None:
            closeout["live_verifier_evidence"] = live_verifier_evidence
    mutated = json.loads(json.dumps(spec))
    mutated_metadata = mutated["metadata"]
    mutated_authority = mutated_metadata["runtime_refresh_authority"]
    if not historical_multi_use_incident:
        mutated_authority["target_binding_receipt"] = authority["target_binding_receipt"]
        mutated_authority["consumption"] = expected_consumption
    if historical_multi_use_incident:
        mutated["state"] = "superseded"
        mutated_metadata["runtime_incident_closeout"] = closeout
        idempotency_key = (
            f"runtime-refresh-multi-use-incident-closeout:{approval_task_id}:{result_sha256}"
        )
        mutation_source = "runtime-refresh-multi-use-incident-closeout"
        closeout_field = "runtime_incident_closeout"
        expected_terminal_state = "superseded"
        closeout_validator = _validated_runtime_incident_closeout
    else:
        mutated["state"] = "verified"
        mutated_metadata["runtime_closeout"] = closeout
        idempotency_key = f"runtime-refresh-no-run-closeout:{approval_task_id}:{result_sha256}"
        mutation_source = "runtime-refresh-no-run-closeout"
        closeout_field = "runtime_closeout"
        expected_terminal_state = "verified"
        closeout_validator = _validated_runtime_closeout
    changed = _put_authority_task(
        store,
        mutated,
        idempotency_key=idempotency_key,
        expected_revision=current["revision"],
        source=mutation_source,
    )
    readback_task = _read_authority_task(store, approval_task_id)
    observed_closeout = closeout_validator(
        readback_task["spec"]["metadata"].get(closeout_field)
    )
    if (
        readback_task.get("revision") != changed.get("revision")
        or readback_task.get("spec_sha256") != changed.get("spec_sha256")
        or readback_task["spec"].get("state") != expected_terminal_state
        or observed_closeout != closeout
    ):
        raise RuntimeRefreshError(
            "authority-closeout-readback-failed",
            "terminal TaskSpec readback differs from the closeout CAS result",
        )
    _validate_state_store_health(store)
    closed = {
        "task_id": approval_task_id,
        "revision": readback_task["revision"],
        "spec_sha256": readback_task["spec_sha256"],
        "closeout": observed_closeout,
        "idempotent_replay": False,
    }
    if create_successor_standby and not historical_multi_use_incident:
        # The closeout above is durable; a failure here is recovered by replaying it.
        closed["successor_standby"] = _ensure_standby_successor(
            store=store,
            predecessor=readback_task["spec"],
            closeout=observed_closeout,
            intent=intent,
            result=result,
            manifest_loader=successor_manifest_loader,
        )
    return closed



def reconcile_after_effect_unclear_runtime_refresh_authority(
    *,
    state_root: Path,
    approval_task_id: str,
    expected_revision: int,
    expected_spec_sha256: str,
    intent_sha256: str,
    result_sha256: str,
    source_repository: Path,
    authority_store: Any | None = None,
    create_record: bool = False,
) -> dict[str, Any]:
    """Authenticate one original unclear/effect-started install, without replay.

    A dedicated CREATE-ONLY evidence record is not a terminal TaskSpec closeout.
    The original live-verifier acceptance contract still governs verified closeout.
    """
    if (
        not isinstance(expected_revision, int)
        or isinstance(expected_revision, bool)
        or expected_revision < 1
        or not all(_is_sha256(x) for x in (
            expected_spec_sha256, intent_sha256, result_sha256
        ))
    ):
        raise RuntimeRefreshError(
            "after-effect-unclear-binding-invalid",
            "exact original TaskSpec revision, intent and result digests are required",
        )
    root = state_root.expanduser().resolve()
    intent_path = root / "intents" / f"{intent_sha256}.json"
    intent = read_json(intent_path)
    verify_digest(intent, "intent_sha256")
    if (
        intent.get("intent_sha256") != intent_sha256
        or intent.get("approval_task_id") != approval_task_id
        or Path(str(intent.get("state_root", ""))).expanduser().resolve() != root
        or not _is_sha256(intent.get("target_sha256"))
    ):
        raise RuntimeRefreshError(
            "after-effect-unclear-intent-mismatch",
            "the immutable intent is not bound to this original TaskSpec",
        )
    validate_runtime_refresh_intent(intent_path, now=parse_time(intent["created_at"]))
    target = intent["target_sha256"]
    started_path = root / "attempts" / target / "started.json"
    result_path = root / "attempts" / target / "result.json"
    result = _validate_result_for_intent(read_json(result_path), intent)
    if (
        result.get("result_sha256") != result_sha256
        or result.get("status") != "unclear"
        or result.get("effect_started") is not True
        or not isinstance(result.get("error"), dict)
    ):
        raise RuntimeRefreshError(
            "after-effect-unclear-result-invalid",
            "only the matching original unclear/effect-started result qualifies",
        )
    started = read_json(started_path)
    verify_digest(started, "start_sha256")
    if (
        started.get("intent_sha256") != intent_sha256
        or started.get("target_sha256") != target
        or started.get("effect_started") is not False
        or started.get("lease_binding") != result.get("lease_binding")
        or parse_time(started["started_at"]) > parse_time(result["finished_at"])
    ):
        raise RuntimeRefreshError(
            "after-effect-unclear-start-mismatch",
            "original start journal is not bound to the failed installer attempt",
        )
    lease = result.get("lease_binding")
    if not isinstance(lease, dict):
        raise RuntimeRefreshError(
            "after-effect-unclear-lease-binding-invalid", "historical lease binding is absent",
        )
    material = {k: v for k, v in lease.items() if k != "lease_binding_sha256"}
    if (
        lease.get("lease_binding_sha256") != sha256_bytes(canonical_bytes(material))
        or lease.get("resource_keys") != intent.get("required_resource_keys")
    ):
        raise RuntimeRefreshError(
            "after-effect-unclear-lease-binding-invalid", "historical lease digest drift",
        )
    store = authority_store or _default_read_only_authority_store()
    if getattr(store, "read_only", False) is not True:
        raise RuntimeRefreshError(
            "after-effect-unclear-store-not-readonly",
            "reconciliation must read the original StateStore without mutation",
        )
    if _authority_store_binding(store) != intent.get("authority_state_store"):
        raise RuntimeRefreshError(
            "after-effect-unclear-store-mismatch", "original intent StateStore binding drift",
        )
    current = _read_authority_task(store, approval_task_id)
    if (
        current["revision"] != expected_revision
        or current["spec_sha256"] != expected_spec_sha256
        or current["spec"]["state"] != "ready"
    ):
        raise RuntimeRefreshError(
            "after-effect-unclear-taskspec-drift", "original ready TaskSpec changed",
        )
    metadata, authority = _runtime_authority_metadata(current["spec"])
    _validate_runtime_refresh_authority_contract(
        spec=current["spec"], approval_task_id=approval_task_id, allow_planned=False
    )
    if any(value is not None for value in (
        authority.get("consumption"), metadata.get("runtime_closeout"),
        metadata.get("runtime_incident_closeout"),
        metadata.get("runtime_unused_authority_closeout"),
    )):
        raise RuntimeRefreshError(
            "after-effect-unclear-already-terminal",
            "used or terminal authority cannot be reclassified as a fresh unclear effect",
        )
    baseline = intent.get("authority_task_spec")
    if not isinstance(baseline, dict):
        raise RuntimeRefreshError(
            "after-effect-unclear-intent-authority-missing",
            "the historical intent lacks its original TaskSpec CAS binding",
        )
    historic = _read_authority_task_revision(store, approval_task_id, baseline["revision"])
    binding = _validated_authority_target_binding(authority.get("target_binding_receipt"))
    if (
        historic["spec_sha256"] != baseline.get("spec_sha256")
        or binding.get("task_id") != approval_task_id
        or binding.get("authority_revision") != historic["revision"]
        or binding.get("authority_spec_sha256") != historic["spec_sha256"]
        or binding.get("target_sha256") != target
        or binding.get("intent_sha256") != intent_sha256
        or result.get("authority_task_spec", {}).get("spec_sha256")
        != expected_spec_sha256
    ):
        raise RuntimeRefreshError(
            "after-effect-unclear-authority-drift",
            "the original target binding, pre-effect TaskSpec, and result disagree",
        )
    history = _runtime_authority_effect_history(root, approval_task_id)
    if history != [{
        "intent_sha256": intent_sha256,
        "target_sha256": target,
        "result_sha256": result_sha256,
        "status": "unclear",
        "main_commit": intent["main_commit"],
    }]:
        raise RuntimeRefreshError(
            "after-effect-unclear-multiple-effects",
            "exactly one result-bound historical effect must be authenticated",
            details={"effect_count": len(history)},
        )
    prefix = Path(intent["prefix"]).expanduser().resolve()
    receipts_root = prefix / "receipts"
    if receipts_root.is_symlink() or not receipts_root.is_dir():
        raise RuntimeRefreshError(
            "after-effect-unclear-receipt-root-invalid", "receipt root is not a real directory",
        )
    candidates = sorted(receipts_root.glob(f"{intent['main_commit'][:12]}-src*-*.json"))
    if len(candidates) > MAX_RUNTIME_BACKUP_ARTIFACT_DIRS or any(
        path.is_symlink() or not path.is_file() for path in candidates
    ):
        raise RuntimeRefreshError(
            "after-effect-unclear-receipt-scan-invalid", "receipt scan is unsafe or unbounded",
        )
    matching = [(path, read_json(path)) for path in candidates]
    matching = [
        (path, receipt) for path, receipt in matching
        if receipt.get("runtime_approval") == intent
    ]
    if len(matching) != 1:
        raise RuntimeRefreshError(
            "after-effect-unclear-receipt-ambiguous",
            "exactly one independently persisted installer receipt must bind the original intent",
            details={"count": len(matching)},
        )
    receipt_path, receipt = matching[0]
    if (
        receipt_path.read_bytes() != canonical_bytes(receipt)
        or receipt.get("kind") != "bureau_runtime_install_receipt"
        or receipt.get("release_id", "").split("-src")[0] != intent["main_commit"][:12]
        or not _is_sha256(receipt.get("manifest_sha256"))
        or not (
            parse_time(started["started_at"])
            <= parse_time(receipt["installed_at"])
            <= parse_time(result["finished_at"])
        )
    ):
        raise RuntimeRefreshError(
            "after-effect-unclear-receipt-invalid",
            "the intent-bound historical install receipt is not canonical or temporally valid",
        )
    backups_root = prefix / "backups"
    if backups_root.is_symlink() or not backups_root.is_dir():
        raise RuntimeRefreshError(
            "after-effect-unclear-backup-root-invalid", "historical backup root is unsafe",
        )
    backups = sorted(backups_root.iterdir())
    if len(backups) > MAX_RUNTIME_BACKUP_ARTIFACT_DIRS or any(
        item.is_symlink() for item in backups
    ):
        raise RuntimeRefreshError(
            "after-effect-unclear-backup-scan-invalid", "historical backup scan is unsafe",
        )
    originals = [
        path for path in [prefix] + [p for p in backups if p.is_dir()]
        if (path / "deployment-manifest.json").is_file()
        and not (path / "deployment-manifest.json").is_symlink()
        and sha256_bytes((path / "deployment-manifest.json").read_bytes())
        == receipt["manifest_sha256"]
    ]
    if not originals:
        raise RuntimeRefreshError(
            "after-effect-unclear-original-manifest-missing",
            "the original installer manifest is not retained",
        )
    snapshot = originals[0]
    manifest, manifest_sha256 = load_manifest(snapshot / "deployment-manifest.json")
    if manifest.get("source_commit") != intent["main_commit"] or any(
        manifest.get(field) != receipt.get(field)
        for field in (
            "release_id", "package_tree_sha256", "canonical_registry_root",
            "canonical_registry_tree_sha256", "runtime_approval",
            "installed_at", "rollback", "scheduler",
        )
    ):
        raise RuntimeRefreshError(
            "after-effect-unclear-manifest-drift",
            "historical manifest and its original installer receipt do not agree",
        )
    release = _historical_nonsymlink_path(
        Path(manifest["immutable_release_path"]), label="historical immutable release",
    )
    if (
        release != prefix / "releases" / receipt["release_id"]
        or not release.is_dir()
        or _historical_package_tree_sha256(release) != receipt["package_tree_sha256"]
        or _historical_artifact_sha256(
            Path(manifest["module_path"]), label="historical runtime module"
        ) != manifest.get("module_sha256")
    ):
        raise RuntimeRefreshError(
            "after-effect-unclear-package-drift",
            "historical immutable release or runtime module differs from installer receipt",
        )
    registry = registry_snapshot.canonical_registry_identity(manifest)
    if (
        registry.get("valid") is not True
        or registry.get("source_commit") != intent["main_commit"]
        or registry.get("tree_sha256") != receipt["canonical_registry_tree_sha256"]
    ):
        raise RuntimeRefreshError(
            "after-effect-unclear-registry-drift",
            "historical Registry snapshot does not authenticate the installed release",
        )
    archived = Path(intent["bin_dir"]) if snapshot == prefix else snapshot
    launchers = (
        ("bureau", "launcher_sha256"),
        ("bureau-runtime-refresh", "runtime_refresh_launcher_sha256"),
        ("bureau-status-capsule", "status_capsule_launcher_sha256"),
    )
    hashes = {
        name: _historical_artifact_sha256(archived / name, label=name)
        for name, _field in launchers
    }
    if any(hashes[name] != receipt[field] for name, field in launchers[1:]):
        raise RuntimeRefreshError(
            "after-effect-unclear-launcher-drift",
            "both retained historical control launchers must match the installer receipt",
        )
    current_runtime = _current_runtime_continuity(
        prefix=prefix,
        intended_main_commit=intent["main_commit"],
        source_repository=source_repository,
    )
    health = _validate_state_store_health(store)
    record = bind_digest({
        "schema_version": 1,
        "kind": "bureau_runtime_refresh_after_effect_unclear_reconciliation",
        "status": "historical_effect_authenticated",
        "task_id": approval_task_id,
        "original_taskspec_revision": expected_revision,
        "original_taskspec_sha256": expected_spec_sha256,
        "original_intent_sha256": intent_sha256,
        "original_result_sha256": result_sha256,
        "original_started_sha256": started["start_sha256"],
        "effect_history_sha256": sha256_bytes(canonical_bytes(history)),
        "installer_receipt_file_sha256": sha256_bytes(receipt_path.read_bytes()),
        "installer_receipt_path": str(receipt_path),
        "installed_at": receipt["installed_at"],
        "historical_source_commit": intent["main_commit"],
        "historical_release_id": receipt["release_id"],
        "historical_manifest_sha256": manifest_sha256,
        "historical_package_tree_sha256": receipt["package_tree_sha256"],
        "historical_registry_tree_sha256": registry["tree_sha256"],
        "original_bureau_launcher_expected_sha256": receipt["launcher_sha256"],
        "original_bureau_launcher_archived_sha256": hashes["bureau"],
        "original_bureau_launcher_archived_matches": (
            hashes["bureau"] == receipt["launcher_sha256"]
        ),
        "current_source_commit": current_runtime["source_commit"],
        "current_manifest_sha256": current_runtime["manifest_sha256"],
        "current_registry_tree_sha256": current_runtime["registry_tree_sha256"],
        "state_store_root_sha256": health["authoritative_root_sha256"],
        "observed_at": isoformat(utc_now()),
        "does_not_establish": [
            "original_unclear_result_is_success",
            "original_TaskSpec_terminal_closeout",
            "retained_historical_bureau_launcher_matches_installer",
            "original_lease_release",
            "live_verifier_degraded_false",
            "safe_effect_retry",
            "new_target_runtime_authority",
            "future_runtime_health",
        ],
    }, "reconciliation_sha256")
    path = (
        root / "after-effect-unclear-reconciliations"
        / f"{intent_sha256}-{result_sha256}.json"
    )
    if not create_record:
        return {"reconciliation": record, "path": str(path), "persisted": False}
    if path.exists():
        old = read_json(path)
        verify_digest(old, "reconciliation_sha256")
        for field in (
            "task_id", "original_taskspec_revision", "original_taskspec_sha256",
            "original_intent_sha256", "original_result_sha256",
            "original_started_sha256", "effect_history_sha256",
            "installer_receipt_file_sha256", "historical_manifest_sha256",
        ):
            if old.get(field) != record[field]:
                raise RuntimeRefreshError(
                    "after-effect-unclear-create-only-conflict",
                    "immutable reconciliation is bound to different original evidence",
                )
        return {"reconciliation": old, "path": str(path), "persisted": True,
                "idempotent_replay": True, "fresh_current_runtime": current_runtime}
    # Revalidate preimage before atomic O_EXCL creation. No historical file changes.
    refreshed = _read_authority_task(store, approval_task_id)
    _, fresh_sha = load_manifest(prefix / "deployment-manifest.json")
    if (
        refreshed["revision"] != expected_revision
        or refreshed["spec_sha256"] != expected_spec_sha256
        or fresh_sha != current_runtime["manifest_sha256"]
        or sha256_bytes(receipt_path.read_bytes()) != record["installer_receipt_file_sha256"]
        or read_json(result_path) != result
    ):
        raise RuntimeRefreshError(
            "after-effect-unclear-final-drift",
            "the original authority, result, installer or current manifest changed before CAS",
        )
    create_only(path, canonical_bytes(record))
    persisted = read_json(path)
    verify_digest(persisted, "reconciliation_sha256")
    if persisted != record:
        raise RuntimeRefreshError(
            "after-effect-unclear-readback-invalid",
            "the immutable reconciliation differs after CREATE-ONLY write",
        )
    return {"reconciliation": persisted, "path": str(path), "persisted": True}


def closeout_runtime_refresh_authority(
    *,
    state_root: Path,
    approval_task_id: str,
    target_sha256: str,
    intent_sha256: str,
    result_sha256: str,
    resource_db: Path = DEFAULT_GRABOWSKI_RESOURCE_DB,
    now: datetime | None = None,
    authority_store: Any | None = None,
    readback: Callable[..., dict[str, Any]] = readback_historical_install,
    scheduler_readback: Callable[..., dict[str, Any]] = readback_user_scheduler,
    create_successor_standby: bool = False,
    successor_manifest_loader: Callable[[Path], tuple[dict[str, Any], str]] = load_manifest,
) -> dict[str, Any]:
    return _closeout_runtime_refresh_authority(
        create_successor_standby=create_successor_standby,
        successor_manifest_loader=successor_manifest_loader,
        historical_multi_use_incident=False,
        state_root=state_root,
        approval_task_id=approval_task_id,
        target_sha256=target_sha256,
        intent_sha256=intent_sha256,
        result_sha256=result_sha256,
        resource_db=resource_db,
        now=now,
        authority_store=authority_store,
        readback=readback,
        scheduler_readback=scheduler_readback,
    )


def closeout_historical_multi_use_runtime_refresh_authority(
    *,
    state_root: Path,
    approval_task_id: str,
    target_sha256: str,
    intent_sha256: str,
    result_sha256: str,
    resource_db: Path = DEFAULT_GRABOWSKI_RESOURCE_DB,
    now: datetime | None = None,
    authority_store: Any | None = None,
    readback: Callable[..., dict[str, Any]] = readback_historical_install,
    scheduler_readback: Callable[..., dict[str, Any]] = readback_user_scheduler,
) -> dict[str, Any]:
    return _closeout_runtime_refresh_authority(
        historical_multi_use_incident=True,
        state_root=state_root,
        approval_task_id=approval_task_id,
        target_sha256=target_sha256,
        intent_sha256=intent_sha256,
        result_sha256=result_sha256,
        resource_db=resource_db,
        now=now,
        authority_store=authority_store,
        readback=readback,
        scheduler_readback=scheduler_readback,
    )


def apply_runtime_refresh(
    *,
    intent_path: Path,
    lease_binding: dict[str, Any],
    manifest_path: Path,
    state_root: Path,
    resource_db: Path = DEFAULT_GRABOWSKI_RESOURCE_DB,
    now: datetime | None = None,
    observer: Callable[..., dict[str, Any]] = observe_runtime_refresh,
    source_preparer: Callable[..., dict[str, Any]] = prepare_source_checkout,
    installer: Callable[..., dict[str, Any]] = run_installer,
    readback: Callable[..., dict[str, Any]] = readback_install,
    authority_store: Any | None = None,
) -> dict[str, Any]:
    current = now or utc_now()
    # Production invariant: every initial authority consumption must prove the exact
    # transient Grabowski executor and executor-bound live leases. Exact replay of an
    # already-consumed successful result requires no new runtime effect or lease.
    intent = read_json(intent_path)
    verify_digest(intent, "intent_sha256")
    if intent.get("kind") != "bureau_runtime_refresh_intent":
        raise RuntimeRefreshError("intent-kind-invalid", "runtime-refresh intent kind is invalid")
    validate_runtime_refresh_intent(
        intent_path,
        now=current,
        minimum_remaining_seconds=DEFAULT_MIN_RUNTIME_APPROVAL_REMAINING_SECONDS,
    )
    resolved_state_root = state_root.expanduser().resolve()
    if Path(intent["state_root"]).expanduser().resolve() != resolved_state_root:
        raise RuntimeRefreshError("intent-state-root-mismatch", "intent state root differs")
    routine = _reserved_executor_intent(intent)
    if routine:
        _validate_reserved_executor_scope(
            intent, manifest_path=manifest_path, resource_db=resource_db
        )
    store = None if routine else _bound_authority_store(intent, authority_store)
    expected_authority = None if routine else _intent_authority_record(intent)
    attempt_dir = resolved_state_root / "attempts" / intent["target_sha256"]
    started_path = attempt_dir / "started.json"
    result_path = attempt_dir / "result.json"
    no_effect_result_path = (
        resolved_state_root
        / "no-effect-results"
        / f"{intent['intent_sha256']}.json"
    )
    prefix = Path(intent["prefix"]).expanduser().resolve()
    bin_dir = Path(intent["bin_dir"]).expanduser().resolve()
    user_unit_dir = Path(intent["user_unit_dir"]).expanduser().resolve()
    libexec_dir = Path(intent["libexec_dir"]).expanduser().resolve()
    runtime_user_unit_dir = Path(intent["runtime_user_unit_dir"]).expanduser().resolve()
    validate_runtime_user_unit_dir(runtime_user_unit_dir)
    expected_executor_unit: str | None = None

    def execution_preflight(
        mutation_roots: dict[str, Path] | None = None,
    ) -> dict[str, Any]:
        nonlocal expected_executor_unit
        evidence = runtime_prefix_execution_context_preflight(
            prefix=prefix,
            now=current,
            require_grabowski_task_executor=True,
            expected_grabowski_task_unit=expected_executor_unit,
            mutation_roots=mutation_roots,
        )
        if expected_executor_unit is None:
            observed_unit = evidence.get("systemd_unit")
            if not isinstance(observed_unit, str):
                raise RuntimeRefreshError(
                    "runtime-executor-identity-unobserved",
                    "runtime-refresh did not produce a concrete transient executor unit",
                )
            expected_executor_unit = observed_unit
        return evidence

    def validate_execution_bound_leases() -> dict[str, Any]:
        if expected_executor_unit is None:
            execution_preflight()
        required_metadata = _execution_lease_metadata(intent, lease_binding, expected_executor_unit)
        return validate_live_lease_binding(
            intent,
            lease_binding,
            resource_db=resource_db,
            now=current,
            required_metadata=required_metadata,
        )

    def guard_authority_consumption() -> dict[str, Any]:
        execution_preflight()
        guarded_binding = validate_execution_bound_leases()
        final_execution_context_preflight = execution_preflight()
        return {
            "lease_binding": guarded_binding,
            "execution_context_preflight": final_execution_context_preflight,
        }
    if no_effect_result_path.exists():
        existing = _validate_result_for_intent(read_json(no_effect_result_path), intent)
        if (
            existing.get("status") != "already_current"
            or existing.get("effect_started") is not False
        ):
            raise RuntimeRefreshError(
                "no-effect-result-invalid",
                "intent-bound no-effect result is not an already-current success",
            )
        if not routine:
            consume_runtime_refresh_authority(
                store=store,
                intent=intent,
                result=existing,
                now=current,
                before_initial_consumption=guard_authority_consumption,
            )
        return {**existing, "reused": True}
    if result_path.exists():
        existing = read_json(result_path)
        verify_digest(existing, "result_sha256")
        result_intent_sha256 = existing.get("intent_sha256")
        if result_intent_sha256 == intent.get("intent_sha256"):
            result_intent = intent
        elif _is_sha256(result_intent_sha256):
            result_intent = read_json(
                resolved_state_root / "intents" / f"{result_intent_sha256}.json"
            )
            verify_digest(result_intent, "intent_sha256")
            if (
                _reserved_executor_intent(result_intent) != routine
                or result_intent.get("approval_task_id") != intent.get("approval_task_id")
                or result_intent.get("target_sha256") != intent.get("target_sha256")
                or result_intent.get("main_commit") != intent.get("main_commit")
                or result_intent.get("authority_state_store") != intent.get("authority_state_store")
            ):
                raise RuntimeRefreshError(
                    "result-intent-binding-invalid",
                    "target result was produced by another authority binding",
                )
        else:
            raise RuntimeRefreshError(
                "result-intent-binding-invalid",
                "target result has no valid intent digest",
            )
        existing = _validate_result_for_intent(existing, result_intent)
        if routine:
            return {**existing, "reused": True}
        if existing.get("status") in {"deployed", "already_current"}:
            consume_runtime_refresh_authority(
                store=store,
                intent=result_intent,
                result=existing,
                now=current,
                before_initial_consumption=guard_authority_consumption,
            )
        else:
            validate_authoritative_runtime_refresh_task(
                store=store,
                approval_task_id=expected_authority["task_id"],
                target_sha256=expected_authority["target_sha256"],
                expected_intent_sha256=intent["intent_sha256"],
                allow_bound_intent=True,
                target_main_commit=intent["main_commit"],
            )
        return {**existing, "reused": True}
    if started_path.exists():
        if not routine:
            validate_authoritative_runtime_refresh_task(
                store=store,
                approval_task_id=expected_authority["task_id"],
                target_sha256=expected_authority["target_sha256"],
                expected_intent_sha256=intent["intent_sha256"],
                allow_bound_intent=True,
                target_main_commit=intent["main_commit"],
            )
        started = read_json(started_path)
        return {
            "schema_version": SCHEMA_VERSION,
            "kind": "bureau_runtime_refresh_result",
            "status": "unclear_existing_attempt",
            "intent_sha256": intent["intent_sha256"],
            "started": started,
            "reused": True,
            "does_not_establish": ["safe_retry", "deployment_outcome"],
        }

    source_precondition = None
    if not routine:
        validate_authoritative_runtime_refresh_task(
            store=store,
            approval_task_id=expected_authority["task_id"],
            target_sha256=expected_authority["target_sha256"],
            expected_revision=expected_authority["revision"],
            expected_spec_sha256=expected_authority["spec_sha256"],
            target_main_commit=intent["main_commit"],
        )
        current_authority = _read_authority_task(store, expected_authority["task_id"])
        _metadata, authority_contract = _runtime_authority_metadata(current_authority["spec"])
        _validate_intent_authority_contract_generation(
            expected_authority=expected_authority, authority=authority_contract
        )
        source_precondition = _validated_runtime_source_precondition(
            authority_contract.get("source_precondition")
        )
        if intent.get("source_precondition") != source_precondition:
            raise RuntimeRefreshError(
                "source-precondition-intent-drift",
                "runtime-refresh intent source precondition differs from current authority",
            )
    intent_resource_keys = set(intent.get("required_resource_keys", []))
    live_launcher_keys = set(launcher_mutation_resource_keys(prefix=prefix, bin_dir=bin_dir))
    unleased_launcher_drift = sorted(live_launcher_keys - intent_resource_keys)
    if unleased_launcher_drift:
        raise RuntimeRefreshError(
            "launcher-drift-after-intent",
            "a launcher now requires mutation but is absent from the intent leases",
            details={"resource_keys": unleased_launcher_drift},
        )
    missing_scheduler_resources = sorted(
        set(
            scheduler_resource_keys(
                user_unit_dir=user_unit_dir,
                libexec_dir=libexec_dir,
                runtime_user_unit_dir=runtime_user_unit_dir,
            )
        )
        - intent_resource_keys
    )
    if missing_scheduler_resources:
        raise RuntimeRefreshError(
            "scheduler-resources-unleased",
            "scheduler convergence is absent from the exact runtime-refresh leases",
            details={"resource_keys": missing_scheduler_resources},
        )
    forbidden_scheduler_resources = sorted(
        forbidden_scheduler_parent_resource_keys(
            user_unit_dir=user_unit_dir,
            libexec_dir=libexec_dir,
            runtime_user_unit_dir=runtime_user_unit_dir,
        )
        & intent_resource_keys
    )
    if forbidden_scheduler_resources:
        raise RuntimeRefreshError(
            "scheduler-resources-overbroad",
            "scheduler convergence intent contains broad directory leases",
            details={"resource_keys": forbidden_scheduler_resources},
        )
    binding = validate_execution_bound_leases()

    required_checks = tuple(intent["required_checks"])
    observer_arguments: dict[str, Any] = {
        "repository": intent["repository"],
        "manifest_path": manifest_path,
        "required_checks": required_checks,
        "now": current,
    }
    if source_precondition is not None:
        observer_arguments["registered_source_commit"] = source_precondition[
            "registered_deployed_source_commit"
        ]
    live = observer(**observer_arguments)
    verify_digest(live, "observation_sha256")
    if live.get("main_commit") != intent["main_commit"]:
        raise RuntimeRefreshError("main-drift", "GitHub main changed after intent creation")
    _validate_candidate_source_precondition(live, source_precondition)
    source_precondition_result_fields: dict[str, Any] = {}
    if source_precondition is not None:
        source_precondition_observation_path = persist_source_precondition_observation(
            resolved_state_root,
            intent_sha256=intent["intent_sha256"],
            observation=live,
        )
        source_precondition_result_fields = {
            "source_precondition_evidence": {
                "observation_sha256": live["observation_sha256"],
                "observation_path": str(source_precondition_observation_path),
                "source_ancestry": live["source_ancestry"],
                "runtime_source_identity": live["runtime_source_identity"],
            }
        }
    if live.get("status") == "already_current":
        scheduler_evidence = live.get("scheduler")
        manifest_sha256 = live.get("deployed_manifest_sha256")
        if (
            not isinstance(scheduler_evidence, dict)
            or scheduler_evidence.get("kind") != "bureau_runtime_scheduler_readback"
            or scheduler_evidence.get("source_commit") != intent["main_commit"]
            or scheduler_evidence.get("authoritative") is not True
            or not _is_sha256(manifest_sha256)
        ):
            raise RuntimeRefreshError(
                "already-current-evidence-invalid",
                "already-current result lacks authoritative scheduler or manifest evidence",
            )
        guarded = guard_authority_consumption()
        execution_context_preflight = None
        if guarded is not None:
            binding = guarded["lease_binding"]
            execution_context_preflight = guarded["execution_context_preflight"]
        authority_fields = {} if routine else {
            "authority_task_spec": bind_runtime_refresh_authority(
                store=store, intent=intent, now=current
            )
        }
        result = _write_attempt_result(
            no_effect_result_path,
            {
                "schema_version": SCHEMA_VERSION,
                "kind": "bureau_runtime_refresh_result",
                "status": "already_current",
                "intent_sha256": intent["intent_sha256"],
                "target_sha256": intent["target_sha256"],
                "observed_target_sha256": live.get("target_sha256"),
                "main_commit": intent["main_commit"],
                **authority_fields,
                "scheduler": scheduler_evidence,
                "manifest_sha256": manifest_sha256,
                "finished_at": isoformat(current),
                "effect_started": False,
                "lease_binding": binding,
                "execution_context_preflight": execution_context_preflight,
                **source_precondition_result_fields,
            },
        )
        if not routine:
            consume_runtime_refresh_authority(
                store=store, intent=intent, result=result, now=current
            )
        return result
    if live.get("target_sha256") != intent.get("target_sha256"):
        raise RuntimeRefreshError(
            "target-drift",
            "live deployment target differs from explicit intent",
            details={"intent": intent.get("target_sha256"), "live": live.get("target_sha256")},
        )
    if live.get("status") not in {"candidate", "alert"}:
        raise RuntimeRefreshError(
            "live-candidate-blocked",
            "live observation is not deployable",
            details={"status": live.get("status"), "reason_codes": live.get("reason_codes")},
        )
    current_manifest, current_manifest_sha = load_manifest(manifest_path)
    if (
        current_manifest.get("source_commit") != intent["expected_deployed_source_commit"]
        or current_manifest_sha != intent["expected_manifest_sha256"]
    ):
        raise RuntimeRefreshError(
            "deployed-boundary-drift", "deployed runtime changed after intent"
        )

    # Revalidate exact live leases after remote observation and immediately before
    # the final namespace check/CAS so same-owner metadata drift cannot burn authority.
    binding = validate_execution_bound_leases()

    # Prove the actual process namespace can write every installer mutation root before
    # consuming any single-use authority or creating an attempt ledger.
    execution_context_preflight = execution_preflight(
        {
            "bin_dir": bin_dir,
            "user_unit_dir": user_unit_dir,
            "libexec_dir": libexec_dir,
            "runtime_user_unit_dir": runtime_user_unit_dir,
        }
    )

    # For routine releases the exact executor leases and create-only target ledger
    # already serialize effects. Only exceptional legacy intents bind a TaskSpec.
    authority_fields = {} if routine else {
        "authority_task_spec": bind_runtime_refresh_authority(
            store=store, intent=intent, now=current
        )
    }
    started = bind_digest(
        {
            "schema_version": SCHEMA_VERSION,
            "kind": "bureau_runtime_refresh_attempt_start",
            "intent_sha256": intent["intent_sha256"],
            "target_sha256": intent["target_sha256"],
            "main_commit": intent["main_commit"],
            **authority_fields,
            "lease_binding": binding,
            "execution_context_preflight": execution_context_preflight,
            **source_precondition_result_fields,
            "started_at": isoformat(current),
            "effect_started": False,
        },
        "start_sha256",
    )
    create_only(started_path, canonical_bytes(started))
    effect_started = False
    workspace = Path(intent["workspace"])
    launcher_key_to_path = {
        f"path:{bin_dir / name}": bin_dir / name
        for name, _entrypoint in RUNTIME_LAUNCHER_ENTRYPOINTS
    }
    allowed_launcher_paths = [
        path for key, path in launcher_key_to_path.items() if key in intent_resource_keys
    ]
    try:
        source_identity = source_preparer(
            remote_url=intent["remote_url"],
            workspace=workspace,
            expected_commit=intent["main_commit"],
            workspaces_root=resolved_state_root / "workspaces",
        )
        effect_started = True
        install_receipt = installer(
            source=workspace,
            prefix=prefix,
            bin_dir=bin_dir,
            user_unit_dir=user_unit_dir,
            libexec_dir=libexec_dir,
            runtime_user_unit_dir=runtime_user_unit_dir,
            approval_intent=intent_path,
            allowed_launcher_paths=allowed_launcher_paths,
        )
        evidence = readback(
            expected_commit=intent["main_commit"],
            prefix=prefix,
            bin_dir=bin_dir,
            install_receipt=install_receipt,
        )
        result = _write_attempt_result(
            result_path,
            {
                "schema_version": SCHEMA_VERSION,
                "kind": "bureau_runtime_refresh_result",
                "status": "deployed",
                "intent_sha256": intent["intent_sha256"],
                "target_sha256": intent["target_sha256"],
                "main_commit": intent["main_commit"],
                **authority_fields,
                "source_identity": source_identity,
                "install_receipt": install_receipt,
                "readback": evidence,
                "lease_binding": binding,
                "execution_context_preflight": execution_context_preflight,
                **source_precondition_result_fields,
                "finished_at": isoformat(utc_now()),
                "effect_started": True,
                "does_not_establish": ["future_runtime_health", "future_main_stability"],
            },
        )
    except subprocess.TimeoutExpired as exc:
        error = {
            "code": "effect-timeout",
            "message": str(exc),
            "details": {"cmd": exc.cmd, "timeout": exc.timeout},
        }
        status = "unclear" if effect_started else "failed"
    except RuntimeRefreshError as exc:
        error = exc.as_dict()
        status = "unclear" if effect_started else "failed"
    except Exception as exc:  # fail closed; effect outcome may be ambiguous
        error = {"code": "unexpected-error", "message": repr(exc), "details": {}}
        status = "unclear" if effect_started else "failed"
    else:
        if not routine:
            consume_runtime_refresh_authority(
                store=store, intent=intent, result=result, now=current
            )
        # The immutable deployed result and any legacy authority consumption
        # are already committed. A failed scratch cleanup cannot undo them
        # or turn a proven deployment into a failed terminal executor.
        try:
            shutil.rmtree(workspace)
        except OSError as exc:
            print(
                f"runtime refresh deployed; workspace cleanup failed: "
                f"{type(exc).__name__} (errno={exc.errno}): {workspace}",
                file=sys.stderr,
            )
        return result
    return _write_attempt_result(
        result_path,
        {
            "schema_version": SCHEMA_VERSION,
            "kind": "bureau_runtime_refresh_result",
            "status": status,
            "intent_sha256": intent["intent_sha256"],
            "target_sha256": intent["target_sha256"],
            "main_commit": intent["main_commit"],
            **authority_fields,
            "error": error,
            "lease_binding": binding,
            "execution_context_preflight": execution_context_preflight,
            **source_precondition_result_fields,
            "finished_at": isoformat(utc_now()),
            "effect_started": effect_started,
            "workspace_preserved": os.path.lexists(workspace),
            "does_not_establish": ["safe_retry", "deployment_outcome"]
            if status == "unclear"
            else ["future_success"],
        },
    )


def status_report(state_root: Path, manifest_path: Path) -> dict[str, Any]:
    manifest, manifest_sha = load_manifest(manifest_path)
    latest_path = state_root / "latest-observation.json"
    latest = read_json(latest_path) if latest_path.exists() else None
    attempts = []
    attempts_root = state_root / "attempts"
    if attempts_root.exists():
        for directory in sorted(attempts_root.iterdir()):
            if not directory.is_dir() or directory.is_symlink():
                continue
            result_path = directory / "result.json"
            started_path = directory / "started.json"
            if result_path.exists():
                value = read_json(result_path)
                attempts.append(
                    {
                        "target_sha256": directory.name,
                        "intent_sha256": value.get("intent_sha256"),
                        "status": value.get("status"),
                        "result_sha256": value.get("result_sha256"),
                    }
                )
            elif started_path.exists():
                attempts.append(
                    {"intent_sha256": directory.name, "status": "unclear_existing_attempt"}
                )
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "bureau_runtime_refresh_status",
        "deployed_source_commit": manifest["source_commit"],
        "deployed_manifest_sha256": manifest_sha,
        "latest_observation": latest,
        "attempts": attempts[-20:],
        "does_not_establish": ["future_runtime_health", "deployment_authority"],
    }


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(prog="bureau-runtime-refresh")
    value.add_argument(
        "--state-root",
        default=DEFAULT_RUNTIME_REFRESH_STATE_ROOT,
        type=Path,
    )
    value.add_argument(
        "--manifest",
        default=os.environ.get(
            "BUREAU_RUNTIME_MANIFEST",
            "~/.local/share/bureau/deployment-manifest.json",
        ),
        type=Path,
    )
    sub = value.add_subparsers(dest="command", required=True)

    observe = sub.add_parser("observe")
    observe.add_argument("--repository", default=DEFAULT_REPOSITORY)
    observe.add_argument("--required-check", action="append", default=[])
    observe.add_argument("--slo-seconds", type=int, default=DEFAULT_SLO_SECONDS)

    adopt = sub.add_parser("adopt-authority")
    adopt.add_argument("--registry-root", required=True, type=Path)
    adopt.add_argument("--repository", default=DEFAULT_REPOSITORY)
    adopt.add_argument("--approval-task-id", required=True)
    adopt.add_argument("--publication-pr", required=True, type=int)
    adopt.add_argument("--publication-merge-commit", required=True)
    adopt.add_argument("--expected-main-commit", required=True)
    adopt.add_argument("--task-file-sha256", required=True)
    adopt.add_argument("--required-check", action="append", default=[])

    activate = sub.add_parser("activate-authority")
    activate.add_argument("--registry-root", required=True, type=Path)
    activate.add_argument("--repository", default=DEFAULT_REPOSITORY)
    activate.add_argument("--approval-task-id", required=True)
    activate.add_argument("--publication-pr", required=True, type=int)
    activate.add_argument("--publication-merge-commit", required=True)
    activate.add_argument("--expected-main-commit", required=True)
    activate.add_argument("--task-file-sha256", required=True)
    activate.add_argument("--required-check", action="append", default=[])

    intent = sub.add_parser("prepare-intent")
    intent.add_argument("--candidate", required=True, type=Path)
    intent.add_argument("--prefix", default="~/.local/share/bureau", type=Path)
    intent.add_argument("--bin-dir", default="~/.local/bin", type=Path)
    intent.add_argument("--user-unit-dir", default=DEFAULT_USER_SYSTEMD_UNIT_ROOT, type=Path)
    intent.add_argument("--libexec-dir", default=DEFAULT_RUNTIME_LIBEXEC_ROOT, type=Path)
    intent.add_argument("--runtime-user-unit-dir", type=Path)
    intent.add_argument("--remote-url", default=DEFAULT_REMOTE_URL)
    intent.add_argument("--authorized-by", default="")
    intent.add_argument("--authorization", default="")
    intent.add_argument("--break-glass", action="store_true")
    intent.add_argument("--approval-reference", default="")
    intent.add_argument("--approval-task-id", default="")
    intent.add_argument("--ttl-seconds", type=int, default=DEFAULT_INTENT_TTL_SECONDS)

    validate = sub.add_parser("validate-intent")
    validate.add_argument("--intent", required=True, type=Path)

    apply = sub.add_parser("apply")
    apply.add_argument("--intent", required=True, type=Path)
    apply.add_argument("--lease-owner", required=True)
    apply.add_argument("--lease-task-id", required=True)

    closeout = sub.add_parser("closeout-authority")
    closeout.add_argument("--approval-task-id", required=True)
    closeout.add_argument("--target-sha256", required=True)
    closeout.add_argument("--intent-sha256", required=True)
    closeout.add_argument("--result-sha256", required=True)

    incident_closeout = sub.add_parser("closeout-authority-incident")
    incident_closeout.add_argument("--approval-task-id", required=True)
    incident_closeout.add_argument("--target-sha256", required=True)
    incident_closeout.add_argument("--intent-sha256", required=True)
    incident_closeout.add_argument("--result-sha256", required=True)

    reconcile = sub.add_parser("reconcile-after-effect-unclear")
    reconcile.add_argument("--approval-task-id", required=True)
    reconcile.add_argument("--expected-revision", required=True, type=int)
    reconcile.add_argument("--expected-spec-sha256", required=True)
    reconcile.add_argument("--intent-sha256", required=True)
    reconcile.add_argument("--result-sha256", required=True)
    reconcile.add_argument("--source-repository", required=True, type=Path)
    reconcile.add_argument("--create-only", action="store_true")

    sub.add_parser("status")
    return value


def _resolved(path: Path) -> Path:
    return path.expanduser().resolve()


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    state_root = _resolved(args.state_root)
    manifest_path = _resolved(args.manifest)
    try:
        if args.command == "observe":
            checks = tuple(args.required_check) or DEFAULT_REQUIRED_CHECKS
            observation = observe_runtime_refresh(
                repository=args.repository,
                manifest_path=manifest_path,
                required_checks=checks,
                slo_seconds=args.slo_seconds,
            )
            path = persist_observation(state_root, observation)
            output = {**observation, "observation_path": str(path)}
            print(json.dumps(output, sort_keys=True))
            return 0
        if args.command == "adopt-authority":
            checks = (
                tuple(args.required_check)
                or DEFAULT_AUTHORITY_ADOPTION_REQUIRED_CHECKS
            )
            result = adopt_runtime_refresh_authority(
                registry_root=_resolved(args.registry_root),
                repository=args.repository,
                approval_task_id=args.approval_task_id,
                publication_pr=args.publication_pr,
                publication_merge_commit=args.publication_merge_commit,
                expected_main_commit=args.expected_main_commit,
                expected_task_file_sha256=args.task_file_sha256,
                required_checks=checks,
            )
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.command == "activate-authority":
            checks = (
                tuple(args.required_check)
                or DEFAULT_AUTHORITY_ADOPTION_REQUIRED_CHECKS
            )
            result = activate_runtime_refresh_authority(
                registry_root=_resolved(args.registry_root),
                manifest_path=manifest_path,
                repository=args.repository,
                approval_task_id=args.approval_task_id,
                publication_pr=args.publication_pr,
                publication_merge_commit=args.publication_merge_commit,
                expected_main_commit=args.expected_main_commit,
                expected_task_file_sha256=args.task_file_sha256,
                required_checks=checks,
            )
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.command == "prepare-intent":
            candidate = read_json(_resolved(args.candidate))
            intent, path = prepare_intent(
                candidate=candidate,
                state_root=state_root,
                prefix=_resolved(args.prefix),
                bin_dir=_resolved(args.bin_dir),
                user_unit_dir=_resolved(args.user_unit_dir),
                libexec_dir=_resolved(args.libexec_dir),
                runtime_user_unit_dir=(
                    _resolved(args.runtime_user_unit_dir)
                    if args.runtime_user_unit_dir is not None
                    else default_runtime_user_unit_dir()
                ),
                remote_url=args.remote_url,
                authorized_by=args.authorized_by,
                authorization=args.authorization,
                break_glass=args.break_glass,
                approval_reference=args.approval_reference,
                approval_task_id=args.approval_task_id,
                ttl_seconds=args.ttl_seconds,
                manifest_path=manifest_path,
            )
            print(json.dumps({**intent, "intent_path": str(path)}, sort_keys=True))
            return 0
        if args.command == "validate-intent":
            intent = validate_runtime_refresh_intent(
                _resolved(args.intent),
                minimum_remaining_seconds=DEFAULT_MIN_RUNTIME_APPROVAL_REMAINING_SECONDS,
            )
            if _reserved_executor_intent(intent):
                _validate_reserved_executor_scope(intent, manifest_path=manifest_path)
            print(json.dumps(intent, sort_keys=True))
            return 0
        if args.command == "apply":
            result = apply_runtime_refresh(
                intent_path=_resolved(args.intent),
                lease_binding={
                    "owner_id": args.lease_owner,
                    "task_id": args.lease_task_id,
                },
                manifest_path=manifest_path,
                state_root=state_root,
            )
            print(json.dumps(result, sort_keys=True))
            return 0 if result.get("status") in {"deployed", "already_current"} else 2
        if args.command == "reconcile-after-effect-unclear":
            out = reconcile_after_effect_unclear_runtime_refresh_authority(
                state_root=state_root,
                approval_task_id=args.approval_task_id,
                expected_revision=args.expected_revision,
                expected_spec_sha256=args.expected_spec_sha256,
                intent_sha256=args.intent_sha256,
                result_sha256=args.result_sha256,
                source_repository=_resolved(args.source_repository),
                create_record=args.create_only,
            )
            print(json.dumps(out, sort_keys=True))
            return 0
        if args.command == "closeout-authority":
            result = closeout_runtime_refresh_authority(
                state_root=state_root,
                approval_task_id=args.approval_task_id,
                target_sha256=args.target_sha256,
                intent_sha256=args.intent_sha256,
                result_sha256=args.result_sha256,
                create_successor_standby=True,
            )
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.command == "closeout-authority-incident":
            result = closeout_historical_multi_use_runtime_refresh_authority(
                state_root=state_root,
                approval_task_id=args.approval_task_id,
                target_sha256=args.target_sha256,
                intent_sha256=args.intent_sha256,
                result_sha256=args.result_sha256,
            )
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.command == "status":
            print(json.dumps(status_report(state_root, manifest_path), sort_keys=True))
            return 0
    except RuntimeRefreshError as exc:
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "kind": "bureau_runtime_refresh_error",
                    "status": "blocked",
                    "error": exc.as_dict(),
                },
                sort_keys=True,
            )
        )
        return 2
    raise AssertionError(args.command)


if __name__ == "__main__":
    raise SystemExit(main())
