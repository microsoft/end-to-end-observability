"""Offline real M1 -> M2 -> M3 integration; only external source/provider I/O is fake."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import sqlite3
from types import SimpleNamespace

import pytest

from agentic_itops.consumer.budget import BudgetLedger, BudgetLimits
from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json, utc
from agentic_itops.watch_agent.config import WatchAgentConfig
from agentic_itops.watch_agent.contracts import INTERPRETATIONS, profile_identity, runtime_agent
from agentic_itops.watch_agent.engine import WatchAgentEngine, model_output, validate_assessment_envelope
from agentic_itops.watch_agent.runner import WatchAgentRunner
from agentic_itops.watch_agent.store import SQLiteWatchAgentStore
from agentic_itops.watch_analysis.runtime import WatchAnalysisBackend
from tests.test_watch_agent_engine import assessment, call, check_arguments, final, initial, tool_entry
from tests.test_watch_agent_store import table_count
from tests.test_watch_analysis_math import START, series
from tests.test_watch_analysis_store import analysis_setup
from tests.test_watch_core import setup as collector_setup


RUN = "2a274e8f-c483-4564-8ea9-0a5eec133269"
PROJECT_SCOPE = digest("https://offline-existing-project.example/api/projects/observability")
LIMITS = BudgetLimits(
    "watch-integration-v1", "approved Luna rates; local fake-provider usage only",
    131072, 8192, 550, 1980, 9_900_000_000, 3 * (131072 + 8192),
    api_calls=3, tool_calls=6, deadline_seconds=90,
)
LEGACY_PROFILE_SHA256 = "ea89357ab41089c47297593958489fea1d94e075582c30de828175badb718cfb"


class SelectingProvider:
    """Select real M2 functions, then cite their returned exact numerical facts."""

    def __init__(self):
        self.plans, self.reviews, self.calls = [], {}, []

    def respond(self, agent, history, max_output_tokens, timeout_seconds):
        self.calls.append(deepcopy(history))
        context = strict_json(history[0]["content"])["context"]
        review_id = context["review_scope"]["review_id"]
        first = review_id not in self.reviews
        if first:
            assert self.plans, "unexpected additional paid review"
            self.reviews[review_id] = self.plans.pop(0)
        plan = self.reviews[review_id]
        document = initial(history)["document"]
        profiles = {item["measurement"]: item["series_key"] for item in document["profiles"]
                    if item["coverage"] == "covered"}
        vibration = profiles["vibration_velocity_rms"]
        if first:
            if plan == "timeout":
                raise TimeoutError("offline ambiguous provider outcome")
            if plan == "change":
                arguments = {
                    "method": "signal_comparison", "signal_key": None,
                    "left_signal_key": vibration, "right_signal_key": profiles["speed"],
                }
            else:
                arguments = check_arguments(vibration, "recovery" if plan == "recovery"
                                            else "persistent_deviation")
            return call("run_analytical_check", arguments)
        if plan == "malformed":
            return final({"category": "supported_change"})
        category = {
            "normal": "no_supported_concern", "change": "supported_change",
            "recovery": "observed_recovery", "insufficient": "insufficient_evidence",
        }[plan]
        prior = context["previous_assessment"]
        relation = "none" if prior is None else "consistent" if prior["category"] == category else "revised"
        if plan == "change":
            source = initial(history)
            fi, si = next((fi, si) for fi, finding in enumerate(source["document"]["findings"])
                          for si, signal in enumerate(finding["signals"])
                          if signal["series_key"] == vibration)
            value = assessment(
                history, category, [vibration, profiles["speed"]],
                [f"/findings/{fi}/signals/{si}/deviation_condition"], relation=relation, entry=source,
            )
            comparison = tool_entry(history)
            value["facts"].append({
                "fact_id": "f2", "evidence_id": comparison["evidence_id"],
                "path": "/results/0/reason", "value": comparison["document"]["results"][0]["reason"],
            })
            value["alternatives"] = [{
                "code": "co_observed_speed_change", "status": "not_supported", "fact_ids": ["f2"],
            }]
        else:
            path = ("/results/0/result/deviation_transitions/1/kind" if plan == "recovery"
                    else "/results/0/result/condition")
            value = assessment(history, category, [vibration], [path], relation=relation)
        return final(value)


class ShortSelectingProvider:
    """Use only the advertised sN/eNfN handles; never derive hashes or repair selections."""

    def __init__(self, profile_version="2"):
        self.profile_version = profile_version
        self.plans, self.reviews, self.calls, self.proposals = [], {}, [], []

    def respond(self, agent, history, max_output_tokens, timeout_seconds):
        self.calls.append(deepcopy(history))
        context = strict_json(history[0]["content"])["context"]
        key = digest(context)
        first = key not in self.reviews
        if first:
            assert self.plans, "unexpected additional paid review"
            self.reviews[key] = self.plans.pop(0)
        plan = self.reviews[key]
        signals = {item["measurement"]: item["signal_key"] for item in context["signal_reference_catalog"]
                   if item["coverage"] == "covered"}
        vibration, speed = signals["vibration_velocity_rms"], signals["speed"]
        if first:
            if plan == "change":
                arguments = {"method": "signal_comparison", "signal_key": None,
                             "left_signal_key": vibration, "right_signal_key": speed}
            else:
                arguments = check_arguments(vibration, "recovery" if plan == "recovery"
                                            else "persistent_deviation")
            return call("run_analytical_check", arguments)
        category = {"normal": "no_supported_concern", "change": "supported_change",
                    "recovery": "observed_recovery", "invalid": "insufficient_evidence"}[plan]
        prior = context["previous_assessment"]
        relation = "none" if prior is None else "consistent" if prior["category"] == category else "revised"
        tool = tool_entry(history)
        if plan == "change":
            source = initial(history)
            selected = [
                next(item for item in source["fact_options"]
                     if item["field"] == "deviation_condition" and item["value"] == "candidate_anomaly"
                     and item.get("signal", {}).get("signal_key") == vibration),
                next(item for item in tool["fact_options"] if item["path"] == "/results/0/reason"),
            ]
        else:
            path = ("/results/0/result/deviation_transitions/1/kind" if plan == "recovery"
                    else "/results/0/result/condition")
            selected = [next(item for item in tool["fact_options"] if item["path"] == path)]
        value = {
            "category": category, "scope_signal_keys": [vibration, speed] if plan == "change" else [vibration],
            "interpretations": [{"code": INTERPRETATIONS[category],
                                 "fact_refs": [item["fact_ref"] for item in selected]}],
            "alternatives": [{"code": "co_observed_speed_change" if plan == "change" else "data_quality_or_gap",
                              "status": "not_supported" if plan == "change" else "unresolved",
                              "fact_refs": [selected[-1]["fact_ref"]]}],
            "gaps": ["causation_not_established", "no_engineering_limit_assessed"],
            "previous_assessment_relation": relation,
        }
        if plan == "invalid":
            value["gaps"].append("contradictory_evidence")
            value["interpretations"][0]["fact_refs"][0] = "e7f999999"
        if self.profile_version == "3":
            for interpretation in value["interpretations"]:
                interpretation.pop("code")
        self.proposals.append(deepcopy(value))
        return final(value)


@pytest.fixture
def integrated(analysis_setup):
    analysis_config, analysis_store, analysis_runner, original = analysis_setup
    _, collector_store, _, transport, collector_runner, clock = original
    agent = runtime_agent("1", {"registration_sha256": digest("offline-watch-integration-registration")},
                          profile_version="1")
    config = WatchAgentConfig(
        analysis_config, "approved-integration", "1", START + timedelta(minutes=13),
        agent.reference.name, agent.reference.version, digest(agent.definition),
        profile_identity(profile_version="1")["sha256"], analysis_config.pack_identity, enabled=True,
    )
    store = SQLiteWatchAgentStore(analysis_store.path, clock=analysis_store.clock)
    store.bootstrap_schema()
    ledger = BudgetLedger(
        lambda: sqlite3.connect(collector_store.path, timeout=10, isolation_level=None),
        LIMITS, PROJECT_SCOPE, dialect="sqlite-local-test", clock=lambda: clock[0],
    )
    ledger.migrate()
    backend = WatchAnalysisBackend(analysis_config, analysis_store, analysis_runner)
    provider = SelectingProvider()
    engine = WatchAgentEngine(backend, agent, provider, ledger)
    runner = WatchAgentRunner(config, store, analysis_store, engine.execute)

    def ingest(first, stop, *, changed=False, bad=False):
        for measurement in ("vibration_velocity_rms", "speed"):
            values = (lambda _index: 2.01) if changed and measurement == "vibration_velocity_rms" else None
            for index, row in enumerate(series(measurement, count=stop, values=values)):
                if index < first:
                    continue
                row["RunId"] = RUN
                if bad and measurement == "vibration_velocity_rms":
                    row["Payload"]["quality"] = "bad"
                transport.add(row, utc(row["ObservedAt"]) + timedelta(seconds=1))
        clock[0] = START + timedelta(minutes=stop)
        for _ in range(3):
            collector_runner.tick(now=clock[0])
            analysis_runner.tick(now=clock[0])
        revision = analysis_store.read_result(analysis_config, RUN)
        assert revision is not None
        assert len(analysis_store.read_snapshot(analysis_config, revision["snapshot_id"])["rows"]) == stop * 2
        return revision

    return SimpleNamespace(
        config=config, store=store, ledger=ledger, backend=backend, engine=engine, runner=runner,
        provider=provider, clock=clock, ingest=ingest, analysis_store=analysis_store,
        analysis_config=analysis_config, analysis_runner=analysis_runner,
    )


def saved(harness):
    value = harness.store.read_assessment(harness.config, RUN)
    assert value is not None
    validate_assessment_envelope(value["assessment"], expected_agent=harness.engine.agent)
    return value


def activate_v2(harness):
    return activate_short_profile(harness, "2")


def activate_short_profile(harness, profile_version):
    old_identity = harness.config.identity
    agent = runtime_agent(
        profile_version, {"registration_sha256": digest(f"offline-watch-integration-registration-v{profile_version}")},
        profile_version=profile_version,
    )
    harness.config = replace(
        harness.config, agent_name=agent.reference.name, agent_version=agent.reference.version,
        contract_sha256=digest(agent.definition), profile_sha256=profile_identity(profile_version)["sha256"],
    )
    assert harness.config.identity == old_identity
    harness.provider = ShortSelectingProvider(profile_version)
    harness.engine = WatchAgentEngine(harness.backend, agent, harness.provider, harness.ledger)
    harness.runner = WatchAgentRunner(harness.config, harness.store, harness.analysis_store, harness.engine.execute)
    return harness


@pytest.fixture
def integrated_v2(integrated):
    return activate_v2(integrated)


@pytest.fixture
def integrated_v3(integrated):
    return activate_short_profile(integrated, "3")


def test_exhausted_tool_loop_fails_without_a_phantom_uncertain_invocation(integrated):
    h = integrated
    h.ingest(0, 15)
    requests = []

    def request_another_tool(agent, history, max_output_tokens, timeout_seconds):
        requests.append(deepcopy(history))
        profile = next(item for item in initial(history)["document"]["profiles"]
                       if item["measurement"] == "vibration_velocity_rms")
        return call("run_analytical_check", check_arguments(profile["series_key"]),
                    call_id=f"tool-{len(requests)}")

    h.provider.respond = request_another_tool
    tick = h.runner.tick()
    assert tick["status"] == "failed"
    assert len(requests) == 3
    last_state = strict_json(requests[-1][-1]["content"])["trusted_runtime_state"]
    assert last_state["remaining_provider_calls"] == 1
    assert last_state["final_response_required"] is True
    review = h.store.read_review(h.config, tick["review_id"], include_events=True)
    assert review["state"] == "failed"
    assert h.store.read_assessment(h.config, RUN) is None
    assert h.ledger.inspect_workflow(tick["review_id"])["api_calls"] == 3


def test_fresh_no_detector_proactive_review_replays_real_tool_and_unchanged_evidence_never_spends(integrated):
    h = integrated
    numerical = h.ingest(0, 15)
    assert numerical["result"]["findings"] == []
    h.provider.plans.append("normal")
    tick = h.runner.tick()
    assert tick["status"] == "available" and tick["completed"] == tick["admitted"] == 1
    result = saved(h)
    assert result["assessment"]["trigger"] == "periodic"
    assert result["assessment"]["assessment"]["category"] == "no_supported_concern"
    tool = next(entry for entry in result["assessment"]["evidence_manifest"]
                if entry["kind"] == "run_analytical_check")
    assert tool["document"]["replay_verified"] is True
    assert tool["request"]["method"] == "persistent_deviation"
    assert tool["request"]["snapshot_id"] == numerical["snapshot_id"]
    assert tool["request"]["revision_id"] == numerical["revision_id"]
    assert tool["document"]["results"][0]["result"]["condition"] == "normal"
    before = h.ledger.inspect_workflow(tick["review_id"])
    assert before["api_calls"] == 2 and before["tool_calls"] == 1
    h.clock[0] += timedelta(minutes=6)
    h.analysis_runner.tick(now=h.clock[0])
    stale = h.analysis_store.read_result(h.analysis_config, RUN)
    assert stale["revision_id"] != numerical["revision_id"]
    assert stale["result"]["evidence_sha256"] == numerical["result"]["evidence_sha256"]
    for _ in range(3):
        assert h.runner.tick()["admitted"] == 0
    assert len(h.provider.calls) == 2 and table_count(h.store, "Assessments") == 1
    assert h.ledger.inspect_workflow(tick["review_id"]) == before
    encoded = canonical(h.provider.calls).decode()
    assert '"Context"' not in encoded and '"scenario"' not in encoded


def test_meaningful_deviation_chooses_comparison_then_recovery_revises_contradictory_evidence(integrated):
    h = integrated
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    assert h.runner.tick()["completed"] == 1
    first = saved(h)
    changed = h.ingest(15, 18, changed=True)
    assert changed["result"]["findings"][0]["observed_state"] == "active"
    h.provider.plans.append("change")
    assert h.runner.tick()["completed"] == 1
    second = saved(h)
    assessed = second["assessment"]["assessment"]
    assert second["assessment"]["trigger"] == "change"
    assert assessed["category"] == "supported_change"
    assert assessed["previous_assessment_relation"] == "revised"
    assert assessed["facts"][0]["value"] == "candidate_anomaly"
    assert assessed["facts"][1]["value"] == "left_only_changed"
    entry = next(item for item in second["assessment"]["evidence_manifest"]
                 if item["kind"] == "run_analytical_check")
    assert entry["request"]["method"] == "signal_comparison"
    assert entry["document"]["results"][0]["left"]["unit"] == "mm/s"
    assert entry["document"]["results"][0]["right"]["unit"] == "rpm"
    assert second["review_id"] != first["review_id"]
    h.ingest(18, 28)
    h.provider.plans.append("recovery")
    assert h.runner.tick()["completed"] == 1
    third = saved(h)
    assert third["assessment"]["assessment"]["category"] == "observed_recovery"
    assert third["assessment"]["assessment"]["previous_assessment_relation"] == "revised"
    assert third["assessment"]["assessment"]["facts"][0]["value"] == "recovery_observed"
    assert len(h.provider.calls) == 6 and table_count(h.store, "Assessments") == 3
    assert all(h.ledger.inspect_workflow(item["review_id"])["api_calls"] == 2
               for item in (first, second, third))


def test_full_validated_journal_recovers_immutable_assessment_without_new_provider_attempt(integrated):
    h = integrated
    numerical = h.ingest(0, 15)
    h.provider.plans.append("normal")
    captured = {}

    def expire_after_durable_validation(context, guard, sink):
        captured["context"] = deepcopy(context)

        def journal(kind, event):
            sink(kind, event)
            if kind == "stage_validated":
                captured["assessment"] = deepcopy(event["validated_assessment"])
                h.clock[0] += timedelta(seconds=h.config.lease_seconds + 1)

        return h.engine.execute(context, guard, journal)

    interrupted = WatchAgentRunner(h.config, h.store, h.analysis_store, expire_after_durable_validation)
    tick = interrupted.tick()
    assert tick["status"] == "superseded"
    assert table_count(h.store, "Assessments") == 0 and len(h.provider.calls) == 2
    journal = h.store.read_review(h.config, tick["review_id"], include_events=True)["events"]
    assert journal[-1]["kind"] == "stage_validated"
    assert journal[-1]["output"] == captured["assessment"]
    assert journal[-1]["output_sha256"] == digest(captured["assessment"])
    before = h.ledger.inspect_workflow(tick["review_id"])
    restarted = WatchAgentRunner(h.config, h.store, h.analysis_store, h.engine.execute)
    recovered = restarted.tick()
    assert recovered["status"] == "available" and recovered["recovered"] == recovered["completed"] == 1
    result = saved(h)
    assert result["assessment"] == captured["assessment"]
    assert result["snapshot_id"] == numerical["snapshot_id"]
    validate_assessment_envelope(result["assessment"], expected_context=captured["context"],
                                 expected_agent=h.engine.agent)
    assert len(h.provider.calls) == 2
    assert h.ledger.inspect_workflow(tick["review_id"]) == before
    assert h.analysis_store.read_result(h.analysis_config, RUN, numerical["revision_id"]) == numerical


@pytest.mark.parametrize("failure,expected", [("malformed", "failed"), ("timeout", "uncertain")])
def test_newer_failed_review_preserves_prior_valid_assessment_and_never_resubmits(integrated, failure, expected):
    h = integrated
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    assert h.runner.tick()["completed"] == 1
    first = saved(h)
    h.ingest(15, 16, bad=True)
    h.provider.plans.append(failure)
    tick = h.runner.tick()
    assert tick["status"] == expected and tick["completed"] == 0
    retained = saved(h)
    assert retained["review_id"] == first["review_id"]
    assert retained["assessment"] == first["assessment"]
    assert retained["review"]["outdated"] is True
    listing = h.store.list_assessments(h.config, RUN)["assessments"][0]
    assert listing["latest"]["state"] == expected and listing["available"]["state"] == "available"
    audit = h.store.read_review(h.config, tick["review_id"])
    failure_event = next(event for event in audit["events"] if event["kind"] == "stage_failed")
    diagnostic = failure_event["metadata"]["failure_diagnostic"]
    assert diagnostic["error_type"] == ("TimeoutError" if failure == "timeout" else "ValidationError")
    assert diagnostic["frames"]
    count = len(h.provider.calls)
    for _ in range(3):
        h.runner.tick()
    assert len(h.provider.calls) == count and table_count(h.store, "Assessments") == 1
    if failure == "timeout":
        assert h.ledger.inspect_workflow(tick["review_id"])["call_states"] == {"unknown": 1}


def test_poor_quality_meaningful_change_is_insufficient_not_normal_or_recovered(integrated):
    h = integrated
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    assert h.runner.tick()["completed"] == 1
    h.ingest(15, 16, bad=True)
    h.provider.plans.append("insufficient")
    tick = h.runner.tick()
    assert tick["status"] == "available" and tick["completed"] == 1
    result = saved(h)
    assert result["assessment"]["trigger"] == "change"
    assessment_value = result["assessment"]["assessment"]
    assert assessment_value["category"] == "insufficient_evidence"
    assert assessment_value["previous_assessment_relation"] == "revised"
    assert assessment_value["facts"][0]["value"] == "data_quality"
    assert "missing_or_poor_quality" in assessment_value["gaps"]
    assert len(h.provider.calls) == 4


def test_v2_raw_selection_and_resolved_facts_are_journaled_without_rebinding_receipt(integrated_v2):
    h = integrated_v2
    numerical = h.ingest(0, 15)
    h.provider.plans.append("normal")
    tick = h.runner.tick()
    assert tick["status"] == "available", [
        event["metadata"].get("failure_diagnostic") for event in
        h.store.read_review(h.config, tick["review_id"])["events"] if event["kind"] == "stage_failed"]
    retained = saved(h)
    envelope = retained["assessment"]
    raw, resolved = envelope["model_assessment"], envelope["assessment"]
    assert envelope["schema_version"] == "watch-agent-assessment-v2"
    assert raw == h.provider.proposals[0] == model_output(envelope)
    assert all(key.startswith("s") and len(key) < 6 for key in raw["scope_signal_keys"])
    assert all(len(key) == 64 for key in resolved["scope_signal_keys"])
    assert "facts" not in raw
    assert raw["interpretations"][0]["fact_refs"][0].startswith("e2f")
    assert set(resolved["facts"][0]) == {"fact_id", "evidence_id", "path", "value"}
    assert resolved["facts"][0]["value"] == "normal"
    assert envelope["receipts"][0]["output_sha256"] == digest(raw) != digest(resolved)
    entries = envelope["evidence_manifest"]
    assert [entry["model_reference"] for entry in entries] == ["e1", "e2"]
    assert all(len(entry["evidence_id"]) == 64 for entry in entries)
    final_event = h.store.read_review(h.config, tick["review_id"], include_events=True)["events"][-1]
    assert final_event["output"] == envelope
    assert final_event["output_sha256"] == digest(envelope)
    assert final_event["model_output_sha256"] == envelope["receipts"][0]["output_sha256"]
    assert final_event["metadata"]["output_contract_version"] == "watch-agent-assessment-v2"
    assert retained["snapshot_id"] == numerical["snapshot_id"]
    assert len(h.provider.calls) == 2


@pytest.mark.parametrize("side", [
    "raw", "resolved", "raw_event", "receipt_event", "model_reference",
    "raw_only", "metadata_version", "unknown_envelope",
])
def test_v2_tampering_never_creates_a_validated_journal_or_available_assessment(integrated_v2, side):
    h = integrated_v2
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    validated_callbacks = []

    def tampered_execute(context, guard, sink):
        def journal(kind, original):
            event = deepcopy(original)
            if kind == "stage_validated":
                validated_callbacks.append(kind)
                envelope = event["validated_assessment"]
                if side == "raw":
                    envelope["model_assessment"]["interpretations"][0]["fact_refs"][0] = "e7f999999"
                    envelope["receipts"][0]["output_sha256"] = digest(envelope["model_assessment"])
                    event["output"] = deepcopy(envelope["model_assessment"])
                    event["receipt"] = deepcopy(envelope["receipts"][0])
                elif side == "resolved":
                    envelope["assessment"]["facts"][0]["value"] = "candidate_anomaly"
                elif side == "raw_event":
                    event["output"]["interpretations"][0]["fact_refs"][0] = "e7f999999"
                elif side == "receipt_event":
                    event["receipt"]["output_sha256"] = "f" * 64
                elif side == "model_reference":
                    envelope["evidence_manifest"][1]["model_reference"] = "e7"
                elif side == "raw_only":
                    event.pop("validated_assessment")
                elif side == "metadata_version":
                    event["output_contract_version"] = "watch-agent-assessment-v1"
                else:
                    envelope["schema_version"] = "watch-agent-assessment-v3"
            sink(kind, event)
        return h.engine.execute(context, guard, journal)

    tick = WatchAgentRunner(h.config, h.store, h.analysis_store, tampered_execute).tick()
    assert validated_callbacks == ["stage_validated"]
    assert tick["status"] == "failed" and tick["completed"] == 0
    assert h.store.read_assessment(h.config, RUN) is None
    events = h.store.read_review(h.config, tick["review_id"], include_events=True)["events"]
    assert not any(event["kind"] == "stage_validated" for event in events)
    assert len(h.provider.calls) == 2
    assert h.runner.tick()["admitted"] == 0
    assert len(h.provider.calls) == 2


def test_v2_validated_event_recovers_raw_and_resolved_exactly_without_paid_replay(integrated_v2):
    h = integrated_v2
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    captured = {}

    def interrupted(context, guard, sink):
        captured["context"] = deepcopy(context)

        def journal(kind, event):
            sink(kind, event)
            if kind == "stage_validated":
                captured["envelope"] = deepcopy(event["validated_assessment"])
                captured["raw"] = deepcopy(event["output"])
                h.clock[0] += timedelta(seconds=h.config.lease_seconds + 1)
        return h.engine.execute(context, guard, journal)

    first = WatchAgentRunner(h.config, h.store, h.analysis_store, interrupted).tick()
    assert first["status"] == "superseded" and table_count(h.store, "Assessments") == 0
    usage = h.ledger.inspect_workflow(first["review_id"])
    recovered = WatchAgentRunner(h.config, h.store, h.analysis_store, h.engine.execute).tick()
    assert recovered["status"] == "available" and recovered["recovered"] == 1
    retained = saved(h)["assessment"]
    assert canonical(retained) == canonical(captured["envelope"])
    assert model_output(retained) == captured["raw"]
    validate_assessment_envelope(retained, expected_context=captured["context"], expected_agent=h.engine.agent)
    assert h.ledger.inspect_workflow(first["review_id"]) == usage
    assert len(h.provider.calls) == 2


def test_v1_history_under_v2_pins_is_original_and_v2_uses_same_source_policy(integrated):
    h = integrated
    assert h.config.profile_sha256 == LEGACY_PROFILE_SHA256
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    assert h.runner.tick()["completed"] == 1
    old_config, old_agent = h.config, h.engine.agent
    old = saved(h)
    old_audit = h.store.read_review(old_config, old["review_id"], include_events=True)
    activate_v2(h)
    retained = h.store.read_assessment(h.config, RUN)
    assert canonical(retained["assessment"]) == canonical(old["assessment"])
    assert retained["pins"] == old["pins"] and retained["pins"]["profile_sha256"] == LEGACY_PROFILE_SHA256
    assert retained["assessment"]["schema_version"] == "watch-agent-assessment-v1"
    assert retained["review"]["outdated"] and retained["review"]["profile_mismatch"]
    assert not retained["review"]["revision_outdated"]
    validate_assessment_envelope(retained["assessment"], expected_agent=old_agent)
    assert h.store.read_review(h.config, old["review_id"], include_events=True)["events"] == old_audit["events"]
    assert h.runner.tick()["admitted"] == 0 and h.provider.calls == []

    h.ingest(15, 16)
    h.provider.plans.append("normal")
    assert h.runner.tick()["completed"] == 1
    new = saved(h)
    assert new["assessment"]["schema_version"] == "watch-agent-assessment-v2"
    assert new["review_id"] != old["review_id"] and new["profile_identity"] != old["profile_identity"]
    assert not new["review"]["outdated"] and not new["review"]["profile_mismatch"]
    assert table_count(h.store, "Policies") == 1 and table_count(h.store, "Assessments") == 2
    old_again = h.store.read_assessment(h.config, RUN, old["review_id"])
    assert old_again["review"]["revision_outdated"] and old_again["review"]["profile_mismatch"]
    assert old_again["assessment"] == old["assessment"]
    history = h.store.read_history(h.config, RUN)["reviews"]
    assert [item["pins"]["profile_sha256"] for item in history] == [
        h.config.profile_sha256, LEGACY_PROFILE_SHA256,
    ]
    assert old_config.identity == h.config.identity


def test_new_invalid_v2_proposal_keeps_available_v1_unmodified(integrated):
    h = integrated
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    h.runner.tick()
    old = saved(h)
    activate_v2(h)
    h.ingest(15, 16, bad=True)
    h.provider.plans.append("invalid")
    failed = h.runner.tick()
    assert failed["status"] == "failed"
    retained = h.store.read_assessment(h.config, RUN)
    assert retained["review_id"] == old["review_id"] and retained["assessment"] == old["assessment"]
    assert retained["review"]["outdated"] and retained["review"]["profile_mismatch"]
    latest = h.store.list_assessments(h.config, RUN)["assessments"][0]
    assert latest["latest"]["state"] == "failed" and latest["available"]["state"] == "available"
    assert latest["latest"]["pins"]["profile_sha256"] == h.config.profile_sha256
    assert latest["available"]["pins"]["profile_sha256"] == LEGACY_PROFILE_SHA256
    assert len(h.provider.calls) == 2
    h.runner.tick()
    assert len(h.provider.calls) == 2 and table_count(h.store, "Assessments") == 1


def test_v1_durable_validation_finalizes_under_new_config_without_relabelling(integrated, monkeypatch):
    h = integrated
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    captured = {}

    def expire(context, guard, sink):
        def journal(kind, event):
            sink(kind, event)
            if kind == "stage_validated":
                captured["envelope"] = deepcopy(event["validated_assessment"])
                h.clock[0] += timedelta(seconds=h.config.lease_seconds + 1)
        return h.engine.execute(context, guard, journal)

    interrupted = WatchAgentRunner(h.config, h.store, h.analysis_store, expire).tick()
    assert interrupted["status"] == "superseded"
    old_provider, old_agent = h.provider, h.engine.agent
    activate_v2(h)
    usage = h.ledger.inspect_workflow(interrupted["review_id"])
    original_events = h.store._events

    def legacy_events(*args):
        rows = original_events(*args)
        for row in rows:
            row.pop("model_output_sha256", None)
        return rows

    monkeypatch.setattr(h.store, "_events", legacy_events)
    assert h.runner.tick()["recovered"] == 1
    value = h.store.read_assessment(h.config, RUN)
    assert value["assessment"] == captured["envelope"]
    assert value["pins"]["profile_sha256"] == LEGACY_PROFILE_SHA256 and value["review"]["profile_mismatch"]
    validate_assessment_envelope(value["assessment"], expected_agent=old_agent)
    assert h.provider.calls == [] and len(old_provider.calls) == 2
    assert h.ledger.inspect_workflow(interrupted["review_id"]) == usage


def test_v2_change_and_recovery_keep_legacy_read_shape_and_full_hash_scope(integrated_v2):
    h = integrated_v2
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    assert h.runner.tick()["completed"] == 1
    h.ingest(15, 18, changed=True)
    h.provider.plans.append("change")
    assert h.runner.tick()["completed"] == 1
    changed = saved(h)["assessment"]
    assert changed["assessment"]["category"] == "supported_change"
    assert changed["assessment"]["facts"][0]["value"] == "candidate_anomaly"
    assert changed["assessment"]["facts"][1]["value"] == "left_only_changed"
    assert all(len(key) == 64 for key in changed["assessment"]["scope_signal_keys"])
    h.ingest(18, 28)
    h.provider.plans.append("recovery")
    assert h.runner.tick()["completed"] == 1
    recovered = saved(h)["assessment"]
    assert recovered["assessment"]["category"] == "observed_recovery"
    assert recovered["assessment"]["previous_assessment_relation"] == "revised"
    assert recovered["assessment"]["facts"][0]["value"] == "recovery_observed"
    assert len(h.provider.calls) == 6 and table_count(h.store, "Assessments") == 3


def private_selections(harness, review_id):
    return [event for event in harness.store.read_review(
        harness.config, review_id, include_events=True)["events"]
        if event["kind"] == "proposal_observed"]


def test_v3_selection_is_private_immutable_and_bound_to_raw_receipt(integrated_v3):
    h = integrated_v3
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    result = h.runner.tick()
    assert result["completed"] == 1
    retained = saved(h)["assessment"]
    assert retained["schema_version"] == "watch-agent-assessment-v3"
    assert retained["model_assessment"] == h.provider.proposals[0]
    assert set(retained["model_assessment"]["interpretations"][0]) == {"fact_refs"}
    assert retained["assessment"]["interpretations"][0]["code"] == INTERPRETATIONS["no_supported_concern"]
    selections = private_selections(h, result["review_id"])
    assert len(selections) == 1
    diagnostic = selections[0]["selection_diagnostic"]
    assert diagnostic["model_selection"] == model_output(retained)
    assert diagnostic["model_selection_sha256"] == retained["receipts"][0]["output_sha256"]
    assert diagnostic["catalogue_sha256"] == digest(diagnostic["catalogue"])
    assert diagnostic["profile_version"] == "3" and diagnostic["diagnostic_only"] is True
    assert diagnostic["execution_allowed"] is False
    assert all(item["binding"] == "current" for item in diagnostic["catalogue"]["selected_facts"])
    assert b'"value":' not in canonical(diagnostic) and b'"document":' not in canonical(diagnostic)
    assert b"vibration_velocity_rms" not in canonical(diagnostic)
    compact = h.store.read_review(h.config, result["review_id"])
    audit = next(event for event in compact["events"] if event["kind"] == "proposal_observed")
    assert audit["selection_audit"]["model_selection_sha256"] == digest(model_output(retained))
    assert "selection_diagnostic" not in audit and "catalogue" not in audit
    assert "model_selection" not in audit["selection_audit"]
    assert b'"model_selection":' not in canonical(h.store.read_history(h.config, RUN))
    assert b'"selection_diagnostic":' not in canonical(h.store.list_assessments(h.config, RUN))
    assert private_selections(h, result["review_id"]) == selections


def test_v3_invalid_selection_is_retained_privately_but_never_published_or_retried(integrated_v3):
    h = integrated_v3
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    assert h.runner.tick()["completed"] == 1
    previous = saved(h)
    h.ingest(15, 16, bad=True)
    h.provider.plans.append("invalid")
    failed = h.runner.tick()
    assert failed["status"] == "failed"
    private = private_selections(h, failed["review_id"])[0]["selection_diagnostic"]
    assert private["model_selection"] == h.provider.proposals[-1]
    unknown = next(item for item in private["catalogue"]["selected_facts"] if item["fact_ref"] == "e7f999999")
    assert unknown["binding"] == "unknown" and unknown["path"] is None
    compact = h.store.read_review(h.config, failed["review_id"])
    assert compact["artifact"] is None
    assert b"e7f999999" not in canonical(compact)
    assert b'"model_selection":' not in canonical(compact)
    assert b'"catalogue":' not in canonical(compact)
    error = next(event for event in compact["events"] if event["kind"] == "stage_failed")
    assert error["metadata"]["failure_diagnostic"]["code"] == "watch_agent_fact_reference_unknown"
    assert h.store.read_assessment(h.config, RUN)["assessment"] == previous["assessment"]
    assert table_count(h.store, "Assessments") == 1 and len(h.provider.calls) == 4
    h.runner.tick()
    assert len(h.provider.calls) == 4


def test_v3_schema_invalid_freeform_is_not_retained_as_selection(integrated_v3):
    h = integrated_v3
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    original = h.provider.respond

    def invalid(*args):
        response = original(*args)
        if response["output"][0]["type"] == "message":
            proposal = strict_json(response["output"][0]["content"][0]["text"])
            proposal["unapproved_freeform"] = "must-not-be-retained"
            return final(proposal)
        return response

    h.provider.respond = invalid
    result = h.runner.tick()
    assert result["status"] == "failed"
    assert private_selections(h, result["review_id"]) == []
    assert b"must-not-be-retained" not in canonical(h.store.read_review(
        h.config, result["review_id"], include_events=True))
    assert table_count(h.store, "Assessments") == 0


@pytest.mark.parametrize("prior_version", ["1", "2", "3"])
def test_pending_validated_versions_finalize_under_v3_without_new_paid_call(integrated, prior_version):
    h = integrated
    if prior_version != "1":
        activate_short_profile(h, prior_version)
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    captured = {}

    def interrupted(context, guard, sink):
        def journal(kind, event):
            sink(kind, event)
            if kind == "stage_validated":
                captured["envelope"] = deepcopy(event["validated_assessment"])
                h.clock[0] += timedelta(seconds=h.config.lease_seconds + 1)
        return h.engine.execute(context, guard, journal)

    pending = WatchAgentRunner(h.config, h.store, h.analysis_store, interrupted).tick()
    assert pending["status"] == "superseded"
    prior_config, prior_provider = h.config, h.provider
    usage = h.ledger.inspect_workflow(pending["review_id"])
    activate_short_profile(h, "3")
    recovered = h.runner.tick()
    assert recovered["recovered"] == recovered["completed"] == 1
    retained = h.store.read_assessment(h.config, RUN)
    assert canonical(retained["assessment"]) == canonical(captured["envelope"])
    assert retained["pins"]["profile_sha256"] == prior_config.profile_sha256
    assert retained["review"]["profile_mismatch"] == (prior_version != "3")
    assert h.ledger.inspect_workflow(pending["review_id"]) == usage
    assert len(prior_provider.calls) == 2 and not h.provider.calls
    assert len(private_selections(h, pending["review_id"])) == (1 if prior_version == "3" else 0)


@pytest.mark.parametrize("prior_version", ["1", "2"])
def test_prior_assessment_history_keeps_original_identity_after_v3_activation(integrated, prior_version):
    h = integrated
    if prior_version == "2":
        activate_v2(h)
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    assert h.runner.tick()["completed"] == 1
    previous = saved(h)
    activate_short_profile(h, "3")
    assert h.runner.tick()["admitted"] == 0 and not h.provider.calls
    old = h.store.read_assessment(h.config, RUN)
    assert old["assessment"] == previous["assessment"] and old["pins"] == previous["pins"]
    assert old["review"]["profile_mismatch"] and not old["review"]["revision_outdated"]
    h.ingest(15, 16)
    h.provider.plans.append("normal")
    assert h.runner.tick()["completed"] == 1
    current = saved(h)
    assert current["assessment"]["schema_version"] == "watch-agent-assessment-v3"
    assert table_count(h.store, "Policies") == 1 and table_count(h.store, "Assessments") == 2
    history = h.store.read_history(h.config, RUN)["reviews"]
    assert [item["pins"]["profile_sha256"] for item in history] == [
        profile_identity("3")["sha256"], profile_identity(prior_version)["sha256"]]
    assert h.store.read_assessment(h.config, RUN, previous["review_id"])["assessment"] == previous["assessment"]


@pytest.mark.parametrize("tamper", [
    "raw_hash", "catalogue_hash", "freeform", "measurement", "bound", "profile", "invocation", "missing",
])
def test_v3_private_selection_rejection_fails_closed(integrated_v3, tamper):
    h = integrated_v3
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    attempted = []

    def execute(context, guard, sink):
        def journal(kind, original):
            event = deepcopy(original)
            if kind == "proposal_observed":
                attempted.append(kind)
                if tamper == "missing":
                    return
                if tamper == "raw_hash":
                    event["model_selection_sha256"] = "f" * 64
                elif tamper == "catalogue_hash":
                    event["catalogue_sha256"] = "f" * 64
                elif tamper == "freeform":
                    event["model_selection"]["freeform"] = "not-retained"
                    event["model_selection_sha256"] = digest(event["model_selection"])
                elif tamper == "measurement":
                    event["catalogue"]["selected_facts"][0]["value"] = 2.01
                    event["catalogue_sha256"] = digest(event["catalogue"])
                elif tamper == "bound":
                    event["extra"] = "x" * 65536
                elif tamper == "profile":
                    event["profile_version"] = "2"
                else:
                    event["invocation_id"] = "f" * 32
            sink(kind, event)
        return h.engine.execute(context, guard, journal)

    result = WatchAgentRunner(h.config, h.store, h.analysis_store, execute).tick()
    assert attempted == ["proposal_observed"]
    assert result["status"] == "failed"
    assert private_selections(h, result["review_id"]) == []
    assert table_count(h.store, "Assessments") == 0
    assert len(h.provider.calls) == 2
    h.runner.tick()
    assert len(h.provider.calls) == 2


@pytest.mark.parametrize("mode", ["replay", "conflict", "different_validated_output", "lease_expired"])
def test_v3_selection_atomicity_and_fencing(integrated_v3, mode):
    h = integrated_v3
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    observed = []

    def execute(context, guard, sink):
        def journal(kind, event):
            if kind == "proposal_observed":
                observed.append(kind)
                if mode == "lease_expired":
                    h.clock[0] += timedelta(seconds=h.config.lease_seconds + 1)
                if mode in ("conflict", "different_validated_output"):
                    changed = deepcopy(event)
                    changed["model_selection"]["previous_assessment_relation"] = "indeterminate"
                    changed["model_selection_sha256"] = digest(changed["model_selection"])
                    changed["event_id"] = digest([
                        changed["review_id"], changed["invocation_id"], "proposal_observed",
                        changed["model_selection_sha256"], changed["catalogue_sha256"],
                    ])
                    if mode == "conflict":
                        sink(kind, event)
                    sink(kind, changed)
                    return
                sink(kind, event)
                if mode == "replay":
                    sink(kind, event)
                return
            sink(kind, event)
        return h.engine.execute(context, guard, journal)

    result = WatchAgentRunner(h.config, h.store, h.analysis_store, execute).tick()
    assert observed == ["proposal_observed"]
    assert result["status"] == ("available" if mode == "replay" else
                                "superseded" if mode == "lease_expired" else "failed")
    assert len(private_selections(h, result["review_id"])) == (0 if mode == "lease_expired" else 1)
    assert table_count(h.store, "Assessments") == (1 if mode == "replay" else 0)
    h.runner.tick()
    assert len(h.provider.calls) == 2
