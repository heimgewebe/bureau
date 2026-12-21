from pathlib import Path
from types import SimpleNamespace

from bureau import cli, grabowski_adapter


def test_active_nix_python_comes_from_systemd_executable(monkeypatch):
    native = Path(
        "/nix/store/" + "a" * 32 + "-grabowski-operator-02c70ad4/bin/python3"
    )
    operator = native.with_name("grabowski-operator")

    def fake_run(argv, **kwargs):
        assert argv[:2] == ["systemctl", "show"]
        return SimpleNamespace(
            returncode=0,
            stdout=(
                "ActiveState=active\n"
                f"ExecStart={{ path={operator} ; argv[]={operator} ; }}\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(grabowski_adapter.subprocess, "run", fake_run)
    monkeypatch.setattr(Path, "is_file", lambda path: path == native)
    assert grabowski_adapter._active_grabowski_python() == native


def test_inactive_operator_does_not_offer_a_false_runtime(monkeypatch):
    monkeypatch.setattr(
        grabowski_adapter.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout="ActiveState=inactive\n", stderr=""
        ),
    )
    assert grabowski_adapter._active_grabowski_python() is None


def test_live_bridge_preserves_task_api_and_keeps_argv_off_command_line(monkeypatch):
    native = Path("/nix/store/known-operator/bin/python3")
    legacy_root = Path("/temporary/legacy-grabowski-python310")
    requests = []

    def fake_run(argv, **kwargs):
        assert argv[:3] == [str(native), "-I", "-B"]
        assert kwargs["timeout"] == 45
        import json

        payload = json.loads(kwargs["input"])
        requests.append({"argv": argv, "payload": payload})
        method = payload["method"]
        responses = {
            "_probe": {"python": [3, 12]},
            "grabowski_task_start": {"task": {"task_id": "started-task"}},
            "grabowski_task_status": {
                "task_id": "started-task",
                "state": "completed",
            },
            "grabowski_task_cancel": {"state": "cancelled"},
            "grabowski_task_resume": {"state": "running"},
            "grabowski_task_find_by_request_id": None,
        }
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"result": responses[method]}),
            stderr="",
        )

    monkeypatch.setattr(grabowski_adapter, "_active_grabowski_python", lambda: native)
    monkeypatch.setattr(grabowski_adapter.subprocess, "run", fake_run)
    adapter = grabowski_adapter.GrabowskiTaskAdapter(
        legacy_root, prefer_live_operator=True
    )
    assert adapter.dispatch({
        "host": "heim-pc", "argv": ["echo", "secret-example-value"]
    }) == "started-task"
    observed = adapter.observe("started-task")
    assert observed.state == "succeeded"
    assert observed.detail["task_id"] == "started-task"
    assert adapter.recover("not-present") is None
    assert adapter.cancel("started-task")["state"] == "cancelled"
    assert adapter.resume("started-task")["state"] == "running"
    assert [x["payload"]["method"] for x in requests] == [
        "_probe",
        "grabowski_task_start",
        "grabowski_task_status",
        "grabowski_task_find_by_request_id",
        "grabowski_task_cancel",
        "grabowski_task_resume",
    ]
    for call in requests:
        assert "secret-example-value" not in " ".join(call["argv"])


def test_timeout_never_implicitly_retries_task_dispatch(monkeypatch):
    import json
    import subprocess

    calls = []

    def fake_run(argv, **kwargs):
        payload = json.loads(kwargs["input"])
        calls.append(payload["method"])
        if payload["method"] == "_probe":
            return SimpleNamespace(
                returncode=0,
                stdout='{"result":{"python":[3,12]}}',
                stderr="",
            )
        raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs["timeout"])

    monkeypatch.setattr(grabowski_adapter.subprocess, "run", fake_run)
    bridge = grabowski_adapter._NixTasksBridge(Path("/nix/store/known/bin/python3"))
    try:
        bridge.grabowski_task_start(host="heim-pc", argv=["true"])
    except RuntimeError as exc:
        assert "outcome unknown" in str(exc)
    else:
        raise AssertionError("task dispatch timeout was incorrectly accepted")
    assert calls == ["_probe", "grabowski_task_start"]


def test_cli_keeps_explicit_source_override(monkeypatch, tmp_path):
    calls = []

    class Adapter:
        system = "grabowski-task"
        aliases = ("grabowski-job",)

        def __init__(self, path, **kwargs):
            calls.append((path, kwargs))

    monkeypatch.setattr(grabowski_adapter, "GrabowskiTaskAdapter", Adapter)
    source = tmp_path / "explicit-grabowski-src"
    assert cli.adapters(SimpleNamespace(grabowski_source=str(source))).status()[
        "grabowski-task"
    ] == {"available": True}
    assert calls == [(source, {})]
    monkeypatch.setattr(cli, "default_grabowski_source", lambda: source)
    assert cli.adapters(SimpleNamespace(grabowski_source=None)).status()[
        "grabowski-task"
    ] == {"available": True}
    assert calls[-1] == (source, {"prefer_live_operator": True})



