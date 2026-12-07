"""Durability, evidence ordering and fencing with a local-only SQLite ledger."""
from dataclasses import replace
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
import re
import shutil
import sqlite3
from uuid import uuid4

import pytest

from agentic_itops.consumer.contracts import (
    ContractError, Observation, canonical, digest, iso, strict_json, utc,
)
from agentic_itops.consumer.evidence import evidence_ref
from agentic_itops.consumer.logs import IncompleteQuery
from agentic_itops.consumer.storage_contract import LostLease
from agentic_itops.watch import (
    SQLiteWatchStore, SqlServerWatchStore, WatchConfig, WatchIntegrityError, WatchRunner, WatchSource,
)
from tests.test_consumer_observations import SCOPE
from tests.test_log_bridge import START, WORKSPACE, row
from tests.test_watch_source import payload


class MemoryEvidence:
    def __init__(self):
        self.contents = {}
        self.fail_put = self.fail_read = False

    def put(self, content):
        if self.fail_put:
            raise RuntimeError("private storage error")
        reference = evidence_ref(content)
        self.contents[reference.key] = content
        return reference

    def read(self, reference):
        if self.fail_read:
            raise RuntimeError("private storage read error")
        return self.contents[reference.key]


class IntervalTransport:
    def __init__(self):
        self.deliveries, self.calls, self.error = [], [], None

    def add(self, value, ingested):
        self.deliveries.append((value, ingested))

    def query(self, workspace, query):
        self.calls.append(query)
        if self.error:
            raise self.error
        start, end = [utc(value) for value in re.findall(r"datetime\(([^)]+)\)", query)]
        values = [(row, at) for row, at in self.deliveries if start <= at < end]
        result = payload([value[0] for value in values])
        for record, (_, at) in zip(result["tables"][0]["rows"], values):
            record[-1] = iso(at)
        cap = int(re.search(r"take (\d+)", query).group(1))
        result["tables"][0]["rows"] = result["tables"][0]["rows"][:cap]
        return result


@pytest.fixture
def setup():
    root = Path.cwd() / ".watch-test-state" / uuid4().hex
    root.mkdir(parents=True)
    clock = [START + timedelta(minutes=15)]
    config = WatchConfig("midstream", "v1", START, SCOPE, WORKSPACE,
                         max_batches_per_tick=4, visibility_delay_seconds=0)
    store = SQLiteWatchStore(root / "watch.db", clock=lambda: clock[0])
    store.bootstrap_schema()
    evidence, transport = MemoryEvidence(), IntervalTransport()
    source = WatchSource(SCOPE, WORKSPACE, transport)
    runner = WatchRunner(config, store, evidence, source)
    yield config, store, evidence, transport, runner, clock
    shutil.rmtree(root)
    if not any(root.parent.iterdir()):
        root.parent.rmdir()


def count(store, table):
    with closing(sqlite3.connect(store.path)) as connection:
        return connection.execute(f"SELECT COUNT(*) FROM Watch{table}").fetchone()[0]


def test_incremental_duplicate_overlap_and_empty_not_health(setup):
    config, store, evidence, transport, runner, clock = setup
    transport.add(row(), START + timedelta(minutes=1))
    first = runner.tick(now=clock[0])
    assert first["completed"] == 2  # forward + bounded reconciliation
    assert count(store, "Events") == count(store, "Runs") == 1
    status = store.status(config)
    assert status["event_count"] == 1 and status["coverage"] == "complete_as_queried"
    assert utc(status["capture_checkpoint"]) == clock[0]
    assert "healthy" not in str(status)
    transport.add(row(number=1), START + timedelta(minutes=16))
    clock[0] += timedelta(minutes=2)
    runner.tick(now=clock[0])
    assert count(store, "Events") == 2
    assert store.status(config)["runs"][0]["event_count"] == 2
    packets = [strict_json(content) for content in evidence.contents.values()]
    assert all(packet["schema_version"] == "watch-evidence-v1" for packet in packets)
    assert all(not packet["execution_allowed"] for packet in packets)


