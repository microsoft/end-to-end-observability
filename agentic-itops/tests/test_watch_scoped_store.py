"""Two logical analyses retain the same complete, once-collected M1 event set."""
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
import sqlite3

import pytest

from agentic_itops.consumer.contracts import digest
from agentic_itops.consumer.storage_contract import LostLease
from agentic_itops.watch import WatchRunner
from agentic_itops.watch_analysis.config import WatchAnalysisConfig
from agentic_itops.watch_analysis.runner import WatchAnalysisRunner
from agentic_itops.watch_analysis.runtime import WatchAnalysisBackend
from agentic_itops.watch_analysis.store import SQLiteWatchAnalysisStore
from agentic_itops.watch_scopes import COMPRESSOR, PUMP
from tests.test_log_bridge import START, row
from tests.test_watch_core import setup as collector_setup


def neutral_frame():
    from agentic_itops.watch_analysis import CompressorPack, WatchPack

    rows = [row(number=i) for i in range(6)]
    for pack, levels in ((WatchPack(), [80, 60, 1700, 1.4]),
                         (CompressorPack(), [4500, 6500, 800, 1.0])):
        for signal, value in zip(pack.signals, levels):
            item = row(number=len(rows), unit=signal.unit, value=value, at=START)
            item.update(EntityId=pack.entity_id, LocationId=pack.location_id)
            item["Payload"].update(measurement=signal.measurement)
            item["Payload"].pop("tag_id", None)
            item["Payload"].pop("phase", None)
            context = item["Context"]
            context["details_profile"] = pack.profile
            context["measurement"].update(measurement=signal.measurement, unit=signal.unit)
            context["asset"].update(asset_type="gas_compressor" if isinstance(pack, CompressorPack) else "pump")
            context["topology"].update(links=[], available_link_count=0, omitted_link_count=0)
            rows.append(item)
    return rows


def build_two_watch_backend(original, *, rows=None, max_events_per_tick=200):
    from agentic_itops.watch_analysis import CompressorPack

    watch, collector, evidence, transport, original_runner, clock = original
    watch = replace(watch, watch_id=PUMP)
    collector_runner = WatchRunner(watch, collector, evidence, original_runner.source)
    for item in neutral_frame() if rows is None else rows:
        transport.add(item, START + timedelta(minutes=1))
    collector_runner.tick(now=clock[0])
    store = SQLiteWatchAnalysisStore(collector.path, clock=lambda: clock[0])
    store.bootstrap_schema()
    pump = WatchAnalysisConfig(watch, enabled=True, max_events_per_tick=max_events_per_tick)
    compressor = WatchAnalysisConfig(
        watch, enabled=True, analysis_watch_id=COMPRESSOR, pack=CompressorPack(),
        max_events_per_tick=max_events_per_tick)
    backends = {
        config.watch_id: WatchAnalysisBackend(config, store, WatchAnalysisRunner(config, store, evidence))
        for config in (pump, compressor)
    }
    return backends, watch, store


@pytest.fixture
def two_watches(collector_setup):
    return (*build_two_watch_backend(collector_setup), collector_setup)


def run_both(backends, clock, run_id="bridge-run"):
    for backend in backends.values():
        assert backend.runner.tick(now=clock[0])["completed"] == 1
    return {
        watch_id: backend.store.read_history(backend.config, run_id, 20)["revisions"][0]
        for watch_id, backend in backends.items()
    }


