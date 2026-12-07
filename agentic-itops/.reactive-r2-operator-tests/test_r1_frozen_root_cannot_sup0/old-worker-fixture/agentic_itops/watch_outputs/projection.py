"""Project trusted immutable tool receipts; never run detection or contact a provider."""
from copy import deepcopy

from ..consumer.contracts import digest, iso, utc
from ..watch_agent.binding import scoped_numerical_document
from ..watch_agent.contracts import CATEGORIES, GAPS, INTERPRETATIONS, LEGACY_OUTPUT_SCHEMA
from ..watch_agent.engine import _projection, validate_assessment_envelope
from .contracts import (
    OBSERVED_STATES, RECOVERY_SEMANTICS, SAFETY, OutputScope, bounded_document,
    bounded_list, case_identity, is_hash, require, seal, verify_safety, verify_seal,
)


SOURCE_FIELDS = (
    "watch_id", "run_id", "snapshot_id", "revision_id", "baseline_start", "reference_time",
    "pack_id", "pack_version", "pack_sha256", "evidence_sha256", "replayed_result_sha256",
)
DEVIATION = ("normal", "candidate_anomaly", "data_quality", "insufficient_evidence", "uncovered")
TREND = ("no_material_trend", "candidate_trend", "insufficient_evidence", "uncovered")
REASONS = (
    "baseline_not_ready", "missing_or_poor_quality", "samples_stale_at_reference",
    "current_method_insufficient", "current_episode_unknown",
    "expected_asset_has_uncovered_signal", "expected_covered_signal_missing",
)


def _receipt(document, scope, *, recovery=False):
    bounded_document(document)
    verify_safety(document)
    require(document.get("schema_version") == "watch-analytical-tool-result-v1"
            and document.get("replay_verified") is True
            and set(SOURCE_FIELDS) <= document.keys(), "receipt_invalid")
    require(all(document[key] == getattr(scope, key)
                for key in ("watch_id", "pack_id", "pack_version", "pack_sha256")), "scope_differs")
    require(all(is_hash(document[key]) for key in (
        "snapshot_id", "revision_id", "pack_sha256", "evidence_sha256", "replayed_result_sha256",
    )), "receipt_hash_invalid")
    require(type(document["run_id"]) is str and 0 < len(document["run_id"]) <= 256, "run_invalid")
    start, cutoff = utc(document["baseline_start"]), utc(document["reference_time"])
    require(0 < (cutoff - start).total_seconds() <= 7200, "window_invalid")
    if recovery:
        results = bounded_list(document.get("results"))
        require(document.get("method") == "recovery", "recovery_method_required")
        request = {key: document[key] for key in ("snapshot_id", "revision_id")}
        request["method"] = "recovery"
        require(document.get("selection_sha256") == digest(request)
                and document.get("result_sha256") == digest(results), "selection_or_result_hash_differs")
    else:
        bounded_list(document.get("profiles"))
    return start, cutoff


def _index(items):
    result = {}
    for item in bounded_list(items):
        require(type(item) is dict and is_hash(item.get("series_key"))
                and item["series_key"] not in result, "signal_identity_invalid")
        result[item["series_key"]] = item
    return result


def _references(receipt, producer_key):
    references, keys = {}, {}
    for item in bounded_list(receipt.get("evidence_refs")):
        require(type(item) is dict and set(item) == {"event_id", "event_key", "source_sha256"}
                and is_hash(item["event_key"]) and is_hash(item["source_sha256"])
                and type(item["event_id"]) is str and 0 < len(item["event_id"]) <= 256,
                "evidence_reference_invalid")
        require(item["event_id"] not in references and item["event_key"] not in keys,
                "duplicate_evidence_reference")
        require(item["event_key"] == digest([producer_key, item["event_id"]]), "evidence_producer_differs")
        references[item["event_id"]] = deepcopy(item)
        keys[item["event_key"]] = item
    return references


def _proof(ids, references, *, recovery=False, allow_empty=False):
    bounded_list(ids)
    require(all(type(item) is str and item in references for item in ids)
            and len(ids) == len(set(ids)), "episode_evidence_invalid")
    require(len(ids) >= (3 if recovery else 0 if allow_empty else 1), "episode_evidence_insufficient")
    return sorted(ids)


