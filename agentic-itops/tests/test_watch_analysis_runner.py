"""Verified receipts, bounded progress, immutable replay and isolated failure."""
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
import sqlite3

import pytest

from agentic_itops.consumer.contracts import ContractError, Observation, canonical, digest, iso, strict_json, utc
from agentic_itops.consumer.storage_contract import LostLease
from agentic_itops.watch_analysis.analytics import analyze_snapshot
from agentic_itops.watch_analysis.runner import WatchAnalysisRunner, _BudgetExhausted
from agentic_itops.watch_analysis.store import AnalysisIntegrityError, SQLiteWatchAnalysisStore
from agentic_itops.watch.store import WatchIntegrityError
from tests.test_log_bridge import START, row
from tests.test_watch_analysis_store import analysis_setup, collect, count
from tests.test_watch_core import setup as collector_setup


def rewrite(store, table, change, where=""):
    with closing(sqlite3.connect(store.path)) as connection:
        rows = connection.execute(f"SELECT rowid,body FROM Watch{table} {where}").fetchall()
        for key, body in rows:
            document = strict_json(body)
            change(document)
            connection.execute(f"UPDATE Watch{table} SET body=? WHERE rowid=?",
                               (canonical(document).decode(), key))
        connection.commit()


@pytest.mark.parametrize("kind", ["unaccepted", "missing_metadata", "failed_receipt",
                                  "partial_receipt", "missing_receipt", "pending_interval"])
def test_only_complete_accepted_retained_receipts(analysis_setup, kind):
    config, store, runner, original = analysis_setup
    collect(original)
    if kind == "unaccepted":
        rewrite(store, "Events", lambda doc: doc.update(accepted=False))
    elif kind == "missing_metadata":
        rewrite(store, "Events", lambda doc: doc.pop("accepted_receipt_id"))
    elif kind == "failed_receipt":
        rewrite(store, "Receipts", lambda doc: doc.update(error="watch_event_conflict"))
    elif kind == "partial_receipt":
        rewrite(store, "Receipts", lambda doc: doc.update(coverage="incomplete"))
    else:
        with closing(sqlite3.connect(store.path)) as connection:
            connection.execute("DELETE FROM WatchReceipts" if kind == "missing_receipt"
                               else "UPDATE WatchIntervals SET state='pending'")
            connection.commit()
    result = runner.tick(now=original[-1][0])
    assert result["completed"] == 0
    assert count(store, "Snapshots") == count(store, "Evidence") == 0


@pytest.mark.parametrize("kind", ["corrupt", "missing", "foreign"])
def test_blob_integrity_never_fabricates_raw_rows(analysis_setup, kind):
    config, store, runner, original = analysis_setup
    collect(original)
    evidence = original[2]
    if kind == "corrupt":
        for key in evidence.contents:
            evidence.contents[key] = b'{"secret":"provider payload"}'
    elif kind == "missing":
        evidence.contents.clear()
    else:
        rewrite(store, "Events", lambda doc: doc.update(run_key="f" * 64))
    result = runner.tick(now=original[-1][0])
    assert result["completed"] == 0
    assert result["status"] == "error"
    assert count(store, "Evidence") == 0
    assert "secret" not in str(store.status(config))


def test_projection_checkpoint_resume_and_cyclic_run_fairness(analysis_setup):
    config, store, _, original = analysis_setup
    collect(original, [dict(row(number=number), RunId=f"run-{number}") for number in range(7)])
    bounded = replace(config, max_events_per_tick=1, max_runs_per_tick=1)
    first = WatchAnalysisRunner(bounded, store, original[2])
    first.tick(now=original[-1][0])
    assert count(store, "Evidence") == 1
    position = store.status(config)["event_cursor"]
    for _ in range(25):
        fresh = WatchAnalysisRunner(bounded, SQLiteWatchAnalysisStore(store.path, clock=store.clock), original[2])
        fresh.tick(now=original[-1][0])
    assert count(store, "Evidence") == count(store, "Revisions") == 7
    assert store.status(config)["event_sweeps"] >= 1
    assert position != ["", ""]