def test_complete_source_eventset_distinct_artifacts_and_one_collector(two_watches):
    backends, watch, store, original = two_watches
    calls = list(original[3].calls)
    revisions = run_both(backends, original[-1])
    snapshots = {
        watch_id: store.read_snapshot(backend.config, revisions[watch_id]["snapshot_id"])
        for watch_id, backend in backends.items()
    }
    pump, compressor = snapshots[PUMP], snapshots[COMPRESSOR]
    assert len(pump["rows"]) == len(compressor["rows"]) == 14
    for field in ("rows", "event_identities", "event_provenance", "evidence_sha256",
                  "source_policy_identity", "receipts"):
        assert pump[field] == compressor[field]
    assert pump["snapshot_id"] != compressor["snapshot_id"]
    assert pump["watch_id"] == PUMP and compressor["watch_id"] == COMPRESSOR
    assert original[3].calls == calls
    assert backends[PUMP].config.identity == digest(["watch-analysis-policy-v1", watch.identity])
    assert backends[COMPRESSOR].config.identity != backends[PUMP].config.identity
    with closing(sqlite3.connect(store.path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM WatchPolicies").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM WatchAnalysisPolicies").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM WatchAnalysisEvidence").fetchone()[0] == 28
    for owner, other in ((PUMP, COMPRESSOR), (COMPRESSOR, PUMP)):
        backend = backends[owner]
        assert store.read_snapshot(backend.config, snapshots[other]["snapshot_id"]) is None
        with pytest.raises(KeyError):
            backend.invoke("read_watch_evidence", {"snapshot_id": snapshots[other]["snapshot_id"]})
        assert store.read_result(backend.config, "bridge-run", revisions[other]["revision_id"]) is None
        assert backend.invoke("profile_signals", {
            "snapshot_id": snapshots[owner]["snapshot_id"],
            "revision_id": revisions[owner]["revision_id"],
        })["evidence_sha256"] == pump["evidence_sha256"]


def test_projection_pagination_resume_and_caches_are_logical(collector_setup):
    backends, _, store = build_two_watch_backend(collector_setup, max_events_per_tick=3)
    clock = collector_setup[-1]
    for _ in range(10):
        for backend in backends.values():
            fresh = WatchAnalysisRunner(backend.config, store, collector_setup[2])
            fresh.tick(now=clock[0])
        clock[0] += timedelta(seconds=31)
    for backend in backends.values():
        status = store.status(backend.config)
        assert status["accepted_events"] == 14
        lease = store.acquire(backend.config, now=clock[0])
        assert lease is not None
        assert store.event_page(backend.config, lease, now=clock[0]) == []
        store.release(backend.config, lease, now=clock[0])


def test_independent_leases_and_paused_zero_io(two_watches):
    backends, _, store, original = two_watches
    clock = original[-1]
    pump, compressor = backends[PUMP].config, backends[COMPRESSOR].config
    first = store.acquire(pump, now=clock[0])
    second = store.acquire(compressor, now=clock[0])
    assert first is not None and second is not None
    with pytest.raises(LostLease):
        store.event_page(compressor, first, now=clock[0])
    assert store.event_page(compressor, second, now=clock[0])
    paused = WatchAnalysisRunner(replace(compressor, enabled=False), object(), object())
    assert paused.tick()["status"] == "paused"
    store.release(pump, first, now=clock[0])
    store.release(compressor, second, now=clock[0])


@pytest.mark.parametrize("limit", [{"max_snapshot_bytes": 1024}, {"max_rows": 13}])
def test_analysis_failure_does_not_affect_other_watch_or_collection(two_watches, limit):
    backends, watch, store, original = two_watches
    pump, compressor = backends[PUMP], backends[COMPRESSOR]
    limited = replace(compressor.config, **limit)
    assert WatchAnalysisRunner(limited, store, original[2]).tick(now=original[-1][0])["completed"] == 0
    assert store.status(limited)["last_error"] == "analysis_bounds_exceeded"
    assert pump.runner.tick(now=original[-1][0])["completed"] == 1
    assert store.status(pump.config)["last_error"] is None
    assert original[1].status(watch, now=original[-1][0])["event_count"] == 14


def test_source_change_during_compressor_compute_cannot_commit(two_watches, monkeypatch):
    import agentic_itops.watch_analysis.runner as runner_module

    backends, watch, store, original = two_watches
    original_analysis = runner_module.analyze_snapshot
    def changed(*args, **kwargs):
        result = original_analysis(*args, **kwargs)
        original[3].add(row(number=100, at=START + timedelta(minutes=16)),
                        START + timedelta(minutes=16))
        original[-1][0] += timedelta(minutes=2)
        WatchRunner(watch, original[1], original[2], original[4].source).tick(now=original[-1][0])
        return result
    backend = backends[COMPRESSOR]
    monkeypatch.setattr(backend.runner, "analyze", changed)
    assert backend.runner.tick(now=original[-1][0])["completed"] == 0
    assert store.read_result(backend.config, "bridge-run") is None
    assert store.status(backend.config)["last_error"] == "analysis_source_changed"


def test_sqlserver_source_joins_bind_source_then_logical_scope():
    from types import SimpleNamespace
    from agentic_itops.watch_analysis.store import SqlServerWatchAnalysisStore

    class Cursor:
        def execute(self, query, parameters):
            self.query, self.parameters = query, parameters
        def fetchall(self):
            return []
        def fetchmany(self, size):
            return []
    cursor = Cursor()
    config = SimpleNamespace(watch_id=COMPRESSOR, source_watch_id=PUMP, max_rows=2000,
                             max_snapshot_bytes=4_000_000)
    store = SqlServerWatchAnalysisStore(lambda: None)
    assert store._event_rows(cursor, config, 10, "AND e.event_key>?", ("a",)) == []
    assert cursor.parameters == (PUMP, "a", COMPRESSOR)
    assert "p.watch_id=?" in cursor.query and "TOP (10)" in cursor.query
    store._validate_snapshot_source(cursor, config, {
        "run_key": "b" * 64, "accepted_metadata_sha256": digest([])})
    assert cursor.parameters == (PUMP, COMPRESSOR, "b" * 64)
    assert "m.watch_id=?" in cursor.query
    assert "r.watch_id=m.watch_id" in cursor.query
