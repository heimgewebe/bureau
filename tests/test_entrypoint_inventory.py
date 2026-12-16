from __future__ import annotations

from pathlib import Path

from bureau.entrypoint_inventory import build_inventory

ROOT = Path(__file__).resolve().parents[1]


def test_inventory_lists_all_packaged_console_scripts() -> None:
    inventory = build_inventory(ROOT)
    names = {entry["name"] for entry in inventory["console_scripts"]}

    assert inventory["summary"]["packaged_console_scripts"] == 12
    assert "bureau" in names
    assert "bureau-agent-scout" in names
    assert not any(name.startswith("bureau-systemkatalog-") for name in names)
    assert not any(name.startswith("bureau-cabinet-") for name in names)
    assert "bureau-gemini-preflight" in names
    assert "bureau-gemini-review-lane" in names
    assert "bureau-status-capsule" in names


def test_inventory_covers_systemd_exec_start_commands() -> None:
    inventory = build_inventory(ROOT)
    units = {unit["unit"]: unit for unit in inventory["systemd_units"]}

    snapshot_service = ROOT / "ops/systemd/bureau-state-snapshot.service"
    snapshot_timer = ROOT / "ops/systemd/bureau-state-snapshot.timer"
    assert snapshot_service.is_file() is snapshot_timer.is_file()
    expected_unit_count = 15 if snapshot_service.is_file() else 14

    assert inventory["summary"]["systemd_services"] == expected_unit_count + 1
    assert inventory["summary"]["systemd_timers"] == expected_unit_count
    if snapshot_service.is_file():
        assert (
            units["ops/systemd/bureau-state-snapshot.service"]["matched_console_script"]
            == "bureau"
        )
    assert (
        units["ops/systemd/bureau-status-projection.service"]["matched_console_script"] == "bureau"
    )
    assert units["ops/systemd/bureau-reconcile.service"]["matched_console_script"] == "bureau"
    assert (
        units["ops/systemd/bureau-status-capsule.service"]["matched_console_script"]
        == "bureau-status-capsule"
    )
    assert units["ops/systemd/bureau-task-supply.service"]["command_basename"] == "bureau"
    assert (
        units["ops/systemd/bureau-task-supply.service"]["matched_console_script"]
        == "bureau"
    )
    assert (
        units["ops/systemd/bureau-source-pr-bridge.service"]["matched_console_script"]
        == "bureau"
    )
    assert (
        units["ops/systemd/bureau-review-steward.service"]["matched_console_script"]
        == "bureau-review-steward"
    )
    assert units["ops/systemd/bureau-agent-frontier.service"]["command_basename"] == (
        "bureau-agent-frontier"
    )
    assert "ops/systemd/bureau-codex-bridge.service" not in units
    assert units["ops/systemd/bureau-state-backup.service"]["matched_console_script"] == "bureau"
    assert (
        units["ops/systemd/bureau-state-restore-test.service"]["matched_console_script"] == "bureau"
    )
    assert (
        units["ops/systemd/bureau-state-retention.service"]["matched_console_script"] == "bureau"
    )
    restore = (ROOT / "ops/systemd/bureau-state-restore-test.service").read_text(
        encoding="utf-8"
    ).splitlines()
    assert "OnSuccess=bureau-state-retention.service" in restore
    assert [line for line in restore if line.startswith("RestrictAddressFamilies=")] == [
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6"
    ]
    for step in ("backup", "retention"):
        unit = (ROOT / f"ops/systemd/bureau-state-{step}.service").read_text(encoding="utf-8")
        assert "RestrictAddressFamilies=AF_UNIX" in unit.splitlines()
    assert "-%h/.local/state/bureau-closure/review-receipts" in (
        ROOT / "ops/systemd/bureau-state-retention.service"
    ).read_text(encoding="utf-8")


def test_inventory_records_hidden_or_module_entrypoints_without_promoting_them() -> None:
    inventory = build_inventory(ROOT)
    modules = {entry["module"] for entry in inventory["module_entrypoints"]}

    assert "bureau.cli" in modules
    assert "bureau.cycle_contract" in modules
    assert "bureau.discovery" in modules
    assert "safe_to_remove_entrypoints" in inventory["does_not_establish"]


def test_consolidation_plan_lists_current_console_scripts_and_units() -> None:
    inventory = build_inventory(ROOT)
    plan = (ROOT / "docs/bur-2026-004-t004-console-entrypoint-consolidation-plan.md").read_text(
        encoding="utf-8"
    )

    for entry in inventory["console_scripts"]:
        assert f"`{entry['name']}`" in plan
    for unit in inventory["systemd_units"]:
        assert f"`{Path(unit['unit']).name}`" in plan
    assert "T014-authorized Cabinet-to-Systemkatalog identity migration" in plan
    assert "No warning may be printed in `--json` mode" in plan


def test_retired_system_catalog_candidate_commands_are_absent() -> None:
    from argparse import _SubParsersAction

    from bureau.cli import parser

    command_choices: set[str] = set()
    for action in parser()._actions:
        if isinstance(action, _SubParsersAction):
            command_choices.update(action.choices)

    retired = {
        "systemkatalog-graph",
        "systemkatalog-frontier",
        "systemkatalog-bridge-probe",
        "systemkatalog-promote",
        "systemkatalog-validate-task",
        "systemkatalog-import-preview",
        "systemkatalog-import-reviewed",
    }

    assert retired.isdisjoint(command_choices)
    assert {
        "frontier",
        "what-now",
        "repo-balls",
        "live-register",
        "state-backup",
        "state-restore-test",
        "state-retention",
    } <= command_choices