def test_native_dispatch_identity_survives_ack_loss(monkeypatch, tmp_path):
    import json

    manifest = tmp_path / "deployment-manifest.json"
    head = "c" * 40
    manifest.write_text(json.dumps({"source_commit": head}), encoding="utf-8")
    monkeypatch.setenv("BUREAU_RUNTIME_MANIFEST", str(manifest))
    runtime_python = Path("/nix/store/native-operator/bin/python3")
    monkeypatch.setattr(
        grabowski_adapter, "_active_grabowski_python", lambda: runtime_python
    )
    operations = []
    commands = []

    def fake_run(argv, **kwargs):
        commands.append(argv)
        payload = json.loads(kwargs["input"])
        operations.append(payload)
        if payload["method"] == "_probe":
            result = {"python": [3, 12]}
        elif payload["method"] == "grabowski_task_start":
            result = {"task": {"task_id": "durable-native-task"}}
        elif payload["method"] == "grabowski_task_find_by_request_id":
            result = {"task_id": "durable-native-task"}
        else:
            raise AssertionError(payload["method"])
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"result": result}), stderr=""
        )

    monkeypatch.setattr(grabowski_adapter.subprocess, "run", fake_run)
    adapter = grabowski_adapter.GrabowskiTaskAdapter(prefer_live_operator=True)
    run_id = "BUR-RUN-20261031T085200Z-0123456789"
    rid = run_id + ":dispatch-1"
    request = {
        "host": "heim-pc",
        "cwd": "/home/alex",
        "argv": ["echo", "test-only"],
        "resource_keys": ["repo:/home/alex/repos/example"],
        "request_id": rid,
        "origin_ref": "bureau:" + run_id,
        "task_sha256": "1" * 64,
        "plan_sha256": "2" * 64,
        "envelope_sha256": "3" * 64,
        "coordination_scope_sha256": "4" * 64,
    }
    assert adapter.dispatch(request) == "durable-native-task"
    assert adapter.recover(rid) == "durable-native-task"
    start = operations[1]
    assert start["method"] == "grabowski_task_start"
    identity = start["kwargs"]["operation_identity"]
    assert identity["repository_head"] == head
    assert identity["scope_sha256"] == "4" * 64
    assert identity["purpose"] == "bureau-dispatch:" + rid
    assert len(identity["source_fingerprint_sha256"]) == 64
    assert operations[2]["args"] == [rid]
    for command in commands:
        assert rid not in " ".join(command)
        assert command[:3] == [str(runtime_python), "-I", "-B"]


def test_native_dispatch_rejects_mismatched_bureau_origin_before_launch(
    monkeypatch, tmp_path
):
    import json

    manifest = tmp_path / "deployment-manifest.json"
    manifest.write_text(
        json.dumps({"source_commit": "c" * 40}), encoding="utf-8"
    )
    monkeypatch.setenv("BUREAU_RUNTIME_MANIFEST", str(manifest))
    python = Path("/nix/store/native/bin/python3")
    monkeypatch.setattr(grabowski_adapter, "_active_grabowski_python", lambda: python)
    executed = []

    def fake_run(argv, **kwargs):
        payload = json.loads(kwargs["input"])
        executed.append(payload["method"])
        if payload["method"] != "_probe":
            raise AssertionError("malformed identity reached native task API")
        return SimpleNamespace(
            returncode=0,
            stdout='{"result":{"python":[3,12]}}',
            stderr="",
        )

    monkeypatch.setattr(grabowski_adapter.subprocess, "run", fake_run)
    adapter = grabowski_adapter.GrabowskiTaskAdapter(prefer_live_operator=True)
    try:
        adapter.dispatch({
            "host": "heim-pc",
            "argv": ["true"],
            "request_id": "BUR-RUN-20261031T085200Z-0123456789:dispatch-1",
            "origin_ref": "bureau:unrelated",
        })
    except ValueError as exc:
        assert "request/origin" in str(exc)
    else:
        raise AssertionError("mismatched Bureau run identity was dispatched")
    assert executed == ["_probe"]


def _reserved_request(**extra):
    return {
        "host": "heim-pc",
        "cwd": "/home/alex",
        "argv": [
            grabowski_adapter.RUNTIME_REFRESH_EXECUTOR_COMMAND,
            "--intent", "/home/alex/.local/state/bureau/runtime-refresh/intents/i.json",
            "--expected-intent-sha256", "a" * 64,
            "--lease-owner", "owner",
            "--lease-task-id", "b" * 24,
        ],
        **extra,
    }