def _episodes(result, signal_key, references, start, cutoff):
    episodes = []
    transitions = bounded_list(result.get("deviation_transitions"))
    for transition in transitions:
        require(type(transition) is dict and is_hash(transition.get("episode_id"))
                and transition.get("kind") in ("fired", "unknown", "recovery_observed"),
                "transition_invalid")
        require(start <= utc(transition.get("at")) <= cutoff, "transition_time_invalid")
        _proof(transition.get("evidence_event_ids"), references, allow_empty=transition["kind"] == "unknown")
    for family in ("deviation", "trend"):
        seen = set()
        for episode in bounded_list(result.get(family + "_episodes")):
            require(type(episode) is dict and is_hash(episode.get("episode_id"))
                    and episode["episode_id"] not in seen, "episode_identity_invalid")
            seen.add(episode["episode_id"])
            state = episode.get("observed_state")
            require(state in ("active", "unknown", "recovery_observed"), "episode_state_invalid")
            onset, confirmed = utc(episode.get("onset_at")), utc(episode.get("confirmed_at"))
            require(start <= onset <= confirmed <= cutoff, "episode_time_invalid")
            evidence = _proof(episode.get("evidence_event_ids"), references)
            recovered, recovery_ids = episode.get("recovered_at"), []
            if state == "recovery_observed":
                require(recovered is not None and confirmed <= utc(recovered) <= cutoff,
                        "episode_recovery_time_invalid")
                if family == "trend":
                    recovery_ids = _proof(episode.get("recovery_evidence_event_ids"), references, recovery=True)
                else:
                    matches = [item for item in transitions
                               if item["episode_id"] == episode["episode_id"]
                               and item["kind"] == "recovery_observed" and utc(item["at"]) == utc(recovered)]
                    require(len(matches) == 1, "episode_recovery_transition_missing")
                    recovery_ids = _proof(matches[0]["evidence_event_ids"], references, recovery=True)
            else:
                require(recovered is None, "episode_recovery_state_differs")
            episodes.append({
                "episode_key": digest(["watch-output-episode-v1", signal_key, family, episode["episode_id"]]),
                "series_key": signal_key, "family": family, "episode_id": episode["episode_id"],
                "onset_at": iso(onset), "confirmed_at": iso(confirmed),
                "recovered_at": iso(recovered) if recovered else None, "observed_state": state,
                "evidence_event_ids": evidence, "recovery_evidence_event_ids": recovery_ids,
            })
        if family == "deviation":
            require(all(item["episode_id"] in seen for item in transitions), "orphan_transition")
    return episodes


def _assessment(envelope, scope, profile_receipt, expected_context, signal_keys):
    if envelope is None:
        require(expected_context is None, "assessment_context_without_assessment")
        return {"status": "not_available"}
    bounded_document(envelope)
    validate_assessment_envelope(envelope, expected_context=expected_context)
    require(all(envelope.get(key) == profile_receipt[key] for key in (
        "watch_id", "run_id", "snapshot_id", "revision_id", "pack_sha256",
        "evidence_sha256",
    )) and all(utc(envelope.get(key)) == utc(profile_receipt[key])
               for key in ("baseline_start", "reference_time")), "assessment_source_differs")
    agent = {
        "name": scope.agent_name, "version": scope.agent_version,
        "profile_sha256": scope.profile_sha256, "contract_sha256": scope.agent_contract_sha256,
    }
    require(envelope["agent"] == agent, "assessment_agent_differs")
    initial = next(item for item in envelope["evidence_manifest"] if item["kind"] == "initial")
    expected_profiles = _projection(scoped_numerical_document(
        {"profiles": profile_receipt["profiles"]}, profile_name=scope.agent_name))["profiles"]
    require(initial["document"]["profiles"] == expected_profiles, "assessment_profiles_differ")
    result = envelope["assessment"]
    require(set(result["scope_signal_keys"]) <= signal_keys, "assessment_signal_scope_differs")
    return {
        "status": "validated", "review_id": envelope["review_id"],
        "assessment_sha256": digest(envelope), "agent": agent, "category": result["category"],
        "scope_signal_keys": sorted(set(result["scope_signal_keys"])), "gaps": sorted(set(result["gaps"])),
        "interpretations": sorted({item["code"] for item in result["interpretations"]}),
        "alternatives": [{"code": code, "status": status} for code, status in sorted(
            {(item["code"], item["status"]) for item in result["alternatives"]})],
        "evidence_manifest_sha256": digest(envelope["evidence_manifest"]),
        "validation": "existing_assessment_envelope_validator",
    }