def test_empty_success_waiting_and_disabled_no_work(setup):
    config, store, evidence, transport, runner, clock = setup
    runner.tick(now=clock[0])
    status = store.status(config)
    assert status["status"] == "waiting" and status["coverage"] == "no_observations"
    assert status["last_success"] and status["last_capture"] is None
    paused = WatchRunner(replace(config, enabled=False), store, evidence, runner.source)
    calls = len(transport.calls)
    assert paused.tick()["status"] == "paused"
    assert len(transport.calls) == calls
    assert store.status(replace(config, enabled=False))["status"] == "paused"


def test_disabled_unconfigured_creates_no_policy_or_evidence(setup):
    config, store, evidence, transport, runner, _ = setup
    paused = WatchRunner(replace(config, enabled=False), store, evidence, runner.source)
    paused.tick()
    assert count(store, "Policies") == 0 and not evidence.contents and not transport.calls


def test_conflict_persists_both_hashes_safe_failure_without_advance(setup):
    config, store, evidence, transport, runner, clock = setup
    transport.add(row(), START + timedelta(minutes=1))
    transport.add(row(value=9), START + timedelta(minutes=2))
    with pytest.raises(WatchIntegrityError, match="watch_event_conflict"):
        runner.tick(now=clock[0])
    assert count(store, "Events") == 2 and count(store, "Receipts") == 1
    assert count(store, "Runs") == 0
    state = store.status(config)
    assert utc(state["capture_checkpoint"]) == START
    assert state["last_error"] == "watch_event_conflict"
    assert state["status"] == "error" and state["retry_at"]
    assert state["lease_until"] is None


def test_conflict_across_ticks_and_delivery_time_changes(setup):
    config, store, evidence, transport, runner, clock = setup
    original = row()
    transport.add(original, START + timedelta(minutes=1))
    runner.tick(now=clock[0])
    duplicate = dict(original, TimeGenerated=iso(clock[0]))
    transport.add(duplicate, clock[0])
    clock[0] += timedelta(minutes=1)
    runner.tick(now=clock[0])
    assert count(store, "Events") == 1
    transport.add(row(value=11), clock[0])
    before = store.status(config)["capture_checkpoint"]
    clock[0] += timedelta(minutes=1)
    with pytest.raises(WatchIntegrityError):
        runner.tick(now=clock[0])
    assert store.status(config)["capture_checkpoint"] == before
    assert count(store, "Events") == 2


def test_late_observed_and_out_of_order_delivery(setup):
    config, store, evidence, transport, runner, clock = setup
    transport.add(row(number=2, at=START - timedelta(days=10)), START + timedelta(minutes=2))
    transport.add(row(number=1, at=START - timedelta(days=10, minutes=5)), START + timedelta(minutes=1))
    runner.tick(now=clock[0])
    run = store.status(config)["runs"][0]
    assert utc(run["observed_start"]) < START - timedelta(days=9)
    assert utc(run["ingestion_start"]) > START
    assert utc(run["last_capture"]) == clock[0]
    assert run["event_count"] == 2


def test_visibility_reconciliation_recovers_beyond_overlap(setup):
    config, store, evidence, transport, runner, clock = setup
    runner.tick(now=clock[0])
    # Becomes visible only after both the forward query and first reconciliation.
    transport.add(row(), START + timedelta(minutes=1))
    clock[0] += timedelta(hours=1)
    for _ in range(8):
        runner.tick(now=clock[0])
    assert store.status(config)["event_count"] == 1
    assert store.status(config)["reconcile_completed"]


@pytest.mark.parametrize("mode", ["put", "read"])
def test_interruption_before_or_after_evidence_write_keeps_cursor(setup, mode):
    config, store, evidence, transport, runner, clock = setup
    transport.add(row(), START + timedelta(minutes=1))
    setattr(evidence, "fail_" + mode, True)
    with pytest.raises(IncompleteQuery, match="watch_evidence_failed"):
        runner.tick(now=clock[0])
    assert count(store, "Receipts") == count(store, "Events") == 0
    assert utc(store.status(config)["capture_checkpoint"]) == START
    setattr(evidence, "fail_" + mode, False)
    clock[0] += timedelta(seconds=31)
    restarted = WatchRunner(config, SQLiteWatchStore(store.path, clock=lambda: clock[0]),
                            evidence, runner.source)
    restarted.tick(now=clock[0])
    assert count(store, "Events") == 1


