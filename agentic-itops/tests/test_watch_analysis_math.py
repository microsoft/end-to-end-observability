"""Independent holdout cases; pack thresholds are fixed by source-scale calibration."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import random

import pytest

from agentic_itops.consumer.contracts import (
    ContractError, Observation, canonical, digest, iso, utc,
)
from agentic_itops.watch_analysis import WatchPack, analyze_snapshot, default_pack, run_analytical_check
from tests.test_consumer_observations import ROWS, SCOPE


START = utc("2026-01-01T12:00:00Z")
PACK = default_pack()
RUN = "watch-math-independent-holdout"
LEVELS = {"vibration_velocity_rms": 1.37, "bearing_temperature": 36.2,
          "speed": 1772.0, "active_power": 242.0}
TEMPLATE = next(row for row in ROWS if row["Surface"] == "midstream"
                and row["Payload"]["quality"] == "good")


def series(measurement="vibration_velocity_rms", *, count=25, values=None):
    signal = next(item for item in PACK.signals if item.measurement == measurement)
    result = []
    for index in range(count):
        row = deepcopy(TEMPLATE)
        at = START + timedelta(minutes=index)
        row.update(EventId=digest([measurement, index]), RunId=RUN,
                   EntityId=PACK.entity_id, LocationId=PACK.location_id)
        for field in ("ObservedAt", "SimulatedAt", "TimeGenerated"):
            row[field] = iso(at)
        row["Payload"].update(measurement=measurement, unit=signal.unit,
                              quality="good", source_time_utc=iso(at),
                              value=LEVELS[measurement] if values is None else values(index))
        row["Payload"].pop("tag_id", None)
        row["Payload"].pop("phase", None)
        row["Context"]["measurement"].update(measurement=measurement, unit=signal.unit)
        row["Context"]["asset"].update(asset_type="pump_driver",
                                      generic_model="generic-centrifugal-pump-vfd")
        result.append(row)
    return result


def analyze(rows, *, minutes=24, **kwargs):
    return analyze_snapshot(SCOPE, rows, watch_id="math-watch", run_id=RUN,
                            baseline_start=START, reference_time=START + timedelta(minutes=minutes),
                            **kwargs)


def selected(result, measurement="vibration_velocity_rms"):
    return next(item for item in result["analyses"]
                if item["measurement"] == measurement and item["coverage"] == "covered")


def test_pack_units_are_source_literal_and_thresholds_are_not_holdout_fitted():
    assert WatchPack() == default_pack()
    assert [(item.measurement, item.unit, item.absolute_floor) for item in PACK.signals] == [
        ("active_power", "kW", 5.0), ("bearing_temperature", "Cel", 1.0),
        ("speed", "rpm", 20.0), ("vibration_velocity_rms", "mm/s", 0.2),
    ]
    for signal in PACK.signals:
        Observation.parse(SCOPE, series(signal.measurement, count=1)[0])
    assert len(PACK.sha256) == 64
    assert "Not fitted to acceptance outcomes" in PACK.identity()["calibration_basis"]


def test_normal_zero_mad_and_small_jitter_never_become_fault_claims():
    for noise in (0, 0.006):
        result = analyze(series(values=lambda i: 1.37 + noise * (-1 if i % 2 else 1)))
        signal = selected(result)
        assert signal["deviation"]["condition"] == "normal"
        assert signal["trend"]["condition"] == "no_material_trend"
        assert result["findings"] == []
        assert signal["deviation"]["baseline"]["change_threshold"] == 0.2
        assert result["IsSynthetic"] is True
        assert result["OperationalUse"] == "prohibited"
        assert result["execution_allowed"] is False


def test_persistent_deviation_and_three_sample_observed_recovery():
    rows = series(values=lambda i: 2.01 if 10 <= i <= 14 else 1.37)
    first = analyze(rows[:15], minutes=14)
    deviation = selected(first)["deviation"]
    assert deviation["episodes"][0]["confirmed_at"] == iso(START + timedelta(minutes=12))
    assert first["findings"][0]["observed_state"] == "active"
    for count in (16, 17):
        result = analyze(rows[:count], minutes=count - 1)
        assert selected(result)["deviation"]["episodes"][0]["recovered_at"] is None
    final = analyze(rows)
    episode = selected(final)["deviation"]["episodes"][0]
    assert episode["recovered_at"] == iso(START + timedelta(minutes=17))
    assert final["findings"][0]["observed_state"] == "recovery_observed"
    assert first["findings"][0]["finding_id"] == final["findings"][0]["finding_id"]
    assert first["revision_id"] != final["revision_id"]


def test_gradual_drift_uses_six_points_robust_slope_and_movement_floor():
    rows = series(values=lambda i: 36.2 + max(0, i - 9) * 0.43,
                  measurement="bearing_temperature")
    early = selected(analyze(rows[:15], minutes=14), "bearing_temperature")["trend"]
    assert early["condition"] == "insufficient_evidence"
    first_window = selected(analyze(rows[:16], minutes=15), "bearing_temperature")
    assert first_window["deviation"]["condition"] == "normal"
    assert first_window["condition"] == "candidate_trend"
    result = analyze(rows)
    trend = selected(result, "bearing_temperature")["trend"]
    assert trend["condition"] == "candidate_trend"
    assert trend["latest_window"]["sample_count"] == 6
    assert trend["latest_window"]["slope_per_second"] == pytest.approx(0.43 / 60)
    assert trend["latest_window"]["movement"] == pytest.approx(3 * 0.43)
    assert result["findings"][0]["classification"] == "numerical_reference_change"


def test_misleading_speed_relationship_never_suppresses_vibration_change():
    rows = series(values=lambda i: 2.01 if i >= 10 else 1.37)
    rows += series("speed")
    rows += series("bearing_temperature")
    rows += series("active_power", values=lambda i: 290 if i >= 10 else 242)
    result = analyze(rows)
    assert len(result["comparisons"]) == 3
    assert {item["reason"] for item in result["comparisons"]} == {"left_only_changed"}
    assert selected(result)["deviation"]["condition"] == "candidate_anomaly"
    assert len(result["findings"]) == 1
    comparison = result["comparisons"][0]
    assert comparison["left"]["unit"] == "mm/s"
    assert comparison["right"]["unit"] == "rpm"
    assert "correlation" not in canonical(result).decode()


@pytest.mark.parametrize("fault", ["bad", "missing", "stale", "no_source_time", "clock_ahead"])
def test_bad_missing_stale_samples_do_not_recover(fault):
    rows = series(values=lambda i: 2.01 if 10 <= i < 15 else 1.37)
    for row in rows[15:]:
        if fault == "bad":
            row["Payload"]["quality"] = "bad"
        elif fault == "missing":
            row["Payload"].update(quality="missing", value=None)
        elif fault == "no_source_time":
            row["Payload"]["source_time_utc"] = None
        else:
            row["Payload"]["source_time_utc"] = iso(
                utc(row["SimulatedAt"]) + timedelta(seconds=10 if fault == "clock_ahead" else -181))
    result = analyze(rows)
    episode = selected(result)["deviation"]["episodes"][0]
    assert episode["observed_state"] == "unknown" and episode["recovered_at"] is None
    assert result["findings"][0]["observed_state"] == "unknown"
    profile = next(item for item in result["profiles"] if item["coverage"] == "covered")
    assert profile["valid_sample_count"] == 15
    assert sum(profile["quality_counts"].values()) == 10


def test_missing_tail_and_internal_gap_are_never_observed_recovery():
    rows = series(values=lambda i: 2.01 if i >= 10 else 1.37)
    result = analyze(rows[:15], minutes=18)
    assert selected(result)["deviation"]["reason"] == "observations_missing_at_reference_time"
    assert result["findings"][0]["observed_state"] == "unknown"
    recovery = series(values=lambda i: 2.01 if 10 <= i < 15 else 1.37)
    # Only two good points after the interruption, insufficient for recovery.
    result = analyze(recovery[:15] + recovery[20:22], minutes=21)
    assert selected(result)["deviation"]["episodes"][0]["recovered_at"] is None
    assert selected(result)["trend"]["condition"] == "insufficient_evidence"


def test_quality_interruption_resets_consecutive_trend_and_recovery_counts():
    rows = series(values=lambda i: 2.01 if 10 <= i < 15 else 1.37)
    rows[16]["Payload"]["quality"] = "bad"
    result = analyze(rows[:19], minutes=18)
    assert selected(result)["deviation"]["episodes"][0]["recovered_at"] is None
    assert selected(result)["trend"]["condition"] == "insufficient_evidence"
    result = analyze(rows[:20], minutes=19)
    assert selected(result)["deviation"]["episodes"][0]["recovered_at"] == iso(
        START + timedelta(minutes=19))


def test_fractional_timestamps_are_ordered_chronologically_not_lexically():
    rows = series()
    extra = deepcopy(rows[3])
    extra["EventId"] = digest("fractional-sample")
    for field in ("ObservedAt", "SimulatedAt", "TimeGenerated"):
        extra[field] = iso(utc(extra[field]) + timedelta(milliseconds=500))
    extra["Payload"]["source_time_utc"] = extra["SimulatedAt"]
    result = analyze(rows + [extra])
    ids = selected(result)["deviation"]["baseline"]["evidence_event_ids"]
    assert ids.index(rows[3]["EventId"]) < ids.index(extra["EventId"])
    assert analyze(list(reversed(rows + [extra]))) == result


def test_nine_samples_and_bad_warmup_do_not_widen_baseline():
    assert selected(analyze(series(count=9), minutes=10))["deviation"]["reason"] == "baseline_not_ready"
    rows = series()
    rows[4]["Payload"]["quality"] = "stale"
    assert selected(analyze(rows))["deviation"]["reason"] == "baseline_not_ready"
    shifted = analyze_snapshot(
        SCOPE, series(), watch_id="math-watch", run_id=RUN,
        baseline_start=START + timedelta(minutes=1),
        reference_time=START + timedelta(minutes=24),
    )
    assert shifted["baseline_start"] == iso(START + timedelta(minutes=1))
    assert shifted["late_before_baseline_count"] == 1
    assert shifted["late_before_baseline_event_keys"] == [Observation.parse(SCOPE, series()[0]).event_key]
    assert selected(shifted)["deviation"]["baseline"]["sample_count"] == 10
    assert len(shifted["evidence_refs"]) == 25


def test_duplicates_reordering_delivery_time_and_exact_evidence_digest():
    rows = series(values=lambda i: 2.01 if i >= 10 else 1.37)
    first = analyze(rows)
    duplicate = deepcopy(rows[3])
    duplicate["TimeGenerated"] = iso(START + timedelta(hours=1))
    reordered = list(reversed(rows)) + [duplicate]
    random.Random(817).shuffle(reordered)
    assert first == analyze(reordered)
    observations = [Observation.parse(SCOPE, row) for row in rows]
    assert first["evidence_sha256"] == digest(
        sorted([[item.event_key, item.source_sha256] for item in observations]))
    assert {ref["event_id"] for ref in first["evidence_refs"]} == {row["EventId"] for row in rows}


def test_late_evidence_revises_episode_not_public_finding_identity():
    rows = series(count=30, values=lambda i: 2.01 if i >= 10 else 1.37)
    earlier = analyze([row for i, row in enumerate(rows) if i != 11], minutes=29)
    revised = analyze(rows, minutes=29)
    assert earlier["findings"][0]["finding_id"] == revised["findings"][0]["finding_id"]
    assert earlier["revision_id"] != revised["revision_id"]
    old = selected(earlier)["deviation"]["episodes"][0]
    new = selected(revised)["deviation"]["episodes"][0]
    assert old["episode_id"] != new["episode_id"]
    assert new["onset_at"] < old["onset_at"]
    assert "removed_findings" in revised["revision_semantics"]


def test_pre_anchor_late_evidence_is_hashed_but_never_changes_numerical_baseline():
    rows = series(values=lambda i: 2.01 if i >= 10 else 1.37)
    before = deepcopy(rows[0])
    before["EventId"] = digest("late-before-anchor")
    before["Payload"]["value"] = 43.6
    for field in ("ObservedAt", "TimeGenerated", "SimulatedAt"):
        before[field] = iso(START - timedelta(minutes=1))
    before["Payload"]["source_time_utc"] = before["SimulatedAt"]
    original = analyze(rows)
    revised = analyze(rows + [before])
    assert revised["analyses"] == original["analyses"]
    assert revised["profiles"] == original["profiles"]
    assert revised["late_before_baseline_count"] == 1
    assert revised["evidence_sha256"] != original["evidence_sha256"]
    assert revised["revision_id"] != original["revision_id"]
    assert revised["findings"][0]["finding_id"] == original["findings"][0]["finding_id"]
    assert revised["late_before_baseline_disposition"] == (
        "retained_as_evidence_excluded_from_numerical_analysis")
    assert analyze([before] + list(reversed(rows))) == revised
    before["ObservedAt"] = iso(START - timedelta(hours=3))
    with pytest.raises(ContractError, match="exceeds_bounded_run"):
        analyze(rows + [before])


def test_conflicting_event_and_signal_timestamp_are_rejected():
    rows = series()
    duplicate = deepcopy(rows[3])
    duplicate["Payload"]["value"] = 14
    with pytest.raises(ContractError, match="conflicting_event"):
        analyze(rows + [duplicate])
    duplicate["EventId"] = digest("other-event")
    with pytest.raises(ContractError, match="conflicting_signal_timestamp"):
        analyze(rows + [duplicate])
    duplicate["Payload"]["value"] = rows[3]["Payload"]["value"]
    result = analyze(rows + [duplicate])
    assert selected(result)["deviation"]["baseline"]["sample_count"] == 10
    assert len(result["evidence_refs"]) == 26


@pytest.mark.parametrize("mutation", ["unit", "profile", "asset", "location", "tag", "measurement"])
def test_unsupported_scope_is_uncovered_never_normal(mutation):
    rows = series()
    for row in rows:
        if mutation == "unit":
            row["Payload"]["unit"] = "m/s"
            row["Context"]["measurement"]["unit"] = "m/s"
        elif mutation == "profile":
            row["Context"]["details_profile"] = "other-profile"
        elif mutation == "asset":
            row["EntityId"] = "other-pump"
        elif mutation == "location":
            row["LocationId"] = "other-site"
        elif mutation == "tag":
            row["Payload"]["tag_id"] = "other-tag"
        else:
            row["Payload"]["measurement"] = "pressure"
            row["Context"]["measurement"]["measurement"] = "pressure"
    result = analyze(rows)
    assert all(item["coverage"] == "uncovered" for item in result["analyses"])
    assert not result["findings"]
    assert all(item["condition"] == "uncovered" for item in result["comparisons"])


def test_exact_alignment_does_not_interpolate_or_compare_cross_asset():
    vibration, speed = series(), series("speed")
    for row in speed:
        row["ObservedAt"] = iso(utc(row["ObservedAt"]) + timedelta(seconds=1))
    result = analyze(vibration + speed, minutes=25)
    pair = result["comparisons"][0]
    assert pair["condition"] == "insufficient_evidence"
    assert "left" not in pair
    for row in speed:
        row["EntityId"] = "another-pump"
    assert analyze(vibration + speed, minutes=25)["comparisons"][0]["condition"] == "uncovered"


def test_scope_finite_precision_and_window_bounds():
    for field, value in (("RunId", "other-run"), ("Surface", "upstream"),
                         ("Domain", "upstream"), ("IsSynthetic", False)):
        rows = series()
        rows[0][field] = value
        with pytest.raises(ContractError, match="scope_invalid"):
            analyze(rows)
    for value in (True, float("nan"), float("inf"), 2 ** 53 + 1):
        rows = series()
        rows[0]["Payload"]["value"] = value
        with pytest.raises(ContractError, match="numeric_precision"):
            analyze(rows)
    with pytest.raises(ContractError, match="row_limit"):
        analyze(series(count=1) * 2001)
    with pytest.raises(ContractError, match="window_invalid"):
        analyze([], minutes=121)
    with pytest.raises(ContractError, match="output_byte_limit"):
        analyze(series(), pack=replace(PACK, maximum_output_bytes=1024))
    with pytest.raises(ContractError, match="outside_fixed_window"):
        analyze(series(), minutes=23)


def test_no_labels_or_extra_context_enter_numerical_output(monkeypatch):
    rows = series()
    for row in rows:
        row["Context"]["scenario_label"] = "SECRET_SIMULATION_CONTROL"
        row["Context"]["configuration_note"] = "NEVER_PROPAGATE_THIS"
    # No parser, filesystem, wall clock, network or orchestration is needed by this API.
    monkeypatch.setattr(Observation, "parse", lambda *args, **kwargs: pytest.fail("source parser called"))
    import builtins
    monkeypatch.setattr(builtins, "open", lambda *args, **kwargs: pytest.fail("filesystem called"))
    result = analyze(rows)
    encoded = canonical(result).decode()
    assert "SECRET_SIMULATION_CONTROL" not in encoded
    assert "NEVER_PROPAGATE_THIS" not in encoded
    assert analyze(rows) == result


def test_empty_snapshot_explicitly_reports_expected_missing_signals():
    result = analyze([])
    assert len(result["profiles"]) == len(PACK.signals)
    assert all(item["readiness"] == "insufficient_evidence" for item in result["profiles"])
    assert all(item["condition"] == "insufficient_evidence" for item in result["analyses"])
    assert not result["findings"]
    assert result["evidence_sha256"] == digest([])


@pytest.mark.parametrize("method", ["profile_signals", "deviation", "robust_trend", "aligned_comparison"])
def test_on_demand_method_recomputes_exact_retained_snapshot(method):
    rows = series(values=lambda i: 2.01 if i >= 10 else 1.37) + series("speed")
    snapshot = analyze(rows)
    check = run_analytical_check(
        SCOPE, rows, watch_id="math-watch", run_id=RUN, baseline_start=START,
        reference_time=START + timedelta(minutes=24), method=method,
        expected_evidence_sha256=snapshot["evidence_sha256"],
    )
    assert check["schema_version"] == "watch-analytical-check-v1"
    assert check["method"] == method
    assert check["snapshot_revision_id"] == snapshot["revision_id"]
    assert check["evidence_refs"] == snapshot["evidence_refs"]
    assert check["execution_allowed"] is False
    if method in ("profile_signals", "aligned_comparison"):
        field = "profiles" if method == "profile_signals" else "comparisons"
        assert check["results"] == snapshot[field]
    else:
        field = "deviation" if method == "deviation" else "trend"
        assert [item["result"] for item in check["results"]] == [
            item[field] for item in snapshot["analyses"]]
    replay = run_analytical_check(
        SCOPE, list(reversed(rows)), watch_id="math-watch", run_id=RUN, baseline_start=START,
        reference_time=START + timedelta(minutes=24), method=method,
        expected_evidence_sha256=snapshot["evidence_sha256"],
    )
    assert replay == check
    changed = deepcopy(rows)
    changed[12]["Payload"]["value"] = 3.18
    with pytest.raises(ContractError, match="retained_evidence_hash_mismatch"):
        run_analytical_check(
            SCOPE, changed, watch_id="math-watch", run_id=RUN, baseline_start=START,
            reference_time=START + timedelta(minutes=24), method=method,
            expected_evidence_sha256=snapshot["evidence_sha256"],
        )


def test_named_check_rejects_arbitrary_methods_and_invalid_expected_hashes():
    kwargs = dict(watch_id="math-watch", run_id=RUN, baseline_start=START,
                  reference_time=START + timedelta(minutes=24))
    with pytest.raises(ContractError, match="method_unsupported"):
        run_analytical_check(SCOPE, [], method="run_anything", **kwargs)
    with pytest.raises(ContractError, match="expected_evidence_hash_invalid"):
        run_analytical_check(SCOPE, [], method="deviation", expected_evidence_sha256="bad", **kwargs)
