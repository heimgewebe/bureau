from bureau import cli
from bureau.core import Dispatcher, Registry, StateStore


def test_brief_is_bounded_read_only_and_preserves_uncertainty(registry_factory, tmp_path):
    registry = Registry.load(registry_factory(task_count=3))
    store = StateStore(tmp_path / "bureau.sqlite3", tmp_path)
    dispatcher = Dispatcher(registry, store)
    result = dispatcher.what_now(set(), compact=True, limit=128)
    with store.connect() as conn:
        before = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    brief = cli._brief_work(result, store, 2)
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == before
    assert brief["advisory_only"] is True
    assert brief["pr_scope"] == result["open_pr_observation"]["status"]
    assert len(brief["items"]) == 2
    assert len({item["task_id"] for item in brief["items"]}) == 2
    assert not cli._brief_work(result, store, 0)["items"]
    assert (
        cli._command_effect_scope(cli.parser().parse_args(["what-now", "--brief"])) == "read_only"
    )


def test_brief_distinguishes_history_from_live_blockers(registry_factory, tmp_path, capsys):
    import json

    from bureau.v2 import fail_run

    registry = Registry.load(registry_factory(task_count=3))
    store = StateStore(tmp_path / "bureau.sqlite3", tmp_path)
    dispatcher = Dispatcher(registry, store)
    run = dispatcher.claim_next("worker", ("repository",))["run"]
    fail_run(store, run["run_id"], "PR_HANDOFF_PENDING: private details")
    result = dispatcher.what_now(set(), compact=True, limit=128)
    card = {
        "task_id": run["task_id"],
        "title": "existing",
        "eligible": True,
        "effective_state": "ready",
    }
    result.update(ranked_eligible=[card], advisory_candidates=[], blocked=[])
    brief = cli._brief_work(result, store, 4)
    assert brief["items"][0]["action"] == "check_handoff"
    assert "private details" not in str(brief)
    cli.emit(brief, True)
    encoded = capsys.readouterr().out
    assert len(encoded.splitlines()) == 1
    decoded = json.loads(encoded)
    assert decoded.get("result", decoded)["items"] == brief["items"]
    card["blocking_child_task_ids"] = ["child"]
    wait = cli._brief_work(result, store, 4)["items"][0]
    assert wait["action"] == "wait" and wait["child"] == "child"