def test_source_fail_backoff_safe_error_no_cursor_advance(setup):
    config, store, evidence, transport, runner, clock = setup
    transport.error = RuntimeError("secret token and SQL password")
    with pytest.raises(IncompleteQuery, match="^watch_source_unavailable$"):
        runner.tick(now=clock[0])
    status = store.status(config)
    assert utc(status["capture_checkpoint"]) == START
    assert "secret" not in canonical(status).decode()
    calls = len(transport.calls)
    assert runner.tick(now=clock[0])["status"] == "waiting"
    assert len(transport.calls) == calls
    clock[0] += timedelta(seconds=30)
    with pytest.raises(IncompleteQuery):
        runner.tick(now=clock[0])
    status = store.status(config)
    assert status["failures"] == 2
    assert utc(status["retry_at"]) == clock[0] + timedelta(seconds=60)


def test_fenced_expiry_reclaimed_owner_cannot_commit_split_or_fail(setup):
    config, store, evidence, transport, runner, clock = setup
    first = store.acquire(config)
    interval = store.next_interval(config, first)
    assert store.acquire(config) is None
    clock[0] += timedelta(seconds=config.lease_seconds + 1)
    second = store.acquire(config)
    assert second.fence > first.fence
    with pytest.raises(LostLease):
        store.split(config, first, interval)
    with pytest.raises(LostLease):
        store.fail(config, first, "watch_internal_failure")
    with pytest.raises(LostLease):
        store.release(config, first)
    assert store.status(config)["status"] == "running"
    clock[0] += timedelta(seconds=config.lease_seconds + config.stale_seconds + 1)
    assert store.status(config)["status"] == "delayed"


def test_receipt_retry_idempotent_and_expired_commit_rejected(setup):
    config, store, evidence, transport, runner, clock = setup
    lease = store.acquire(config)
    interval = store.next_interval(config, lease)
    batch = runner.source.read(START, utc(interval["end"]))
    reference = evidence.put(canonical({"test": "verified evidence"}))
    first = store.commit(config, lease, interval, batch, reference, clock[0])
    assert store.commit(config, lease, interval, batch, reference, clock[0]) == first
    assert count(store, "Receipts") == 1
    clock[0] += timedelta(seconds=config.lease_seconds + 1)
    with pytest.raises(LostLease):
        store.commit(config, lease, interval, batch, reference, clock[0])


def test_split_bounded_restart_and_fair_forward_reconciliation(setup):
    config, store, evidence, transport, runner, clock = setup
    config = replace(config, max_rows=1, max_batches_per_tick=2)
    runner = WatchRunner(config, store, evidence, runner.source)
    transport.add(row(), START + timedelta(minutes=1))
    transport.add(row(number=1), START + timedelta(minutes=10))
    first = runner.tick(now=clock[0])
    assert first["splits"] == 2 and first["completed"] == 0
    assert len(transport.calls) == 2
    assert count(store, "Receipts") == 0
    for _ in range(10):
        runner.tick(now=clock[0])
    status = store.status(config)
    assert status["event_count"] == 2
    assert utc(status["capture_checkpoint"]) == clock[0]
    assert status["reconcile_completed"] and status["pending_intervals"] == 0


def test_two_hour_span_cap_skips_later_rows_without_blocking_capture(setup):
    config, store, evidence, transport, runner, clock = setup
    transport.add(row(), START + timedelta(minutes=1))
    transport.add(row(number=1, at=START + timedelta(hours=2, seconds=1)),
                  START + timedelta(minutes=2))
    runner.tick(now=clock[0])
    status = store.status(config)
    assert status["pending_intervals"] == 0 and status["last_error"] is None
    assert status["runs"][0]["unique_count"] == 1
    assert status["latest_receipt"]["error"] is None