def test_idempotence_restarts_and_no_unbounded_staleness_revisions(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original)
    runner.tick(now=original[-1][0])
    first = store.read_result(config, "bridge-run")
    for days in (0, 1, 30):
        restarted = WatchAnalysisRunner(config, store, original[2])
        for _ in range(3):
            restarted.tick(now=original[-1][0] + timedelta(days=days))
    assert count(store, "Revisions") == 1
    assert store.read_result(config, "bridge-run") == first


def test_source_changes_during_compute_prevent_commit(analysis_setup):
    config, store, _, original = analysis_setup
    collect(original)

    def changing(*args, **kwargs):
        output = analyze_snapshot(*args, **kwargs)
        rewrite(store, "Runs", lambda doc: doc.update(event_set_sha256="f" * 64))
        return output

    result = WatchAnalysisRunner(config, store, original[2], analyze=changing).tick(now=original[-1][0])
    assert result["completed"] == 0 and result["status"] == "error"
    assert count(store, "Snapshots") == count(store, "Revisions") == 0


def test_receipt_changes_during_compute_prevent_commit(analysis_setup):
    config, store, _, original = analysis_setup
    collect(original)

    def changing(*args, **kwargs):
        output = analyze_snapshot(*args, **kwargs)
        rewrite(store, "Receipts", lambda doc: doc.update(coverage="incomplete"))
        return output

    result = WatchAnalysisRunner(config, store, original[2], analyze=changing).tick(now=original[-1][0])
    assert result["completed"] == 0
    assert count(store, "Snapshots") == count(store, "Revisions") == 0


def test_expired_lease_during_compute_prevents_commit(analysis_setup):
    config, store, _, original = analysis_setup
    collect(original)

    def expiring(*args, **kwargs):
        output = analyze_snapshot(*args, **kwargs)
        original[-1][0] += timedelta(seconds=config.lease_seconds + 1)
        assert store.acquire(config)
        return output

    result = WatchAnalysisRunner(config, store, original[2], analyze=expiring).tick(now=original[-1][0])
    assert result["status"] == "superseded"
    assert count(store, "Revisions") == 0


def test_blob_failure_backoff_and_recovery_keeps_collector_healthy(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original)
    before = original[1].status(config.watch_config)
    original[2].fail_read = True
    assert runner.tick(now=original[-1][0])["status"] == "error"
    assert runner.tick(now=original[-1][0])["status"] == "waiting"
    assert original[1].status(config.watch_config) == before
    original[2].fail_read = False
    original[-1][0] += timedelta(seconds=config.retry_seconds + 1)
    for _ in range(4):
        runner.tick(now=original[-1][0])
    assert count(store, "Revisions") == 1


def test_insufficient_baseline_preserved_not_healthy(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original, [row(quality="bad")])
    runner.tick(now=original[-1][0])
    result = store.read_result(config, "bridge-run")["result"]
    assert any(item["condition"] in ("insufficient_evidence", "uncovered") for item in result["analyses"])
    assert result["execution_allowed"] is False


def test_unchanged_snapshot_does_not_reread_immutable_blob(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original)
    runner.tick(now=original[-1][0])
    original[2].fail_read = True
    for _ in range(3):
        assert runner.tick(now=original[-1][0])["status"] == "completed"
    assert count(store, "Revisions") == 1


def test_late_evidence_preserves_origin_and_links_revisions(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original, [row(at=START + timedelta(minutes=2))])
    runner.tick(now=original[-1][0])
    first = store.read_result(config, "bridge-run")
    original[3].add(row(number=1, at=START + timedelta(minutes=1)), original[-1][0])
    original[-1][0] += timedelta(minutes=1)
    original[4].tick(now=original[-1][0])
    for _ in range(4):
        runner.tick(now=original[-1][0])
    second = store.read_result(config, "bridge-run")
    assert second["baseline_start"] == first["baseline_start"]
    assert second["supersedes_revision_id"] == first["revision_id"]
    assert second["interpretation"] == "accepted_evidence_reinterpretation"
    assert second["result"]["late_before_baseline_count"] == 1
    assert second["result"]["evidence_sha256"] != first["result"]["evidence_sha256"]
    assert store.read_result(config, "bridge-run", first["revision_id"]) == first
    assert count(store, "Revisions") == 2


