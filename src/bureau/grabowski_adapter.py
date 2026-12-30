from __future__ import annotations

import hashlib
import importlib
import inspect
import json
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .adapters import Observation

# Reserved Grabowski durable-executor command for the immutable Bureau runtime
# refresh.  Grabowski owns its resource leases, operation identity and no-retry
# policy server-side and rejects caller-supplied values for them.
RUNTIME_REFRESH_EXECUTOR_COMMAND = "grabowski-bureau-runtime-refresh-apply"

_OPERATOR_EXECUTABLE = re.compile(
    r"(?:^|\s)path=(/nix/store/[a-z0-9]{32}-[^ ;\r\n]+/bin/grabowski-operator)(?=\s|;)"
)

_TASK_WORKER = r'''
import contextlib
import io
import json
import sys

request = json.load(sys.stdin)
method = request["method"]
allowed = {
    "_probe", "registration_snapshot", "start_if_unregistered",
    "grabowski_task_start",
    "grabowski_task_find_by_request_id",
    "grabowski_task_status",
    "grabowski_task_cancel",
    "grabowski_task_resume",
}
if method not in allowed:
    raise SystemExit("unsupported Grabowski task method")
with contextlib.redirect_stdout(io.StringIO()):
    import grabowski_tasks
    if method == "_probe":
        result = {"python": list(sys.version_info[:2])}
    elif method in ("registration_snapshot", "start_if_unregistered"):
        # In a separate Nix interpreter the parent cannot retain the flock.
        # Compare the same snapshot inside the actual child launch lock.
        import hashlib
        import re
        handoff, expected = request["args"]
        with grabowski_tasks._task_mutation_lock():
            with grabowski_tasks._task_readonly_snapshot() as db:
                version = grabowski_tasks._task_reconcile_revision_contract(db)
                if (not version or version.get("contract_version") != "1"
                        or not re.fullmatch("[a-f0-9]{64}", version["revision"])
                        or "launching" not in grabowski_tasks.TASK_RECONCILE_CANDIDATE_STATES):
                    raise RuntimeError("unverified task revision")
                path = grabowski_tasks.TASK_DB
                info = path.stat()
                proof = [str(path), info.st_dev, info.st_ino, version, handoff]
                result = hashlib.sha256(
                    json.dumps(proof, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()
            existing = grabowski_tasks.grabowski_task_find_by_request_id(handoff["request_id"])
            if existing is not None:
                if method != "registration_snapshot":
                    raise RuntimeError("registration already present")
                result = {"existing": existing}
            elif method == "start_if_unregistered":
                if not expected or result != expected:
                    raise RuntimeError("task registration changed")
                result = grabowski_tasks.grabowski_task_start(**request["kwargs"])
    elif method == "grabowski_task_find_by_request_id" and not hasattr(
        grabowski_tasks, method
    ):
        # Compatibility with older operators during rollout or rollback.
        # Recover against its existing signed operation identity, read-only.
        request_id = request["args"][0]
        purpose = "bureau-dispatch:" + request_id
        with grabowski_tasks._task_readonly_snapshot() as connection:
            rows = connection.execute(
                "SELECT * FROM tasks WHERE launcher_json IS NOT NULL "
                "AND json_valid(launcher_json) "
                "AND json_extract(launcher_json, '$.operation_identity.purpose')=? "
                "ORDER BY created_at_unix DESC, rowid DESC LIMIT 2",
                (purpose,),
            ).fetchall()
        if len(rows) > 1:
            raise RuntimeError("ambiguous Bureau request identity; manual reconcile")
        if not rows:
            result = None
        else:
            record = dict(rows[0])
            identity = grabowski_tasks._persisted_task_operation_identity(record)
            if identity is None or identity["purpose"] != purpose:
                raise RuntimeError("Bureau request operation identity is inconsistent")
            result = {"task_id": record["task_id"]}
    else:
        function = getattr(grabowski_tasks, method, None)
        if function is None:
            raise RuntimeError("Grabowski task method unavailable")
        result = function(*request["args"], **request["kwargs"])
print(json.dumps({"result": result}, ensure_ascii=False, allow_nan=False))
'''


