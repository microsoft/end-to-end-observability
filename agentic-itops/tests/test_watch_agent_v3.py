"""Profile 3 selections: real numerical witnesses, immutable replay, private rejection audit."""
from copy import deepcopy

import pytest
from jsonschema import Draft202012Validator, ValidationError

from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json
from agentic_itops.consumer.responses import AgentFailure
from agentic_itops.watch_agent.contracts import (
    INTERPRETATIONS, OUTPUT_SCHEMA, OUTPUT_VERSION, model_output, profile_contract,
    profile_definition, profile_identity, profile_version_for_sha256,
)
from agentic_itops.watch_agent.diagnostics import validate_selection_diagnostic
from agentic_itops.watch_agent.engine import validate_assessment_envelope
from tests.test_watch_agent_engine import call, create, final, initial, run, tool_entry
from tests.test_watch_agent_v2 import selected_check, selection as v2_selection, signal
from tests.test_watch_analysis_math import series


def selection(history, category="no_supported_concern", paths=None, **kwargs):
    value = v2_selection(history, category, paths or ["/results/0/result/condition"], **kwargs)
    for claim in value["interpretations"]:
        del claim["code"]
    if "coverage_unavailable" not in value["gaps"]:
        value["gaps"].append("coverage_unavailable")
    return value


def normal_reply(history):
    return final(selection(history))


def mixed_rows(case):
    rows = []
    for measurement in ("vibration_velocity_rms", "bearing_temperature", "speed", "active_power"):
        values = None
        if measurement == "vibration_velocity_rms":
            values = lambda index: 2.01 if (
                case == "change" and index >= 10 or case == "recovery" and 10 <= index < 15
            ) else 1.37
        elif measurement == "bearing_temperature" and case == "developing":
            values = lambda index: 36.2 + max(0, index - 9) * 0.08
        part = series(measurement, values=values)
        if measurement == "vibration_velocity_rms" and case == "insufficient":
            for row in part[15:]:
                row["Payload"]["quality"] = "bad"
        rows.extend(part)
    uncovered = series("speed")
    for row in uncovered:
        row["EventId"] = digest(["uncovered", row["EventId"]])
        row["Payload"].update(measurement="uncovered_pressure", unit="kPa")
        row["Context"]["measurement"].update(measurement="uncovered_pressure", unit="kPa")
    return rows + uncovered


def test_v3_schema_has_one_category_choice_and_preserves_frozen_compilers():
    assert OUTPUT_VERSION == "watch-agent-assessment-v3"
    assert profile_identity("1")["sha256"] == "ea89357ab41089c47297593958489fea1d94e075582c30de828175badb718cfb"
    assert profile_identity("2")["sha256"] == "81cc152355bd87994eb52dfb9481f0a23ecff1c323bd5a1e2f06855a5254f1fc"
    assert profile_version_for_sha256(profile_identity()["sha256"]) == "3"
    assert set(OUTPUT_SCHEMA["properties"]["interpretations"]["items"]["properties"]) == {"fact_refs"}
    assert "code" in profile_contract("2")["output_schema"]["properties"]["interpretations"]["items"]["properties"]
    for version in ("1", "2", "3"):
        definition = profile_definition("gpt-5-6-luna", profile_version=version)
        assert len(canonical(definition)) <= 32768
        assert definition["text"]["format"]["schema"] == profile_contract(version)["output_schema"]
    instructions = profile_contract("3")["instructions"]
    for requirement in (
        "Do not author interpretation code", "SAME sign", "field is exactly condition",
        "No INITIAL finding anywhere", "across retained", "THREE unique recovery evidence IDs",
        "SIX tool calls", "NINETY seconds", "ADDITIONAL allowed gap",
        "reference_change: positive candidate_anomaly; negative normal",
        "Each non-null option.signal_ref", "never a forced verdict",
    ):
        assert requirement in instructions


