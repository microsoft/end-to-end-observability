"""Real local interleaving: M3 completion after independent numerical projection."""
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import timedelta
import sqlite3
from unittest.mock import Mock

import pytest

from agentic_itops.consumer.contracts import canonical, utc
from agentic_itops.consumer.storage_contract import IntegrityConflict
from agentic_itops.service_watch_outputs import WorkerWatchOutputsService
from agentic_itops.watch import WatchRunner
from agentic_itops.watch_outputs.contracts import verify_seal
from agentic_itops.watch_outputs.runner import WatchOutputsRunner
from agentic_itops.watch_outputs.runtime import WatchOutputsBackend
from agentic_itops.watch_outputs.store import SQLiteWatchOutputsStore
from agentic_itops.watch_scopes import COMPRESSOR
from tests.test_watch_analysis_gateway import BUILD
from tests.test_watch_analysis_math import START
from tests.test_watch_compressor_math import mixed_rows
from tests.test_watch_core import setup
from tests.test_watch_outputs_store import case_pipeline


@contextmanager
def _pipeline():
    fixture = setup.__wrapped__()
    original = next(fixture)
    try:
        yield case_pipeline.__wrapped__(original)
    finally:
        next(fixture, None)


def _append_samples(item, start, end):
    rows = mixed_rows(count=end, values=lambda index: 1.2 if index >= 20 else 0.43)
    at = START + timedelta(minutes=end, seconds=1)
    for row in rows:
        if utc(row["ObservedAt"]) >= START + timedelta(minutes=start):
            item.source.original[3].add(row, at - timedelta(seconds=1))
    item.clock[0] = at
    collector = WatchRunner(item.source.watch, item.source.original[1], item.source.original[2],
                            item.source.original[4].source)
    for _ in range(8):
        collector.tick(now=at)
        state = item.source.original[1].status(item.source.watch, now=at)
        if state["event_count"] == len(rows) and state["backlog_seconds"] == 0 and state["pending_intervals"] == 0:
            break
    else:
        raise AssertionError("offline collector did not finish bounded catch-up")
    backend = item.source.backends[COMPRESSOR]
    for _ in range(8):
        backend.runner.tick(now=at)
        runs = backend.invoke("status", {})["runs"]
        run = next((run for run in runs if run.get("latest_snapshot_id")), None)
        if run and len(backend.store.read_snapshot(backend.config, run["latest_snapshot_id"])["rows"]) == len(rows):
            return
    raise AssertionError("offline analysis did not finish bounded catch-up")


def async_assessment_view_fixtures(mode="historical_material"):
    """Callable actual service envelopes for parent/frontend local acceptance gates."""
    if mode not in ("historical_material", "historical_noop", "matching_noop"):
        raise ValueError("unknown offline interleaving")
    with _pipeline() as item:
        if mode != "historical_material":
            _append_samples(item, 25, 35)
        assert item.runner.tick()["material_revisions"] == 1
        case_id = item.store.list_cases(item.config)["cases"][0]["case_id"]
        service = WorkerWatchOutputsService(
            Mock(), WatchOutputsBackend(item.config, item.store, item.runner),
            watch_id=COMPRESSOR, build_probe=lambda: BUILD)

        def capture():
            return {operation: service.invoke({}, operation, body) for operation, body in {
                "status": {}, "cases": {"limit": 10}, "read_case": {"case_id": case_id, "limit": 10},
                "notification_previews": {"case_id": case_id, "limit": 10},
            }.items()}

        before = capture()
        during = {}
        execute = item.source.runner.execute
        if mode == "matching_noop":
            _append_samples(item, 35, 36)

        def delayed_finalize(context, guard, event_sink):
            result = execute(context, guard, event_sink)
            if mode == "historical_material":
                item.clock[0] += timedelta(seconds=60)
                assert item.source.backends[COMPRESSOR].runner.tick(now=item.clock[0])["completed"] == 1
            elif mode == "historical_noop":
                _append_samples(item, 35, 36)
            tick = item.runner.tick()
            assert tick["status"] == "projected"
            assert tick["material_revisions"] == int(mode == "historical_material")
            during.update(capture())
            assert during["read_case"]["data"]["assessment_history"] == []
            return result

        item.source.runner.execute = delayed_finalize
        assert item.source.runner.tick()["completed"] == 1
        provider_calls = len(item.source.provider.calls)
        available = capture()
        tick = item.runner.tick()
        assert tick["status"] == "projected"
        assert tick["material_revisions"] == int(mode == "matching_noop")
        after = capture()
        store = SQLiteWatchOutputsStore(item.store.path, clock=lambda: item.clock[0])
        restarted = WatchOutputsRunner(item.config, store, item.source.backends[COMPRESSOR])
        assert restarted.tick()["material_revisions"] == 0
        retained = store.read_case(item.config, case_id)
        assert retained["assessment_history"] == after["read_case"]["data"]["assessment_history"]
        assert len(item.source.provider.calls) == provider_calls
        return {"fixture_source": "actual_local_interleaved_M1_M2_M3_outputs_facade",
                "mode": mode, "watch_id": COMPRESSOR, "before": before, "during": during,
                "available": available, "after": after, "scripted_provider_calls": provider_calls}


