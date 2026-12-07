"""Independent reversal repro: deviation recovery is not composite recovery.

Uses unchanged numerical code and the real read-only tool adapter with an
in-memory immutable store. These fixtures are not reconstructed live R6 rows.
"""
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest

from agentic_itops.consumer.contracts import digest, iso, utc
from agentic_itops.watch_analysis.analytics import SAFETY
from agentic_itops.watch_analysis.runtime import WatchAnalysisBackend
from tests.test_consumer_observations import SCOPE
from tests.test_watch_compressor_math import PACK, RUN, START, WATCH, analyze, compressor_series


def reversal_rows(normal_points):
    rows = []
    cycles = PACK.identity()["calibration_basis"]["normal_cycle"]
    for signal in PACK.signals:
        cycle = cycles[signal.measurement]
        # Deliberately independent step magnitudes, not live injected values.
        delta = 0 if "suction" in signal.measurement else 20 * signal.absolute_floor
        if "discharge" in signal.measurement:
            delta = -delta
        rows.extend(compressor_series(
            signal.measurement, count=32 + normal_points,
            values=lambda i, cycle=cycle, delta=delta: cycle[i % 3] + (delta if 22 <= i < 32 else 0),
        ))
    return rows


def retained_backend(rows, minutes):
    result = analyze(rows, minutes=minutes)
    config = SimpleNamespace(
        producer=SCOPE, watch_id=WATCH, pack=PACK, pack_identity=PACK.sha256,
        watch_config=SimpleNamespace(identity=digest("independent-offline-source-policy")),
    )
    snapshot_id = digest(["reversal-fixture-snapshot", result["evidence_sha256"]])
    snapshot = {
        "schema_version": "watch-analysis-snapshot-v1", "watch_id": WATCH, "run_id": RUN,
        "producer_key": SCOPE.key, "source_policy_identity": config.watch_config.identity,
        "rows": deepcopy(rows), "baseline_start": iso(START), "evidence_sha256": result["evidence_sha256"],
        **SAFETY,
    }
    revision = {
        "snapshot_id": snapshot_id, "revision_id": result["revision_id"],
        "pack_identity": PACK.sha256, "reference_time": result["reference_time"], "result": result,
    }
    store = SimpleNamespace(
        read_snapshot=lambda _, key: deepcopy(snapshot) if key == snapshot_id else None,
        read_result=lambda _, run, key: deepcopy(revision)
        if (run, key) == (RUN, revision["revision_id"]) else None,
    )
    return WatchAnalysisBackend(config, store, None), {
        "snapshot_id": snapshot_id, "revision_id": revision["revision_id"],
    }, result


@pytest.mark.parametrize("normal_points", [3, 4, 5, 6, 7])
def test_recovery_tool_covers_both_concern_families_without_erasing_history(normal_points):
    backend, pins, numerical = retained_backend(reversal_rows(normal_points), 31 + normal_points)
    profiles = backend.invoke("profile_signals", pins)
    recovery = backend.invoke("run_analytical_check", {**pins, "method": "recovery"})
    comparisons = backend.invoke("run_analytical_check", {**pins, "method": "signal_comparison"})
    for key in ("watch_id", "run_id", "snapshot_id", "revision_id", "pack_sha256",
                "evidence_sha256", "baseline_start", "reference_time", "replayed_result_sha256"):
        assert profiles[key] == recovery[key] == comparisons[key]
    assert profiles["replay_verified"] and recovery["replay_verified"]
    assert all(profile["baseline_ready"] and profile["coverage"] == "covered"
               and profile["sample_count"] == profile["valid_sample_count"]
               and not profile["quality_counts"] and profile["gap_count"] == 0
               for profile in profiles["profiles"])
    results = recovery["results"]
    assert len(results) == 4
    assert all(item["result"]["deviation_condition"] == "normal" for item in results)
    affected = [item["result"] for item in results if "suction" not in item["measurement"]]
    assert len(affected) == 3
    assert all(all(episode["observed_state"] == "recovery_observed"
                   for episode in item["deviation_episodes"]) for item in affected)
    assert all(any(event["kind"] == "recovery_observed" and len(set(event["evidence_event_ids"])) >= 3
                   for event in item["deviation_transitions"]) for item in affected)
    ready = all(item["result"]["trend_condition"] == "no_material_trend" for item in results)
    assert ready is (normal_points == 7)
    if normal_points < 7:
        expected = "candidate_trend" if normal_points < 5 else "insufficient_evidence"
        assert all(item["trend_condition"] == expected for item in affected)
        assert numerical["findings"][0]["observed_state"] == "active"
    else:
        assert numerical["findings"][0]["observed_state"] == "recovery_observed"
        for item in affected:
            episodes = item["deviation_episodes"] + item["trend_episodes"]
            assert episodes  # History must remain; requiring an empty history is incorrect.
            assert all(episode["observed_state"] == "recovery_observed" and episode["recovered_at"]
                       for episode in episodes)
            assert all(len(set(episode["recovery_evidence_event_ids"])) >= 3
                       for episode in item["trend_episodes"])
    suction = next(item["result"] for item in results if "suction" in item["measurement"])
    assert suction["deviation_episodes"] == suction["trend_episodes"] == []
    # A comparison is a co-observation, not a third episode-producing concern family.
    assert len(comparisons["results"]) == 2
    assert all(item["condition"] == "observed_comparison" for item in comparisons["results"])
    assert all(item["reason"] == "neither_materially_changed" for item in comparisons["results"])


@pytest.mark.parametrize("problem", ["bad", "stale", "missing_tail"])
def test_elapsed_time_or_dirty_tail_cannot_replace_observed_composite_recovery(problem):
    rows = reversal_rows(7)
    if problem == "missing_tail":
        rows = [row for row in rows if utc(row["ObservedAt"]) < START + timedelta(minutes=37)]
    else:
        for row in rows:
            if utc(row["ObservedAt"]) == START + timedelta(minutes=38):
                if problem == "bad":
                    row["Payload"]["quality"] = "bad"
                else:
                    row["Payload"]["source_time_utc"] = iso(START + timedelta(minutes=34))
    backend, pins, _ = retained_backend(rows, 38)
    result = backend.invoke("run_analytical_check", {**pins, "method": "recovery"})
    assert not all(item["result"]["deviation_condition"] == "normal"
                   and item["result"]["trend_condition"] == "no_material_trend"
                   for item in result["results"])