def test_duplicate_delivery_time_changes_do_not_change_analysis(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original)
    runner.tick(now=original[-1][0])
    first = store.read_result(config, "bridge-run")
    original[3].add(dict(row(), TimeGenerated=iso(original[-1][0])), original[-1][0])
    original[-1][0] += timedelta(minutes=1)
    original[4].tick(now=original[-1][0])
    for _ in range(4):
        runner.tick(now=original[-1][0])
    assert count(store, "Revisions") == count(store, "Evidence") == 1
    assert store.read_result(config, "bridge-run") == first


@pytest.mark.parametrize("change", [{"watch_id": "other"}, {"run_id": "other"},
                                  {"producer_key": "f" * 64}, {"execution_allowed": True},
                                  {"pack": {"sha256": "f" * 64}}])
def test_store_rejects_out_of_scope_computed_artifacts(analysis_setup, change):
    config, store, _, original = analysis_setup
    collect(original)

    def forged(*args, **kwargs):
        return {**analyze_snapshot(*args, **kwargs), **change}

    output = WatchAnalysisRunner(config, store, original[2], analyze=forged).tick(now=original[-1][0])
    assert output["completed"] == 0 and output["status"] == "error"
    assert count(store, "Revisions") == 0


def test_row_and_byte_bounds_fail_closed_without_starving_cursor(analysis_setup):
    config, store, _, original = analysis_setup
    collect(original, [row(number=number) for number in range(3)])
    restricted = replace(config, max_rows=2)
    output = WatchAnalysisRunner(restricted, store, original[2]).tick(now=original[-1][0])
    assert output["completed"] == 0
    # An over-span run is recorded on that run but must not make the tick unhealthy.
    assert output["rejected"] == 0 and output["over_span"] == 1 and output["status"] == "completed"
    assert store.status(config)["last_error"] == "analysis_bounds_exceeded"
    assert store.status(config)["run_cursor"]


def test_snapshot_replay_is_exact_and_unapproved_pack_revision_rejected(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original)
    runner.tick(now=original[-1][0])
    revision = store.read_result(config, "bridge-run")
    snapshot = store.read_snapshot(config, revision["snapshot_id"])
    replay = analyze_snapshot(config.producer, snapshot["rows"], watch_id=config.watch_id,
                              run_id=snapshot["run_id"], baseline_start=utc(snapshot["baseline_start"]),
                              reference_time=utc(revision["reference_time"]), pack=config.pack)
    assert canonical(replay) == canonical(revision["result"])
    with pytest.raises(ContractError):
        replace(config, pack=replace(config.pack, version="2"))
    assert store.read_result(config, "bridge-run") == revision


def test_high_water_sweeps_finish_despite_new_run_append(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original)
    config = replace(config, max_runs_per_tick=1, max_events_per_tick=1)
    runner = WatchAnalysisRunner(config, store, original[2])
    runner.tick(now=original[-1][0])
    initial = store.status(config)
    assert initial["run_target"] and initial["event_target"]
    with closing(sqlite3.connect(store.path)) as connection:
        connection.execute("INSERT INTO WatchRuns(watch_id,run_key,last_capture,body) VALUES (?,?,?,?)",
                           (config.watch_id, "f" * 64, iso(original[-1][0]), "{}"))
        connection.execute("INSERT INTO WatchEvents(watch_id,event_key,source_hash,body) VALUES (?,?,?,?)",
                           (config.watch_id, "f" * 64, "f" * 64, '{"accepted":false}'))
        connection.commit()
    runner.tick(now=original[-1][0])
    after = store.status(config)
    assert after["run_sweeps"] == after["event_sweeps"] == 1
    assert after["run_cursor"] == initial["run_cursor"]
    assert after["event_cursor"] == ["f" * 64, "f" * 64]
    assert after["run_target"] == "f" * 64
    assert after["event_target"] == ["f" * 64, "f" * 64]