def project_case(scope: OutputScope, profile_receipt: dict, recovery_receipt: dict, *,
                 source_sequence: int, assessment: dict | None = None,
                 expected_context: dict | None = None) -> dict:
    """Inputs must originate from the trusted replay/store boundary, not client JSON.

    This is a historical, as-of-cutoff projection, not a current recovery admission
    gate. It preserves exact input hashes but does not authenticate input receipts.
    """
    require(type(scope) is OutputScope, "scope_invalid")
    require(type(source_sequence) is int and 0 < source_sequence < 2 ** 63, "source_sequence_invalid")
    start, cutoff = _receipt(profile_receipt, scope)
    _receipt(recovery_receipt, scope, recovery=True)
    require(all(profile_receipt[key] == recovery_receipt[key] for key in SOURCE_FIELDS),
            "receipts_differ")
    profiles, results = _index(profile_receipt["profiles"]), _index(recovery_receipt["results"])
    require(profiles.keys() == results.keys(), "receipt_signal_sets_differ")
    require(all(type(item.get("sample_count")) is int and 0 <= item["sample_count"] <= 2000
                for item in profiles.values())
            and sum(item["sample_count"] for item in profiles.values()) <= 2000, "sample_count_invalid")
    pack, references = scope.pack(), _references(recovery_receipt, scope.producer_key)
    expected = {signal.measurement: signal for signal in pack.signals}
    covered, signals, episodes, reasons = set(), [], [], set()
    for key, profile in sorted(profiles.items()):
        item = results[key]
        require(all(profile.get(name) == item.get(name) for name in (
            "series_key", "entity_id", "location_id", "measurement", "unit", "coverage",
        )), "signal_binding_differs")
        own = profile.get("entity_id") == pack.entity_id and profile.get("location_id") == pack.location_id
        require(profile.get("coverage") in ("covered", "uncovered"), "coverage_invalid")
        if profile["coverage"] != "covered":
            if own:
                reasons.add("expected_asset_has_uncovered_signal")
            continue
        measurement = profile.get("measurement")
        require(own and type(measurement) is str and measurement in expected and measurement not in covered
                and profile.get("unit") == expected[measurement].unit
                and profile.get("profile") == pack.profile
                and profile.get("tag_id") is None and profile.get("phase") is None,
                "covered_signal_set_differs")
        covered.add(measurement)
        count, valid = profile.get("sample_count"), profile.get("valid_sample_count")
        require(type(count) is int and type(valid) is int and 0 <= valid <= count <= 2000,
                "sample_count_invalid")
        quality = profile.get("quality_counts")
        require(type(quality) is dict and all(type(name) is str and type(value) is int and value > 0
                                            for name, value in quality.items())
                and valid + sum(quality.values()) == count, "quality_counts_invalid")
        require(type(profile.get("gap_count")) is int and profile["gap_count"] >= 0,
                "gap_count_invalid")
        if profile.get("baseline_ready") is not True or profile.get("readiness") != "ready":
            reasons.add("baseline_not_ready")
        if quality or count != valid or profile["gap_count"]:
            reasons.add("missing_or_poor_quality")
        age = profile.get("latest_age_seconds")
        if type(age) not in (int, float) or not 0 <= age <= pack.policy(expected[measurement]).maximum_gap_seconds:
            reasons.add("samples_stale_at_reference")
        result = item.get("result")
        require(type(result) is dict and result.get("semantics") == RECOVERY_SEMANTICS,
                "recovery_semantics_invalid")
        deviation, trend = result.get("deviation_condition"), result.get("trend_condition")
        require(deviation in DEVIATION and trend in TREND, "condition_invalid")
        if deviation in ("data_quality", "insufficient_evidence", "uncovered") or trend in ("insufficient_evidence", "uncovered"):
            reasons.add("current_method_insufficient")
        signals.append({"series_key": key, "measurement": measurement, "unit": expected[measurement].unit,
                        "deviation_condition": deviation, "trend_condition": trend})
        episodes.extend(_episodes(result, key, references, start, cutoff))
    if covered != set(expected):
        reasons.add("expected_covered_signal_missing")
    states = {episode["observed_state"] for episode in episodes}
    active = "active" in states or any(item["deviation_condition"] == "candidate_anomaly"
                                      or item["trend_condition"] == "candidate_trend" for item in signals)
    if "unknown" in states:
        reasons.add("current_episode_unknown")
    condition = ("unknown" if reasons else "active" if active else
                 "recovery_observed" if episodes else "no_current_concern")
    # An active concern remains explicit even when coverage makes the aggregate unknown.
    observed = {
        "condition": condition, "has_active_concerns": active, "coverage_ready": not reasons,
        "reasons": sorted(reasons), "signals": signals,
        "episodes": sorted(episodes, key=lambda item: item["episode_key"]),
        "recovery_semantics": RECOVERY_SEMANTICS,
    }
    source = {key: deepcopy(profile_receipt[key]) for key in SOURCE_FIELDS}
    source.update(
        source_watch_id=scope.source_watch_id, producer_key=scope.producer_key,
        sequence=source_sequence, profile_receipt_sha256=digest(profile_receipt),
        recovery_receipt_sha256=digest(recovery_receipt),
    )
    return seal({
        "schema_version": "watch-output-projection-v1",
        "case_id": case_identity(scope, source["run_id"]), "scope": scope.document(),
        "entity": {"entity_id": pack.entity_id, "location_id": pack.location_id, "profile": pack.profile},
        "source": source, "observed": observed,
        "assessment": _assessment(assessment, scope, profile_receipt, expected_context, {
            key for key, item in profiles.items()
            if item.get("entity_id") == pack.entity_id and item.get("location_id") == pack.location_id}),
        "evidence_refs": sorted(references.values(), key=lambda item: item["event_key"]),
        "historical_as_of_reference": True, "current_admission_authorized": False,
        **SAFETY,
    }, "projection_sha256")


