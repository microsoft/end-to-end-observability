"""Original-observation adapter, without operator/detector approval substitution."""
from copy import deepcopy
from datetime import timedelta
from statistics import median

from ..consumer.contracts import Observation, canonical, digest, iso, utc
from ..watch_outputs.contracts import SAFETY
from ..watch_outputs.reducer import validate_case_revision
from .config import require


SEVERITY_BASIS = "watch_pack_relative_departure_v1: >=100% high, >=30% medium, else low"
# Fictional prototype asset register; stands in for ARM/CMDB context that synthetic entities lack.
ASSET_REGISTER = {
    "midstream-pump-screening": {
        "asset_type": "pipeline_transfer_pump", "name": "Gulf transfer pump 001",
        "criticality": "high", "criticality_basis": "primary transfer pump at a fictional terminal",
        "environment": "synthetic_prototype", "ot_zone": True, "safety_instrumented": False,
        "owner": "fictional midstream operations", "customer_impact": "none_synthetic",
    },
    "midstream-compressor-screening": {
        "asset_type": "gas_compressor", "name": "Midstream gas compressor 001",
        "criticality": "high", "criticality_basis": "primary gas compression unit at a fictional station",
        "environment": "synthetic_prototype", "ot_zone": True, "safety_instrumented": False,
        "owner": "fictional midstream operations", "customer_impact": "none_synthetic",
    },
}


def asset_context(pack):
    entry = ASSET_REGISTER.get(pack.pack_id)
    if entry is None:
        return None
    return {**entry, "entity_id": pack.entity_id, "location_id": pack.location_id,
            "dependencies": {"located_at": pack.location_id},
            "authority": "trusted_worker_synthetic_asset_register_v1",
            "semantics": "fictional_prototype_context_not_a_real_asset_record"}


def signal_baselines(pack, rows, projection, baseline_start):
    """Per active signal: baseline window median, latest median and relative departure."""
    units = {signal.measurement: signal.unit for signal in pack.signals}
    by_key = {item["series_key"]: item["measurement"] for item in projection["observed"]["signals"]}
    active = sorted({by_key[item["series_key"]] for item in projection["observed"]["episodes"]
                     if item["observed_state"] == "active" and item["series_key"] in by_key})
    start = utc(baseline_start)
    results = []
    for measurement in active:
        policy = pack.policy(next(item for item in pack.signals if item.measurement == measurement))
        end = start + timedelta(seconds=policy.baseline_seconds)
        points = sorted((utc(row["ObservedAt"]), row["Payload"]["value"]) for row in rows
                        if row["Payload"].get("measurement") == measurement
                        and row["Payload"].get("quality") in policy.allowed_quality
                        and type(row["Payload"].get("value")) in (int, float))
        window = [value for at, value in points if start <= at < end]
        latest = [value for at, value in points if at >= end][-3:]
        if not window or not latest:
            continue
        base, current = median(window), median(latest)
        relative = abs(current - base) / abs(base) if base else None
        results.append({
            "measurement": measurement, "unit": units[measurement],
            "baseline_median": round(base, 6), "baseline_window_start": iso(start),
            "baseline_window_end": iso(end), "baseline_sample_count": len(window),
            "latest_median": round(current, 6), "latest_sample_count": len(latest),
            "absolute_change": round(current - base, 6),
            "relative_change": round(relative, 4) if relative is not None else None,
        })
    return results


def assigned_severity(baselines):
    changes = [item["relative_change"] for item in baselines if item["relative_change"] is not None]
    if not changes:
        return None
    peak = max(changes)
    return "high" if peak >= 1.0 else "medium" if peak >= 0.3 else "low"


def eligibility(config, head, snapshot, revision, now, *, watermark=None):
    projection = head["projection"]
    source = projection["source"]
    authority = config.authority
    if not config.authorized(now):
        return "authority_inactive"
    if not head.get("source_ready"):
        return "source_not_ready"
    if projection["observed"]["condition"] != "active":
        return "condition_not_active"
    if not any(item["observed_state"] == "active" for item in projection["observed"]["episodes"]):
        return "no_active_episode"
    cutoff = max(utc(authority.enrollment_watermark), utc(watermark or authority.enrollment_watermark))
    if (utc(revision["committed_at"]) <= cutoff
            or utc(source["reference_time"]) <= cutoff
            or utc(head["latest_revision"]["projection"]["source"]["reference_time"])
            <= cutoff):
        return "before_enrollment_watermark"
    at = utc(now)
    pack = config.output_config.analysis_config.pack
    target_rows = [row for row in snapshot["rows"] if row["EntityId"] == pack.entity_id
                   and row["LocationId"] == pack.location_id and row["Surface"] == "midstream"]
    if not target_rows:
        return "target_evidence_missing"
    latest = max(utc(row["ObservedAt"]) for row in target_rows)
    reference = utc(source["reference_time"])
    if not 0 <= (at - reference).total_seconds() <= config.freshness_seconds:
        return "reference_stale_or_future"
    if not 0 <= (at - latest).total_seconds() <= config.freshness_seconds:
        return "observations_stale_or_future"
    if latest <= cutoff:
        return "observations_before_enrollment_watermark"
    return "eligible"