def test_duplicate_and_delivery_provenance_retained(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original, [row(), dict(row(), TimeGenerated=iso(START + timedelta(minutes=1)))])
    runner.tick(now=original[-1][0])
    result = store.read_result(config, "bridge-run")
    snapshot = store.read_snapshot(config, result["snapshot_id"])
    assert len(snapshot["rows"]) == 1
    assert snapshot["event_provenance"][0]["duplicate_deliveries_in_receipt"] == 1
    assert snapshot["event_provenance"][0]["accepted_receipt_id"] in snapshot["receipts"]


def test_accepted_receipt_not_original_failed_receipt_is_authority(analysis_setup):
    config, store, runner, original = analysis_setup
    with pytest.raises(WatchIntegrityError):
        collect(original, [row(), row(value=19), row(number=1)])
    changed = dict(row(number=1), TimeGenerated=iso(START + timedelta(minutes=2)))
    original[3].deliveries = [(changed, START + timedelta(minutes=2))]
    original[-1][0] += timedelta(seconds=config.retry_seconds + 1)
    original[4].tick(now=original[-1][0])
    output = runner.tick(now=original[-1][0])
    assert output["completed"] == 1, output
    snapshot_id = store.read_result(config, "bridge-run")["snapshot_id"]
    snapshot = store.read_snapshot(config, snapshot_id)
    assert snapshot["rows"] == [changed]
    assert snapshot["event_provenance"][0]["original_observation_hash_matches"] is False
    assert count(store, "Evidence") == 1


def test_revision_wrapper_integrity_is_checked(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original)
    runner.tick(now=original[-1][0])
    rewrite(store, "AnalysisRevisions", lambda doc: doc.update(execution_allowed=True))
    with pytest.raises(AnalysisIntegrityError):
        store.read_result(config, "bridge-run")
    assert runner.tick(now=original[-1][0])["status"] == "error"
    assert runner.tick(now=original[-1][0])["status"] == "waiting"


def test_recovery_of_unchanged_evidence_clears_retry_error(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original)
    runner.tick(now=original[-1][0])
    lease = store.acquire(config)
    store.fail(config, lease, "analysis_internal_failure")
    store.release(config, lease)
    original[-1][0] += timedelta(seconds=config.retry_seconds + 1)
    for _ in range(3):
        runner.tick(now=original[-1][0])
    assert store.status(config)["last_error"] is None
    assert store.status(config)["retry_at"] is None
    assert count(store, "Revisions") == 1


def test_new_arrival_bypasses_large_cached_history(analysis_setup):
    config, store, _, original = analysis_setup
    history = [row(number=number) for number in range(300)]
    collect(original, history)
    bootstrap = WatchAnalysisRunner(replace(config, max_events_per_tick=400), store, original[2])
    assert bootstrap.tick(now=original[-1][0])["completed"] == 1
    bootstrap.tick(now=original[-1][0])
    assert count(store, "Evidence") == 300
    assert store.status(config)["event_cursor"] == ["", ""]

    largest = max(Observation.parse(config.producer, value).event_key for value in history)
    for number in range(1000, 10000):
        arrival = row(number=number, at=START + timedelta(minutes=5))
        if Observation.parse(config.producer, arrival).event_key > largest:
            break
    else:
        pytest.fail("could not construct hash-ordered arrival")
    original[3].add(arrival, original[-1][0])
    original[-1][0] += timedelta(minutes=1)
    original[4].tick(now=original[-1][0])

    bounded = WatchAnalysisRunner(replace(config, max_events_per_tick=1), store, original[2])
    output = bounded.tick(now=original[-1][0])
    assert output["projected"] == output["completed"] == 1, output
    assert output["blob_reads"] == 1
    assert count(store, "Evidence") == 301
    assert count(store, "Revisions") == 2


def test_projected_metadata_is_revalidated_without_event_replay(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original)
    runner.tick(now=original[-1][0])
    rewrite(store, "Events", lambda document: document.update(accepted=False))
    output = runner.tick(now=original[-1][0])
    assert output["projected"] == 0
    assert output["status"] == "error"
    assert runner.tick(now=original[-1][0])["status"] == "waiting"
    assert store.status(config)["last_error"] == "analysis_source_changed"
    assert count(store, "Revisions") == 1