def _active_grabowski_python() -> Path | None:
    # Follow the active NixOS service, not a stale mutable MCP release manifest.
    try:
        result = subprocess.run(
            [
                "systemctl", "show", "grabowski-operator.service",
                "-p", "ActiveState", "-p", "ExecStart",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode or "ActiveState=active" not in result.stdout.splitlines():
        return None
    match = _OPERATOR_EXECUTABLE.search(result.stdout)
    if match is None:
        return None
    interpreter = Path(match.group(1)).with_name("python3")
    return interpreter if interpreter.is_file() else None


def _bureau_operation_identity(request: dict[str, Any]) -> dict[str, str]:
    # Every coordinated Bureau dispatch has a durable, unique request ID.
    # Bind the native Grabowski operation identity to its real Bureau source.
    request_id = request.get("request_id")
    origin_ref = request.get("origin_ref")
    if (
        not isinstance(request_id, str)
        or re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", request_id) is None
        or not request_id.endswith(":dispatch-1")
        or origin_ref != "bureau:" + request_id.removesuffix(":dispatch-1")
    ):
        raise ValueError("Bureau dispatch request/origin identity is invalid")
    manifest = Path(
        os.environ.get(
            "BUREAU_RUNTIME_MANIFEST",
            str(Path.home() / ".local/share/bureau/deployment-manifest.json"),
        )
    )
    try:
        deployed = json.loads(manifest.read_text(encoding="utf-8"))
        head = deployed["source_commit"]
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise RuntimeError("Bureau deployment source identity unavailable") from exc
    if not isinstance(head, str) or re.fullmatch(r"[0-9a-f]{40}", head) is None:
        raise RuntimeError("Bureau deployment source commit is invalid")
    for key in ("task_sha256", "plan_sha256", "envelope_sha256"):
        if not isinstance(request.get(key), str) or re.fullmatch(
            r"[0-9a-f]{64}", request[key]
        ) is None:
            raise ValueError(f"Bureau dispatch {key} is invalid")
    source_material = {
        "task_sha256": request["task_sha256"],
        "plan_sha256": request["plan_sha256"],
        "envelope_sha256": request["envelope_sha256"],
        "origin_ref": origin_ref,
    }
    source_fingerprint = hashlib.sha256(
        json.dumps(source_material, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    scope = request.get("coordination_scope_sha256")
    if scope is None:
        scope = hashlib.sha256(
            json.dumps(
                {
                    "cwd": request.get("cwd"),
                    "resource_keys": sorted(request.get("resource_keys", [])),
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
    if not isinstance(scope, str) or re.fullmatch(r"[0-9a-f]{64}", scope) is None:
        raise ValueError("Bureau coordination scope identity is invalid")
    return {
        "repository_head": head,
        "source_fingerprint_sha256": source_fingerprint,
        "scope_sha256": scope,
        "purpose": "bureau-dispatch:" + request_id,
    }


class _NixTasksBridge:
    # The active Grabowski Nix Python owns its native extension ABI.
    def __init__(self, interpreter: Path) -> None:
        self.interpreter = interpreter
        self._call("_probe")

    def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        payload = json.dumps(
            {"method": method, "args": args, "kwargs": kwargs},
            ensure_ascii=False,
            allow_nan=False,
        )
        try:
            completed = subprocess.run(
                [str(self.interpreter), "-I", "-B", "-c", _TASK_WORKER],
                input=payload,
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                "Grabowski task call timed out; outcome unknown, reconcile before retry"
            ) from exc
        except OSError as exc:
            raise RuntimeError("Grabowski task interpreter unavailable") from exc
        if completed.returncode:
            raise RuntimeError(
                "Grabowski task call failed in its native Python runtime: "
                + completed.stderr.strip()[-600:]
            )
        if len(completed.stdout) > 8 * 1024 * 1024:
            raise RuntimeError("Grabowski task response exceeded size limit")
        try:
            response = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "Grabowski task response was not JSON; reconcile before retry"
            ) from exc
        if not isinstance(response, dict) or set(response) != {"result"}:
            raise RuntimeError("Grabowski task response contract invalid")
        return response["result"]

    def grabowski_task_start(self, **kwargs: Any) -> dict[str, Any]:
        return self._call("grabowski_task_start", **kwargs)

    def grabowski_task_find_by_request_id(self, request_id: str) -> Any:
        return self._call("grabowski_task_find_by_request_id", request_id)

    def grabowski_task_status(self, task_id: str) -> dict[str, Any]:
        return self._call("grabowski_task_status", task_id)

    def grabowski_task_cancel(self, task_id: str) -> dict[str, Any]:
        return self._call("grabowski_task_cancel", task_id)

    def grabowski_task_resume(self, task_id: str) -> dict[str, Any]:
        return self._call("grabowski_task_resume", task_id)


@dataclass(frozen=True)
class ExistingRegistration:
    """An observed task, never permission to start one."""

    task_id: str


class GrabowskiTaskAdapter:
    """Adapter for Grabowski's persistent task API, with native Python isolation."""

    system = "grabowski-task"
    aliases = ("grabowski-job",)

    def __init__(
        self, source_root: Path | None = None, *, prefer_live_operator: bool = False
    ):
        interpreter = _active_grabowski_python() if prefer_live_operator else None
        if interpreter is not None:
            self.tasks = _NixTasksBridge(interpreter)
            return
        configured = os.environ.get("BUREAU_GRABOWSKI_SRC")
        candidate = source_root or (Path(configured) if configured else None)
        if candidate is None:
            default = Path.home() / "repos/grabowski/src"
            candidate = default if default.is_dir() else None
        if candidate is not None:
            resolved = str(candidate.expanduser().resolve())
            if resolved not in sys.path:
                sys.path.insert(0, resolved)
        self.tasks = importlib.import_module("grabowski_tasks")

    @staticmethod
    def _record(value: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(value, dict) or ("task" in value and not isinstance(value["task"], dict)):
            raise RuntimeError("invalid Grabowski task record")
        return value.get("task", value)

    @staticmethod
    def registration_supported(handoff: dict[str, Any]) -> bool:
        return bool(
            handoff.get("host") == "heim-pc" and handoff.get("policy") == "autonomous"
            and handoff.get("resume_policy") == "never"
            and handoff.get("request_id") == handoff["run_id"] + ":dispatch-1"
            and handoff.get("resource_keys") and handoff.get("argv")
            and handoff["argv"][0] != RUNTIME_REFRESH_EXECUTOR_COMMAND
        )

    @contextmanager
    def registration_window(self, handoff: dict[str, Any]):
        """Hold Grabowski's own reentrant task writer through registration.

        A native launch persists 'launching' before lease adoption or execution.
        The schema-checked trigger changes the revision on that very insert.
        An unrelated task change can conservatively prevent recovery too.
        """
        tasks = self.tasks
        if not self.registration_supported(handoff):
            raise RuntimeError("no local registration proof for this dispatch")
        if isinstance(tasks, _NixTasksBridge):
            digest = tasks._call("registration_snapshot", handoff, None)
            if isinstance(digest, dict) and set(digest) == {"existing"}:
                yield ExistingRegistration(self._registered_id(digest["existing"]))
                return
            if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
                raise RuntimeError("invalid native registration snapshot")
            yield digest
            return
        if ("launching" not in tasks.TASK_RECONCILE_CANDIDATE_STATES
                or not callable(getattr(tasks, "grabowski_task_find_by_request_id", None))):
            raise RuntimeError("no local registration proof for this dispatch")
        with tasks._task_mutation_lock():
            with tasks._task_readonly_snapshot() as db:
                version = tasks._task_reconcile_revision_contract(db)
                if (not version or version.get("contract_version") != "1"
                        or not re.fullmatch("[a-f0-9]{64}", version["revision"])):
                    raise RuntimeError("unverified task revision")
                path = tasks.TASK_DB
                info = path.stat()
                proof = [str(path), info.st_dev, info.st_ino, version, handoff]
                digest = hashlib.sha256(
                    json.dumps(proof, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()
            existing = self.recover(handoff["request_id"])
            yield ExistingRegistration(existing) if existing is not None else digest

    def dispatch(self, request: dict[str, Any], *, registration: str | None = None) -> str:
        start = self.tasks.grabowski_task_start
        argv = list(request["argv"])
        reserved = bool(argv) and argv[0] == RUNTIME_REFRESH_EXECUTOR_COMMAND
        kwargs: dict[str, Any] = {
            "host": request["host"],
            "argv": argv,
            "cwd": request.get("cwd"),
            "runtime_seconds": int(request.get("runtime_seconds", 7200)),
            "resume_policy": request.get(
                "resume_policy", "never" if reserved else "verify-then-retry"
            ),
            "cpu_weight": int(request.get("cpu_weight", 100)),
            "io_weight": int(request.get("io_weight", 100)),
            "memory_max_bytes": request.get("memory_max_bytes"),
        }
        if reserved:
            # Never synthesize resource_keys or operation_identity: the reserved
            # executor derives both from the hash-bound intent and rejects callers
            # that supply them, even as an empty list.
            if request.get("resource_keys"):
                raise ValueError("runtime-refresh executor resource_keys are server-owned")
        else:
            kwargs["resource_keys"] = list(request.get("resource_keys", []))
        parameters = inspect.signature(start).parameters
        if isinstance(self.tasks, _NixTasksBridge) or "operation_identity" in parameters:
            if not reserved and (
                request.get("request_id") is not None or request.get("origin_ref") is not None
            ):
                kwargs["operation_identity"] = _bureau_operation_identity(request)
        elif not reserved:
            for key in ("origin_ref", "request_id"):
                if key in parameters and key in request:
                    kwargs[key] = request[key]
        if registration is not None and isinstance(self.tasks, _NixTasksBridge):
            result = self._record(self.tasks._call(
                "start_if_unregistered", request, registration, **kwargs,
            ))
        else:
            result = self._record(start(**kwargs))
        task_id = result.get("task_id") or result.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise RuntimeError("Grabowski did not return a task id")
        return task_id

    def recover(self, request_id: str) -> str | None:
        finder = getattr(self.tasks, "grabowski_task_find_by_request_id", None)
        if finder is None:
            return None
        result = finder(request_id)
        if result is None:
            return None
        return self._registered_id(result)

    def _registered_id(self, result: dict[str, Any]) -> str:
        record = self._record(result)
        task_id = record.get("task_id") or record.get("id")
        if not isinstance(task_id, str) or not task_id or task_id.strip() != task_id:
            raise RuntimeError("invalid Grabowski request binding")
        return task_id

    def cancel(self, external_id: str) -> dict[str, Any]:
        return self._record(self.tasks.grabowski_task_cancel(external_id))

    def resume(self, external_id: str) -> dict[str, Any]:
        return self._record(self.tasks.grabowski_task_resume(external_id))

    def observe(self, external_id: str) -> Observation:
        record = self._record(self.tasks.grabowski_task_status(external_id))
        state = str(record.get("state", "unknown"))
        mapped = {
            "launching": "running",
            "running": "running",
            "completed": "succeeded",
            "failed": "failed",
            "cancelled": "cancelled",
            "interrupted": "interrupted",
        }.get(state, "unknown")
        return Observation(mapped, record)
