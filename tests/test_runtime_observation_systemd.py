"""Static safety checks for the runtime observation reference units.

systemd is a reference deployment, not a Bureau Core dependency. These tests
only read the unit files; they assert that the units stay one-shot, hardened
and free of dispatch, merge, completion, queue or cleanup mutations.
"""

from __future__ import annotations

from pathlib import Path

import pytest

OPS = Path(__file__).parents[1] / "ops/systemd"

SERVICES = (
    OPS / "bureau-status-projection.service",
    OPS / "bureau-reconcile.service",
    OPS / "bureau-status-capsule.service",
)
TIMERS = (
    OPS / "bureau-status-projection.timer",
    OPS / "bureau-reconcile.timer",
    OPS / "bureau-status-capsule.timer",
)

FORBIDDEN_SUBCOMMANDS = (
    "claim-next",
    "checkout-next",
    "complete",
    "fail",
    "handoff",
    "workspace-cleanup",
    "workspace-create",
    "source-sync",
    "verification-stamp",
    "merge",
)

REQUIRED_HARDENING = (
    "Type=oneshot",
    "NoNewPrivileges=true",
    "PrivateTmp=true",
    "ProtectSystem=strict",
    "ProtectHome=read-only",
    "UMask=0077",
)

PRIVILEGED_ONLY_HARDENING = (
    "ProtectKernelTunables=true",
    "ProtectKernelModules=true",
    "ProtectControlGroups=true",
)


def test_reference_units_exist() -> None:
    for unit in (*SERVICES, *TIMERS):
        assert unit.is_file(), unit


def test_services_are_hardened_oneshots() -> None:
    for service in SERVICES:
        text = service.read_text(encoding="utf-8")
        for line in REQUIRED_HARDENING:
            assert line in text, f"{service.name} is missing {line}"
        for line in PRIVILEGED_ONLY_HARDENING:
            assert line not in text, f"{service.name} must not use {line} (user unit)"


def test_services_run_only_allowed_one_shot_commands() -> None:
    for service in SERVICES:
        text = service.read_text(encoding="utf-8")
        exec_lines = [
            line for line in text.splitlines() if line.startswith("ExecStart=")
        ]
        assert len(exec_lines) == 1, f"{service.name} must have exactly one ExecStart"
        exec_line = exec_lines[0]
        for forbidden in FORBIDDEN_SUBCOMMANDS:
            assert forbidden not in exec_line, (
                f"{service.name} must not run '{forbidden}'"
            )
        assert "ExecStartPre" not in text
        assert "ExecStopPost" not in text


def test_core_cli_units_use_the_manifest_bound_launcher() -> None:
    for name in ("bureau-status-projection.service", "bureau-reconcile.service"):
        text = (OPS / name).read_text(encoding="utf-8")
        assert "ConditionFileIsExecutable=%h/.local/bin/bureau" in text
        assert "ExecStart=%h/.local/bin/bureau " in text
        assert "/bureau/venv/bin/bureau" not in text


def test_projection_service_is_read_only() -> None:
    text = (OPS / "bureau-status-projection.service").read_text(encoding="utf-8")
    assert "status-projection" in text
    assert "ReadWritePaths" not in text, "the projection unit must stay read-only"


def test_reconcile_service_is_bounded_to_the_state_root() -> None:
    text = (OPS / "bureau-reconcile.service").read_text(encoding="utf-8")
    assert " reconcile" in text
    assert "ReadWritePaths=%h/.local/state/bureau" in text
    assert "--stale-after" in text
    assert "--periodic-runs-only" in text
    assert "--state-root %h/.local/state/bureau" in text
    assert "--root %h/repos/bureau" not in text
    assert "ReadWritePaths=%h/.local/state/bureau %h/.local/state/grabowski" in text