def build_candidate(config, head, snapshot, revision):
    material = head["latest_revision"]
    validate_case_revision(material)
    projection = head["projection"]
    source = projection["source"]
    analysis = config.output_config.analysis_config
    require(digest(snapshot) == source["snapshot_id"]
            and source["revision_id"] == revision["revision_id"]
            and source["snapshot_id"] == revision["snapshot_id"]
            and source["evidence_sha256"] == snapshot["evidence_sha256"]
            and source["replayed_result_sha256"] == revision["result_sha256"]
            and snapshot["producer_key"] == analysis.producer.key
            and snapshot["watch_id"] == config.watch_id
            and snapshot["source_policy_identity"] == analysis.watch_config.identity
            and snapshot["run_key"] == head["run_key"]
            and revision["pack_identity"] == analysis.pack_identity
            and revision["sequence"] == source["sequence"]
            and source["pack_sha256"] == analysis.pack_identity
            and snapshot["run_id"] == head["run_id"], "candidate_source_differs")
    pack = analysis.pack
    observations = [Observation.parse(analysis.producer, row) for row in snapshot["rows"]]
    require(0 < len(observations) <= 2000 and all(item.row["RunId"] == head["run_id"]
            for item in observations), "candidate_target_differs")
    require(sorted([[item.event_key, item.source_sha256] for item in observations])
            == sorted(snapshot["event_identities"]), "original_evidence_differs")
    observations = [item for item in observations
                    if item.row["EntityId"] == pack.entity_id
                    and item.row["LocationId"] == pack.location_id and item.row["Surface"] == "midstream"]
    require(bool(observations), "candidate_target_missing")
    rows = [{key: value for key, value in item.row.items() if key != "TimeGenerated"}
            for item in observations]
    evidence = [{"event_id": item.row["EventId"], "event_key": item.event_key,
                 "source_sha256": item.source_sha256} for item in observations]
    require(len({item["event_id"] for item in evidence}) == len(evidence),
            "duplicate_candidate_evidence")
    target = {"kind": "synthetic_entity", "domain": rows[0]["Domain"], "surface": "midstream",
              "entity_id": pack.entity_id, "location_id": pack.location_id,
              "producer_key": analysis.producer.key}
    identity = "watch-investigation-" + digest([config.watch_id, head["case_id"], material["revision_id"]])
    episodes = [item for item in projection["observed"]["episodes"] if item["observed_state"] == "active"]
    require(bool(episodes), "active_episode_required")
    baselines = signal_baselines(pack, rows, projection, source["baseline_start"])
    primary = max(baselines, key=lambda item: item["relative_change"] or 0, default=None)
    severity = assigned_severity(baselines)
    candidate = {
        "schema_version": "1", "incident_id": identity, "incident_fingerprint": identity,
        "source": {"producer_key": analysis.producer.key, "run_id": head["run_id"],
                   "domain": rows[0]["Domain"], "surfaces": ["midstream"]},
        "finding_membership": [item["episode_key"] for item in episodes],
        "correlation_basis": "pinned_watch_numerical_episode_not_verified_physical_cause",
        "observed_lifecycle": "active", "onset_at": min(item["onset_at"] for item in episodes),
        "confirmed_at": min(item["confirmed_at"] for item in episodes), "recovered_at": None,
        "observed_transitions": [], "severity": severity,
        "severity_basis": SEVERITY_BASIS if severity else "not_assigned_by_watch",
        "target": {**target, "id": "urn:agentic-itops:synthetic-entity:" + digest(target),
                   "component": "watch_measurement_pack"},
        "detector": {"status": "watch_numerical_episode", "policy_id": pack.pack_id,
                     "policy_version": pack.version, "policy_sha256": analysis.pack_identity,
                     "analysis_sha256": revision["result_sha256"],
                     "baseline": primary, "unit": primary["unit"] if primary else None,
                     "signals": baselines},
        "asset_context": asset_context(pack),
        "watch_numerical_context": {
            "baseline_start": source["baseline_start"], "reference_time": source["reference_time"],
            "observed": deepcopy(projection["observed"]),
            "interpretation": "numerical_reference_change_not_verified_equipment_fault_or_repair",
        },
        "watch_provenance": {
            "kind": "automatic_watch_case_investigation", "watch_id": config.watch_id,
            "case_id": head["case_id"],
            "case_revision_id": material["revision_id"], "meaning_sha256": material["meaning_sha256"],
            "snapshot_id": source["snapshot_id"], "revision_id": source["revision_id"],
            "original_evidence_sha256": snapshot["evidence_sha256"],
            "target_selection": "all_original_observations_for_exact_pack_entity_location_surface",
            "selected_evidence_sha256": digest(sorted(
                [[item.event_key, item.source_sha256] for item in observations])),
            "latest_observed_at": iso(max(utc(row["ObservedAt"]) for row in rows)),
            "detected_incident": False, "operator_requested": False,
        },
        "evidence_refs": evidence, "observations": rows,
        "observation_projection": "original_source_fields_excluding_service_assigned_TimeGenerated",
        **SAFETY,
    }
    require(len(canonical(candidate)) <= 900000, "candidate_too_large")
    return deepcopy(candidate)