def test_version_identity_rebinding_rejected_and_no_legacy_tables(setup):
    config, store, evidence, transport, runner, clock = setup
    runner.tick(now=clock[0])
    with pytest.raises(ContractError, match="identity_mismatch"):
        store.acquire(replace(config, version="v2"))
    with pytest.raises(ContractError, match="identity_mismatch"):
        store.acquire(replace(config, activated_at=START - timedelta(minutes=1)))
    with closing(sqlite3.connect(store.path)) as connection:
        tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    assert set(tables) == {"WatchPolicies", "WatchEvents", "WatchRuns", "WatchIntervals", "WatchReceipts"}
    assert "detector" not in canonical(store.status(config)).decode().lower()


def test_sqlserver_construction_never_calls_factory():
    def forbidden():
        raise AssertionError("construction must not connect or migrate")
    store = SqlServerWatchStore(forbidden)
    assert store.sql_server


def test_concurrent_claim_has_exactly_one_owner(setup):
    config, store, _, _, _, _ = setup
    with ThreadPoolExecutor(max_workers=4) as executor:
        leases = list(executor.map(lambda _: store.acquire(config), range(4)))
    assert sum(value is not None for value in leases) == 1


def test_process_interrupt_after_receipt_commit_restarts_without_duplicate_events(setup):
    config, store, evidence, transport, runner, clock = setup
    transport.add(row(), START + timedelta(minutes=1))
    original = store.commit

    def committed_then_interrupted(*args, **kwargs):
        original(*args, **kwargs)
        raise KeyboardInterrupt()

    store.commit = committed_then_interrupted
    with pytest.raises(KeyboardInterrupt):
        runner.tick(now=clock[0])
    assert count(store, "Events") == count(store, "Receipts") == 1
    assert utc(store.status(config)["capture_checkpoint"]) == clock[0]
    store.commit = original
    runner.tick(now=clock[0])
    assert count(store, "Events") == 1


def test_five_minute_overlap_recovers_newly_visible_delivery(setup):
    config, store, _, transport, runner, clock = setup
    runner.tick(now=clock[0])
    transport.add(row(), START + timedelta(minutes=12))
    clock[0] += timedelta(minutes=1)
    runner.tick(now=clock[0])
    assert store.status(config)["event_count"] == 1
    assert "datetime(2026-01-01T12:10:00Z)" in transport.calls[-1]


def test_boundaries_include_ingestion_start_exclude_end(setup):
    config, store, _, transport, runner, clock = setup
    transport.add(row(), START)
    transport.add(row(number=1), clock[0])
    runner.tick(now=clock[0])
    assert store.status(config)["event_count"] == 1
    clock[0] += timedelta(seconds=1)
    runner.tick(now=clock[0])
    assert store.status(config)["event_count"] == 2


def test_unsplittable_density_is_explicit_and_does_not_advance(setup):
    config, store, evidence, transport, runner, clock = setup
    config = replace(config, max_rows=1, max_slice_seconds=1)
    runner = WatchRunner(config, store, evidence, runner.source)
    transport.add(row(), START)
    transport.add(row(number=1), START)
    with pytest.raises(IncompleteQuery, match="watch_interval_unsplittable"):
        runner.tick(now=clock[0])
    assert utc(store.status(config)["capture_checkpoint"]) == START
    assert not evidence.contents


def test_run_scope_accumulates_across_receipts_and_rejects_late_extension(setup):
    config, store, _, transport, runner, clock = setup
    transport.add(row(), START + timedelta(minutes=1))
    runner.tick(now=clock[0])
    transport.add(row(number=1, at=START - timedelta(hours=2, seconds=1)), clock[0])
    before = store.status(config)["capture_checkpoint"]
    clock[0] += timedelta(minutes=1)
    runner.tick(now=clock[0])
    assert store.status(config)["capture_checkpoint"] != before
    assert store.status(config)["runs"][0]["unique_count"] == 1