def test_continuous_ingestion_cannot_phase_lock_projection_and_analysis(analysis_setup):
    config, store, _, original = analysis_setup
    outputs, captured_counts = [], []
    for minute, prefix in enumerate("fedcba987"):
        # Each real M1 batch sorts below the preceding cursor. A partial cold
        # backfill puts the two independently persisted pagers out of phase.
        batch = []
        for nonce in range(10000):
            event_id = digest(["continuous-page-regression", minute, nonce])
            if digest([config.producer.key, event_id]).startswith(prefix):
                batch.append(dict(row(number=minute * 10 + len(batch),
                                      at=START + timedelta(minutes=minute, seconds=len(batch) * 6)),
                                  EventId=event_id))
                if len(batch) == 10:
                    break
        assert len(batch) == 10
        for index, value in enumerate(batch):
            original[3].add(value, original[-1][0] + timedelta(seconds=index))
        original[-1][0] += timedelta(minutes=1)
        original[4].tick(now=original[-1][0])
        assert original[1].status(config.watch_config)["event_count"] == (minute + 1) * 10
        bounded = replace(config, max_events_per_tick=1) if minute == 0 else config
        restarted = WatchAnalysisRunner(bounded, store, original[2])
        outputs.append(restarted.tick(now=original[-1][0]))
        revision = store.read_result(config, "bridge-run")
        captured_counts.append(len(revision["result"]["evidence_refs"]) if revision else 0)
    assert all(output["completed"] == 1 for output in outputs[1:]), outputs
    assert captured_counts[1:] == list(range(20, 91, 10))
    assert store.read_result(config, "bridge-run")["sequence"] == 8
    assert store.status(config)["last_error"] is None


def test_real_concurrent_m1_commit_rejected_then_complete_retry_succeeds(analysis_setup):
    config, store, _, original = analysis_setup
    collect(original)
    computations = []

    def racing(*args, **kwargs):
        result = analyze_snapshot(*args, **kwargs)
        computations.append(result)
        if len(computations) == 1:
            original[3].add(row(number=1, at=START + timedelta(minutes=1)), original[-1][0])
            original[-1][0] += timedelta(minutes=1)
            original[4].tick(now=original[-1][0])
        return result

    runner = WatchAnalysisRunner(config, store, original[2], analyze=racing)
    rejected = runner.tick(now=original[-1][0])
    assert rejected["status"] == "error" and rejected["completed"] == 0
    assert store.status(config)["last_error"] == "analysis_source_changed"
    assert count(store, "Snapshots") == count(store, "Revisions") == 0
    original[-1][0] += timedelta(seconds=config.retry_seconds + 1)
    assert runner.tick(now=original[-1][0])["completed"] == 1
    revision = store.read_result(config, "bridge-run")
    assert len(revision["result"]["evidence_refs"]) == 2
    assert revision["result"]["evidence_sha256"] == original[1].status(
        config.watch_config)["runs"][0]["event_set_sha256"]
    assert count(store, "Revisions") == 1


@pytest.mark.parametrize("new_ingestion", [False, True])
def test_real_duplicate_overlap_compares_evidence_not_delivery_metadata(analysis_setup, new_ingestion):
    config, store, _, original = analysis_setup
    original[3].add(row(), START + timedelta(minutes=14))
    original[4].tick(now=original[-1][0])
    before = original[1].status(config.watch_config)["runs"][0]

    def overlap_during_compute(*args, **kwargs):
        result = analyze_snapshot(*args, **kwargs)
        if new_ingestion:
            original[3].add(row(), original[-1][0])
        original[-1][0] += timedelta(minutes=1)
        original[4].tick(now=original[-1][0])
        return result

    output = WatchAnalysisRunner(
        config, store, original[2], analyze=overlap_during_compute).tick(now=original[-1][0])
    after = original[1].status(config.watch_config)["runs"][0]
    assert after["last_capture"] != before["last_capture"]
    assert after["last_receipt_id"] != before["last_receipt_id"]
    assert after["last_evidence"] != before["last_evidence"]
    assert after["event_set_sha256"] == before["event_set_sha256"]
    assert after["event_count"] == before["event_count"] == 1
    if new_ingestion:
        assert after["ingestion_end"] != before["ingestion_end"]
        assert output["completed"] == 0 and output["status"] == "error"
        assert store.status(config)["last_error"] == "analysis_source_changed"
        assert count(store, "Snapshots") == count(store, "Revisions") == 0
    else:
        assert after["ingestion_end"] == before["ingestion_end"]
        assert output["completed"] == 1, output
        revision = store.read_result(config, "bridge-run")
        assert revision["result"]["evidence_sha256"] == before["event_set_sha256"]
        assert len(revision["result"]["evidence_refs"]) == 1