def test_reserved_runtime_refresh_dispatch_omits_server_owned_fields(monkeypatch):
    import json

    monkeypatch.setattr(
        grabowski_adapter, "_active_grabowski_python",
        lambda: Path("/nix/store/native-operator/bin/python3"),
    )
    operations = []

    def fake_run(argv, **kwargs):
        payload = json.loads(kwargs["input"])
        operations.append(payload)
        result = {"python": [3, 12]} if payload["method"] == "_probe" else {
            "task": {"task_id": "reserved-task"}
        }
        return SimpleNamespace(returncode=0, stdout=json.dumps({"result": result}), stderr="")

    monkeypatch.setattr(grabowski_adapter.subprocess, "run", fake_run)
    adapter = grabowski_adapter.GrabowskiTaskAdapter(prefer_live_operator=True)
    run_id = "BUR-RUN-20261031T085200Z-0123456789"
    assert adapter.dispatch(_reserved_request(
        request_id=run_id + ":dispatch-1", origin_ref="bureau:" + run_id,
    )) == "reserved-task"
    kwargs = operations[1]["kwargs"]
    # Grabowski rejects both keys even when empty, so they must be absent.
    assert "resource_keys" not in kwargs
    assert "operation_identity" not in kwargs
    assert kwargs["resume_policy"] == "never"
    assert kwargs["cwd"] == "/home/alex"


def test_reserved_runtime_refresh_dispatch_rejects_caller_resources_before_start(monkeypatch):
    import json

    monkeypatch.setattr(
        grabowski_adapter, "_active_grabowski_python",
        lambda: Path("/nix/store/native-operator/bin/python3"),
    )
    methods = []

    def fake_run(argv, **kwargs):
        methods.append(json.loads(kwargs["input"])["method"])
        return SimpleNamespace(returncode=0, stdout='{"result":{"python":[3,12]}}', stderr="")

    monkeypatch.setattr(grabowski_adapter.subprocess, "run", fake_run)
    adapter = grabowski_adapter.GrabowskiTaskAdapter(prefer_live_operator=True)
    try:
        adapter.dispatch(_reserved_request(resource_keys=["path:/home/alex/.local/bin/bureau"]))
    except ValueError as exc:
        assert "server-owned" in str(exc)
    else:
        raise AssertionError("caller resource_keys reached the reserved executor")
    assert methods == ["_probe"]


def test_reserved_runtime_refresh_dispatch_keeps_explicit_resume_policy_for_grabowski_to_reject(
    monkeypatch,
):
    captured = {}

    def start(**kwargs):
        captured.update(kwargs)
        return {"task_id": "t"}

    adapter = grabowski_adapter.GrabowskiTaskAdapter.__new__(
        grabowski_adapter.GrabowskiTaskAdapter
    )
    adapter.tasks = SimpleNamespace(grabowski_task_start=start)
    assert adapter.dispatch(_reserved_request(resume_policy="verify-then-retry")) == "t"
    assert captured["resume_policy"] == "verify-then-retry"
    assert "resource_keys" not in captured and "operation_identity" not in captured


def test_direct_dispatch_recovers_after_lost_reply(monkeypatch, tmp_path):
    import json

    import pytest

    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"source_commit": "a" * 40}), encoding="utf-8")
    monkeypatch.setenv("BUREAU_RUNTIME_MANIFEST", str(manifest))
    run = "BUR-RUN-20261221T070000Z-0123456789"
    request = {
        "host": "heim-pc", "argv": ["true"], "cwd": str(tmp_path),
        "request_id": run + ":dispatch-1", "origin_ref": "bureau:" + run,
        "task_sha256": "1" * 64, "plan_sha256": "2" * 64, "envelope_sha256": "3" * 64,
    }
    starts = []

    def start(*, operation_identity=None, **kwargs):
        starts.append(operation_identity)
        raise TimeoutError("reply lost")

    def find(request_id):
        if starts[0]["purpose"] == "bureau-dispatch:" + request_id:
            return {"task_id": "original"}

    adapter = grabowski_adapter.GrabowskiTaskAdapter.__new__(grabowski_adapter.GrabowskiTaskAdapter)
    adapter.tasks = SimpleNamespace(
        grabowski_task_start=start, grabowski_task_find_by_request_id=find,
    )
    with pytest.raises(TimeoutError):
        adapter.dispatch(request)
    assert starts == [grabowski_adapter._bureau_operation_identity(request)]
    assert adapter.recover(request["request_id"]) == "original"
    assert adapter.recover("other:dispatch-1") is None
    with pytest.raises(ValueError, match="request/origin"):
        adapter.dispatch(dict(request, origin_ref="bureau:another"))
    assert len(starts) == 1