@pytest.mark.parametrize("case,method,category", [
    ("normal", "persistent_deviation", "no_supported_concern"),
    ("change", "persistent_deviation", "supported_change"),
    ("developing", "trend", "developing_pattern"),
    ("insufficient", "persistent_deviation", "insufficient_evidence"),
    ("recovery", "recovery", "observed_recovery"),
])
def test_v3_all_categories_use_real_numerical_witnesses_with_mixed_coverage(create, case, method, category):
    measurement = "bearing_temperature" if case == "developing" else "vibration_velocity_rms"
    paths = (["/results/0/result/deviation_transitions/1/kind"] if case == "recovery" else
             ["/results/0/result/latest_window/slope_per_second", "/results/0/result/latest_window/movement"]
             if case == "developing" else ["/results/0/result/condition"])
    engine, context, backend, provider, ledger, _ = create(
        mixed_rows(case), replies=[selected_check(method, measurement),
            lambda history: final(selection(history, category, paths, measurement=measurement))],
        profile_version="3",
    )
    result, events = run(engine, context)
    assert sum(item["coverage"] == "covered" for item in context["profiles"]) == 4
    assert any(item["coverage"] != "covered" for item in context["profiles"])
    assert result["assessment"]["category"] == category
    assert result["assessment"]["interpretations"][0]["code"] == INTERPRETATIONS[category]
    raw = model_output(result)
    assert all(set(claim) == {"fact_refs"} for claim in raw["interpretations"])
    assert "facts" not in raw and "coverage_unavailable" in raw["gaps"]
    assert backend.calls[0][1]["signal_key"] == result["assessment"]["scope_signal_keys"][0]
    assert result["receipts"][0]["output_sha256"] == digest(raw) != digest(result["assessment"])
    validate_assessment_envelope(strict_json(canonical(result)), expected_context=context, expected_agent=engine.agent)
    assert [kind for kind, _ in events][-2:] == ["proposal_observed", "stage_validated"]
    proposal = events[-2][1]
    validate_selection_diagnostic(proposal, expected_context=context)
    assert proposal["model_selection"] == raw
    assert proposal["invocation_id"] == result["receipts"][0]["invocation_id"]
    assert proposal["diagnostic_only"] is True and proposal["execution_allowed"] is False
    assert all(item["binding"] == "current" for item in proposal["catalogue"]["selected_facts"])
    assert not any(key in canonical(proposal).decode() for key in ('"value":', '"document":', '"Context":'))
    assert ledger.inspect_workflow(context["review_id"])["api_calls"] == len(provider.calls) == 2
    assert ledger.inspect_workflow(context["review_id"])["tool_calls"] == 1


@pytest.mark.parametrize("case,error", [
    ("unsupported_change", "supported_change_not_grounded"),
    ("false_recovery", "recovery_not_observed"),
    ("false_pattern", "pattern_requires_approved_slope_and_movement"),
    ("scope", "fact_outside_assessed_signals"),
    ("unknown_scope", "signal_reference_unknown"),
    ("duplicate_scope", "assessment_scope_invalid"),
    ("unknown_fact", "fact_reference_unknown"),
    ("wrong_normal_witness", "normal_requires_exact_checked_conditions"),
    ("alternative", "alternative_not_grounded"),
    ("missing_gap", "evidence_gap_required"),
    ("prior_contradiction", "previous_relation_invalid"),
])
def test_schema_valid_rejections_retain_private_selection_before_semantics(create, case, error):
    raw_selection, events = {}, []

    def propose(history):
        value = selection(history)
        if case == "unsupported_change":
            value["category"] = "supported_change"
        elif case == "false_recovery":
            value["category"] = "observed_recovery"
        elif case == "false_pattern":
            value["category"] = "developing_pattern"
        elif case == "scope":
            value["scope_signal_keys"] = [signal(history, "speed")]
        elif case == "unknown_scope":
            value["scope_signal_keys"] = ["s9999"]
        elif case == "duplicate_scope":
            value["scope_signal_keys"] *= 2
        elif case == "unknown_fact":
            value["interpretations"][0]["fact_refs"] = ["e7f999"]
        elif case == "wrong_normal_witness":
            value = selection(history, paths=["/results/0/result/baseline/median"])
        elif case == "alternative":
            value["alternatives"][0].update(code="reference_change", status="supported")
        elif case == "missing_gap":
            value["category"] = "insufficient_evidence"
            value["gaps"] = ["causation_not_established", "no_engineering_limit_assessed"]
        else:
            value["previous_assessment_relation"] = "consistent"
        assert Draft202012Validator(OUTPUT_SCHEMA).is_valid(value)
        raw_selection.update(value)
        return final(value)

    prior = {"category": "supported_change"} if case == "prior_contradiction" else None
    engine, context, _, provider, ledger, _ = create(
        mixed_rows("normal"), [selected_check(), propose], profile_version="3", previous=prior)
    with pytest.raises(ContractError, match=error):
        run(engine, context, event_sink=lambda kind, event: events.append((kind, event)))
    assert [kind for kind, _ in events][-2:] == ["proposal_observed", "stage_failed"]
    proposal = events[-2][1]
    validate_selection_diagnostic(proposal, expected_context=context)
    assert proposal["model_selection"] == raw_selection
    assert proposal["model_selection_sha256"] == digest(raw_selection)
    assert not any(kind == "stage_validated" for kind, _ in events)
    assert events[-1][1]["failure_diagnostic"]["code"] == "watch_agent_" + error
    assert ledger.inspect_workflow(context["review_id"])["api_calls"] == len(provider.calls) == 2
    if case == "unknown_fact":
        assert proposal["catalogue"]["selected_facts"][0] == {
            "fact_ref": "e7f999", "binding": "unknown", "evidence_ref": None, "signal_ref": None, "path": None,
        }