@pytest.mark.parametrize("field,value", [
    ("event_count", 2),
    ("unique_count", 2),
    ("event_set_sha256", "f" * 64),
    ("event_set_hash_contract", "other"),
    ("observed_start", iso(START - timedelta(seconds=1))),
    ("observed_end", iso(START + timedelta(seconds=1))),
    ("ingestion_start", iso(START + timedelta(seconds=59))),
    ("ingestion_end", iso(START + timedelta(minutes=2))),
    ("coverage", "incomplete"),
    ("run_id", "other-run"),
    ("surface", "upstream"),
    ("first_capture", iso(START)),
])
def test_evidence_defining_source_change_during_compute_is_rejected(analysis_setup, field, value):
    config, store, _, original = analysis_setup
    collect(original)

    def mutate_source(*args, **kwargs):
        result = analyze_snapshot(*args, **kwargs)
        rewrite(store, "Runs", lambda document: document.update({field: value}))
        return result

    output = WatchAnalysisRunner(config, store, original[2], analyze=mutate_source).tick(now=original[-1][0])
    assert output["completed"] == 0 and output["status"] == "error"
    assert store.status(config)["last_error"] == "analysis_source_changed"
    assert count(store, "Snapshots") == count(store, "Revisions") == 0


def hash_selected_rows(config, predicate, count, minute, *, offset=0, run_id="bridge-run"):
    values = []
    for nonce in range(10000):
        event_id = digest(["mixed-page-regression", run_id, minute, offset, nonce])
        if predicate(digest([config.producer.key, event_id])):
            values.append(dict(row(number=minute * 10 + offset + len(values),
                                   at=START + timedelta(minutes=minute, seconds=(offset + len(values)) * 6)),
                               EventId=event_id, RunId=run_id))
            if len(values) == count:
                return values
    pytest.fail("could not construct requested hash range")


def ingest_next_minute(original, values):
    for index, value in enumerate(values):
        original[3].add(value, original[-1][0] + timedelta(seconds=index))
    original[-1][0] += timedelta(minutes=1)
    original[4].tick(now=original[-1][0])


def test_continuous_mixed_hash_arrivals_fill_short_tail_before_analysis(analysis_setup):
    config, store, runner, original = analysis_setup
    historical = hash_selected_rows(config, lambda key: key.startswith("f"), 1, 0, run_id="closed-run")
    initial = hash_selected_rows(config, lambda key: key.startswith("8"), 10, 0)
    collect(original, historical + initial)
    assert runner.tick(now=original[-1][0])["completed"] == 2
    ingest_next_minute(original, hash_selected_rows(config, lambda key: key.startswith("8"), 10, 1))
    assert runner.tick(now=original[-1][0])["completed"] == 1

    for minute, lower_prefix in enumerate("7654321", start=2):
        state = store.status(config)
        cursor_key, target_key = state["event_cursor"][0], state["event_target"][0]
        lower = hash_selected_rows(config, lambda key: key.startswith(lower_prefix), 5, minute)
        upper = hash_selected_rows(config, lambda key: cursor_key < key < target_key, 5, minute, offset=5)
        assert all(Observation.parse(config.producer, value).event_key < cursor_key for value in lower)
        ingest_next_minute(original, lower + upper)
        output = WatchAnalysisRunner(config, store, original[2]).tick(now=original[-1][0])
        assert output["projected"] == 10 and output["completed"] == 1, output
        revision = store.read_result(config, "bridge-run")
        assert len(revision["result"]["evidence_refs"]) == (minute + 1) * 10
        active_source = next(item for item in original[1].status(config.watch_config)["runs"]
                             if item["run_id"] == "bridge-run")
        assert revision["result"]["evidence_sha256"] == active_source["event_set_sha256"]
    assert store.read_result(config, "bridge-run")["sequence"] == 9
    assert count(store, "Evidence") == 91


