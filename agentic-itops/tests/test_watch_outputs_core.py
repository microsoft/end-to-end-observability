"""Actual immutable numerical-tool receipts and scripted, independently validated AI."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest, iso, utc
from agentic_itops.watch_agent.contracts import COMPRESSOR_PROFILE_NAME, PROFILE_NAME, runtime_agent
from agentic_itops.watch_analysis import CompressorPack, WatchPack, analyze_snapshot
from agentic_itops.watch_analysis.analytics import SAFETY
from agentic_itops.watch_analysis.runtime import WatchAnalysisBackend
from agentic_itops.watch_outputs import (
    OutputScope, notification_preview, project_case, reduce_case,
    validate_case_revision,
)
from tests.test_consumer_observations import SCOPE
from tests.test_watch_agent_engine import create, run
from tests.test_watch_agent_v2 import selected_check
from tests.test_watch_analysis_math import RUN, START, series
from tests.test_watch_compressor_agent import answer, compressor_engine
from tests.test_watch_compressor_math import VIBRATION, mixed_rows
from tests.test_watch_compressor_recovery_gate import reversal_rows


def retained(rows=None, *, pack=None, minutes=38, watch_id=None):
    pack = pack or CompressorPack()
    compressor = type(pack) is CompressorPack
    watch_id = watch_id or ("midstream-compressor-v1" if compressor else "midstream-observations-v1")
    source_watch_id = "midstream-observations-v1" if compressor else watch_id
    rows = reversal_rows(7) if rows is None else rows
    numerical = analyze_snapshot(SCOPE, rows, watch_id=watch_id, run_id=RUN, pack=pack,
                                baseline_start=START, reference_time=START + timedelta(minutes=minutes))
    policy = digest("independent-offline-source-policy")
    snapshot_id = digest(["output-fixture-snapshot", numerical["evidence_sha256"]])
    snapshot = {
        "schema_version": "watch-analysis-snapshot-v1", "watch_id": watch_id, "run_id": RUN,
        "producer_key": SCOPE.key, "source_policy_identity": policy,
        "rows": deepcopy(rows), "baseline_start": iso(START),
        "evidence_sha256": numerical["evidence_sha256"], **SAFETY,
    }
    revision = {
        "snapshot_id": snapshot_id, "revision_id": numerical["revision_id"],
        "pack_identity": pack.sha256, "reference_time": numerical["reference_time"], "result": numerical,
    }
    config = SimpleNamespace(producer=SCOPE, watch_id=watch_id, pack=pack, pack_identity=pack.sha256,
                             watch_config=SimpleNamespace(identity=policy))
    store = SimpleNamespace(
        read_snapshot=lambda _, key: deepcopy(snapshot) if key == snapshot_id else None,
        read_result=lambda _, run_id, key: deepcopy(revision)
        if (run_id, key) == (RUN, revision["revision_id"]) else None,
    )
    backend = WatchAnalysisBackend(config, store, None)
    pins = {"snapshot_id": snapshot_id, "revision_id": revision["revision_id"]}
    agent = runtime_agent("37", {"registration_sha256": digest("offline-compressor-registration")},
                          profile_version="1" if compressor else "3",
                          profile_name=COMPRESSOR_PROFILE_NAME if compressor else PROFILE_NAME)
    scope = OutputScope(
        watch_id, source_watch_id, SCOPE.key, pack.pack_id, pack.version, pack.sha256,
        agent.reference.name, agent.reference.version, agent.definition["provenance"]["profile_sha256"],
        digest(agent.definition),
    )
    return (scope, backend.invoke("profile_signals", pins),
            backend.invoke("run_analytical_check", {**pins, "method": "recovery"}), backend, numerical)


def projection(data=None, *, sequence=1, **kwargs):
    scope, profiles, recovery, _, _ = data or retained()
    return project_case(scope, profiles, recovery, source_sequence=sequence, **kwargs)


def resign(document, key):
    document[key] = digest({name: value for name, value in document.items() if name != key})


@pytest.mark.parametrize("points,condition,active", [
    (0, "active", True), (3, "active", True), (4, "active", True),
    (5, "unknown", True), (6, "unknown", True), (7, "recovery_observed", False),
])
def test_return_edge_requires_both_current_families(points, condition, active):
    data = retained(reversal_rows(points), minutes=31 + points)
    result = projection(data)
    assert result["observed"]["condition"] == condition
    assert result["observed"]["has_active_concerns"] is active
    assert result["observed"]["episodes"]
    if points == 3:
        assert all(item["deviation_condition"] == "normal" for item in result["observed"]["signals"])
        assert any(item["trend_condition"] == "candidate_trend" for item in result["observed"]["signals"])
    if points == 7:
        assert all(item["observed_state"] == "recovery_observed" for item in result["observed"]["episodes"])
        assert all(len(item["recovery_evidence_event_ids"]) >= 3 for item in result["observed"]["episodes"])
        assert result["assessment"] == {"status": "not_available"}
    validate_case_revision(reduce_case(None, result))


@pytest.mark.parametrize("problem", ["bad", "stale_source", "missing_tail", "no_data", "missing_channel"])
def test_unknown_never_becomes_recovery(problem):
    rows = reversal_rows(7)
    if problem == "no_data":
        rows = []
    elif problem == "missing_channel":
        rows = [row for row in rows if row["Payload"]["measurement"] != VIBRATION]
    elif problem == "missing_tail":
        rows = [row for row in rows if utc(row["ObservedAt"]) < START + timedelta(minutes=37)]
    else:
        for row in rows:
            if utc(row["ObservedAt"]) == START + timedelta(minutes=38):
                if problem == "bad":
                    row["Payload"]["quality"] = "bad"
                else:
                    row["Payload"]["source_time_utc"] = iso(START + timedelta(minutes=34))
    value = projection(retained(rows))
    assert value["observed"]["condition"] == "unknown"
    assert value["observed"]["coverage_ready"] is False
    assert value["observed"]["reasons"]


def test_absent_or_uncovered_expected_signals_are_explicit_not_falsely_normal():
    rows = mixed_rows()
    for row in rows:
        if row["Payload"]["measurement"] == VIBRATION:
            row["Payload"]["unit"] = "mm/s"
            row["Context"]["measurement"]["unit"] = "mm/s"
    result = projection(retained(rows, minutes=24))
    assert result["observed"]["condition"] == "unknown"
    assert "expected_asset_has_uncovered_signal" in result["observed"]["reasons"]


def test_full_shared_snapshot_has_isolated_pump_and_compressor_cases():
    rows = mixed_rows()
    compressor = projection(retained(rows, minutes=24))
    pump = projection(retained(rows, pack=WatchPack(), minutes=24))
    assert compressor["case_id"] != pump["case_id"]
    assert compressor["source"]["evidence_sha256"] == pump["source"]["evidence_sha256"]
    assert compressor["observed"]["condition"] == pump["observed"]["condition"] == "no_current_concern"
    assert len(compressor["observed"]["signals"]) == len(pump["observed"]["signals"]) == 4
    assert reduce_case(None, compressor) is None
    assert reduce_case(None, pump) is None
    with pytest.raises(ContractError, match="case_identity_differs"):
        reduce_case(reduce_case(None, projection()), pump)
    with pytest.raises(ContractError):
        replace(retained()[0], profile_sha256=pump["scope"]["profile_sha256"])


@pytest.mark.parametrize("field", [
    "watch_id", "run_id", "snapshot_id", "revision_id", "pack_sha256",
    "reference_time", "evidence_sha256", "replayed_result_sha256",
])
def test_receipts_must_bind_identical_immutable_source(field):
    scope, profiles, recovery, _, _ = retained()
    recovery[field] = iso(START + timedelta(minutes=39)) if field == "reference_time" else digest("different")
    with pytest.raises(ContractError):
        project_case(scope, profiles, recovery, source_sequence=1)


@pytest.mark.parametrize("mutation", [
    lambda value: value.update(replay_verified=False),
    lambda value: value.update(execution_allowed=True),
    lambda value: value.update(method="persistent_deviation"),
    lambda value: value.update(selection_sha256=digest("selected-not-whole-watch")),
    lambda value: value["results"].pop(),
    lambda value: value["evidence_refs"][0].update(source_sha256="not-a-hash"),
    lambda value: value["evidence_refs"].append(deepcopy(value["evidence_refs"][0])),
])
def test_untrusted_receipt_shape_hash_and_reference_fail_closed(mutation):
    scope, profiles, recovery, _, _ = retained()
    mutation(recovery)
    with pytest.raises(ContractError):
        project_case(scope, profiles, recovery, source_sequence=1)


def test_recovery_requires_distinct_retained_event_proof_not_just_state():
    scope, profiles, recovery, _, _ = retained()
    episode = next(item["result"]["trend_episodes"][0] for item in recovery["results"]
                   if item["result"]["trend_episodes"])
    episode["recovery_evidence_event_ids"] = episode["recovery_evidence_event_ids"][:2]
    recovery["result_sha256"] = digest(recovery["results"])
    with pytest.raises(ContractError, match="episode_evidence_insufficient"):
        project_case(scope, profiles, recovery, source_sequence=1)
    scope = replace(scope, producer_key=digest("foreign-producer"))
    with pytest.raises(ContractError, match="evidence_producer_differs"):
        project_case(scope, profiles, recovery, source_sequence=1)


def test_append_only_stable_identity_and_idempotent_scans():
    data = retained(reversal_rows(0), minutes=31)
    first = projection(data)
    first_bytes = canonical(first)
    revision = reduce_case(None, first)
    assert reduce_case(revision, first) is None
    extended = projection(retained(reversal_rows(0) + [
        row for row in reversal_rows(3) if utc(row["ObservedAt"]) > START + timedelta(minutes=31)
    ], minutes=34), sequence=2)
    # Deviation recovery and a return-edge trend are meaningful changes, not new cases.
    updated = reduce_case(revision, extended)
    assert updated["case_id"] == revision["case_id"]
    assert updated["sequence"] == 2 and updated["supersedes_revision_id"] == revision["revision_id"]
    assert canonical(first) == first_bytes
    assert reduce_case(updated, extended) is None
    with pytest.raises(ContractError, match="source_out_of_order"):
        reduce_case(updated, first)


def test_unchanged_normal_scans_and_growing_history_do_not_emit_new_revision():
    first = projection(retained(mixed_rows(count=25), minutes=24))
    newer = projection(retained(mixed_rows(count=26), minutes=25), sequence=2)
    assert first["source"] != newer["source"]
    assert reduce_case(None, first) is None
    assert reduce_case(reduce_case(None, first), newer) is None
    first = projection(retained(reversal_rows(7)))
    newer = projection(retained(reversal_rows(8), minutes=39), sequence=2)
    assert reduce_case(reduce_case(None, first), newer) is None


def test_late_evidence_supersedes_same_public_case_even_when_onset_changes():
    complete = reversal_rows(0)
    delayed = [row for row in complete if utc(row["ObservedAt"]) != START + timedelta(minutes=22)]
    before = reduce_case(None, projection(retained(delayed, minutes=31)))
    after = reduce_case(before, projection(retained(complete, minutes=31), sequence=2))
    assert after["case_id"] == before["case_id"]
    assert after["changes"]["removed_episode_keys"] and after["changes"]["added_episode_keys"]
    assert after["supersedes_revision_id"] == before["revision_id"]


def test_ordering_bounds_and_no_input_mutation():
    data = retained()
    before = canonical({"profiles": data[1], "recovery": data[2]})
    first = projection(data)
    data[1]["profiles"].reverse()
    data[2]["results"].reverse()
    data[2]["evidence_refs"].reverse()
    data[2]["result_sha256"] = digest(data[2]["results"])
    reordered = projection(data)
    assert first["observed"] == reordered["observed"]
    assert reduce_case(reduce_case(None, first), reordered) is None
    assert canonical({"profiles": retained()[1], "recovery": retained()[2]}) == before
    assert projection(retained()) == first
    assert len(canonical(first)) < 2_000_000
    for bad in (True, 0, -1, 2 ** 63):
        with pytest.raises(ContractError):
            projection(data, sequence=bad)
    data[1]["profiles"] *= 501
    with pytest.raises(ContractError):
        projection(data)


def test_numerical_recovery_neither_closes_human_case_nor_sends_notification():
    import agentic_itops.watch_outputs as outputs
    revision = reduce_case(None, projection())
    assert not hasattr(outputs, "reduce_human_state")
    assert "human_state" not in revision
    assert revision["human_state_managed_separately"] is True
    preview = notification_preview(revision)
    assert preview == notification_preview(revision)
    assert preview["deep_link"] == (
        "/watch?watch_id=midstream-compressor-v1&case_id=" + revision["case_id"] + "#outputs")
    assert preview["delivery"] == {"state": "preview_only", "sent": False}
    assert not any(key in preview for key in ("recipient", "recipients", "urgency", "webhook_url"))
    assert preview["execution_allowed"] is False and preview["current_admission_authorized"] is False


def assessed(compressor_engine, *, recovered=False):
    rows = mixed_rows(values=(lambda i: 3.7 if 10 <= i < 15 else 0.43) if recovered else None)
    data = retained(rows, minutes=24)
    replies = ([selected_check("recovery", VIBRATION),
                lambda history: answer(history, "observed_recovery",
                                       ["/results/0/result/deviation_transitions/1/kind"])]
               if recovered else [selected_check("persistent_deviation", VIBRATION), answer])
    engine, context, _, _, _, _ = compressor_engine(
        rows, replies)
    engine.backend = data[3]
    context.update({key: data[1][key] for key in (
        "watch_id", "run_id", "snapshot_id", "revision_id", "pack_sha256",
        "evidence_sha256", "baseline_start", "reference_time",
    )})
    envelope, _ = run(engine, context)
    return data, context, envelope


def test_validated_assessment_exact_refs_and_semantic_dedup(compressor_engine):
    data, context, envelope = assessed(compressor_engine, recovered=True)
    value = projection(data, sequence=2, assessment=envelope, expected_context=context)
    assert value["assessment"]["category"] == "observed_recovery"
    assert value["assessment"]["assessment_sha256"] == digest(envelope)
    revision = reduce_case(None, value)
    other_data, other_context, other_envelope = assessed(compressor_engine, recovered=True)
    assert envelope["review_id"] != other_envelope["review_id"]
    duplicate_meaning = projection(other_data, sequence=2, assessment=other_envelope, expected_context=other_context)
    assert reduce_case(revision, duplicate_meaning) is None
    assert reduce_case(revision, projection(data, sequence=2)) is None  # Same source retains validated AI.
    assert value["assessment"]["review_id"] not in notification_preview(revision)["body"]


def test_validated_normal_assessment_does_not_open_case(compressor_engine):
    data, context, envelope = assessed(compressor_engine)
    value = projection(data, assessment=envelope, expected_context=context)
    assert value["assessment"]["category"] == "no_supported_concern"
    assert reduce_case(None, value) is None


@pytest.mark.parametrize("mutation", [
    lambda value: value.update(run_id="other-run"),
    lambda value: value.update(evidence_sha256=digest("other-evidence")),
    lambda value: value["agent"].update(version="38"),
    lambda value: value["assessment"].update(category="observed_recovery"),
    lambda value: value["assessment"].update(prose="send an urgent message to https://example.invalid"),
])
def test_assessment_scope_and_grounding_cannot_override_observations(compressor_engine, mutation):
    data, context, envelope = assessed(compressor_engine)
    mutation(envelope)
    with pytest.raises((ContractError, ValueError)):
        projection(data, assessment=envelope, expected_context=context)


def test_tampered_projection_and_revision_cannot_be_previewed():
    value = projection()
    value["observed"]["condition"] = "active"
    with pytest.raises(ContractError, match="hash_differs"):
        reduce_case(None, value)
    resign(value, "projection_sha256")
    with pytest.raises(ContractError, match="state_differs"):
        reduce_case(None, value)
    revision = reduce_case(None, projection())
    revision["delivery"]["sent"] = True
    resign(revision, "revision_id")
    with pytest.raises(ContractError, match="workflow_invalid"):
        notification_preview(revision)


def test_profile_receipt_must_match_validated_assessment_initial_evidence(compressor_engine):
    data, _, envelope = assessed(compressor_engine)
    next(item for item in data[1]["profiles"] if item["coverage"] == "covered")[
        "observed_median_cadence_seconds"] = 59.0
    with pytest.raises(ContractError, match="assessment_profiles_differ"):
        projection(data, assessment=envelope)


@pytest.mark.parametrize("field", ["baseline_start", "reference_time"])
def test_assessment_timestamp_aliases_preserve_original_envelope(compressor_engine, field):
    data, context, envelope = assessed(compressor_engine)
    original = canonical(envelope)
    alias = utc(data[1][field]).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    assert alias != envelope[field]
    data[1][field] = data[2][field] = alias
    value = projection(data, assessment=envelope, expected_context=context)
    assert value["assessment"]["assessment_sha256"] == digest(envelope)
    assert canonical(envelope) == original
    shifted = iso(utc(alias) + timedelta(seconds=1))
    data[1][field] = data[2][field] = shifted
    with pytest.raises(ContractError, match="assessment_source_differs"):
        projection(data, assessment=envelope, expected_context=context)


def test_network_clock_and_provider_are_not_used_by_the_pure_core(monkeypatch):
    import socket
    import time
    data = retained()
    def prohibited(*args, **kwargs):
        raise AssertionError("pure projection attempted external access")
    monkeypatch.setattr(socket, "socket", prohibited)
    monkeypatch.setattr(time, "time", prohibited)
    first = projection(data)
    revision = reduce_case(None, first)
    assert projection(data) == first
    assert notification_preview(revision)["execution_allowed"] is False


def test_same_sequence_cannot_change_source():
    first = reduce_case(None, projection())
    changed = projection(retained(reversal_rows(8), minutes=39))
    with pytest.raises(ContractError, match="source_sequence_conflict"):
        reduce_case(first, changed)


@pytest.mark.parametrize("recovered", [False, True])
def test_pump_episodes_use_identical_composite_recovery_contract(recovered):
    pack = WatchPack()
    rows = []
    for signal in pack.signals:
        values = ((lambda i: 3.7 if 10 <= i < 15 else 1.37) if recovered
                  else (lambda i: 3.7 if i >= 10 else 1.37)) if signal.measurement == "vibration_velocity_rms" else None
        rows.extend(series(signal.measurement, values=values))
    result = projection(retained(rows, pack=pack, minutes=24))
    assert result["observed"]["condition"] == ("recovery_observed" if recovered else "active")
    assert {episode["family"] for episode in result["observed"]["episodes"]} == (
        {"deviation", "trend"} if recovered else {"deviation"})
    assert result["scope"]["agent_name"] == PROFILE_NAME
    assert result["source"]["source_watch_id"] == result["scope"]["watch_id"]
    assert notification_preview(reduce_case(None, result))["deep_link"] == (
        "/watch?watch_id=midstream-observations-v1&case_id=" + result["case_id"] + "#outputs")


def test_growing_active_episode_evidence_is_not_a_duplicate_notification():
    rows = reversal_rows(0)
    first_rows = [row for row in rows if utc(row["ObservedAt"]) <= START + timedelta(minutes=30)]
    first = projection(retained(first_rows, minutes=30))
    later = projection(retained(rows, minutes=31), sequence=2)
    assert first["observed"]["condition"] == later["observed"]["condition"] == "active"
    assert first["evidence_refs"] != later["evidence_refs"]
    assert reduce_case(reduce_case(None, first), later) is None


def test_existing_case_retains_genuine_recovery_then_stale_unknown():
    active = reduce_case(None, projection(retained(reversal_rows(0), minutes=31)))
    recovered = reduce_case(active, projection(sequence=2))
    unknown = reduce_case(recovered, projection(retained(minutes=41), sequence=3))
    assert active["case_id"] == recovered["case_id"] == unknown["case_id"]
    assert [item["projection"]["observed"]["condition"] for item in (active, recovered, unknown)] == [
        "active", "recovery_observed", "unknown"]
    assert unknown["supersedes_revision_id"] == recovered["revision_id"]
    assert recovered["projection"]["observed"]["condition"] == "recovery_observed"
    assert unknown["projection"]["historical_as_of_reference"] is True
    assert unknown["projection"]["current_admission_authorized"] is False


@pytest.mark.parametrize("problem", ["baseline", "no_data", "missing_channel", "bad_quality"])
def test_initial_unknown_without_supported_episode_stays_quiet(problem):
    rows = mixed_rows(count=10 if problem == "baseline" else 25)
    if problem == "no_data":
        rows = []
    elif problem == "missing_channel":
        rows = [row for row in rows if row["Payload"]["measurement"] != VIBRATION]
    elif problem == "bad_quality":
        for row in rows:
            if row["Payload"]["measurement"] == VIBRATION:
                row["Payload"]["quality"] = "bad"
    result = projection(retained(rows, minutes=9 if problem == "baseline" else 24))
    assert result["observed"]["condition"] == "unknown"
    assert result["observed"]["episodes"] == []
    assert reduce_case(None, result) is None


def test_unknown_with_genuine_historical_concern_retains_case():
    result = projection(retained(minutes=41))
    assert result["observed"]["condition"] == "unknown"
    assert result["observed"]["episodes"]
    revision = reduce_case(None, result)
    assert revision["projection"]["observed"]["condition"] == "unknown"
    assert notification_preview(revision)["current_admission_authorized"] is False


def test_existing_case_survives_late_baseline_evidence_removing_concern():
    original = mixed_rows(values=lambda i: 3.7 if i >= 10 else 0.43)
    first = reduce_case(None, projection(retained(original, minutes=24)))
    assert first["projection"]["observed"]["condition"] == "active"
    additions = []
    for row in original:
        if row["Payload"]["measurement"] == VIBRATION and utc(row["ObservedAt"]) < START + timedelta(minutes=10):
            late = deepcopy(row)
            at = iso(utc(row["ObservedAt"]) + timedelta(seconds=30))
            late.update(EventId=digest(["late-baseline", row["EventId"]]),
                        ObservedAt=at, SimulatedAt=at, TimeGenerated=at)
            late["Payload"].update(value=3.7, source_time_utc=at)
            additions.append(late)
    complete = projection(retained(original + additions, minutes=24), sequence=2)
    assert complete["observed"]["condition"] == "no_current_concern"
    assert complete["observed"]["episodes"] == []
    assert reduce_case(None, complete) is None
    corrected = reduce_case(first, complete)
    assert corrected["case_id"] == first["case_id"]
    assert corrected["changes"]["removed_episode_keys"]
    assert corrected["supersedes_revision_id"] == first["revision_id"]
    assert first["projection"]["observed"]["condition"] == "active"