@pytest.mark.parametrize("mode", ["historical_material", "historical_noop", "matching_noop"])
def test_late_ai_keeps_original_immutable_source_and_does_not_follow_numerical_cursor(mode):
    views = async_assessment_view_fixtures(mode)
    before, during, available, after = [views[key]["read_case"]["data"]
                                       for key in ("before", "during", "available", "after")]
    old, current = before["case"]["projection"]["source"], during["case"]["projection"]["source"]
    assert current["sequence"] > old["sequence"]
    history = after["assessment_history"]
    assert len(history) == 1
    contribution = history[0]
    verify_seal(contribution, "contribution_id")
    assert contribution["timeline_role"] == "historical_assessment"
    assert contribution["historical_as_of_reference"] is True
    assert contribution["current_admission_authorized"] is False
    expected = current if mode == "matching_noop" else old
    for key in ("sequence", "snapshot_id", "revision_id", "pack_sha256", "evidence_sha256",
                "reference_time", "baseline_start"):
        assert contribution["source"][key] == expected[key]
    assert available["assessment_history"] == history
    assert after["case"]["projection"]["source"] == current
    assert contribution["assessment"]["status"] == "validated"
    if mode == "matching_noop":
        assert during["case"]["latest_revision"] == before["case"]["latest_revision"]
        assert after["case"]["ai"]["state"] == "validated"
        assert after["case"]["projection"]["assessment"]["review_id"] == contribution["review_id"]
    else:
        assert after["case"]["projection"]["assessment"] == {"status": "not_available"}
        assert after["case"]["ai"]["state"] == "stale"
        assert after["revisions"] == during["revisions"]
        assert views["after"]["notification_previews"]["data"] == views["during"]["notification_previews"]["data"]
    assert after["case"]["human"]["state"] == "open"
    assert len(canonical(after)) <= 400000


def _two_available_reviews(item):
    from tests.test_watch_agent_engine import final
    from tests.test_watch_agent_v3 import selection
    from tests.test_watch_compressor_math import VIBRATION

    replies = list(item.source.provider.replies)
    assert item.runner.tick()["material_revisions"] == 1
    case_id = item.store.list_cases(item.config)["cases"][0]["case_id"]
    service = WorkerWatchOutputsService(
        Mock(), WatchOutputsBackend(item.config, item.store, item.runner),
        watch_id=COMPRESSOR, build_probe=lambda: BUILD)
    empty = service.invoke({}, "read_case", {"case_id": case_id, "limit": 1})
    assert item.source.runner.tick()["completed"] == 1
    assert item.runner.tick()["material_revisions"] == 1
    original = item.store.read_case(item.config, case_id)["assessment_history"][0]
    _append_samples(item, 25, 56)
    replies[-1] = lambda history: final(selection(
        history, "supported_change", ["/results/0/result/condition"],
        measurement=VIBRATION, relation="consistent"))
    item.source.provider.replies = replies
    assert item.source.runner.tick()["completed"] == 1
    assert item.runner.tick()["status"] == "projected"
    return case_id, service, empty, original


def assessment_history_page_fixtures():
    """Actual empty, paginated, and exhausted service envelopes; no fabricated history."""
    with _pipeline() as item:
        case_id, _, empty, original = _two_available_reviews(item)
        config = replace(item.config, max_assessment_history=1)
        service = WorkerWatchOutputsService(
            Mock(), WatchOutputsBackend(config, item.store, item.runner),
            watch_id=COMPRESSOR, build_probe=lambda: BUILD)
        calls = len(item.source.provider.calls)
        first_request = {"case_id": case_id, "limit": 4}
        first = service.invoke({}, "read_case", first_request)
        second_request = {**first_request, "assessment_after": first["data"]["assessment_next"]}
        second = service.invoke({}, "read_case", second_request)
        exhausted_request = {**first_request, "assessment_after": original["review_id"]}
        exhausted = service.invoke({}, "read_case", exhausted_request)
        views = {operation: service.invoke({}, operation, body) for operation, body in {
            "status": {}, "cases": {"limit": 10},
            "notification_previews": {"case_id": case_id, "limit": 10},
        }.items()}
        views["read_case"] = first
        assert len(item.source.provider.calls) == calls
        return {"fixture_source": "actual_local_M1_M2_M3_assessment_history_pages", "watch_id": COMPRESSOR,
                "empty": empty, "first_page": first, "second_page": second, "exhausted": exhausted,
                "views": views, "configured_max_assessment_history": config.max_assessment_history,
                "first_request": first_request, "second_request": second_request,
                "exhausted_request": exhausted_request, "scripted_provider_calls": calls}


