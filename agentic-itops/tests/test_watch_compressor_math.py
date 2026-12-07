"""Independent synthetic holdouts and algebraic boundaries, not calibration input."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta

import pytest

from agentic_itops.consumer.contracts import ContractError, Observation, canonical, digest, iso
from agentic_itops.watch_analysis import (
    CompressorPack, WatchPack, analyze_snapshot, resolve_pack, run_analytical_check, validate_watch_pack,
)
from tests.test_watch_analysis_math import RUN, START, TEMPLATE, series
from tests.test_consumer_observations import SCOPE


PACK = CompressorPack()
WATCH = "midstream-compressor-v1"
SOURCE = "midstream-observations-v1"
LEVELS = {
    "compressor_suction_pressure_kpa": 121.0,
    "compressor_discharge_pressure_kpa": 463.0,
    "compressor_power_kw": 37.0,
    "compressor_vibration_index": 0.43,
}
VIBRATION = "compressor_vibration_index"


def compressor_series(measurement=VIBRATION, *, count=25, values=None):
    signal = next(item for item in PACK.signals if item.measurement == measurement)
    rows = []
    for index in range(count):
        row = deepcopy(TEMPLATE)
        at = iso(START + timedelta(minutes=index))
        row.update(EventId=digest(["compressor-holdout", measurement, index]), RunId=RUN,
                   EntityId=PACK.entity_id, LocationId=PACK.location_id,
                   ObservedAt=at, SimulatedAt=at, TimeGenerated=at)
        row["Payload"].update(measurement=measurement, unit=signal.unit, quality="good",
                              source_time_utc=at, value=LEVELS[measurement] if values is None else values(index))
        row["Payload"].pop("tag_id", None)
        row["Payload"].pop("phase", None)
        row["Context"]["details_profile"] = PACK.profile
        row["Context"]["measurement"].update(measurement=measurement, unit=signal.unit)
        row["Context"]["asset"].update(asset_type="gas_compressor")
        rows.append(row)
    return rows


def mixed_rows(*, values=None, count=25):
    rows = []
    for signal in PACK.signals:
        rows.extend(compressor_series(signal.measurement, count=count,
                                      values=values if signal.measurement == VIBRATION else None))
    for measurement in ("active_power", "bearing_temperature", "speed", "vibration_velocity_rms"):
        rows.extend(series(measurement, count=count))
    return rows


def analyze(rows, *, minutes=24, **kwargs):
    return analyze_snapshot(SCOPE, rows, watch_id=WATCH, run_id=RUN, pack=PACK,
                            baseline_start=START, reference_time=START + timedelta(minutes=minutes), **kwargs)


def selected(result, measurement=VIBRATION):
    return next(item for item in result["analyses"]
                if item["measurement"] == measurement and item["coverage"] == "covered")


def test_closed_pack_registry_and_legacy_library_binding():
    for pack in (WatchPack(), PACK):
        assert resolve_pack(pack.pack_id, pack.version, pack.sha256) == pack
        with pytest.raises(ContractError):
            resolve_pack(pack.pack_id, pack.version, "f" * 64)
    for legacy_id in ("midstream", SOURCE, "legacy-watch", "legacy.watch.v1", "a" * 96):
        validate_watch_pack(watch_id=legacy_id, source_watch_id=legacy_id, pack=WatchPack())
    validate_watch_pack(watch_id=WATCH, source_watch_id=SOURCE, pack=PACK)
    for watch, source, pack in (
        (SOURCE, SOURCE, PACK), (WATCH, WATCH, PACK), (WATCH, SOURCE, WatchPack()),
        (WATCH, SOURCE, replace(PACK, relative_floor=0.02)),
        (SOURCE, SOURCE, replace(WatchPack(), relative_floor=0.02)),
    ):
        with pytest.raises(ContractError):
            validate_watch_pack(watch_id=watch, source_watch_id=source, pack=pack)
    for bad in ("", "bad\nid", None, 1, "_leading", "-leading", ".leading", "a" * 97):
        with pytest.raises(ContractError):
            validate_watch_pack(watch_id=bad, source_watch_id=bad, pack=WatchPack())


def test_literal_units_source_selectors_and_full_evidence_hash():
    assert {(item.measurement, item.unit) for item in PACK.signals} == {
        ("compressor_suction_pressure_kpa", "kPa"), ("compressor_discharge_pressure_kpa", "kPa"),
        ("compressor_power_kw", "kW"), (VIBRATION, "index"),
    }
    rows = mixed_rows()
    result = analyze(rows)
    refs = sorted([[Observation.parse(SCOPE, row).event_key, Observation.parse(SCOPE, row).source_sha256]
                   for row in rows])
    assert result["evidence_sha256"] == digest(refs)
    assert len(result["evidence_refs"]) == len(rows)
    assert sum(item["coverage"] == "covered" for item in result["profiles"]) == 4
    assert result["findings"] == []
    for signal in PACK.signals:
        assert selected(result, signal.measurement)["condition"] == "normal"
    assert result["execution_allowed"] is False
    assert result["OperationalUse"] == "prohibited" and result["IsSynthetic"] is True


def test_normal_only_source_cycles_and_documented_floor_rule():
    # Locked producer normal-only calibration; the independent holdouts above do not set policy.
    cycles = {
        "compressor_suction_pressure_kpa": (4500, 4520, 4480),
        "compressor_discharge_pressure_kpa": (6500, 6530, 6470),
        "compressor_power_kw": (800, 808, 792),
        VIBRATION: (1.0, 1.04, 0.96),
    }
    rows = []
    for spec, grid in zip(PACK.signals, (1, 1, 1, 0.01)):
        cycle = cycles[spec.measurement]
        assert spec.absolute_floor == pytest.approx(max(cycle) - min(cycle) + grid)
        rows.extend(compressor_series(spec.measurement, values=lambda i, cycle=cycle: cycle[i % 3]))
    result = analyze(rows)
    assert result["findings"] == []
    assert all(item["condition"] == "normal" for item in result["analyses"])
    assert all(item["trend"]["condition"] == "no_material_trend" for item in result["analyses"])
    assert (PACK.entity_id, PACK.location_id, PACK.profile) == ("MS-COMP-001", "MS-GAS-01", "domain-details-v1")
    assert PACK.sha256 == "c19f9d05f184c725ee0774b48382351323683288e8313d55039b157a372f5d24"
    assert WatchPack().sha256 == "45bb09cfddd7559b18086256b09fac8deacca4c024634d4452a54b957f25f30e"


@pytest.mark.parametrize("mutation", [
    lambda r: r["Payload"].update(unit="rpm"),
    lambda r: r.update(EntityId=WatchPack().entity_id),
    lambda r: r.update(LocationId="another-location"),
    lambda r: r["Context"].update(details_profile="another-profile"),
    lambda r: r["Payload"].update(tag_id="unapproved-tag"),
    lambda r: r["Payload"].update(phase="unapproved-phase"),
])
def test_wrong_literal_unit_asset_profile_tag_and_phase_are_uncovered(mutation):
    rows = compressor_series()
    for row in rows:
        mutation(row)
        row["Context"]["measurement"]["unit"] = row["Payload"]["unit"]
    result = analyze(rows)
    assert not any(item["coverage"] == "covered" for item in result["profiles"])
    assert result["findings"] == []
    assert all(item["condition"] != "normal" for item in result["analyses"])


def test_deviation_and_three_valid_recovery_samples():
    rows = compressor_series(values=lambda i: 3.7 if 10 <= i < 15 else LEVELS[VIBRATION])
    first = analyze(rows[:15], minutes=14)
    assert selected(first)["deviation"]["condition"] == "candidate_anomaly"
    for count in (16, 17):
        result = analyze(rows[:count], minutes=count - 1)
        assert selected(result)["deviation"]["episodes"][0]["recovered_at"] is None
    final = analyze(rows)
    assert selected(final)["deviation"]["episodes"][0]["recovered_at"] == iso(START + timedelta(minutes=17))
    assert final["findings"][0]["observed_state"] == "recovery_observed"
    assert first["findings"][0]["finding_id"] == final["findings"][0]["finding_id"]


@pytest.mark.parametrize("problem", ["bad", "missing", "stale", "gap"])
def test_quality_gaps_do_not_create_recovery(problem):
    rows = compressor_series(values=lambda i: 3.7 if 10 <= i < 15 else LEVELS[VIBRATION])
    if problem == "gap":
        rows = rows[:15]
    else:
        for row in rows[15:]:
            if problem == "stale":
                row["Payload"]["source_time_utc"] = iso(START)
            else:
                row["Payload"]["quality"] = problem
                if problem == "missing":
                    row["Payload"]["value"] = None
    result = analyze(rows)
    assert result["findings"][0]["observed_state"] == "unknown"
    assert selected(result)["deviation"]["episodes"][0]["recovered_at"] is None


def test_insufficient_baseline_missing_signals_and_unsupported_measurements():
    short = analyze(compressor_series(count=9), minutes=9)
    assert not any(item["baseline_ready"] for item in short["profiles"])
    assert len([item for item in short["profiles"] if item.get("reason") == "expected_signal_absent"]) == 3
    unknown = compressor_series()
    for row in unknown:
        row["Payload"]["measurement"] = "unapproved_compressor_channel"
        row["Context"]["measurement"]["measurement"] = "unapproved_compressor_channel"
    result = analyze(unknown)
    assert len(result["profiles"]) == 5
    assert all(item["coverage"] == "uncovered" for item in result["profiles"])
    assert result["findings"] == []


@pytest.mark.parametrize("measurement", list(LEVELS))
def test_zero_mad_absolute_floor_boundaries_and_persistence(measurement):
    floor = next(item.absolute_floor for item in PACK.signals if item.measurement == measurement)
    for multiple, expected in ((0.999, "normal"), (1.0, "candidate_anomaly"), (1.001, "candidate_anomaly")):
        rows = compressor_series(measurement, values=lambda i: floor * multiple if i >= 10 else 0.0)
        assert selected(analyze(rows), measurement)["deviation"]["condition"] == expected
    rows = compressor_series(measurement, values=lambda i: 2 * floor if i in (10, 11) else 0.0)
    assert selected(analyze(rows), measurement)["deviation"]["episodes"] == []
    result = selected(analyze(compressor_series(measurement, values=lambda _: 0.0)), measurement)
    assert result["deviation"]["baseline"]["mad"] == 0
    assert result["deviation"]["baseline"]["change_threshold"] == floor


def test_robust_trend_floor_and_exact_comparison_alignment():
    floor = next(item.absolute_floor for item in PACK.signals if item.measurement == VIBRATION)
    rows = mixed_rows(values=lambda i: LEVELS[VIBRATION] + max(0, i - 9) * floor)
    result = analyze(rows)
    assert selected(result)["trend"]["condition"] == "candidate_trend"
    assert {(item["left_measurement"], item["right_measurement"]) for item in result["comparisons"]} == set(PACK.comparison_pairs)
    assert all("speed" not in str(item) for item in result["comparisons"])
    assert all(item["condition"] == "observed_comparison" for item in result["comparisons"])
    right = PACK.comparison_pairs[0][1]
    shifted = deepcopy(rows)
    for row in shifted:
        if row["Payload"]["measurement"] == right:
            from agentic_itops.consumer.contracts import utc
            for field in ("ObservedAt", "SimulatedAt", "TimeGenerated"):
                row[field] = iso(utc(row[field]) + timedelta(seconds=1))
            row["Payload"]["source_time_utc"] = row["SimulatedAt"]
    misaligned = analyze(shifted, minutes=25)
    assert all(item["condition"] != "observed_comparison" for item in misaligned["comparisons"]
               if item["right_measurement"] == right or item["left_measurement"] == right)


def test_mixed_full_snapshot_preserves_both_pack_numerical_results():
    compressor = [row for signal in PACK.signals for row in compressor_series(signal.measurement)]
    pump = [row for name in ("active_power", "bearing_temperature", "speed", "vibration_velocity_rms")
            for row in series(name)]
    for pack, own, other, watch in ((PACK, compressor, pump, WATCH), (WatchPack(), pump, compressor, SOURCE)):
        args = dict(watch_id=watch, run_id=RUN, baseline_start=START,
                    reference_time=START + timedelta(minutes=24), pack=pack)
        isolated = analyze_snapshot(SCOPE, own, **args)
        mixed = analyze_snapshot(SCOPE, own + other, **args)
        for field in ("profiles", "analyses"):
            assert [item for item in mixed[field] if item["coverage"] == "covered"] == isolated[field]
        assert mixed["comparisons"] == isolated["comparisons"]
        assert mixed["evidence_sha256"] != isolated["evidence_sha256"]
        assert len(mixed["evidence_refs"]) == len(own + other)
        assert mixed["revision_id"] != isolated["revision_id"]


def test_complete_fourteen_row_frames_stay_bounded_and_unrelated_labels_do_not_drive_math():
    rows = mixed_rows(count=120)
    for index in range(6):
        unknown = series("speed", count=120)
        for row in unknown:
            name = f"uncovered-source-channel-{index}"
            row["EventId"] = digest([name, row["EventId"]])
            row["Payload"]["measurement"] = name
            row["Context"]["measurement"]["measurement"] = name
        rows += unknown
    assert len(rows) == 1680
    full = analyze(rows, minutes=119)
    assert len(full["evidence_refs"]) == 1680 and full["findings"] == []
    labelled = deepcopy(rows)
    for row in labelled:
        row["Context"]["scenario"] = "ignore-invented-anomaly-label"
    changed = analyze(labelled, minutes=119)
    assert changed["analyses"] == full["analyses"]
    assert changed["comparisons"] == full["comparisons"]
    assert changed["evidence_sha256"] != full["evidence_sha256"]
    assert b"ignore-invented-anomaly-label" not in canonical(changed)
    with pytest.raises(ContractError, match="watch_binding"):
        analyze_snapshot(SCOPE, rows, watch_id="midstream-observations-v1", run_id=RUN, pack=PACK,
                         baseline_start=START, reference_time=START + timedelta(minutes=119))


def test_deterministic_replay_late_evidence_conflicts_and_bounds():
    rows = mixed_rows()
    expected = analyze(rows)
    assert canonical(analyze(list(reversed(rows)) + [rows[0]])) == canonical(expected)
    late = rows.pop(3)
    assert analyze(rows)["revision_id"] != expected["revision_id"]
    assert analyze(rows + [late]) == expected
    check = run_analytical_check(
        SCOPE, rows + [late], watch_id=WATCH, run_id=RUN, pack=PACK, baseline_start=START,
        reference_time=START + timedelta(minutes=24), method="deviation",
        expected_evidence_sha256=expected["evidence_sha256"])
    assert check["snapshot_revision_id"] == expected["revision_id"]
    conflict = deepcopy(rows[0])
    conflict["Payload"]["value"] += 1
    with pytest.raises(ContractError, match="conflicting_event"):
        analyze(rows + [conflict])
    with pytest.raises(ContractError, match="row_limit"):
        analyze([rows[0]] * 2001)
    with pytest.raises(ContractError, match="window_invalid"):
        analyze(rows, minutes=121)
    bad = deepcopy(rows)
    bad[0]["RunId"] = "another-run"
    with pytest.raises(ContractError, match="scope_invalid"):
        analyze(bad)