def test_reconciliation_does_not_starve_forward_catchup(setup):
    config, store, evidence, transport, runner, clock = setup
    config = replace(config, max_batches_per_tick=2)
    runner = WatchRunner(config, store, evidence, runner.source)
    clock[0] += timedelta(days=1)
    runner.tick(now=clock[0])
    assert len(transport.calls) == 2
    status = store.status(config)
    assert utc(status["capture_checkpoint"]) == START + timedelta(minutes=15)
    assert utc(status["reconcile_checkpoint"]) == START + timedelta(minutes=15)
    assert status["status"] == "catching_up"


def test_native_dbapi_server_clock_and_locking_without_startup_migration():
    statements = []

    class Cursor:
        statement = ""

        def execute(self, statement, parameters=()):
            self.statement = statement
            statements.append((statement, parameters))
            return self

        def fetchone(self):
            if self.statement == "SELECT SYSUTCDATETIME()":
                return (START.replace(tzinfo=None),)
            return None

    class Connection:
        autocommit = False
        closed = committed = False

        def cursor(self):
            return Cursor()

        def commit(self):
            self.committed = True

        def rollback(self):
            raise AssertionError("unexpected rollback")

        def close(self):
            self.closed = True

    connection = Connection()
    store = SqlServerWatchStore(lambda: connection)
    config = WatchConfig("native", "v1", START, SCOPE, WORKSPACE)
    lease = store.acquire(config, now=START + timedelta(days=100))
    assert lease.fence == 1
    assert connection.committed and connection.closed
    assert any("WITH (UPDLOCK,HOLDLOCK)" in statement for statement, _ in statements)
    assert not any("CREATE" in statement or "PRAGMA" in statement for statement, _ in statements)
    insert = next(parameters for statement, parameters in statements if statement.startswith("INSERT"))
    state = strict_json(insert[-1])
    assert utc(state["reconcile_due"]) == START


def test_sql_outage_has_safe_error_and_bounded_local_retry(setup):
    config, store, evidence, transport, runner, clock = setup
    calls = []

    def unavailable(*args):
        calls.append(True)
        raise RuntimeError("private database address and credentials")

    store.acquire = unavailable
    with pytest.raises(IncompleteQuery, match="^watch_state_unavailable$"):
        runner.tick(now=clock[0])
    assert runner.tick(now=clock[0])["status"] == "waiting"
    assert len(calls) == 1 and not transport.calls and not evidence.contents


def test_event_set_hash_exact_sorted_unique_source_values_across_receipts(setup):
    config, store, _, transport, runner, clock = setup
    records = [row(number=9), row(number=1), row(number=7)]
    for number, record in enumerate(records):
        transport.add(record, START + timedelta(minutes=number + 1))
    transport.add(dict(records[0], TimeGenerated=iso(clock[0])), START + timedelta(minutes=5))
    runner.tick(now=clock[0])

    def expected(values):
        observations = [Observation.parse(SCOPE, record) for record in values]
        return digest(sorted([[value.event_key, value.source_sha256] for value in observations]))

    run = store.status(config)["runs"][0]
    assert run["unique_count"] == run["event_count"] == 3
    assert run["event_set_sha256"] == expected(records)
    later = row(number=10, value=19)
    transport.add(later, clock[0])
    clock[0] += timedelta(minutes=1)
    runner.tick(now=clock[0])
    run = store.status(config)["runs"][0]
    assert run["unique_count"] == 4
    assert run["event_set_sha256"] == expected(records + [later])
    assert utc(run["observed_start"]) == min(utc(value["ObservedAt"]) for value in records + [later])
    assert utc(run["observed_end"]) == max(utc(value["ObservedAt"]) for value in records + [later])