@pytest.mark.parametrize("interruption", ["budget", "lease"])
def test_mixed_page_partial_processing_resumes_without_loss_or_duplicates(analysis_setup, interruption):
    config, store, runner, original = analysis_setup
    collect(original, hash_selected_rows(config, lambda key: key.startswith("f"), 1, 0))
    runner.tick(now=original[-1][0])
    ingest_next_minute(original, hash_selected_rows(config, lambda key: key.startswith("8"), 1, 1))
    runner.tick(now=original[-1][0])
    lower = hash_selected_rows(config, lambda key: key.startswith("4"), 1, 2)
    upper = hash_selected_rows(config, lambda key: key.startswith("c"), 1, 2, offset=1)
    ingest_next_minute(original, lower + upper)
    loader, loads, replacement_leases = runner.adapter.load, [], []

    def interrupt_second(event, *args):
        loads.append(event["event_key"])
        if len(loads) == 2:
            if interruption == "budget":
                raise _BudgetExhausted()
            original[-1][0] += timedelta(seconds=config.lease_seconds + 1)
            replacement_leases.append(store.acquire(config))
            raise LostLease("watch_analysis_lease_lost")
        return loader(event, *args)

    runner.adapter.load = interrupt_second
    interrupted = runner.tick(now=original[-1][0])
    assert len(loads) == 2
    assert loads[0] == Observation.parse(config.producer, upper[0]).event_key
    assert loads[1] == Observation.parse(config.producer, lower[0]).event_key
    assert count(store, "Evidence") == 3
    if interruption == "budget":
        assert interrupted["budget_exhausted"]
    else:
        assert interrupted["status"] == "superseded" and replacement_leases[0]
        store.release(config, replacement_leases[0])
    restarted = WatchAnalysisRunner(config, SQLiteWatchAnalysisStore(store.path, clock=store.clock), original[2])
    resumed = restarted.tick(now=original[-1][0])
    assert resumed["projected"] == resumed["completed"] == 1
    assert count(store, "Evidence") == 4
    revision = store.read_result(config, "bridge-run")
    assert len(revision["result"]["evidence_refs"]) == 4
    assert revision["result"]["evidence_sha256"] == original[1].status(
        config.watch_config)["runs"][0]["event_set_sha256"]


def test_event_wrap_capacity_is_shared_and_new_highwater_rows_are_not_lost(analysis_setup):
    config, store, runner, original = analysis_setup
    collect(original, hash_selected_rows(config, lambda key: key.startswith("e"), 1, 0))
    runner.tick(now=original[-1][0])
    ingest_next_minute(original, hash_selected_rows(config, lambda key: key.startswith("8"), 1, 1))
    runner.tick(now=original[-1][0])
    lower = hash_selected_rows(config, lambda key: key.startswith("4"), 2, 2)
    tail = hash_selected_rows(config, lambda key: key.startswith("c"), 1, 2, offset=2)
    beyond = hash_selected_rows(config, lambda key: key.startswith("f"), 1, 2, offset=3)
    ingest_next_minute(original, lower + tail + beyond)
    bounded = replace(config, max_events_per_tick=2)
    first = WatchAnalysisRunner(bounded, store, original[2]).tick(now=original[-1][0])
    assert first["projected"] == 2 and first["completed"] == 0
    assert count(store, "Evidence") == 4
    second = WatchAnalysisRunner(bounded, store, original[2]).tick(now=original[-1][0])
    assert second["projected"] == 2 and second["completed"] == 1
    assert count(store, "Evidence") == 6
    assert len(store.read_result(config, "bridge-run")["result"]["evidence_refs"]) == 6