def test_status_capsule_service_uses_managed_launcher_and_bounded_network() -> None:
    text = (OPS / "bureau-status-capsule.service").read_text(encoding="utf-8")
    assert "ConditionFileIsExecutable=%h/.local/bin/bureau-status-capsule" in text
    assert "ExecStart=%h/.local/bin/bureau-status-capsule write" in text
    assert "/bureau/venv/bin/bureau-status-capsule" not in text
    assert "--canonical-repo %h/repos/bureau" in text
    assert "--state-root %h/.local/state/bureau" in text
    assert "ReadOnlyPaths=%h/repos/bureau %h/.local/state/bureau" in text
    assert "ReadWritePaths=%h/.local/state/bureau-readonly" in text
    assert "ConditionPathIsDirectory=%h/.local/state/bureau-readonly" in text
    assert "StateDirectory=" not in text
    assert "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6" in text.splitlines()
    assert " fetch" not in text
    assert "--root %h/repos/bureau" not in text
    docs = (
        Path(__file__).parents[1] / "docs" / "bureau-status-capsule-v1.md"
    ).read_text(encoding="utf-8")
    assert 'git -C ~/repos/bureau archive --format=tar.gz' in docs
    assert 'release_venv="$HOME/.local/share/bureau/venv-${release}"' in docs
    assert 'test ! -e "$release_venv"' in docs
    assert 'rm -f "$HOME/.local/share/bureau/venv.next"' in docs
    assert 'mv -Tf "$HOME/.local/share/bureau/venv.next"' in docs
    assert "pip install -e" not in docs
    assert "install -d -m 0700 ~/.local/state/bureau-readonly" in docs


def test_timers_reference_their_services_and_persist() -> None:
    for timer in TIMERS:
        text = timer.read_text(encoding="utf-8")
        assert "Persistent=true" in text
        assert "WantedBy=timers.target" in text
        assert f"Unit={timer.stem}.service" in text