def test_failed_conflict_audit_hashes_do_not_change_accepted_run_hash(setup):
    config, store, _, transport, runner, clock = setup
    transport.add(row(), START)
    runner.tick(now=clock[0])
    before = store.status(config)["runs"][0]
    transport.add(row(value=99), clock[0])
    clock[0] += timedelta(minutes=1)
    with pytest.raises(WatchIntegrityError, match="watch_event_conflict"):
        runner.tick(now=clock[0])
    after = store.status(config)["runs"][0]
    assert after["event_set_sha256"] == before["event_set_sha256"]
    assert after["unique_count"] == before["unique_count"] == 1
    assert count(store, "Events") == 2
    assert store.status(config)["latest_receipt"]["inserted_events"] == 0


def test_failed_span_audit_rows_do_not_pollute_later_valid_capture(setup):
    config, store, _, transport, runner, clock = setup
    first = row()
    transport.add(first, START)
    transport.add(row(number=2, at=START + timedelta(hours=3)), START)
    runner.tick(now=clock[0])
    run = store.status(config)["runs"][0]
    observation = Observation.parse(SCOPE, first)
    assert run["unique_count"] == 1
    assert run["event_set_sha256"] == digest([[observation.event_key, observation.source_sha256]])
    assert count(store, "Events") == 1  # over-span rows are skipped, never recorded


def test_sql_migration_refuses_every_partial_untracked_schema_before_ddl():
    migration = (Path(__file__).resolve().parents[1] / "agentic_itops" / "watch" /
                 "migrations" / "001_watch.sql").read_text(encoding="utf-8")
    guard, ddl = migration.split("THROW 51000", 1)
    assert "CREATE TABLE" not in guard
    for name in ("Policies", "Intervals", "Receipts", "Events", "Runs"):
        assert f"OBJECT_ID(N'dbo.Watch{name}', N'U') IS NOT NULL" in guard
        assert f"CREATE TABLE dbo.Watch{name}" in ddl


def test_monotonic_tick_budget_does_not_start_four_slow_source_calls(setup, monkeypatch):
    import agentic_itops.watch.runner as runner_module

    config, store, _, transport, runner, clock = setup
    clock[0] += timedelta(hours=1)
    elapsed = [0.0]
    original = transport.query

    def slow_source(workspace, query):
        result = original(workspace, query)
        elapsed[0] += 80
        return result

    transport.query = slow_source
    monkeypatch.setattr(runner_module.time, "monotonic", lambda: elapsed[0])
    result = runner.tick(now=clock[0])
    assert result["budget_exhausted"] and result["completed"] == 2
    assert result["elapsed_seconds"] == 160
    assert len(transport.calls) == 2
    assert store.status(config)["status"] == "catching_up"
    assert store.status(config)["lease_until"] is None


def test_lease_renewal_is_fenced_and_expired_owner_cannot_renew(setup):
    config, store, _, _, _, clock = setup
    lease = store.acquire(config)
    clock[0] += timedelta(seconds=200)
    store.renew(config, lease)
    assert utc(store.status(config)["lease_until"]) == clock[0] + timedelta(seconds=config.lease_seconds)
    clock[0] += timedelta(seconds=200)
    assert store.acquire(config) is None
    clock[0] += timedelta(seconds=101)
    with pytest.raises(LostLease):
        store.renew(config, lease)


def test_sql_diagnostic_logs_keep_codes_not_secrets_and_api_remains_safe(setup, caplog):
    import logging

    config, store, _, _, runner, clock = setup

    class DatabaseError(Exception):
        driver_error = "SQLState=28000 NativeError=18456 Login failed token=TOP_SECRET_TOKEN"
        ddbc_error = "Invalid object 'private_database.private_table'; Password=TOP_SECRET_PASSWORD"

    def unavailable(*args):
        raise DatabaseError("28000", "[28000] access token TOP_SECRET_TOKEN (18456) (SQLDriverConnect)")

    store.acquire = unavailable
    with caplog.at_level(logging.WARNING, logger="agentic_itops.watch.sql"):
        with pytest.raises(IncompleteQuery, match="^watch_state_unavailable$"):
            runner.tick(now=clock[0])
    assert len(caplog.records) == 1
    logged = caplog.records[0]
    assert not logged.exc_info
    message = logged.getMessage()
    assert "DatabaseError" in message and "28000" in message and "18456" in message
    assert '"authentication"' in message and '"schema"' in message
    for forbidden in ("TOP_SECRET", "private_database", "private_table", "Password=", "Login failed"):
        assert forbidden not in message