def validate_projection(value):
    """Validate a persisted core-produced projection, not authenticate an arbitrary receipt."""
    verify_seal(value, "projection_sha256")
    verify_safety(value)
    require(set(value) == {
        "schema_version", "case_id", "scope", "entity", "source", "observed", "assessment",
        "evidence_refs", "historical_as_of_reference", "current_admission_authorized",
        "projection_sha256", *SAFETY,
    } and value["schema_version"] == "watch-output-projection-v1", "projection_schema_invalid")
    scope = OutputScope.from_document(value["scope"])
    source = value["source"]
    require(type(source) is dict and set(source) == set(SOURCE_FIELDS) | {
        "source_watch_id", "producer_key", "sequence", "profile_receipt_sha256", "recovery_receipt_sha256",
    }, "source_invalid")
    require(type(source["run_id"]) is str and 0 < len(source["run_id"]) <= 256
            and 0 < (utc(source["reference_time"]) - utc(source["baseline_start"])).total_seconds() <= 7200
            and all(is_hash(source[key]) for key in (
                "snapshot_id", "revision_id", "evidence_sha256", "replayed_result_sha256",
                "profile_receipt_sha256", "recovery_receipt_sha256")), "source_invalid")
    require(value["case_id"] == case_identity(scope, source["run_id"])
            and source["watch_id"] == scope.watch_id and source["source_watch_id"] == scope.source_watch_id
            and source["producer_key"] == scope.producer_key and source["pack_sha256"] == scope.pack_sha256
            and source["pack_id"] == scope.pack_id and source["pack_version"] == scope.pack_version,
            "projection_binding_differs")
    pack = scope.pack()
    require(value["entity"] == {"entity_id": pack.entity_id, "location_id": pack.location_id,
                               "profile": pack.profile}, "projection_entity_differs")
    require(value["historical_as_of_reference"] is True and value["current_admission_authorized"] is False
            and type(value["observed"]) is dict and value["observed"].get("condition") in OBSERVED_STATES
            and value["observed"].get("recovery_semantics") == RECOVERY_SEMANTICS,
            "projection_state_invalid")
    require(type(source.get("sequence")) is int and 0 < source["sequence"] < 2 ** 63, "source_sequence_invalid")
    bounded_list(value["observed"].get("episodes"))
    require(type(value["assessment"]) is dict and value["assessment"].get("status") in
            ("not_available", "validated"), "assessment_state_invalid")
    assessment = value["assessment"]
    if assessment["status"] == "not_available":
        require(assessment == {"status": "not_available"}, "assessment_state_invalid")
    else:
        require(set(assessment) == {
            "status", "review_id", "assessment_sha256", "agent", "category", "scope_signal_keys",
            "gaps", "interpretations", "alternatives", "evidence_manifest_sha256", "validation",
        } and assessment.get("category") in CATEGORIES
                and is_hash(assessment.get("assessment_sha256"))
                and is_hash(assessment.get("evidence_manifest_sha256"))
                and type(assessment["review_id"]) is str and 0 < len(assessment["review_id"]) <= 128
                and assessment["validation"] == "existing_assessment_envelope_validator"
                and assessment.get("agent") == {
                    "name": scope.agent_name, "version": scope.agent_version,
                    "profile_sha256": scope.profile_sha256, "contract_sha256": scope.agent_contract_sha256,
                }, "assessment_state_invalid")
        require(all(is_hash(key) for key in bounded_list(assessment["scope_signal_keys"]))
                and all(item in GAPS for item in bounded_list(assessment["gaps"]))
                and all(item in INTERPRETATIONS.values() for item in bounded_list(assessment["interpretations"])),
                "assessment_state_invalid")
        alternatives = LEGACY_OUTPUT_SCHEMA["properties"]["alternatives"]["items"]["properties"]
        require(all(type(item) is dict and set(item) == {"code", "status"}
                    and item["code"] in alternatives["code"]["enum"]
                    and item["status"] in alternatives["status"]["enum"]
                    for item in bounded_list(assessment["alternatives"])), "assessment_state_invalid")
    observed = value["observed"]
    require(set(observed) == {
        "condition", "has_active_concerns", "coverage_ready", "reasons",
        "signals", "episodes", "recovery_semantics",
    }, "projection_state_invalid")
    episodes, signals, reasons = (bounded_list(observed.get(key)) for key in ("episodes", "signals", "reasons"))
    require(all(type(reason) is str and reason in REASONS for reason in reasons)
            and reasons == sorted(set(reasons)), "projection_reasons_invalid")
    expected = {signal.measurement: signal.unit for signal in pack.signals}
    keys, measurements = set(), set()
    for item in signals:
        require(type(item) is dict and set(item) == {
            "series_key", "measurement", "unit", "deviation_condition", "trend_condition",
        } and is_hash(item["series_key"]) and item["series_key"] not in keys
                and type(item["measurement"]) is str and item["measurement"] in expected
                and item["measurement"] not in measurements
                and item["unit"] == expected[item["measurement"]]
                and item["deviation_condition"] in DEVIATION and item["trend_condition"] in TREND,
                "projection_signal_invalid")
        keys.add(item["series_key"])
        measurements.add(item["measurement"])
    require(measurements == set(expected) or "expected_covered_signal_missing" in reasons,
            "projection_coverage_invalid")
    require(not any(item["deviation_condition"] in ("data_quality", "insufficient_evidence", "uncovered")
                    or item["trend_condition"] in ("insufficient_evidence", "uncovered") for item in signals)
            or "current_method_insufficient" in reasons, "projection_state_differs")
    references = _references(value, scope.producer_key)
    start, cutoff = utc(source["baseline_start"]), utc(source["reference_time"])
    episode_keys = set()
    for item in episodes:
        require(type(item) is dict and set(item) == {
            "episode_key", "series_key", "family", "episode_id", "onset_at", "confirmed_at",
            "recovered_at", "observed_state", "evidence_event_ids", "recovery_evidence_event_ids",
        } and is_hash(item["series_key"]) and item["series_key"] in keys
                and item["family"] in ("deviation", "trend") and is_hash(item["episode_id"])
                and item["episode_key"] == digest([
                    "watch-output-episode-v1", item["series_key"], item["family"], item["episode_id"]])
                and item["episode_key"] not in episode_keys
                and item["observed_state"] in ("active", "unknown", "recovery_observed"),
                "projection_episode_invalid")
        episode_keys.add(item["episode_key"])
        require(start <= utc(item["onset_at"]) <= utc(item["confirmed_at"]) <= cutoff,
                "episode_time_invalid")
        _proof(item["evidence_event_ids"], references)
        if item["observed_state"] == "recovery_observed":
            require(utc(item["confirmed_at"]) <= utc(item["recovered_at"]) <= cutoff,
                    "episode_recovery_time_invalid")
            _proof(item["recovery_evidence_event_ids"], references, recovery=True)
        else:
            require(item["recovered_at"] is None and item["recovery_evidence_event_ids"] == [],
                    "episode_recovery_state_differs")
    states = {item["observed_state"] for item in episodes}
    active = "active" in states or any(item["deviation_condition"] == "candidate_anomaly"
                                      or item["trend_condition"] == "candidate_trend" for item in signals)
    condition = ("unknown" if reasons else "active" if active else
                 "recovery_observed" if episodes else "no_current_concern")
    require(observed["condition"] == condition and observed.get("has_active_concerns") is active
            and observed.get("coverage_ready") is (not reasons)
            and ("unknown" not in states or "current_episode_unknown" in reasons),
            "projection_state_differs")
