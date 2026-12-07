"""Deterministic numerical projection of already accepted M1 observations."""
from collections import Counter
from datetime import datetime, timedelta
import math
from statistics import median
from typing import Literal

from ..consumer.contracts import (
    COLUMNS, ContractError, Observation, ProducerScope, canonical, digest, iso, utc,
)
from ..consumer.detectors import analyze_series, series_key
from .pack import ApprovedWatchPack, CompressorPack, WatchPack, default_pack, resolve_pack


SAFETY = {"IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False}
METHODS = ("profile_signals", "deviation", "robust_trend", "aligned_comparison")
AnalyticalMethod = Literal["profile_signals", "deviation", "robust_trend", "aligned_comparison"]


def _text(value):
    return (isinstance(value, str) and 0 < len(value.encode("utf-8")) <= 256
            and all(ord(char) >= 32 for char in value))


def _observations(producer, rows, run_id, start, reference, pack):
    if type(rows) is not list or len(rows) > pack.maximum_rows:
        raise ContractError("watch_analysis_row_limit")
    unique, references = {}, {}
    total_bytes = 0
    for raw in rows:
        if type(raw) is not dict or set(raw) != set(COLUMNS):
            raise ContractError("watch_analysis_row_contract")
        row = dict(raw)
        if (row["RunId"] != run_id or row["Domain"] != "midstream"
                or row["Surface"] != "midstream" or row["RecordType"] != "telemetry"
                or row["Portal"] != "monitoring" or row["IsSynthetic"] is not True
                or row["OperationalUse"] != "prohibited"):
            raise ContractError("watch_analysis_scope_invalid")
        for name in ("EventId", "RunId", "EntityId", "LocationId", "SchemaVersion"):
            if not _text(row[name]):
                raise ContractError("watch_analysis_identity_invalid")
        for name in ("ObservedAt", "SimulatedAt", "TimeGenerated"):
            row[name] = iso(row[name])
        observed = utc(row["ObservedAt"])
        if observed > reference:
            raise ContractError("watch_analysis_evidence_outside_fixed_window")
        if (reference - observed).total_seconds() > 7200:
            raise ContractError("watch_analysis_evidence_exceeds_bounded_run")
        if type(row["Payload"]) is not dict or type(row["Context"]) is not dict:
            raise ContractError("watch_analysis_row_contract")
        payload = dict(row["Payload"])
        for name in ("measurement", "unit", "quality"):
            if not _text(payload.get(name)):
                raise ContractError("watch_analysis_signal_invalid")
        for name in ("tag_id", "phase"):
            if payload.get(name) is not None and not _text(payload[name]):
                raise ContractError("watch_analysis_signal_invalid")
        value = payload.get("value")
        if value is not None and (type(value) not in (int, float)
                                  or not math.isfinite(value) or abs(value) > 2 ** 53):
            raise ContractError("watch_analysis_numeric_precision")
        if payload.get("source_time_utc") is not None:
            payload["source_time_utc"] = iso(payload["source_time_utc"])
        row["Payload"] = payload
        profile = row["Context"].get("details_profile")
        if profile is not None and not _text(profile):
            raise ContractError("watch_analysis_profile_invalid")
        context_measurement = row["Context"].get("measurement")
        if isinstance(context_measurement, dict) and any(
            context_measurement.get(name) != payload[name] for name in ("measurement", "unit")
        ):
            raise ContractError("watch_analysis_context_unit_conflict")
        document = canonical(row)
        total_bytes += len(document)
        if total_bytes > 8_000_000 or len(document) > 100_000:
            raise ContractError("watch_analysis_input_byte_limit")
        accepted = Observation(producer, document)
        key, sha = accepted.event_key, accepted.source_sha256
        if key in references and references[key]["source_sha256"] != sha:
            raise ContractError("watch_analysis_conflicting_event")
        references[key] = {"event_key": key, "event_id": row["EventId"], "source_sha256": sha}
        # Do not feed arbitrary source Context or configuration into analytical methods.
        row["Context"] = {"details_profile": profile}
        row["Payload"] = {name: payload.get(name) for name in (
            "measurement", "unit", "value", "quality", "source_time_utc", "tag_id", "phase",
        )}
        row["TimeGenerated"] = row["ObservedAt"]
        unique[key] = Observation(producer, canonical(row))
    return sorted(unique.values(), key=lambda item: (utc(item.row["ObservedAt"]), item.row["EventId"])), [
        references[key] for key in sorted(references)
    ]


def _problem(observation, policy):
    row, payload = observation.row, observation.row["Payload"]
    if payload["quality"] not in policy.allowed_quality:
        return "source_quality_not_accepted"
    if payload["value"] is None:
        return "value_unavailable"
    age = observation.source_age_seconds
    if age is None:
        return "source_time_unknown"
    if age > policy.maximum_source_age_seconds:
        return "source_stale"
    if age < -policy.maximum_future_skew_seconds:
        return "source_clock_ahead"
    return None


def _distinct_points(group):
    points = {}
    for observation in group:
        at = observation.row["ObservedAt"]
        previous = points.get(at)
        if previous is not None:
            def sample(item):
                return {key: value for key, value in item.row.items()
                        if key not in ("EventId", "TimeGenerated")}
            if digest(sample(previous)) != digest(sample(observation)):
                raise ContractError("watch_analysis_conflicting_signal_timestamp")
        else:
            points[at] = observation
    return list(points.values())


def _identity(group):
    row = group[0].row
    return {
        "series_key": series_key(group[0]), "entity_id": row["EntityId"],
        "location_id": row["LocationId"], "profile": row["Context"].get("details_profile"),
        "measurement": row["Payload"]["measurement"], "unit": row["Payload"]["unit"],
        "tag_id": row["Payload"].get("tag_id"), "phase": row["Payload"].get("phase"),
    }


def _movement(points):
    times = [utc(item.row["ObservedAt"]) for item in points]
    values = [item.row["Payload"]["value"] for item in points]
    slope = median(
        (values[j] - values[i]) / (times[j] - times[i]).total_seconds()
        for i in range(len(points)) for j in range(i + 1, len(points))
    )
    movement = median(values[-3:]) - median(values[:3])
    return {
        "slope_per_second": slope, "movement": movement,
        "movement_semantics": "median_last_three_minus_median_first_three_in_literal_unit",
        "start_at": iso(times[0]), "end_at": iso(times[-1]),
        "sample_count": len(points),
        "evidence_event_ids": [item.row["EventId"] for item in points],
    }


def _trend(points, policy, start, reference, baseline_ready):
    result = {"method": "robust_trend", "condition": "insufficient_evidence",
              "reason": "baseline_not_ready", "episodes": [], "absolute_floor": policy.minimum_absolute_change}
    if not baseline_ready:
        return result
    result["reason"] = "six_consecutive_valid_post_baseline_samples_required"
    window, active, recovery = [], None, []
    previous = None
    for item in points:
        at = utc(item.row["ObservedAt"])
        if at < start + timedelta(seconds=policy.baseline_seconds):
            continue
        gap = previous is not None and (at - previous).total_seconds() > policy.maximum_gap_seconds
        previous = at
        problem = _problem(item, policy)
        if gap or problem:
            window, recovery = [], []
            if active:
                active["observed_state"] = "unknown"
            result.update(condition="insufficient_evidence", reason=problem or "observation_gap")
        if problem:
            continue
        window = (window + [item])[-6:]
        if len(window) < 6:
            result.update(condition="insufficient_evidence",
                          reason="six_consecutive_valid_post_baseline_samples_required")
            continue
        facts = _movement(window)
        result["latest_window"] = facts
        drift = (abs(facts["movement"]) >= policy.minimum_absolute_change
                 and facts["slope_per_second"] * facts["movement"] > 0)
        if drift:
            recovery = []
            if active is None:
                active = {
                    "episode_id": digest(["trend", series_key(item), policy.sha256,
                                          facts["evidence_event_ids"][0]]),
                    "onset_at": facts["start_at"], "confirmed_at": facts["end_at"],
                    "recovered_at": None, "observed_state": "active",
                    "evidence_event_ids": list(facts["evidence_event_ids"]),
                }
                result["episodes"].append(active)
            else:
                active["observed_state"] = "active"
                active["evidence_event_ids"].append(item.row["EventId"])
            result.update(condition="candidate_trend", reason="robust_slope_and_absolute_movement")
        elif active:
            recovery.append(item.row["EventId"])
            active["evidence_event_ids"].append(item.row["EventId"])
            result.update(condition="insufficient_evidence", reason="trend_recovery_not_yet_supported")
            if len(recovery) >= policy.recovery_samples:
                active.update(observed_state="recovery_observed", recovered_at=iso(at))
                active["recovery_evidence_event_ids"] = list(recovery)
                active, recovery = None, []
                result.update(condition="no_material_trend", reason="three_valid_nontrend_windows")
        else:
            result.update(condition="no_material_trend", reason="movement_floor_not_met")
    if not points or (reference - utc(points[-1].row["ObservedAt"])).total_seconds() > policy.maximum_gap_seconds:
        result.update(condition="insufficient_evidence", reason="observations_missing_at_reference_time")
        if active:
            active["observed_state"] = "unknown"
    return result


def _profile(points, identity, policy, deviation, start, reference):
    times = [utc(item.row["ObservedAt"]) for item in points]
    gaps = [(right - left).total_seconds() for left, right in zip(times, times[1:])]
    cadence = median(gaps) if gaps else None
    problems = Counter(_problem(item, policy) for item in points)
    expected = int((reference - start).total_seconds() // cadence) + 1 if cadence else None
    return {
        **identity, "method": "profile_signals", "sample_count": len(points),
        "valid_sample_count": problems.pop(None, 0), "quality_counts": dict(sorted(problems.items())),
        "observed_median_cadence_seconds": cadence, "expected_samples_estimate": expected,
        "missing_samples_estimate": max(0, expected - len(points)) if expected is not None else None,
        "missingness_semantics": "estimate_from_observed_cadence_not_declared_schedule",
        "gap_count": sum(gap > policy.maximum_gap_seconds for gap in gaps),
        "latest_age_seconds": (reference - times[-1]).total_seconds(),
        "baseline_ready": "baseline" in deviation,
        "readiness": "ready" if "baseline" in deviation else "insufficient_evidence",
        "coverage": "covered",
    }


def _comparisons(analyses, groups, policies, start, reference, pack):
    result = []
    pairs = pack.comparison_pairs if type(pack) is CompressorPack else (
        ("vibration_velocity_rms", "speed"),
        ("vibration_velocity_rms", "bearing_temperature"), ("active_power", "speed"),
    )
    for left_name, right_name in pairs:
        lefts = [item for item in analyses if item["measurement"] == left_name
                 and item["coverage"] == "covered"]
        rights = [item for item in analyses if item["measurement"] == right_name
                  and item["coverage"] == "covered"]
        matched = False
        for left in lefts:
            for right in rights:
                if any(left[name] != right[name] for name in
                       ("entity_id", "location_id", "profile", "tag_id", "phase")):
                    continue
                matched = True
                comparison = {
                    "method": "aligned_comparison", "left_series_key": left["series_key"],
                    "right_series_key": right["series_key"], "left_measurement": left_name,
                    "right_measurement": right_name, "condition": "insufficient_evidence",
                    "reason": "six_consecutive_valid_exact_aligned_samples_required",
                    "semantics": "co_observation_not_causation_no_cross_unit_subtraction",
                }
                result.append(comparison)
                if not all("baseline" in item["deviation"] for item in (left, right)):
                    comparison["reason"] = "baseline_not_ready"
                    continue
                left_points = {item.row["ObservedAt"]: item for item in groups[left["series_key"]]}
                right_points = {item.row["ObservedAt"]: item for item in groups[right["series_key"]]}
                pairs = []
                previous = None
                for stamp in sorted(set(left_points) | set(right_points), key=utc):
                    at = utc(stamp)
                    if at < start + timedelta(seconds=600):
                        continue
                    one, two = left_points.get(stamp), right_points.get(stamp)
                    if (one is None or two is None or _problem(one, policies[left["series_key"]])
                            or _problem(two, policies[right["series_key"]])):
                        pairs, previous = [], None
                        continue
                    if previous is not None and (at - previous).total_seconds() > 90:
                        pairs = []
                    previous = at
                    pairs = (pairs + [(one, two)])[-6:]
                if len(pairs) < 6 or (reference - utc(pairs[-1][0].row["ObservedAt"])).total_seconds() > 90:
                    continue
                facts = {}
                changed = []
                for side, analysis, index in (("left", left, 0), ("right", right, 1)):
                    points = [pair[index] for pair in pairs]
                    baseline = analysis["deviation"]["baseline"]
                    current = median(item.row["Payload"]["value"] for item in points[-3:])
                    departure = current - baseline["median"]
                    facts[side] = {
                        **_movement(points), "unit": analysis["unit"], "recent_median": current,
                        "baseline_median": baseline["median"], "reference_change": departure,
                        "reference_threshold": baseline["change_threshold"],
                    }
                    changed.append(abs(departure) >= baseline["change_threshold"])
                relationship = ("both_changed" if all(changed) else "left_only_changed" if changed[0]
                                else "right_only_changed" if changed[1] else "neither_materially_changed")
                comparison.update(condition="observed_comparison", reason=relationship, **facts)
        if not matched:
            result.append({"method": "aligned_comparison", "left_measurement": left_name,
                           "right_measurement": right_name, "condition": "uncovered",
                           "reason": "matching_exact_signal_pair_absent"})
    return result


def analyze_snapshot(
    producer: ProducerScope, rows: list[dict], *, watch_id: str, run_id: str,
    baseline_start: datetime, reference_time: datetime, pack: ApprovedWatchPack | None = None,
) -> dict:
    """Analyze accepted rows without reading files, SQL, network, clocks or models.

    Event/source hashes cover the complete accepted evidence; numerical methods
    receive only whitelisted identity, timing, quality and measurement fields.
    Pre-anchor rows remain hashed evidence with an explicit numerical exclusion.
    Future rows and evidence older than the bounded run are rejected.
    Public finding identity excludes onset and evidence; revisions supersede prior
    analyses even if late evidence changes or removes the earlier signal episode.
    """
    pack = default_pack() if pack is None else pack
    if not isinstance(pack, WatchPack) or not isinstance(producer, ProducerScope):
        raise ContractError("watch_analysis_dependency_invalid")
    if isinstance(pack, CompressorPack):
        if type(pack) is not CompressorPack or pack != resolve_pack(pack.pack_id, pack.version, pack.sha256):
            raise ContractError("watch_pack_not_approved")
        if watch_id != "midstream-compressor-v1":
            raise ContractError("watch_pack_watch_binding_invalid")
    if not _text(watch_id) or not _text(run_id):
        raise ContractError("watch_analysis_identity_invalid")
    start, reference = utc(baseline_start), utc(reference_time)
    if not 0 < (reference - start).total_seconds() <= 7200:
        raise ContractError("watch_analysis_window_invalid")
    observations, refs = _observations(producer, rows, run_id, start, reference, pack)
    before_baseline = sorted(item.event_key for item in observations
                             if utc(item.row["ObservedAt"]) < start)
    groups = {}
    for item in observations:
        if utc(item.row["ObservedAt"]) < start:
            continue
        groups.setdefault(series_key(item), []).append(item)
    groups = {key: _distinct_points(value) for key, value in sorted(groups.items())}
    profiles, analyses, policies = [], [], {}
    for key, points in groups.items():
        identity = _identity(points)
        signal = next((item for item in pack.signals
                       if item.measurement == identity["measurement"] and item.unit == identity["unit"]), None)
        supported = (signal is not None and identity["entity_id"] == pack.entity_id
                     and identity["location_id"] == pack.location_id and identity["profile"] == pack.profile
                     and identity["tag_id"] is None and identity["phase"] is None)
        if not supported:
            item = {**identity, "coverage": "uncovered", "condition": "uncovered",
                    "reason": "unsupported_exact_signal_unit_asset_or_profile"}
            analyses.append({**item, "deviation": {"condition": "uncovered", "episodes": []},
                             "trend": {"condition": "uncovered", "episodes": []}})
            profiles.append({**item, "method": "profile_signals", "sample_count": len(points),
                             "baseline_ready": False, "readiness": "uncovered"})
            continue
        policy = pack.policy(signal)
        policies[key] = policy
        deviation = analyze_series(points, policy, baseline_start=start, reference_time=reference)
        trend = _trend(points, policy, start, reference, "baseline" in deviation)
        condition = ("candidate_trend" if trend["condition"] == "candidate_trend"
                     and deviation["condition"] == "normal" else deviation["condition"])
        analyses.append({**identity, "coverage": "covered", "condition": condition,
                         "deviation": deviation, "trend": trend})
        profiles.append(_profile(points, identity, policy, deviation, start, reference))
    for signal in pack.signals:
        if any(item["coverage"] == "covered" and item["measurement"] == signal.measurement for item in analyses):
            continue
        identity = {
            "series_key": digest([producer.key, run_id, pack.sha256, signal.measurement, "absent"]),
            "entity_id": pack.entity_id, "location_id": pack.location_id, "profile": pack.profile,
            "measurement": signal.measurement, "unit": signal.unit, "tag_id": None, "phase": None,
        }
        analyses.append({**identity, "coverage": "uncovered", "condition": "insufficient_evidence",
                         "reason": "expected_signal_absent",
                         "deviation": {"condition": "insufficient_evidence", "episodes": []},
                         "trend": {"condition": "insufficient_evidence", "episodes": []}})
        profiles.append({**identity, "coverage": "uncovered", "sample_count": 0,
                         "method": "profile_signals", "baseline_ready": False,
                         "readiness": "insufficient_evidence", "reason": "expected_signal_absent"})
    profiles.sort(key=lambda item: item["series_key"])
    analyses.sort(key=lambda item: item["series_key"])
    comparisons = _comparisons(analyses, groups, policies, start, reference, pack)
    evidence_hash = digest(sorted([[item["event_key"], item["source_sha256"]] for item in refs]))
    revision_id = digest(["watch-analysis-v1", producer.key, watch_id, run_id, pack.sha256,
                          iso(start), iso(reference), evidence_hash])
    by_asset = {}
    for item in analyses:
        episodes = [{"method": method, **episode}
                    for method in ("deviation", "trend") for episode in item[method]["episodes"]]
        if episodes:
            key = (item["entity_id"], item["location_id"], item["profile"])
            by_asset.setdefault(key, []).append({
                "series_key": item["series_key"], "measurement": item["measurement"],
                "unit": item["unit"], "episodes": episodes,
                "deviation_condition": item["deviation"]["condition"],
                "trend_condition": item["trend"]["condition"],
            })
    findings = []
    for (entity, location, profile), signals in sorted(by_asset.items()):
        states = [episode["observed_state"] for item in signals for episode in item["episodes"]]
        state = ("unknown" if "unknown" in states else "active" if "active" in states
                 else "recovery_observed")
        finding_id = digest([watch_id, producer.key, run_id, pack.sha256, entity, location, profile])
        findings.append({
            "finding_id": finding_id, "revision_id": revision_id, "entity_id": entity,
            "location_id": location, "profile": profile, "observed_state": state,
            "classification": "numerical_reference_change", "signals": signals,
            "supersession_key": finding_id,
            "revision_semantics": "replace_previous_revision_for_this_finding_not_a_new_onset_identity",
            **SAFETY,
        })
    result = {
        "schema_version": "watch-analysis-v1", "producer_key": producer.key, "watch_id": watch_id,
        "run_id": run_id, "baseline_start": iso(start), "reference_time": iso(reference),
        "pack": {**pack.identity(), "sha256": pack.sha256}, "evidence_sha256": evidence_hash,
        "evidence_refs": refs, "revision_id": revision_id, "profiles": profiles, "analyses": analyses,
        "comparisons": comparisons, "findings": findings, "methods": list(METHODS),
        "late_before_baseline_count": len(before_baseline),
        "late_before_baseline_event_keys": before_baseline,
        "late_before_baseline_disposition": "retained_as_evidence_excluded_from_numerical_analysis",
        "revision_semantics": "complete_snapshot_supersedes_prior_watch_run_pack_revision_including_removed_findings",
        **SAFETY,
    }
    if len(canonical(result)) > pack.maximum_output_bytes:
        raise ContractError("watch_analysis_output_byte_limit")
    return result


def run_analytical_check(
    producer: ProducerScope, rows: list[dict], *, watch_id: str, run_id: str,
    baseline_start: datetime, reference_time: datetime, method: AnalyticalMethod,
    pack: ApprovedWatchPack | None = None, expected_evidence_sha256: str | None = None,
) -> dict:
    """Recompute a named method from retained immutable evidence, not cached results.

    The caller supplies the retained snapshot's anchor, cutoff, pack and rows.
    Providing its evidence digest additionally fences selection of the retained
    evidence set; this function never looks up a newer run or live observation.
    """
    if type(method) is not str or method not in METHODS:
        raise ContractError("watch_analysis_method_unsupported")
    if expected_evidence_sha256 is not None and (
        type(expected_evidence_sha256) is not str or len(expected_evidence_sha256) != 64
        or any(char not in "0123456789abcdef" for char in expected_evidence_sha256)
    ):
        raise ContractError("watch_analysis_expected_evidence_hash_invalid")
    pack = default_pack() if pack is None else pack
    snapshot = analyze_snapshot(
        producer, rows, watch_id=watch_id, run_id=run_id,
        baseline_start=baseline_start, reference_time=reference_time, pack=pack,
    )
    if (expected_evidence_sha256 is not None
            and snapshot["evidence_sha256"] != expected_evidence_sha256):
        raise ContractError("watch_analysis_retained_evidence_hash_mismatch")
    if method == "profile_signals":
        results = snapshot["profiles"]
    elif method == "aligned_comparison":
        results = snapshot["comparisons"]
    else:
        field = "trend" if method == "robust_trend" else "deviation"
        results = [
            {**{key: item[key] for key in (
                "series_key", "entity_id", "location_id", "profile", "measurement",
                "unit", "tag_id", "phase", "coverage",
            )}, "result": item[field]}
            for item in snapshot["analyses"]
        ]
    result = {
        "schema_version": "watch-analytical-check-v1", "method": method,
        "check_id": digest(["watch-analytical-check-v1", snapshot["revision_id"], method]),
        "snapshot_revision_id": snapshot["revision_id"], "results": results,
        **{key: snapshot[key] for key in (
            "producer_key", "watch_id", "run_id", "baseline_start", "reference_time",
            "pack", "evidence_sha256", "evidence_refs",
            "late_before_baseline_count", "late_before_baseline_event_keys",
            "late_before_baseline_disposition",
        )},
        **SAFETY,
    }
    if len(canonical(result)) > pack.maximum_output_bytes:
        raise ContractError("watch_analysis_output_byte_limit")
    return result