@pytest.mark.parametrize("case", ["interpretation_code", "freeform"])
def test_schema_invalid_output_is_not_retained_or_repaired(create, case):
    def invalid(history):
        value = selection(history)
        if case == "interpretation_code":
            value["interpretations"][0]["code"] = INTERPRETATIONS[value["category"]]
        else:
            value["private_note"] = "never retain arbitrary provider prose"
        return final(value)

    engine, context, _, provider, _, _ = create(
        replies=[selected_check(), invalid], profile_version="3")
    events = []
    with pytest.raises(ValidationError):
        run(engine, context, event_sink=lambda kind, event: events.append((kind, event)))
    assert not any(kind in ("proposal_observed", "stage_validated") for kind, _ in events)
    assert b"arbitrary provider prose" not in canonical([event for _, event in events])
    assert len(provider.calls) == 2


def test_history_selection_is_retained_as_non_citeable_not_promoted_to_fact(create):
    def invalid(history):
        value = selection(history, "insufficient_evidence", ["/profile_count"], entry=initial(history))
        value["interpretations"][0]["fact_refs"] = ["e2f1"]
        return final(value)

    engine, context, _, _, _, _ = create(profile_version="3", replies=[
        call("read_finding_history", {"limit": 1}), invalid])
    events = []
    with pytest.raises(ContractError, match="fact_reference_unknown"):
        run(engine, context, event_sink=lambda kind, event: events.append((kind, event)))
    proposal = next(event for kind, event in events if kind == "proposal_observed")
    assert proposal["catalogue"]["selected_facts"][0] == {
        "fact_ref": "e2f1", "binding": "history_non_citeable", "evidence_ref": "e2", "signal_ref": None, "path": None,
    }
    validate_selection_diagnostic(proposal)


def test_private_retention_failure_fails_closed_without_second_write_or_paid_retry(create):
    engine, context, _, provider, ledger, _ = create(
        profile_version="3", replies=[selected_check(), normal_reply])
    events = []

    def fail(kind, event):
        events.append((kind, event))
        if kind == "proposal_observed":
            raise OSError("private database failure text must not be logged")

    with pytest.raises(OSError):
        run(engine, context, event_sink=fail)
    assert [kind for kind, _ in events].count("proposal_observed") == 1
    assert not any(kind == "stage_validated" for kind, _ in events)
    assert b"private database failure" not in canonical([event for _, event in events])
    assert ledger.inspect_workflow(context["review_id"])["api_calls"] == len(provider.calls) == 2
    with pytest.raises(AgentFailure, match="already_attempted"):
        run(engine, context)
    assert len(provider.calls) == 2


