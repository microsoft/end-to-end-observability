from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentic_itops.consumer.contracts import canonical, digest, iso, strict_json
from agentic_itops.consumer.storage_contract import IntegrityConflict, LostLease
from agentic_itops.watch_reactive.runner import WatchReactiveRunner
from agentic_itops.watch_reactive import store as reactive_store
from agentic_itops.watch import WatchRunner
from tests.test_watch_reactive_backend import reactive, case_pipeline, collector_setup
from tests.test_watch_notifications_store import advance
from tests.test_watch_compressor_math import mixed_rows


def collect_only(item):
    source = item.output.source
    at = item.clock[0] + timedelta(seconds=61)
    for number, row in enumerate(mixed_rows(count=1, values=lambda _: 1.2)):
        row.update(EventId=digest(["append", iso(at), number]), ObservedAt=iso(at),
                   SimulatedAt=iso(at), TimeGenerated=iso(at))
        row["Payload"]["source_time_utc"] = iso(at)
        source.original[3].add(row, at)
    item.clock[0] = at + timedelta(seconds=1)
    assert WatchRunner(source.watch, source.original[1], source.original[2],
                       source.original[4].source).tick()["completed"]


def test_original_candidate_survives_verified_append_only_growth(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    original = item.store.candidate(item.config, claim)
    item.store.intent(item.config, claim)
    advance(item.output, minutes=1, count=1)
    assert item.store.guard(item.config, claim) > 0
    assert item.store.candidate(item.config, claim) == original
    assert "admission_projection" not in item.store.public(claim, at=item.clock[0])


def test_collector_only_growth_requires_each_new_original_receipt(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    candidate = item.store.candidate(item.config, claim)
    collect_only(item)
    assert item.store.guard(item.config, claim) > 0
    assert item.store.candidate(item.config, claim) == candidate
    with item.store.transaction() as cursor:
        snapshot = strict_json(cursor.execute("SELECT body FROM WatchAnalysisSnapshots WHERE snapshot_id=?",
                                             (claim["snapshot_id"],)).fetchone()[0])
        run = item.store._collector(cursor, item.config, snapshot["run_key"])
        extra = set(map(tuple, run["_accepted_event_index"])) - set(map(tuple, snapshot["event_identities"]))
        assert extra
        key, sha = next(iter(extra))
        cursor.execute("DELETE FROM WatchEvents WHERE watch_id=? AND event_key=? AND source_hash=?",
                       (item.config.output_config.analysis_config.source_watch_id, key, sha))
    with pytest.raises(IntegrityConflict, match="collector_event_missing"):
        item.store.guard(item.config, claim)


def test_collector_missing_or_inconsistent_index_never_allows_continuation(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    with item.store.transaction() as cursor:
        run_key, body = cursor.execute("SELECT run_key,body FROM WatchRuns").fetchone()
    original = strict_json(body)
    changes = [
        {"coverage": "incomplete"},
        {"event_set_sha256": digest("changed-set")},
        {"event_count": True},
        {"unique_count": original["unique_count"] + 1},
        {"first_capture": "2000-01-01T00:00:00Z"},
        {"_accepted_event_index": None},
        {"_accepted_event_index": original["_accepted_event_index"][1:]},
        {"_accepted_event_index": original["_accepted_event_index"] + [original["_accepted_event_index"][0]]},
    ]
    for change in changes:
        with item.store.transaction() as cursor:
            cursor.execute("UPDATE WatchRuns SET body=? WHERE run_key=?",
                           (canonical({**original, **change}).decode(), run_key))
        with pytest.raises(IntegrityConflict):
            item.store.guard(item.config, claim)
    with item.store.transaction() as cursor:
        cursor.execute("UPDATE WatchRuns SET body=? WHERE run_key=?", (body, run_key))
        source_id = item.config.output_config.analysis_config.source_watch_id
        policy_body = cursor.execute("SELECT body FROM WatchPolicies WHERE watch_id=?", (source_id,)).fetchone()[0]
        policy = strict_json(policy_body)
        cursor.execute("UPDATE WatchPolicies SET body=? WHERE watch_id=?",
                       (canonical({**policy, "last_error": "watch_event_conflict"}).decode(), source_id))
    with pytest.raises(IntegrityConflict, match="collector_unhealthy"):
        item.store.guard(item.config, claim)
    with item.store.transaction() as cursor:
        cursor.execute("UPDATE WatchPolicies SET body=? WHERE watch_id=?", (policy_body, source_id))
        cursor.execute("DELETE FROM WatchRuns WHERE run_key=?", (run_key,))
    with pytest.raises(IntegrityConflict, match="collector_missing"):
        item.store.guard(item.config, claim)


def test_growth_never_refreshes_original_evidence_lifetime(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    item.store.intent(item.config, claim)
    advance(item.output, minutes=1, count=1)
    advance(item.output, minutes=1, count=1)
    with pytest.raises(IntegrityConflict):
        item.store.guard(item.config, claim)


def test_explicit_recovery_still_blocks_paid_continuation(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    item.store.intent(item.config, claim)
    before = item.clock[0]
    advance(item.output, abnormal=False)
    item.clock[0] = before + timedelta(seconds=1)
    with pytest.raises(IntegrityConflict, match="source_authority_changed"):
        item.store.guard(item.config, claim)


def test_recent_case_bypasses_seventeen_old_rows_and_repayments_are_bounded(reactive):
    item = reactive
    with item.store.transaction() as cursor:
        current = cursor.execute("SELECT case_id FROM WatchOutputCases").fetchone()[0]
        for number in range(1, 18):
            key = f"{number:064x}"
            assert key < current
            cursor.execute("INSERT INTO WatchOutputRuns(watch_id,run_key,run_id,body) VALUES (?,?,?,?)",
                           (item.config.watch_id, key, f"old-{number}", "{}"))
            cursor.execute("INSERT INTO WatchOutputCases(watch_id,case_id,run_key,run_id,body,body_sha256) "
                           "VALUES (?,?,?,?,?,?)", (item.config.watch_id, key, key, "old", "{}", digest({})))
    source = item.store._source
    def scoped(cursor, config, case_id, **kwargs):
        if case_id != current:
            raise IntegrityConflict("historical source not ready")
        return source(cursor, config, case_id, **kwargs)
    item.store._source = scoped
    assert item.store.claim(item.config)["case_id"] == current
    assert item.store.claim(item.config) is None
    with item.store.transaction() as cursor:
        state = strict_json(cursor.execute("SELECT body FROM WatchReactivePolicies WHERE watch_id=?",
                                          (item.config.watch_id,)).fetchone()[0])
    assert state["cursor"] == f"{1:064x}"
    assert state["historical_scan_due"] is False


def test_transient_staleness_does_not_burn_unadmitted_material_revision(reactive):
    item = reactive
    original = item.clock[0]
    item.clock[0] += timedelta(seconds=121)
    assert item.store.claim(item.config) is None
    with item.store.transaction() as cursor:
        decisions = [strict_json(row[0]) for row in cursor.execute("SELECT body FROM WatchReactiveDecisions")]
    assert decisions[0]["decision_kind"] == "eligibility_observation"
    item.clock[0] = original
    assert item.store.claim(item.config) is not None
    assert item.store.claim(item.config) is None


def test_pipeline_ownership_blocks_competing_stages_and_fences_expired_owner(reactive):
    item = reactive
    lease = item.store.acquire_pipeline(item.config)
    assert lease is not None
    assert item.store.acquire_pipeline(item.config) is None
    assert item.store.acquire_pipeline(item.config, model_free=True) is None
    item.clock[0] += timedelta(seconds=item.config.lease_seconds + 41)
    replacement = item.store.acquire_pipeline(item.config, model_free=True)
    assert replacement["fence"] == lease["fence"] + 1
    with pytest.raises(LostLease):
        item.store.pipeline_guard(item.config, lease)
    with pytest.raises(LostLease):
        item.store.pipeline_guard(item.config, lease, release=True)
    item.store.pipeline_guard(item.config, replacement)
    item.store.pipeline_guard(item.config, replacement, release=True)


@pytest.mark.parametrize("seconds,analysis_status,paid", [(16, "completed", True),
                                                       (19, "completed", True),
                                                       (35, "completed", True),
                                                       (41, "completed", False),
                                                       (16, "error", False)])
def test_completion_not_offset_controls_admission(seconds, analysis_status, paid):
    config = SimpleNamespace(enabled=True, watch_id="scope")
    store = Mock()
    runner = WatchReactiveRunner(config, store, build_guard=lambda _: None)
    runner.tick = Mock(return_value={"status": "idle", "admitted": 0, "completed": 0})
    elapsed, stages = [0], []
    def analyze():
        elapsed[0] += seconds
        stages.append("analysis-committed")
        return {"status": analysis_status}
    def project():
        assert stages == ["analysis-committed"]
        elapsed[0] += 2
        stages.append("projection-committed")
        return {"status": "projected"}
    runner.coordinated_tick((("analysis", analyze), ("outputs", project)), monotonic=lambda: elapsed[0])
    assert runner.tick.called is paid
    if paid:
        assert stages == ["analysis-committed", "projection-committed"]
    assert store.pipeline_guard.call_args.kwargs == {"release": True}


def grow_collector(item, count):
    # As collect_only, with enough new accepted events for several continuity batches of 100.
    source = item.output.source
    at = item.clock[0] + timedelta(seconds=61)
    rows = []
    while len(rows) < count:
        rows.extend(mixed_rows(count=1, values=lambda _: 1.2))
    for number, row in enumerate(rows[:count]):
        row.update(EventId=digest(["append-batch", iso(at), number]), ObservedAt=iso(at),
                   SimulatedAt=iso(at), TimeGenerated=iso(at))
        row["Payload"]["source_time_utc"] = iso(at)
        source.original[3].add(row, at)
    item.clock[0] = at + timedelta(seconds=1)
    assert WatchRunner(source.watch, source.original[1], source.original[2],
                       source.original[4].source).tick()["completed"]


def new_collector_events(item, claim):
    with item.store.transaction() as cursor:
        snapshot = strict_json(cursor.execute("SELECT body FROM WatchAnalysisSnapshots WHERE snapshot_id=?",
                                             (claim["snapshot_id"],)).fetchone()[0])
        run = item.store._collector(cursor, item.config, snapshot["run_key"])
    return sorted(set(map(tuple, run["_accepted_event_index"])) - set(map(tuple, snapshot["event_identities"])))


def test_collector_growth_over_several_batches_passes_continuity(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    candidate = item.store.candidate(item.config, claim)
    grow_collector(item, 205)
    new = new_collector_events(item, claim)
    assert len(new) >= 205
    statements, factory = [], item.store.connection_factory
    def traced():
        connection = factory()
        connection.set_trace_callback(statements.append)
        return connection
    item.store.connection_factory = traced
    try:
        assert item.store.guard(item.config, claim) > 0
    finally:
        item.store.connection_factory = factory
    assert len([text for text in statements if "m.event_key IN (" in text]) == -(-len(new) // 100) >= 3
    assert item.store.candidate(item.config, claim) == candidate


def test_collector_growth_missing_event_in_a_later_batch_is_refused(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    grow_collector(item, 205)
    new = new_collector_events(item, claim)
    assert len(new) > 200
    key, sha = new[-1]   # in the third batch of 100
    with item.store.transaction() as cursor:
        cursor.execute("DELETE FROM WatchEvents WHERE watch_id=? AND event_key=? AND source_hash=?",
                       (item.config.output_config.analysis_config.source_watch_id, key, sha))
    with pytest.raises(IntegrityConflict, match="collector_event_missing"):
        item.store.guard(item.config, claim)


def test_sql_server_continuity_statement_seeks_by_construction(monkeypatch):
    run_key = digest("run")
    pairs = sorted([digest(["event", number]), digest(["source", number])] for number in range(103))
    anchors = {"run_id": "run-1", "surface": "midstream", "observed_start": "2026-11-29T06:00:00Z",
               "ingestion_start": "2026-11-29T06:00:05Z", "first_capture": "2026-11-29T06:00:10Z"}
    run = {**anchors, "_accepted_event_index": pairs, "event_count": len(pairs), "unique_count": len(pairs),
           "event_set_sha256": digest(pairs), "coverage": "complete_as_queried",
           "event_set_hash_contract": "contract-v1", "observed_end": "2026-11-29T06:50:00Z",
           "ingestion_end": "2026-11-29T06:50:05Z"}
    snapshot = {"run_key": run_key, "run_id": "run-1", "event_set_hash_contract": "contract-v1",
                "event_identities": pairs[:2], "rows": [{"ObservedAt": "2026-11-29T06:40:00Z"}]}
    config = SimpleNamespace(output_config=SimpleNamespace(analysis_config=SimpleNamespace(
        max_rows=2000, source_watch_id="source-watch")))
    new = sorted(set(map(tuple, pairs)) - set(map(tuple, pairs[:2])))
    class Cursor:
        def __init__(self, drop=None):
            self.calls, self.drop = [], drop
        def execute(self, sql, params):
            self.calls.append((sql, params))
        def fetchall(self):
            params = self.calls[-1][1]
            flat = params[1 + (len(params) - 1) // 3:]
            return [(flat[at], flat[at + 1], canonical({"run_key": run_key}).decode(), None, None, None, None)
                    for at in range(0, len(flat), 2) if (flat[at], flat[at + 1]) != self.drop]
    monkeypatch.setattr(reactive_store._GuardAnalysis, "_retained", staticmethod(lambda *_: None))
    batch = new[:100]
    for store, receipt, option in ((reactive_store.SqlServerWatchReactiveStore(lambda: None),
                                    "CAST(JSON_VALUE(m.body,'$.accepted_receipt_id') AS char(64))",
                                    " OPTION (LOOP JOIN)"),
                                   (reactive_store._ReactiveStore(lambda: None),
                                    "json_extract(m.body,'$.accepted_receipt_id')", "")):
        monkeypatch.setattr(store, "_collector", lambda *_: run)
        cursor = Cursor()
        store._collector_continuity(cursor, config, {"collector_anchor": anchors}, snapshot)
        assert [len(params) for _, params in cursor.calls] == [1 + 3 * 100, 1 + 3 * 1]
        sql, params = cursor.calls[0]
        prefix = "dbo." if store.sql_server else ""
        assert (f"LEFT JOIN {prefix}WatchReceipts r ON r.watch_id=m.watch_id AND r.receipt_id={receipt} "
                f"LEFT JOIN {prefix}WatchIntervals i ON i.watch_id=r.watch_id AND i.interval_id=r.interval_id ") in sql
        assert sql.endswith("WHERE m.watch_id=? AND m.event_key IN (" + ",".join("?" * 100) + ") AND ("
                            + " OR ".join("(m.event_key=? AND m.source_hash=?)" for _ in batch) + ")" + option)
        assert sql.count("?") == len(params)
        assert params == ("source-watch", *(key for key, _ in batch), *(part for pair in batch for part in pair))
        assert ("CAST(" in sql) is store.sql_server and ("OPTION" in sql) is store.sql_server
        with pytest.raises(IntegrityConflict, match="collector_event_missing"):
            store._collector_continuity(Cursor(drop=new[-1]), config, {"collector_anchor": anchors}, snapshot)