def test_sql_store_status_failure_logs_before_reraising_and_no_raw_rows(setup, caplog):
    import logging

    from agentic_itops.watch.diagnostics import sql_failure_metadata

    config, _, _, _, _, _ = setup

    class ProviderError(Exception):
        sqlstate = "42000"
        native_code = 208

    error = ProviderError("Invalid object raw_record=(12345678) password=SECRET_CONNECTION")

    def unavailable():
        raise error

    store = SqlServerWatchStore(unavailable)
    with caplog.at_level(logging.WARNING, logger="agentic_itops.watch.sql"):
        with pytest.raises(ProviderError):
            store.status(config)
    metadata = sql_failure_metadata(error)
    assert metadata["native_codes"] == ["208"] and metadata["sql_states"] == ["42000"]
    assert not caplog.records[0].exc_info
    assert "SECRET_CONNECTION" not in caplog.text and "12345678" not in caplog.text
    assert '"operation":"connect"' in caplog.text


def test_current_backlog_and_pending_do_not_claim_historical_coverage_is_current(setup):
    config, store, _, transport, runner, clock = setup
    transport.add(row(), START)
    runner.tick(now=clock[0])
    complete = store.status(config)
    assert complete["committed_evidence_coverage"] == complete["collection_coverage"] == "complete_as_queried"
    clock[0] += timedelta(seconds=1)
    delayed = store.status(config)
    assert delayed["coverage"] == delayed["collection_coverage"] == "incomplete"
    assert delayed["committed_evidence_coverage"] == "complete_as_queried"
    assert delayed["runs"][0]["coverage"] == "complete_as_queried"
    lease = store.acquire(config)
    store.next_interval(config, lease)
    pending = store.status(config)
    assert pending["pending_intervals"] == 1 and pending["coverage"] == "incomplete"
    store.release(config, lease)
    runner.tick(now=clock[0])
    assert store.status(config)["collection_coverage"] == "complete_as_queried"


def test_failed_capture_preserves_only_historical_complete_coverage(setup):
    config, store, _, transport, runner, clock = setup
    transport.add(row(), START)
    runner.tick(now=clock[0])
    transport.error = RuntimeError("source offline")
    clock[0] += timedelta(seconds=1)
    with pytest.raises(IncompleteQuery):
        runner.tick(now=clock[0])
    status = store.status(config)
    assert status["coverage"] == status["collection_coverage"] == "incomplete"
    assert status["committed_evidence_coverage"] == "complete_as_queried"


def test_paused_status_reads_retained_progress_but_disabled_tick_does_no_work(setup):
    config, store, evidence, transport, runner, clock = setup
    transport.add(row(), START)
    runner.tick(now=clock[0])
    previous = store.status(config)
    paused_config = replace(config, enabled=False)
    statements = []
    factory = store.connection_factory

    def traced_connection():
        connection = factory()
        connection.set_trace_callback(statements.append)
        return connection

    store.connection_factory = traced_connection
    status = store.status(paused_config)
    assert status["status"] == "paused" and status["enabled"] is False
    assert status["persisted_state_loaded"] is True
    for key in ("event_count", "run_count", "runs", "capture_checkpoint",
                "discovery_checkpoint", "last_capture", "latest_receipt"):
        assert status[key] == previous[key]
    assert status["event_count"] == status["run_count"] == 1
    assert not any(statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "CREATE"))
                   for statement in statements)
    statements.clear()
    before_calls, before_evidence = len(transport.calls), dict(evidence.contents)
    paused_runner = WatchRunner(paused_config, store, evidence, runner.source)
    assert paused_runner.tick(now=clock[0])["status"] == "paused"
    assert not statements and len(transport.calls) == before_calls
    assert evidence.contents == before_evidence