def test_real_facade_assessment_pages_are_bounded_scoped_and_exhaustible():
    from agentic_itops.service_log_bridge import MAX_RESPONSE_BYTES

    views = assessment_history_page_fixtures()
    assert views["configured_max_assessment_history"] == 1
    assert views["first_request"]["limit"] == views["second_request"]["limit"] == 4
    for name in ("empty", "first_page", "second_page", "exhausted"):
        assert views[name]["watch_id"] == COMPRESSOR
        assert len(canonical(views[name])) <= MAX_RESPONSE_BYTES
    assert set(views["views"]) == {"status", "cases", "read_case", "notification_previews"}
    for envelope in views["views"].values():
        assert envelope["watch_id"] == COMPRESSOR
        assert len(canonical(envelope)) <= MAX_RESPONSE_BYTES
    assert views["empty"]["data"]["assessment_history"] == []
    first, second, exhausted = [views[name]["data"] for name in ("first_page", "second_page", "exhausted")]
    assert first["assessments_truncated"] is True
    assert first["assessment_next"] == views["second_request"]["assessment_after"]
    assert len(first["assessment_history"]) == len(second["assessment_history"]) == 1
    assert first["assessment_history"][0]["review_id"] != second["assessment_history"][0]["review_id"]
    assert first["case"] == second["case"] == exhausted["case"]
    assert second["assessment_next"] is None and second["assessments_truncated"] is False
    assert exhausted["assessment_history"] == []
    assert exhausted["assessment_next"] is None and exhausted["assessments_truncated"] is False


def test_assessment_timeline_pages_all_retained_reviews_not_only_latest_pointer(monkeypatch):
    with _pipeline() as item:
        case_id, _, _, original = _two_available_reviews(item)
        calls = len(item.source.provider.calls)
        statements = []

        def reader():
            connection = sqlite3.connect(item.store.path, timeout=10)
            connection.set_trace_callback(statements.append)
            return connection

        monkeypatch.setattr(item.store, "connection_factory", reader)
        first = item.store.read_case(item.config, case_id, limit=1)
        assert len(first["assessment_history"]) == 1
        assert first["assessments_truncated"] is True
        assert first["assessment_next"] == first["assessment_history"][0]["review_id"]
        second = item.store.read_case(item.config, case_id, limit=1,
                                      assessment_after=first["assessment_next"])
        assert second["assessment_history"] == [original]
        assert second["assessment_next"] is None and second["assessments_truncated"] is False
        assert len(item.store.read_case(item.config, case_id)["assessment_history"]) == 2
        with pytest.raises(KeyError, match="assessment_cursor"):
            item.store.read_case(item.config, case_id, assessment_after="f" * 64)
        assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)
        assert len(item.source.provider.calls) == calls
        with closing(sqlite3.connect(item.store.path)) as connection:
            plan = connection.execute(
                "EXPLAIN QUERY PLAN SELECT body FROM WatchAgentReviews "
                "WHERE watch_id=? AND run_key=? AND profile_identity=? AND state='available' "
                "ORDER BY admitted_at DESC,review_id LIMIT 5",
                (COMPRESSOR, first["case"]["run_key"], item.config.agent_config.profile_identity)).fetchall()
            assert any("IX_WatchAgentReviews_history" in row[3] for row in plan)


def test_assessment_timeline_refuses_corrupt_original_evidence_instead_of_empty_success():
    with _pipeline() as item:
        assert item.runner.tick()["material_revisions"] == 1
        assert item.source.runner.tick()["completed"] == 1
        case_id = item.store.list_cases(item.config)["cases"][0]["case_id"]
        assert len(item.store.read_case(item.config, case_id)["assessment_history"]) == 1
        with closing(sqlite3.connect(item.store.path)) as connection, connection:
            connection.execute(
                "UPDATE WatchAnalysisSnapshots SET body=json_set(body,'$.evidence_sha256',?) WHERE watch_id=?",
                ("0" * 64, COMPRESSOR))
        with pytest.raises(IntegrityConflict):
            item.store.read_case(item.config, case_id)
