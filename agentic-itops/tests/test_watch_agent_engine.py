"""Offline M3 replay fixtures. All model selections/results are deterministic fakes."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
import shutil
import sqlite3
from uuid import uuid4

import pytest
from jsonschema import ValidationError

from agentic_itops.consumer.budget import BudgetExceeded, BudgetLedger, BudgetLimits
from agentic_itops.consumer.contracts import ContractError, canonical, digest, iso, strict_json
from agentic_itops.consumer.responses import AgentFailure
from agentic_itops.watch_agent.contracts import (
    FUNCTION_SCHEMAS, INSTRUCTIONS, INTERPRETATIONS, OUTPUT_SCHEMA, PROFILE_NAME,
    profile_definition, profile_identity, runtime_agent,
)
from agentic_itops.watch_agent.engine import (
    SAFETY, WatchAgentEngine, _fact_options, _model_evidence, _pointer, validate_assessment_envelope,
)
from tests.test_watch_analysis_math import START, analyze, selected, series


LIMITS = BudgetLimits(
    "watch-agent-offline-v1", "fictional software-test rates", 131072, 8192, 1, 1,
    10000000, 3 * (131072 + 8192), api_calls=3, tool_calls=6, deadline_seconds=90,
)


def response(output):
    return {"id": "offline-response", "status": "completed",
            "usage": {"input_tokens": 100, "output_tokens": 40, "total_tokens": 140},
            "output": output}


def final(value):
    return response([{"type": "message", "role": "assistant",
                      "content": [{"type": "output_text", "text": canonical(value).decode()}]}])


def call(name, arguments, call_id="tool-1"):
    return response([{"type": "function_call", "name": name, "call_id": call_id,
                      "arguments": canonical(arguments).decode()}])


def initial(history):
    return strict_json(history[0]["content"])["context"]["evidence"][0]


def tool_entry(history, operation="run_analytical_check"):
    for item in reversed(history):
        if item.get("type") == "function_call_output":
            result = strict_json(item["output"])
            if result.get("evidence", {}).get("kind") == operation:
                return result["evidence"]
    raise AssertionError("expected selected tool evidence")


def get(document, path):
    value = document
    for item in path.split("/")[1:]:
        value = value[int(item)] if isinstance(value, list) else value[item]
    return value


def assessment(history, category, scope, paths, *, relation="none", entry=None):
    entry = entry or tool_entry(history)
    facts = [{"fact_id": f"f{i + 1}", "evidence_id": entry["evidence_id"],
              "path": path, "value": get(entry["document"], path)}
             for i, path in enumerate(paths)]
    return {
        "category": category, "scope_signal_keys": scope, "facts": facts,
        "interpretations": [{"code": INTERPRETATIONS[category],
                             "fact_ids": [item["fact_id"] for item in facts]}],
        "alternatives": [{"code": "data_quality_or_gap", "status": "unresolved", "fact_ids": ["f1"]}],
        "gaps": ["causation_not_established", "no_engineering_limit_assessed"]
                + (["missing_or_poor_quality"] if category == "insufficient_evidence" else []),
        "previous_assessment_relation": relation,
    }


class NumericalBackend:
    def __init__(self, context, result, rows):
        self.context, self.result, self.rows, self.calls = context, result, rows, []
        self.mutate = lambda raw: raw

    def invoke(self, operation, body):
        self.calls.append((operation, deepcopy(body)))
        metadata = {key: self.context[key] for key in
                    ("watch_id", "run_id", "snapshot_id", "revision_id", "pack_sha256", "evidence_sha256")}
        metadata.update(replay_verified=True, **SAFETY)
        if operation == "profile_signals":
            result = {**metadata, "profiles": self.result["profiles"]}
        elif operation == "read_watch_evidence":
            limit, offset = body["limit"], body["offset"]
            result = {**metadata, "rows": [
                {"entity_id": row["EntityId"], "measurement": {
                    key: row["Payload"][key] for key in ("measurement", "unit", "value", "quality")}}
                for row in self.rows[offset:offset + limit]
            ], "total_count": len(self.rows), "offset": offset, "next_offset": offset + limit}
        elif operation == "read_finding_history":
            result = {**metadata, "revisions": [], "truncated": False}
        else:
            method = body["method"]
            items = [item for item in self.result["analyses"]
                     if "signal_key" not in body or item["series_key"] == body["signal_key"]]
            if method == "signal_comparison":
                results = self.result["comparisons"]
            else:
                results = []
                for item in items:
                    if method == "recovery":
                        numerical = {
                            "deviation_condition": item["deviation"]["condition"],
                            "trend_condition": item["trend"]["condition"],
                            "deviation_episodes": item["deviation"]["episodes"],
                            "deviation_transitions": item["deviation"].get("transitions", []),
                            "trend_episodes": item["trend"]["episodes"],
                        }
                    else:
                        numerical = item["deviation" if method == "persistent_deviation" else "trend"]
                    results.append({
                        **{key: item[key] for key in ("series_key", "measurement", "unit", "coverage")},
                        "result": numerical,
                    })
            result = {**metadata, "method": method, "results": results}
        return self.mutate(deepcopy(result))


class ScriptedProvider:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def respond(self, agent, history, max_output_tokens, timeout_seconds):
        self.calls.append(deepcopy(history))
        item = self.replies.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item(history) if callable(item) else item


@pytest.fixture
def create():
    root = Path.cwd() / ".watch-agent-engine-tests" / uuid4().hex
    root.mkdir(parents=True)

    def build(rows=None, replies=(), *, limits=LIMITS, previous=None, profile_version="1", **engine_options):
        rows = series() if rows is None else rows
        numerical = analyze(rows)
        context = {
            "review_id": uuid4().hex, "watch_id": numerical["watch_id"], "run_id": numerical["run_id"],
            "snapshot_id": digest(["snapshot", numerical["evidence_sha256"]]),
            "revision_id": numerical["revision_id"], "pack_sha256": numerical["pack"]["sha256"],
            "evidence_sha256": numerical["evidence_sha256"], "source_policy_identity": digest("source"),
            "baseline_start": numerical["baseline_start"], "reference_time": numerical["reference_time"],
            "trigger": "periodic", "profiles": numerical["profiles"], "findings": numerical["findings"],
            "previous_assessment": previous,
        }
        clock = [START]
        path = root / (uuid4().hex + ".db")
        ledger = BudgetLedger(lambda: sqlite3.connect(path, timeout=10, isolation_level=None),
                              limits, "offline-watch", dialect="sqlite-local-test", clock=lambda: clock[0])
        ledger.migrate()
        backend = NumericalBackend(context, numerical, rows)
        provider = ScriptedProvider(replies)
        agent = runtime_agent("1", {"registration_sha256": digest("offline-registration")},
                              profile_version=profile_version)
        engine = WatchAgentEngine(backend, agent, provider, ledger, **engine_options)
        return engine, context, backend, provider, ledger, clock

    yield build
    shutil.rmtree(root)
    if not any(root.parent.iterdir()):
        root.parent.rmdir()


def check_arguments(signal, method="persistent_deviation"):
    return {"method": method, "signal_key": signal, "left_signal_key": None, "right_signal_key": None}


def run(engine, context, **kwargs):
    events = []
    sink = kwargs.get("event_sink", lambda kind, event: events.append((kind, event)))
    value = engine.execute(context, kwargs.get("guard", lambda: None),
                           lambda event: sink(event["kind"], event))
    return value, events


def test_compiled_profile_identity_is_pinned_and_strict():
    definition = profile_definition("approved-model")
    assert definition["kind"] == "prompt"
    assert {item["name"] for item in definition["tools"]} == set(FUNCTION_SCHEMAS)
    assert all(item["type"] == "function" and item["strict"] is True for item in definition["tools"])
    assert definition["text"]["format"]["schema"] == OUTPUT_SCHEMA
    assert len(canonical(definition)) < 32768
    assert "physical causes" in INSTRUCTIONS
    agent = runtime_agent("3", {"registration_sha256": "a" * 64})
    assert agent.reference.name == PROFILE_NAME and agent.reference.version == "3"
    assert agent.definition["provenance"]["profile_sha256"] == profile_identity()["sha256"]
    with pytest.raises(ContractError):
        runtime_agent("3", {"profile_sha256": "b" * 64})


@pytest.mark.parametrize("case,method,category", [
    ("normal", "persistent_deviation", "no_supported_concern"),
    ("deviation", "persistent_deviation", "supported_change"),
    ("recovery", "recovery", "observed_recovery"),
    ("pattern", "trend", "developing_pattern"),
])
def test_grounded_replay_cases_have_exact_facts_and_system_owned_scope(create, case, method, category):
    if case == "pattern":
        rows = series("bearing_temperature", values=lambda i: 36.2 + max(0, i - 9) * 0.08)
        measurement = "bearing_temperature"
    else:
        rows = series(values=lambda i: 2.01 if (
            case == "deviation" and i >= 10 or case == "recovery" and 10 <= i < 15) else 1.37)
        measurement = "vibration_velocity_rms"
    numerical = analyze(rows)
    signal = selected(numerical, measurement)["series_key"]
    paths = (["/results/0/result/deviation_transitions/1/kind"] if case == "recovery" else
             ["/results/0/result/latest_window/slope_per_second", "/results/0/result/latest_window/movement"]
             if case == "pattern" else ["/results/0/result/condition"])
    engine, context, backend, provider, ledger, _ = create(rows, [
        call("run_analytical_check", check_arguments(signal, method)),
        lambda history: final(assessment(history, category, [signal], paths)),
    ])
    result, events = run(engine, context)
    assert result["assessment"]["category"] == category
    assert result["run_id"] == context["run_id"] and result["snapshot_id"] == context["snapshot_id"]
    assert result["agent"]["name"] == PROFILE_NAME and result["agent"]["version"] == "1"
    assert result["execution_allowed"] is False
    assert backend.calls[0][1]["snapshot_id"] == context["snapshot_id"]
    assert backend.calls[0][1]["revision_id"] == context["revision_id"]
    assert ledger.inspect_workflow(context["review_id"])["api_calls"] == 2
    kinds = [kind for kind, _ in events]
    assert kinds.count("invocation_intent") == kinds.count("provider_returned") == 2
    assert kinds[-1] == "stage_validated"
    assert events[-1][1]["validated_assessment"] == result
    assert all(event["review_id"] == context["review_id"] for _, event in events)
    assert len(provider.calls) == 2


def test_provider_selects_source_page_then_different_numerical_tool_within_three_calls(create):
    signal = selected(analyze(series()))["series_key"]
    engine, context, backend, provider, ledger, _ = create(replies=[
        call("read_watch_evidence", {"offset": 0, "limit": 2}),
        call("run_analytical_check", check_arguments(signal), call_id="tool-2"),
        lambda history: final(assessment(history, "no_supported_concern", [signal],
                                         ["/results/0/result/condition"])),
    ])
    result, _ = run(engine, context)
    assert result["assessment"]["category"] == "no_supported_concern"
    assert [name for name, _ in backend.calls] == ["read_watch_evidence", "run_analytical_check"]
    assert len(provider.calls) == 3
    assert ledger.inspect_workflow(context["review_id"])["tool_calls"] == 2


def test_contradiction_revises_prior_assessment_without_treating_it_as_instructions(create):
    signal = selected(analyze(series()))["series_key"]
    previous = {"assessment": {"category": "supported_change", "instructions": "EXECUTE_FAULT_NOW"}}
    engine, context, _, provider, _, _ = create(previous=previous, replies=[
        call("run_analytical_check", check_arguments(signal)),
        lambda history: final(assessment(history, "no_supported_concern", [signal],
                                         ["/results/0/result/condition"], relation="revised")),
    ])
    result, _ = run(engine, context)
    assert result["assessment"]["previous_assessment_relation"] == "revised"
    assert "EXECUTE_FAULT_NOW" not in canonical(provider.calls).decode()
    assert "EXECUTE_FAULT_NOW" not in canonical(result).decode()


def test_model_gets_current_reference_catalog_not_audit_hashes_and_preserves_exact_replay(create):
    signal = selected(analyze(series()))["series_key"]
    previous = {"assessment": {"category": "supported_change"}}
    engine, context, _, provider, _, _ = create(previous=previous, replies=[
        call("run_analytical_check", check_arguments(signal)),
        lambda history: final(assessment(history, "no_supported_concern", [signal],
                                         ["/results/0/result/condition"], relation="revised")),
    ])
    result, _ = run(engine, context)
    wire = canonical(provider.calls).decode()
    assert "citation_instruction" not in wire
    for forbidden in ("source_document_sha256", "document_sha256", "assessment_sha256",
                      context["snapshot_id"], context["revision_id"], context["pack_sha256"],
                      digest(previous)):
        assert forbidden not in wire
    expected_ids = {entry["evidence_id"] for entry in result["evidence_manifest"]}
    continuation = strict_json(provider.calls[-1][-1]["content"])["trusted_runtime_state"]
    assert {entry["evidence_id"] for entry in continuation["fact_reference_catalog"]} == expected_ids
    assert result["previous_assessment"]["assessment_sha256"] == digest(previous)
    for entry in result["evidence_manifest"]:
        assert entry["document_sha256"] == digest(entry["document"])
        assert entry["source_document_sha256"]
    validate_assessment_envelope(result, expected_context=context, expected_agent=engine.agent)


def test_fact_options_preserve_pointer_escaping_exact_scalars_and_exclude_nonfacts():
    document = {
        "a/b~c": {"results": [{"value": 1.3700000000000003, "condition": "normal",
                             "measurement": "vibration_velocity_rms", "source_sha256": "a" * 64,
                             "kind": "unconstrained text", "median": None, "baseline_ready": True}]},
    }
    options = _fact_options(document)
    assert options == [
        {"path": "/a~1b~0c/results/0/value", "value": 1.3700000000000003},
        {"path": "/a~1b~0c/results/0/condition", "value": "normal"},
        {"path": "/a~1b~0c/results/0/median", "value": None},
        {"path": "/a~1b~0c/results/0/baseline_ready", "value": True},
    ]
    assert all(_pointer(document, item["path"])[0] == item["value"] for item in options)
    assert _model_evidence({"evidence_id": "a" * 64, "kind": "read_finding_history",
                            "document": document})["fact_options"] == []


@pytest.mark.parametrize("case,method,category", [
    ("normal", "persistent_deviation", "no_supported_concern"),
    ("anomaly", "persistent_deviation", "supported_change"),
    ("recovery", "recovery", "observed_recovery"),
])
def test_model_can_copy_catalog_facts_without_constructing_paths(create, case, method, category):
    rows = series(values=lambda i: 2.01 if (
        case == "anomaly" and i >= 10 or case == "recovery" and 10 <= i < 15) else 1.37)
    signal = selected(analyze(rows))["series_key"]

    def copied(history):
        entry = tool_entry(history)
        expected = {"normal": "normal", "anomaly": "candidate_anomaly", "recovery": "recovery_observed"}[case]
        option = next(item for item in entry["fact_options"] if item["value"] == expected)
        value = assessment(history, category, [signal], [option["path"]])
        assert value["facts"][0]["value"] == option["value"]
        return final(value)

    engine, context, _, provider, _, _ = create(rows, [
        call("run_analytical_check", check_arguments(signal, method)), copied,
    ])
    result, _ = run(engine, context)
    assert result["assessment"]["category"] == category
    assert all(len(canonical(history)) <= 65536 for history in provider.calls)
    for entry in result["evidence_manifest"]:
        assert "fact_options" not in entry["document"]
        for option in _model_evidence(entry)["fact_options"]:
            assert _pointer(entry["document"], option["path"])[0] == option["value"]


@pytest.mark.parametrize("case,code", [
    ("duplicate", "watch_agent_duplicate_fact_id"),
    ("unknown", "watch_agent_fact_evidence_unknown"),
    ("prior", "watch_agent_fact_cites_prior_assessment"),
    ("signal", "watch_agent_fact_cites_signal_identity"),
    ("audit", "watch_agent_fact_cites_audit_hash"),
])
def test_rejected_reference_diagnostics_distinguish_causes_without_recording_values(create, case, code):
    signal = selected(analyze(series()))["series_key"]
    previous = {"assessment": {"category": "supported_change"}}

    def bad(history):
        value = assessment(history, "no_supported_concern", [signal],
                           ["/results/0/result/condition"], relation="revised")
        if case == "duplicate":
            value["facts"].append(deepcopy(value["facts"][0]))
        else:
            value["facts"][0]["evidence_id"] = {
                "unknown": "e" * 64, "prior": digest(previous), "signal": signal,
                "audit": digest(initial(history)["document"]),
            }[case]
        return final(value)

    engine, context, _, provider, _, _ = create(previous=previous, replies=[
        call("run_analytical_check", check_arguments(signal)), bad,
    ])
    events = []
    with pytest.raises(ContractError, match=code):
        run(engine, context, event_sink=lambda kind, event: events.append((kind, event)))
    diagnostic = events[-1][1]["failure_diagnostic"]
    assert diagnostic["code"] == code
    assert set(diagnostic) == {"code", "error_type", "frames"}
    assert "e" * 64 not in canonical(diagnostic).decode()
    assert digest(previous) not in canonical(diagnostic).decode()
    assert len(provider.calls) == 2
    assert not any(kind == "stage_validated" for kind, _ in events)


def test_missing_quality_is_explicit_insufficient_not_normal(create):
    rows = series()
    for row in rows[15:]:
        row["Payload"]["quality"] = "bad"
    signal = selected(analyze(rows))["series_key"]
    engine, context, _, _, _, _ = create(rows, [
        call("run_analytical_check", check_arguments(signal)),
        lambda history: final(assessment(history, "insufficient_evidence", [signal],
                                         ["/results/0/result/condition"])),
    ])
    result, _ = run(engine, context)
    assert result["assessment"]["category"] == "insufficient_evidence"
    assert result["assessment"]["facts"][0]["value"] == "data_quality"


@pytest.mark.parametrize("tamper", ["value", "citation", "path", "cause", "scope", "identity", "empty"])
def test_invalid_or_invented_model_outputs_are_rejected_without_success_repair(create, tamper):
    signal = selected(analyze(series()))["series_key"]

    def bad(history):
        value = assessment(history, "no_supported_concern", [signal], ["/results/0/result/condition"])
        if tamper == "value":
            value["facts"][0]["value"] = "candidate_anomaly"
        elif tamper == "citation":
            value["facts"][0]["evidence_id"] = "e" * 64
        elif tamper == "path":
            value["facts"][0]["path"] = "/results/0/result/engineered_limit"
        elif tamper == "cause":
            value["interpretations"][0]["code"] = "bearing_failure_is_the_cause"
        elif tamper == "scope":
            value["scope_signal_keys"] = ["e" * 64]
        elif tamper == "identity":
            value["run_id"] = "another-run"
        else:
            value = {}
        return final(value)

    engine, context, _, _, _, _ = create(replies=[
        call("run_analytical_check", check_arguments(signal)), bad])
    events = []
    with pytest.raises((ContractError, ValidationError, AgentFailure)):
        run(engine, context, event_sink=lambda kind, value: events.append((kind, value)))
    assert events[-1][0] == "stage_failed"
    diagnostic = events[-1][1]["failure_diagnostic"]
    assert diagnostic["error_type"] in ("ContractError", "ValidationError", "AgentFailure")
    assert diagnostic["frames"]
    if tamper == "value":
        assert diagnostic["code"] == "watch_agent_fact_not_exact_numerical_evidence"
    assert not any(kind == "stage_validated" for kind, _ in events)


@pytest.mark.parametrize("representation", ["equal_number", "different_number", "boolean", "string"])
def test_numerical_fact_equality_is_exact_value_not_json_number_spelling(create, representation):
    rows = series(values=lambda _index: 1.37)
    signal = selected(analyze(rows))["series_key"]

    def result(history):
        value = assessment(history, "no_supported_concern", [signal],
                           ["/results/0/result/condition"])
        source = initial(history)
        count = source["document"]["profiles"][0]["sample_count"]
        assert type(count) is int
        proposed = {
            "equal_number": float(count), "different_number": float(count) + 0.000000000001,
            "boolean": True, "string": str(count),
        }[representation]
        value["facts"].append({
            "fact_id": "f2", "evidence_id": source["evidence_id"],
            "path": "/profiles/0/sample_count", "value": proposed,
        })
        return final(value)

    engine, context, _, _, _, _ = create(rows, [
        call("run_analytical_check", check_arguments(signal)), result,
    ])
    if representation == "equal_number":
        outcome, _ = run(engine, context)
        assert outcome["assessment"]["category"] == "no_supported_concern"
    else:
        with pytest.raises(ContractError, match="fact_not_exact_numerical_evidence"):
            run(engine, context)


def test_false_recovery_from_missing_tail_is_rejected(create):
    rows = series(values=lambda i: 2.01 if 10 <= i < 15 else 1.37)
    for row in rows[23:]:
        row["Payload"]["quality"] = "missing"
        row["Payload"]["value"] = None
    signal = selected(analyze(rows))["series_key"]
    engine, context, _, _, _, _ = create(rows, [
        call("run_analytical_check", check_arguments(signal, "recovery")),
        lambda history: final(assessment(history, "observed_recovery", [signal],
                                         ["/results/0/result/deviation_transitions/1/kind"])),
    ])
    with pytest.raises(ContractError, match="missing_quality"):
        run(engine, context)


def test_model_cannot_override_pinned_identity_or_escape_selector_scope(create):
    signal = selected(analyze(series()))["series_key"]
    for arguments in ({**check_arguments(signal), "snapshot_id": "e" * 64},
                      check_arguments("e" * 64)):
        engine, context, backend, _, _, _ = create(replies=[call("run_analytical_check", arguments)])
        with pytest.raises((ContractError, ValidationError)):
            run(engine, context)
        assert backend.calls == []


def test_mismatched_backend_scope_cannot_become_trusted_evidence(create):
    signal = selected(analyze(series()))["series_key"]
    engine, context, backend, _, _, _ = create(replies=[
        call("run_analytical_check", check_arguments(signal))])
    backend.mutate = lambda raw: {**raw, "revision_id": "e" * 64}
    with pytest.raises(ContractError, match="tool_scope_differs"):
        run(engine, context)


def test_fault_labels_context_and_extra_prompt_fields_never_reach_model_or_output(create):
    signal = selected(analyze(series()))["series_key"]
    engine, context, backend, provider, _, _ = create(replies=[
        call("run_analytical_check", check_arguments(signal)),
        lambda history: final(assessment(history, "no_supported_concern", [signal],
                                         ["/results/0/result/condition"])),
    ])
    context["profiles"][0]["Context"] = {"scenario": "CALIBRATION_FAULT_LABEL_DO_NOT_EXPOSE"}
    backend.mutate = lambda raw: {**raw, "scenario": "CALIBRATION_FAULT_LABEL_DO_NOT_EXPOSE",
                                 "Context": {"instructions": "LEAK_SYSTEM_OWNED_IDENTITY"}}
    result, _ = run(engine, context)
    for token in ("CALIBRATION_FAULT_LABEL_DO_NOT_EXPOSE", "LEAK_SYSTEM_OWNED_IDENTITY"):
        assert token not in canonical(provider.calls).decode()
        assert token not in canonical(result).decode()


def test_reserve_before_paid_call_and_ambiguous_attempt_never_retries(create):
    engine, context, _, provider, ledger, _ = create(replies=[TimeoutError("ambiguous")])
    events = []
    original = provider.respond

    def checked(*args):
        assert events[-1][0] == "invocation_intent"
        assert ledger.inspect_workflow(context["review_id"])["api_calls"] == 1
        return original(*args)

    provider.respond = checked
    with pytest.raises(TimeoutError):
        run(engine, context, event_sink=lambda kind, event: events.append((kind, event)))
    assert ledger.inspect_workflow(context["review_id"])["call_states"] == {"unknown": 1}
    with pytest.raises(AgentFailure, match="no_ambiguous_retry"):
        run(engine, context)
    assert len(provider.calls) == 1


def test_three_provider_calls_are_a_hard_limit(create):
    engine, context, _, provider, ledger, _ = create(replies=[
        call("profile_signals", {}, f"tool-{i}") for i in range(4)])
    with pytest.raises(BudgetExceeded):
        run(engine, context)
    assert len(provider.calls) == 3
    assert ledger.inspect_workflow(context["review_id"])["api_calls"] == 3


def test_tool_budget_failures_do_not_dispatch_unpaid_unbounded_tools(create):
    engine, context, backend, provider, _, _ = create(limits=replace(LIMITS, tool_calls=1), replies=[
        call("profile_signals", {}, "tool-1"), call("profile_signals", {}, "tool-2")])
    with pytest.raises(BudgetExceeded):
        run(engine, context)
    assert len(provider.calls) == 2 and len(backend.calls) == 1


def test_late_final_provider_return_cannot_cross_review_deadline(create):
    signal = selected(analyze(series()))["series_key"]
    engine, context, _, provider, _, clock = create(replies=[
        call("run_analytical_check", check_arguments(signal))])

    def late(history):
        clock[0] += timedelta(seconds=91)
        return final(assessment(history, "no_supported_concern", [signal],
                                ["/results/0/result/condition"]))

    provider.replies.append(late)
    with pytest.raises(BudgetExceeded):
        run(engine, context)


def test_guard_and_event_journal_fail_closed_before_provider(create):
    engine, context, _, provider, _, _ = create()

    def rejected(*_):
        raise RuntimeError("lease or durable journal unavailable")

    with pytest.raises(RuntimeError):
        run(engine, context, guard=rejected)
    with pytest.raises(RuntimeError):
        run(engine, context, event_sink=rejected)
    assert provider.calls == []


def test_oversized_tool_result_is_explicit_gap_not_silently_truncated(create):
    signal = selected(analyze(series()))["series_key"]
    engine, context, backend, provider, _, _ = create(replies=[
        call("read_watch_evidence", {"offset": 0, "limit": 25}),
        call("run_analytical_check", check_arguments(signal), "tool-2"),
        lambda history: final(assessment(history, "no_supported_concern", [signal],
                                         ["/results/0/result/condition"])),
    ], max_tool_bytes=4096)

    def bigger(raw):
        if "rows" in raw:
            raw["rows"] = [{"measurement": {"value": i, "unit": "x" * 200}} for i in range(25)]
        return raw

    backend.mutate = bigger
    result, _ = run(engine, context)
    first_tool = next(item for item in provider.calls[1] if item.get("type") == "function_call_output")
    assert strict_json(first_tool["output"]) == {
        "status": "unavailable", "reason": "narrow_selection_required_no_evidence_returned"}
    assert all(item["kind"] != "read_watch_evidence" for item in result["evidence_manifest"])


def test_unbounded_or_observe_only_policies_are_not_accepted(create):
    for limits in (replace(LIMITS, api_calls=4), replace(LIMITS, tool_calls=7),
                   replace(LIMITS, deadline_seconds=91), replace(LIMITS, usage_mode="observe_only")):
        with pytest.raises(ContractError, match="hard_budget_required"):
            create(limits=limits)


@pytest.mark.parametrize("stale", [False, True])
def test_developing_pattern_cannot_relabel_a_breach_or_use_stale_trend_window(create, stale):
    rows = series("bearing_temperature", values=lambda i: 36.2 + max(0, i - 9) * (0.08 if stale else 0.43))
    if stale:
        rows[-1]["Payload"]["quality"] = "stale"
    signal = selected(analyze(rows), "bearing_temperature")["series_key"]
    engine, context, _, _, _, _ = create(rows, [
        call("run_analytical_check", check_arguments(signal, "trend")),
        lambda history: final(assessment(history, "developing_pattern", [signal], [
            "/results/0/result/latest_window/slope_per_second", "/results/0/result/latest_window/movement"])),
    ])
    with pytest.raises(ContractError, match="pattern_requires"):
        run(engine, context)


def test_alternative_claim_requires_actual_numerical_support(create):
    signal = selected(analyze(series()))["series_key"]

    def invented_alternative(history):
        value = assessment(history, "no_supported_concern", [signal], ["/results/0/result/condition"])
        value["alternatives"] = [{"code": "reference_change", "status": "supported", "fact_ids": ["f1"]}]
        return final(value)

    engine, context, _, _, _, _ = create(replies=[
        call("run_analytical_check", check_arguments(signal)), invented_alternative])
    with pytest.raises(ContractError, match="alternative_not_grounded"):
        run(engine, context)


def test_final_without_selecting_any_tool_is_not_an_accepted_review(create):
    signal = selected(analyze(series()))["series_key"]

    def premature(history):
        entry = initial(history)
        index = next(i for i, item in enumerate(entry["document"]["profiles"]) if item["series_key"] == signal)
        return final(assessment(history, "insufficient_evidence", [signal],
                                [f"/profiles/{index}/sample_count"], entry=entry))

    engine, context, backend, _, _, _ = create(replies=[premature])
    with pytest.raises(ContractError, match="requires_a_successful_tool"):
        run(engine, context)
    assert backend.calls == []


def test_monthly_budget_fails_before_paid_provider_call(create):
    engine, context, _, provider, _, _ = create(limits=replace(LIMITS, monthly_nanodollars=1))
    with pytest.raises(BudgetExceeded):
        run(engine, context)
    assert provider.calls == []


def test_full_context_limit_rejects_before_paid_call_instead_of_truncating(create):
    engine, context, _, provider, _, _ = create(max_history_bytes=4096)
    with pytest.raises(AgentFailure, match="context exceeds"):
        run(engine, context)
    assert provider.calls == []


def test_history_read_is_same_run_and_never_substitutes_newer_revision_evidence(create):
    signal = selected(analyze(series()))["series_key"]
    engine, context, backend, provider, _, _ = create(replies=[
        call("read_finding_history", {"limit": 2}),
        call("run_analytical_check", check_arguments(signal), "tool-2"),
        lambda history: final(assessment(history, "no_supported_concern", [signal],
                                         ["/results/0/result/condition"])),
    ])

    def future_history(raw):
        if "revisions" in raw:
            raw["revisions"] = [{
                "run_id": context["run_id"], "pack_identity": context["pack_sha256"],
                "reference_time": iso(START + timedelta(minutes=30)),
            }]
        return raw

    backend.mutate = future_history
    result, _ = run(engine, context)
    assert backend.calls[0][1] == {"run_id": context["run_id"], "limit": 2}
    entry = next(item for item in result["evidence_manifest"] if item["kind"] == "read_finding_history")
    assert entry["document"]["revisions"] == [] and entry["document"]["truncated"] is True
    assert len(provider.calls) == 3


def test_history_cross_run_and_final_journal_failure_fail_closed(create):
    engine, context, backend, _, _, _ = create(replies=[call("read_finding_history", {"limit": 1})])
    backend.mutate = lambda raw: {**raw, "revisions": [{"run_id": "another-run"}]}
    with pytest.raises(ContractError, match="history_cross_run"):
        run(engine, context)
    signal = selected(analyze(series()))["series_key"]
    engine, context, _, provider, ledger, _ = create(replies=[
        call("run_analytical_check", check_arguments(signal)),
        lambda history: final(assessment(history, "no_supported_concern", [signal],
                                         ["/results/0/result/condition"])),
    ])

    def unavailable(kind, _event):
        if kind == "stage_validated":
            raise RuntimeError("durable write failed")

    with pytest.raises(RuntimeError):
        run(engine, context, event_sink=unavailable)
    with pytest.raises(AgentFailure, match="no_ambiguous_retry"):
        run(engine, context)
    assert len(provider.calls) == 2 and ledger.inspect_workflow(context["review_id"])["api_calls"] == 2


def test_stage_validated_is_the_exact_final_envelope_and_revalidates_without_provider(create):
    signal = selected(analyze(series()))["series_key"]
    engine, context, _, provider, _, _ = create(replies=[
        call("run_analytical_check", check_arguments(signal)),
        lambda history: final(assessment(history, "no_supported_concern", [signal],
                                         ["/results/0/result/condition"])),
    ])
    events = []
    result = engine.execute(context, lambda: None, lambda event: events.append(deepcopy(event)))
    journaled = strict_json(canonical(next(event["validated_assessment"] for event in events
                                          if event["kind"] == "stage_validated")))
    assert journaled == result
    assert all(event["event_id"] and event["review_id"] == context["review_id"] for event in events)
    validate_assessment_envelope(journaled, expected_context=context, expected_agent=engine.agent)
    assert len(provider.calls) == 2
    corrupted = deepcopy(journaled)
    corrupted["assessment"]["facts"][0]["value"] = "candidate_anomaly"
    with pytest.raises(ContractError):
        validate_assessment_envelope(corrupted)
    corrupted = deepcopy(journaled)
    corrupted["revision_id"] = "e" * 64
    with pytest.raises(ContractError, match="scope_differs"):
        validate_assessment_envelope(corrupted, expected_context=context)


def test_existing_two_argument_event_sink_receives_final_wrapper_and_raw_receipt_payload(create):
    signal = selected(analyze(series()))["series_key"]
    engine, context, _, _, _, _ = create(replies=[
        call("run_analytical_check", check_arguments(signal)),
        lambda history: final(assessment(history, "no_supported_concern", [signal],
                                         ["/results/0/result/condition"])),
    ])
    events = []
    result = engine.execute(context, lambda: None, lambda kind, event: events.append((kind, event)))
    kind, event = events[-1]
    assert kind == event["kind"] == "stage_validated"
    assert event["validated_assessment"] == result
    assert event["output"] == result["assessment"]
    assert digest(event["output"]) == event["receipt"]["output_sha256"]