@pytest.mark.parametrize("boundary", ["raw", "resolved", "manifest"])
def test_v3_raw_receipt_resolved_semantics_and_manifest_remain_independently_bound(create, boundary):
    engine, context, _, _, _, _ = create(profile_version="3", replies=[selected_check(), normal_reply])
    result, _ = run(engine, context)
    mutated = deepcopy(result)
    if boundary == "raw":
        mutated["model_assessment"]["gaps"].append("comparison_unavailable")
    elif boundary == "resolved":
        mutated["assessment"]["interpretations"][0]["code"] = INTERPRETATIONS["supported_change"]
    else:
        mutated["evidence_manifest"][1]["model_reference"] = "e3"
    with pytest.raises(ContractError):
        validate_assessment_envelope(mutated, expected_context=context)


def test_v3_third_turn_uses_current_reference_catalogue_and_unchanged_budgets(create):
    engine, context, _, provider, ledger, _ = create(profile_version="3", replies=[
        call("read_watch_evidence", {"offset": 0, "limit": 2}),
        selected_check(call_id="second"), normal_reply])
    result, events = run(engine, context)
    assert model_output(result)["interpretations"][0]["fact_refs"][0].startswith("e3f")
    assert ledger.inspect_workflow(context["review_id"])["api_calls"] == 3
    assert ledger.inspect_workflow(context["review_id"])["tool_calls"] == 2
    proposal = next(event for kind, event in events if kind == "proposal_observed")
    assert [entry["model_reference"] for entry in proposal["catalogue"]["evidence"]] == ["e1", "e2", "e3"]
    assert all(len(canonical(history)) + len(canonical(OUTPUT_SCHEMA)) <= 65536 for history in provider.calls)


@pytest.mark.parametrize("case,error", [
    ("retained_bad_quality", "missing_quality_is_not_normal_or_recovery"),
    ("unrelated_active_finding", "open_finding_is_not_normal_or_recovered"),
])
def test_v3_retains_conservative_quality_and_global_open_finding_guards(create, case, error):
    rows = mixed_rows("normal")
    if case == "retained_bad_quality":
        rows[15]["Payload"]["quality"] = "bad"
    else:
        rows = [row for row in rows if row["Payload"]["measurement"] != "active_power"]
        rows += series("active_power", values=lambda index: 290 if index >= 10 else 242)
    engine, context, _, _, _, _ = create(
        rows, [selected_check(), normal_reply], profile_version="3")
    events = []
    with pytest.raises(ContractError, match=error):
        run(engine, context, event_sink=lambda kind, event: events.append((kind, event)))
    assert [kind for kind, _ in events][-2:] == ["proposal_observed", "stage_failed"]


def test_v3_repeated_citations_share_server_assigned_fact_ids(create):
    def repeated(history):
        value = selection(history)
        value["interpretations"][0]["fact_refs"] *= 2
        return final(value)

    engine, context, _, _, _, _ = create(profile_version="3", replies=[selected_check(), repeated])
    result, events = run(engine, context)
    assert len(result["assessment"]["facts"]) == 1
    assert result["assessment"]["interpretations"][0]["fact_ids"] == ["f1", "f1"]
    assert result["assessment"]["alternatives"][0]["fact_ids"] == ["f1"]
    assert len(events[-2][1]["catalogue"]["selected_facts"]) == 1
    validate_assessment_envelope(result, expected_context=context)


def test_v3_diagnostic_keeps_more_than_twelve_refs_without_relaxing_assessment_limit(create):
    def excessive(history):
        value = selection(history)
        first = value["interpretations"][0]["fact_refs"][0]
        options = initial(history)["fact_options"] + tool_entry(history)["fact_options"]
        remaining = [item["fact_ref"] for item in options if item["fact_ref"] != first
                     and item["signal_ref"] in (None, value["scope_signal_keys"][0])][:12]
        assert len(remaining) == 12
        value["interpretations"][0]["fact_refs"] = [first] + remaining[:11]
        value["alternatives"][0]["fact_refs"] = remaining[-1:]
        return final(value)

    engine, context, _, provider, _, _ = create(profile_version="3", replies=[selected_check(), excessive])
    events = []
    with pytest.raises(ContractError, match="fact_reference_limit"):
        run(engine, context, event_sink=lambda kind, event: events.append((kind, event)))
    proposal = next(event for kind, event in events if kind == "proposal_observed")
    validate_selection_diagnostic(proposal)
    assert len(proposal["catalogue"]["selected_facts"]) == 13
    assert len(provider.calls) == 2 and events[-1][0] == "stage_failed"