@pytest.mark.parametrize(
    ("case", "terminal"),
    [
        ("expired", True),
        ("expired_removed", True),
        ("fresh_heartbeat", False),
        ("still_live", False),
        ("foreign", False),
        ("renewed", False),
        ("renewed_expired", False),
        ("lease_writer_blocked", True),
        ("uncertain_dispatch", False),
        ("external", False),
        ("running", False),
        ("heartbeat_race", False),
        ("metadata_drift", False),
        ("unavailable_db", False),
        ("bound_expired", True),
        ("bound_repair", True),
        ("bound_repair_live", False),
        ("bound_repair_missing", False),
        ("bound_repair_removed", False),
        ("bound_repair_changed", False),
        ("bound_repair_envelope", False),
        ("bound_repair_hash", False),
        ("bound_repair_foreign", False),
        ("bound_expired_removed", True),
        ("bound_fresh_heartbeat", False),
        ("bound_still_live", False),
        ("bound_renewed", False),
        ("bound_foreign", False),
        ("bound_drift", False),
        ("bound_external", False),
        ("bound_heartbeat_race", False),
        ("bound_metadata_drift", False),
    ],
)
def test_periodic_reconcile_preserves_exact_execution_and_lease_boundaries(
    registry_factory, tmp_path, monkeypatch, case, terminal,
):
    import sqlite3
    from contextlib import contextmanager
    from datetime import datetime, timedelta, timezone

    from test_v2 import coordinated_lease_database, prepare_coordinated_registry, setup

    from bureau import v2

    root = registry_factory(1, mode="write")
    import json

    if case.startswith("bound_repair"):
        from test_v2 import init_clean_origin_main

        path = next((root / "registry/tasks").glob("*.json"))
        spec = json.loads(path.read_text())
        spec["execution"]["policy"] = "review-before-effect"
        spec["execution"].pop("grabowski_resources", None)
        spec["claims"] = [dict(spec["claims"][0], resource="repo", isolation="worktree")]
        resource = root / "registry/resources/1.json"
        item = json.loads(resource.read_text())
        item["grabowski_key"] = f"repo:{root}"
        resource.write_text(json.dumps(item))
        path.write_text(json.dumps(spec))
        init_clean_origin_main(root)
        task_id = spec["id"]
    else:
        task_id = prepare_coordinated_registry(root)
    registry, store, dispatcher = setup(root, tmp_path, monkeypatch)
    intent = dispatcher.claim_intent(
        "operator", ("repository",), task_id=task_id,
        approved=True, approval_source="periodic reconciliation test",
    )["intent"]
    binding, database = coordinated_lease_database(tmp_path / "lease-db", intent)
    claimed = dispatcher.commit_claim_intent(intent, binding, resource_db=database)
    run_id = claimed["run"]["run_id"]
    v2.create_workspace(
        registry, store, run_id, Path(intent["workspace"]["workspace_path"]).parent
    )
    workspace = Path(intent["workspace"]["workspace_path"])
    marker = workspace / "preserve-test.txt"
    marker.write_text("unchanged")
    actual_now = datetime.now(timezone.utc)
    bound = case.startswith("bound_")
    case = case.removeprefix("bound_")
    future = actual_now if case == "still_live" else actual_now + timedelta(hours=2)
    heartbeat_at = future if case == "fresh_heartbeat" else actual_now - timedelta(hours=1)
    if bound:
        from bureau import bound_activity

        run = store.run(run_id)
        activity_id = "periodic-exact-unbound-test"
        if case.startswith("repair"):
            keys = intent["required_resource_keys"]
            assert len(keys) == 1 and keys[0].startswith("repo:")
            with sqlite3.connect(database) as leases:
                leases.row_factory = sqlite3.Row
                leases.execute(
                    "UPDATE leases SET updated_at_unix=expires_at_unix+2,"
                    "expires_at_unix=expires_at_unix+?",
                    (9000 if case == "repair_live" else 600,),
                )
                snap = dict(leases.execute(
                    "SELECT resource_key,owner_id,acquired_at_unix,updated_at_unix,"
                    "expires_at_unix,metadata_sha256 FROM leases"
                ).fetchone())
                if case == "repair_changed":
                    leases.execute("UPDATE leases SET expires_at_unix=expires_at_unix+1")
                if case == "repair_removed":
                    leases.execute("DELETE FROM leases")
                if case == "repair_foreign":
                    leases.execute("UPDATE leases SET owner_id='foreign'")
            heartbeat_at = actual_now + timedelta(seconds=3610)
            proof = {k: run[k] for k in (
                "run_id", "task_id", "worker_id", "task_sha256", "plan_sha256", "envelope_sha256",
            )}
            proof.update(
                schema_version=1, kind="grabowski_bureau_pickup_lease_reacquire",
                claim_intent_sha256=intent["intent_sha256"], resource_keys=keys,
                groups=[dict(group=keys[0], method="same-owner-rebind",
                             reacquired_resource_keys=keys, resource_keys=keys)],
                external_binding=dict(external_id=None, external_observed_at=None,
                                      external_system=None, external_state=None,
                                      external_unbound=True),
                lease_generation=[snap], lease_generation_sha256=v2.legacy.sha256_json([snap]),
            )
            if case == "repair_envelope":
                proof["envelope_sha256"] = "0"*64
            digest = v2.legacy.sha256_json(proof)
            activity_id = "lease-repair:" + digest
            if case != "repair_missing":
                journal = database.parent
                for part in ("bureau-pickup", "runs", run_id):
                    journal /= part
                    journal.mkdir(mode=0o700)
                if case == "repair_hash":
                    proof["worker_id"] = "changed"
                proof_path = journal / f"lease-repair-obligation-{digest}.json"
                proof_path.write_text(json.dumps(dict(proof, receipt_sha256=digest)))
                proof_path.chmod(0o600)
        with monkeypatch.context() as activity_clock:
            activity_clock.setattr(bound_activity, "utc_now", lambda: heartbeat_at.isoformat())
            bound_activity.bound_activity_heartbeat(
                store, root, run_id, activity_id=activity_id,
                task_id=task_id, worker_id=run["worker_id"],
                task_sha256=run["task_sha256"], plan_sha256=run["plan_sha256"],
                envelope_sha256=run["envelope_sha256"], external_unbound=True,
            )
        assert (
            bound_activity.run_heartbeat_projection(store, run_id)["status"]
            == "valid-bound-activity"
        )

    class TestClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return future.astimezone(tz) if tz else future.replace(tzinfo=None)

    with store.immediate() as connection:
        if not bound or case == "drift":
            row_heartbeat = heartbeat_at - timedelta(seconds=1) if bound else heartbeat_at
            connection.execute(
                "UPDATE runs SET heartbeat_at=? WHERE run_id=?",
                (row_heartbeat.isoformat(), run_id),
            )
        if case == "uncertain_dispatch":
            connection.execute(
                "UPDATE runs SET external_state='dispatch-uncertain' WHERE run_id=?", (run_id,)
            )
        elif case == "external":
            connection.execute(
                "UPDATE runs SET external_system='codex',external_id='external-1' WHERE run_id=?",
                (run_id,),
            )
        elif case == "running":
            connection.execute("UPDATE runs SET state='running' WHERE run_id=?", (run_id,))
    with sqlite3.connect(database) as connection:
        if case == "expired_removed":
            connection.execute("DELETE FROM leases")
        elif case == "foreign":
            connection.execute("UPDATE leases SET owner_id='foreign-owner'")
        elif case == "renewed":
            connection.execute(
                "UPDATE leases SET updated_at_unix=updated_at_unix+1,"
                "expires_at_unix=expires_at_unix+10800"
            )
        elif case == "renewed_expired":
            connection.execute(
                "UPDATE leases SET updated_at_unix=updated_at_unix+1,"
                "expires_at_unix=expires_at_unix+1"
            )
        elif case == "metadata_drift":
            connection.execute("UPDATE leases SET metadata_json='{}'")
        before_leases = connection.execute("SELECT * FROM leases ORDER BY resource_key").fetchall()

    if case == "heartbeat_race":
        barrier = v2._runtime_closeout_resource_write_barrier

        @contextmanager
        def racing_barrier(*args, **kwargs):
            store.heartbeat(run_id, worker_id="operator")
            with barrier(*args, **kwargs) as connection:
                yield connection

        monkeypatch.setattr(v2, "_runtime_closeout_resource_write_barrier", racing_barrier)
    if case == "lease_writer_blocked":
        proof = v2._periodic_pickup_expiry_proven

        def racing_lease_writer(*args, **kwargs):
            with (
                sqlite3.connect(database, timeout=0) as writer,
                pytest.raises(sqlite3.OperationalError, match="locked"),
            ):
                writer.execute("BEGIN IMMEDIATE")
            return proof(*args, **kwargs)

        monkeypatch.setattr(v2, "_periodic_pickup_expiry_proven", racing_lease_writer)
    monkeypatch.setattr(v2, "datetime", TestClock)
    selected_db = database.with_name("absent.sqlite3") if case == "unavailable_db" else database
    before = store.run(run_id)
    before_task = store.task_spec(task_id)
    result = store.reconcile_periodic_runs(resource_db=selected_db)
    after = store.run(run_id)
    assert result["orphaned"] == ([run_id] if terminal else []), result
    if terminal:
        assert after["state"] == "orphaned"
        assert after["reservations"] == []
        assert after["error"] == v2.ORPHANED_STALE_WORKER_ERROR
        assert store.reconcile_periodic_runs(resource_db=database)["orphaned"] == []
    else:
        assert after["state"] == before["state"]
        assert after["reservations"] == before["reservations"]
    assert store.task_spec(task_id) == before_task
    assert after["envelope_sha256"] == before["envelope_sha256"]
    assert marker.read_text() == "unchanged"
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT * FROM leases ORDER BY resource_key"
        ).fetchall() == before_leases
