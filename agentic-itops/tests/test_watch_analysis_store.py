"""M2 has its own transactions, artifacts, scopes and deployment migration."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
import hashlib
from pathlib import Path
import sqlite3

import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json, utc
from agentic_itops.consumer.storage_contract import LostLease
from agentic_itops.watch_analysis.config import WatchAnalysisConfig
from agentic_itops.watch_analysis.runner import WatchAnalysisRunner
from agentic_itops.watch_analysis.store import (
    AnalysisIntegrityError, SQLiteWatchAnalysisStore, SqlServerWatchAnalysisStore,
)
from tests.test_log_bridge import START, row
from tests.test_watch_core import setup as collector_setup


@pytest.fixture
def analysis_setup(collector_setup):
    watch, collector, evidence, transport, runner, clock = collector_setup
    config = WatchAnalysisConfig(watch, enabled=True)
    store = SQLiteWatchAnalysisStore(collector.path, clock=lambda: clock[0])
    store.bootstrap_schema()
    analysis = WatchAnalysisRunner(config, store, evidence)
    return config, store, analysis, collector_setup


def collect(setup, values=None):
    watch, collector, evidence, transport, runner, clock = setup
    for value in values if values is not None else [row()]:
        transport.add(value, START + timedelta(minutes=1))
    runner.tick(now=clock[0])


def tables(store):
    with closing(sqlite3.connect(store.path)) as connection:
        return {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def count(store, table):
    with closing(sqlite3.connect(store.path)) as connection:
        return connection.execute(f"SELECT COUNT(*) FROM WatchAnalysis{table}").fetchone()[0]


def test_constructors_disabled_zero_io(collector_setup):
    watch = collector_setup[0]
    calls = []

    def forbidden():
        calls.append(1)
        raise AssertionError("disabled runner performed I/O")

    store = SqlServerWatchAnalysisStore(forbidden)
    config = WatchAnalysisConfig(watch)
    runner = WatchAnalysisRunner(config, store, object())
    assert runner.tick()["status"] == "paused"
    assert store.acquire(config) is None
    assert calls == []
    path = Path(collector_setup[1].path).with_name("not-created.db")
    SQLiteWatchAnalysisStore(path)
    assert not path.exists()


def test_config_does_not_offer_source_overrides_and_bounds(collector_setup):
    watch = collector_setup[0]
    assert WatchAnalysisConfig(watch).enabled is False
    for change in ({"max_rows": 2001}, {"max_run_span_seconds": 7201},
                   {"max_history": 101}, {"tick_seconds": 240, "lease_seconds": 120}):
        with pytest.raises(ContractError):
            WatchAnalysisConfig(watch, **change)
    with pytest.raises(TypeError):
        WatchAnalysisConfig(watch, workspace_id="not-authority")


def test_additive_schema_refuses_preexisting_and_no_legacy(analysis_setup):
    config, store, _, _ = analysis_setup
    assert tables(store) == {
        "WatchPolicies", "WatchIntervals", "WatchEvents", "WatchReceipts", "WatchRuns",
        "WatchAnalysisPolicies", "WatchAnalysisEvidence", "WatchAnalysisRuns",
        "WatchAnalysisSnapshots", "WatchAnalysisRevisions",
    }
    with pytest.raises(ContractError, match="untracked_watch_analysis_schema"):
        store.bootstrap_schema()
    sql = (Path(__file__).parents[1] / "agentic_itops" / "watch_analysis" /
           "migrations" / "001_analysis.sql").read_text()
    for name in ("Policies", "Evidence", "Runs", "Snapshots", "Revisions"):
        assert f"OBJECT_ID(N'dbo.WatchAnalysis{name}', N'U') IS NOT NULL" in sql
    assert "ALTER TABLE" not in sql and "DELETE" not in sql


def test_atomic_claim_fence_expiry_and_m1_independence(analysis_setup):
    config, store, _, original = analysis_setup
    collect(original)
    with ThreadPoolExecutor(max_workers=2) as pool:
        leases = list(pool.map(lambda _: store.acquire(config), range(2)))
    leases = [lease for lease in leases if lease]
    assert len(leases) == 1
    assert original[1].acquire(config.watch_config) is not None
    original[-1][0] += timedelta(seconds=config.lease_seconds + 1)
    second = store.acquire(config)
    assert second.fence > leases[0].fence
    with pytest.raises(LostLease):
        store.release(config, leases[0])
    store.release(config, second)


def test_persist_snapshot_result_history_and_scoped_read(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original)
    output = runner.tick(now=original[-1][0])
    assert output["completed"] == 1, output
    result = store.read_result(config, "bridge-run")
    snapshot = store.read_snapshot(config, result["snapshot_id"])
    assert snapshot["rows"] == [row()]
    assert snapshot["evidence_sha256"] == result["result"]["evidence_sha256"]
    assert result["result"]["schema_version"] == "watch-analysis-v1"
    assert count(store, "Revisions") == count(store, "Snapshots") == 1
    assert store.read_result(config, "different-run", result["revision_id"]) is None
    assert store.read_history(config, "bridge-run", 1)["revisions"][0]["revision_id"] == result["revision_id"]
    assert store.status(replace(config, enabled=False))["status"] == "paused"
    assert store.read_result(replace(config, enabled=False), "bridge-run") == result
    for value in (result, snapshot, store.list_findings(config)):
        assert value["execution_allowed"] is False and value["IsSynthetic"] is True
    changed = replace(config, watch_config=replace(config.watch_config, version="v2"))
    with pytest.raises(ContractError):
        store.read_result(changed, "bridge-run")
    with pytest.raises(ContractError):
        store.read_history(config, "bridge-run", 101)


def test_artifact_integrity_and_bounded_public_reads(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original)
    runner.tick(now=original[-1][0])
    revision = store.read_result(config, "bridge-run")
    with pytest.raises(ContractError, match="response_too_large"):
        store.read_result(replace(config, max_response_bytes=1024), "bridge-run")
    with closing(sqlite3.connect(store.path)) as connection:
        connection.execute("UPDATE WatchAnalysisSnapshots SET body='{}'")
        connection.commit()
    with pytest.raises(AnalysisIntegrityError):
        store.read_snapshot(config, revision["snapshot_id"])


def test_internal_snapshot_read_uses_snapshot_not_http_response_bound(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original)
    runner.tick(now=original[-1][0])
    revision = store.read_result(config, "bridge-run")
    snapshot = store.read_snapshot(config, revision["snapshot_id"])
    assert len(canonical(snapshot)) > 1024
    assert store.read_snapshot(replace(config, max_response_bytes=1024), revision["snapshot_id"]) == snapshot
    with pytest.raises(ContractError, match="watch_analysis_snapshot_too_large"):
        store.read_snapshot(replace(config, max_snapshot_bytes=1024), revision["snapshot_id"])


def test_failed_transaction_leaves_no_partial_artifact(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original)
    with closing(sqlite3.connect(store.path)) as connection:
        connection.execute("CREATE TRIGGER fail_revision BEFORE INSERT ON WatchAnalysisRevisions "
                           "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
        connection.commit()
    assert runner.tick(now=original[-1][0])["status"] == "error"
    assert count(store, "Snapshots") == count(store, "Revisions") == 0
    assert store.status(config)["retry_at"]
    with closing(sqlite3.connect(store.path)) as connection:
        connection.execute("DROP TRIGGER fail_revision")
        connection.commit()
    original[-1][0] += timedelta(seconds=config.retry_seconds + 1)
    restarted = WatchAnalysisRunner(config, SQLiteWatchAnalysisStore(store.path, clock=store.clock), original[2])
    for _ in range(3):
        restarted.tick(now=original[-1][0])
    assert count(store, "Snapshots") == count(store, "Revisions") == 1


def test_sqlserver_query_shape_uses_existing_primary_key_pages():
    source = (Path(__file__).parents[1] / "agentic_itops" / "watch_analysis" / "store.py").read_text()
    assert "ORDER BY e.event_key,e.source_hash" in source
    assert "AND NOT EXISTS (SELECT 1 FROM" in source
    assert "p.source_hash=e.source_hash" in source
    assert "AND run_key>? AND run_key<=?" in source
    assert "ORDER BY run_key{tail}" in source
    assert "JSON_VALUE" not in source and "json_extract" not in source
    assert "UPDLOCK,HOLDLOCK" in source and "WITH (HOLDLOCK)" in source
    assert "config.max_rows + 1" in source


def test_run_pager_wraps_to_new_lower_key_in_same_bounded_call(analysis_setup):
    config, store, _, original = analysis_setup
    collect(original, [dict(row(number=number), RunId=f"closed-run-{number}") for number in range(2)])
    config = replace(config, max_runs_per_tick=1)
    lease = store.acquire(config)
    first = store.run_page(config, lease)
    assert len(first) == 1
    store.advance_run(config, lease, first[0])
    second = store.run_page(config, lease)
    assert len(second) == 1 and first[0]["run_key"] < second[0]["run_key"]
    store.advance_run(config, lease, second[0])
    for number in range(1000):
        run_id = f"new-lower-run-{number}"
        if digest([config.producer.key, run_id, "midstream"]) < first[0]["run_key"]:
            break
    else:
        pytest.fail("could not construct lower run key")
    original[3].add(dict(row(number=2), RunId=run_id), original[-1][0])
    original[-1][0] += timedelta(minutes=1)
    original[4].tick(now=original[-1][0])
    wrapped = store.run_page(config, lease)
    assert len(wrapped) == 1 and wrapped[0]["source"]["run_id"] == run_id
    assert store.status(config)["run_sweeps"] == 1
    store.advance_run(config, lease, wrapped[0])
    assert store.run_page(config, lease) == first
    store.release(config, lease)


def test_empty_pagers_attempt_at_most_one_wrap(analysis_setup):
    config, store, _, original = analysis_setup
    collect(original, [])
    lease = store.acquire(config)
    statements, factory = [], store.connection_factory

    def traced_connection():
        connection = factory()
        connection.set_trace_callback(statements.append)
        return connection

    store.connection_factory = traced_connection
    for pager, prefix in (
            (store.event_page, "SELECT e.event_key,e.source_hash,e.body FROM WatchEvents e "),
            (store.run_page, "SELECT run_key,body FROM WatchRuns ")):
        statements.clear()
        assert pager(config, lease) == []
        assert sum(statement.startswith(prefix) for statement in statements) == 2
    state = store.status(config)
    assert state["event_sweeps"] == state["run_sweeps"] == 1
    store.release(config, lease)


def test_applied_analysis_migration_is_unchanged():
    migration = (Path(__file__).parents[1] / "agentic_itops" / "watch_analysis" /
                 "migrations" / "001_analysis.sql")
    assert hashlib.sha256(migration.read_bytes()).hexdigest() == (
        "98d6aaa8a99a85baaa2e01ee7a5ab4e21ec81b12a855821d9a8bacf5f6bee443")


def test_run_pager_fills_short_tail_without_exceeding_limit_or_repeating_rows(analysis_setup):
    config, store, _, original = analysis_setup
    collect(original, [dict(row(number=number), RunId=f"run-{number}") for number in range(5)])
    config = replace(config, max_runs_per_tick=3)
    expected = sorted(digest([config.producer.key, f"run-{number}", "midstream"]) for number in range(5))
    lease = store.acquire(config)
    first = store.run_page(config, lease)
    assert [item["run_key"] for item in first] == expected[:3]
    for item in first:
        store.advance_run(config, lease, item)
    second = store.run_page(config, lease)
    assert [item["run_key"] for item in second] == expected[3:] + expected[:1]
    assert len({item["run_key"] for item in second}) == config.max_runs_per_tick
    assert store.status(config)["run_sweeps"] == 1
    for item in second:
        store.advance_run(config, lease, item)
    assert store.status(config)["run_cursor"] == expected[0]
    store.release(config, lease)


def test_fresh_run_bypasses_seventeen_historical_runs_without_moving_sweep_cursor(analysis_setup):
    config, store, analysis, original = analysis_setup
    historical = [dict(row(number=index), RunId=f"historical-{index}") for index in range(17)]
    collect(original, historical)
    for _ in range(20):
        analysis.tick(now=original[-1][0])
    with store.transaction() as cursor:
        before = cursor.execute("SELECT revision_id,body FROM WatchAnalysisRevisions").fetchall()
        state = store.policy(cursor, config)
        state.update(run_cursor="", run_target=None)
        store.save(cursor, config, state)
    assert len(before) == 17
    keys = sorted(digest([config.producer.key, value["RunId"], "midstream"]) for value in historical)
    run_id = next(f"fresh-{index}" for index in range(1000)
                  if digest([config.producer.key, f"fresh-{index}", "midstream"]) > keys[3])
    observed = original[-1][0] - timedelta(seconds=30)
    original[3].add(dict(row(number=1000, at=observed), RunId=run_id), original[-1][0])
    original[-1][0] += timedelta(minutes=1)
    original[4].tick(now=original[-1][0])
    outcome = analysis.tick(now=original[-1][0])
    assert outcome["status"] == "completed"
    status = store.status(config)
    fresh = next(value for value in status["runs"] if value["run_id"] == run_id)
    assert (original[-1][0] - utc(fresh["reference_time"])).total_seconds() < 120
    assert status["run_cursor"] == keys[2]
    with store.transaction() as cursor:
        after = dict(cursor.execute("SELECT revision_id,body FROM WatchAnalysisRevisions").fetchall())
    assert all(after[key] == body for key, body in before)
    assert outcome["completed"] + outcome["skipped"] <= config.max_runs_per_tick


def test_recent_run_hints_are_bounded_and_not_an_authoritative_work_queue():
    from agentic_itops.watch_analysis.store import RECENT_RUN_LIMIT, recent_run_keys, remember_recent_run
    state = {}
    keys = [digest(["run", index]) for index in range(100)]
    for key in keys:
        remember_recent_run(state, "recent_evidence_runs", key)
    assert recent_run_keys(state, "recent_evidence_runs") == list(reversed(keys[-RECENT_RUN_LIMIT:]))
    remember_recent_run(state, "recent_evidence_runs", keys[-2])
    assert state["recent_evidence_runs"][0] == keys[-2]
    assert len(state["recent_evidence_runs"]) == RECENT_RUN_LIMIT
    with pytest.raises(AnalysisIntegrityError):
        recent_run_keys({"recent_evidence_runs": ["invalid"]}, "recent_evidence_runs")
