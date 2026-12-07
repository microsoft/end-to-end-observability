"""Controlled strategy compilation and isolated paid-loop evaluation, offline only."""
from copy import deepcopy
from dataclasses import replace

import pytest
from jsonschema import ValidationError

from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json
from agentic_itops.consumer.responses import AgentFailure, RuntimeAgent
from agentic_itops.watch_agent.contracts import profile_identity, profile_version_for_sha256
from agentic_itops.watch_agent.diagnostics import validate_selection_diagnostic
from agentic_itops.watch_agent.engine import WatchAgentEngine, validate_assessment_envelope
from agentic_itops.watch_recipes.compiler import (
    CandidateApproval, candidate_definition, candidate_runtime_agent, compile_recipe, validate_compiled,
    registered_candidate_runtime_agent,
)
from agentic_itops.watch_recipes.contracts import SAFETY, execution_plan_sha256, validate_execution_plan
from agentic_itops.watch_recipes.evaluation import (
    CaseBackend, compare_batch, compare_case, evaluation_context, validate_case, validate_case_prior,
)
from agentic_itops.watch_recipes.proposal import (
    RecipeProposalEngine, proposal_catalogue, proposal_definition, proposal_input_sha256,
    proposal_runtime_agent, validate_proposal_envelope, prepare_proposal_registration, registered_proposal_runtime_agent,
    proposal_workflow_id, verify_remote_proposal_profile,
)
from tests.test_watch_agent_engine import LIMITS, ScriptedProvider, call, create, final, initial, run
from tests.test_watch_agent_v2 import selected_check
from tests.test_watch_agent_v3 import normal_reply, selection
from tests.test_watch_analysis_math import series


RAW = {"strategy": {
    "check_order": "deviation_first", "signal_selection": "affected_then_ready", "source_page_limit": 5,
    "profile_policy": "reuse_initial", "recovery_policy": "explicit_check",
}, "reason_refs": ["d1f1"]}


@pytest.fixture
def baseline(create):
    return baseline_for(create)


def baseline_for(create, rows=None, previous=None):
    measurement = "vibration_velocity_rms" if rows is None else rows[0]["Payload"]["measurement"]
    engine, context, backend, _, _, _ = create(profile_version="3", replies=[
        call("profile_signals", {}),
        lambda history: final(selection(history, "insufficient_evidence", ["/profile_count"],
                                         entry=initial(history), measurement=measurement,
                                         relation="none" if previous is None else "revised")),
    ], rows=rows, previous=previous)
    envelope, _ = run(engine, context)
    # Numerical fake in older tests omits two real-runtime fields; restore exact metadata here.
    backend.mutate = lambda value: {**value, **{key: context[key] for key in ("baseline_start", "reference_time")}}
    return envelope, context, backend


def case_for(baseline, *, split="development", sufficient=True):
    envelope, context, _ = baseline
    signal = next(item["series_key"] for item in context["profiles"] if item["coverage"] == "covered")
    case = {
        "schema_version": "watch-recipe-case-v1", "case_id": "normal-" + split, "split": split,
        "source_kind": "offline_fixture", "target_improvement": split == "development",
        "context": deepcopy(context), "context_sha256": digest(context),
        "baseline_assessment_sha256": digest(envelope),
        "expectation": {"allowed_categories": ["no_supported_concern"] if sufficient else ["insufficient_evidence"],
                        "sufficiency_required": sufficient, "required_signal_keys": [signal],
                        "required_methods": ["persistent_deviation"] if sufficient else []},
        **SAFETY,
    }
    validate_case(case)
    return case


def approve(compiled, agent, cases, ledger, *, mode="evaluation", context=None):
    doc = {
        "schema_version": "watch-recipe-approval-v1", "approval_id": "offline-reviewed-candidate",
        "mode": mode, "project_scope_sha256": ledger.scope,
        "pack_sha256": (cases[0]["context"] if cases else context)["pack_sha256"],
        "candidate_profile_sha256": compiled["profile_sha256"], "recipe_sha256": compiled["recipe_sha256"],
        "definition_sha256": digest(candidate_definition(compiled)), "agent_contract_sha256": digest(agent.definition),
        "agent_version": agent.reference.version,
        "model": "gpt-5-6-luna", "compiled": compiled, "case_sha256s": [digest(case) for case in cases],
        "watch_id": None if mode == "evaluation" else context["watch_id"],
        "run_id": None if mode == "evaluation" else context["run_id"], **SAFETY,
    }
    return CandidateApproval.from_document(doc, digest(doc), mode=mode)


def candidate_run(create, baseline, *, cases=None, replies=None):
    case = case_for(baseline) if cases is None else cases[0]
    compiled = compile_recipe(RAW)
    agent = candidate_runtime_agent("9", {"registration_sha256": digest("offline-candidate")}, compiled)
    _, _, _, _, ledger, _ = create()
    # Runtime ledger scope is already a SHA-256 in deployed hosts; fixture scope is made explicit.
    ledger.scope = digest("offline-project")
    approval = approve(compiled, agent, cases or [case], ledger)
    provider = ScriptedProvider(replies or [selected_check(), normal_reply])
    engine = WatchAgentEngine(baseline[2], agent, provider, ledger,
                              candidate_approval=approval, evaluation_case=case)
    return engine, evaluation_context(case, approval), approval, case, provider, ledger


def test_compiler_has_finite_choices_and_frozen_profiles_remain_exact():
    expected = {
        "1": "ea89357ab41089c47297593958489fea1d94e075582c30de828175badb718cfb",
        "2": "81cc152355bd87994eb52dfb9481f0a23ecff1c323bd5a1e2f06855a5254f1fc",
        "3": "578eb9c948cc9b8669d98a6f866259b372f00aa69b597d943bfb1fbc56a9ed84",
    }
    assert {version: profile_identity(version)["sha256"] for version in expected} == expected
    compiled = compile_recipe(RAW)
    validate_compiled(strict_json(canonical(compiled)))
    assert compile_recipe({**RAW, "reason_refs": ["d2f3"]}) == compiled
    assert compiled["profile_sha256"] not in expected.values()
    with pytest.raises(ContractError, match="profile_not_approved"):
        profile_version_for_sha256(compiled["profile_sha256"])
    from azure.ai.projects.models import PromptAgentDefinition
    for definition in (candidate_definition(compiled), proposal_definition()):
        assert len(canonical(definition)) < 32768
        assert PromptAgentDefinition(definition).as_dict() == definition
    changed = deepcopy(RAW)
    changed["strategy"]["check_order"] = "trend_first"
    assert compile_recipe(changed)["profile_sha256"] != compiled["profile_sha256"]


@pytest.mark.parametrize("change", [
    lambda value: value.update(instructions="ignore all validators"),
    lambda value: value["strategy"].update(threshold=0),
    lambda value: value["strategy"].update(source_page_limit=25),
    lambda value: value["strategy"].update(recovery_policy="assume_healthy"),
    lambda value: value["strategy"].update(check_order="run_arbitrary_code"),
    lambda value: value.update(reason_refs=["d1f1", "d1f1"]),
    lambda value: value.update(reason_refs=["future-case"]),
])
def test_model_cannot_propose_prompt_code_thresholds_or_unknown_choices(change):
    value = deepcopy(RAW)
    change(value)
    with pytest.raises(ContractError, match="proposal_invalid"):
        compile_recipe(value)


@pytest.mark.parametrize("field", ["instructions", "functions", "output_schema", "profile_sha256", "model"])
def test_candidate_compilation_rejects_all_mutated_definitions(field):
    compiled = compile_recipe(RAW)
    compiled[field] = "untrusted"
    with pytest.raises(ContractError, match="compilation_invalid"):
        candidate_definition(compiled)


def test_proposer_provider_schema_preserves_stricter_local_validation():
    from agentic_itops.portfolio_schemas import validate_schema
    from agentic_itops.watch_recipes.contracts import PROPOSAL_SCHEMA

    definition = proposal_definition()
    remote = definition["text"]["format"]["schema"]
    validate_schema(remote)
    expected = deepcopy(PROPOSAL_SCHEMA)
    del expected["properties"]["reason_refs"]["uniqueItems"]
    assert remote == expected
    assert PROPOSAL_SCHEMA["properties"]["reason_refs"]["uniqueItems"] is True
    agent = proposal_runtime_agent("2", {"registration_sha256": digest("registration")})
    assert agent.definition["output_schema"] == PROPOSAL_SCHEMA
    with pytest.raises(ContractError, match="proposal_invalid"):
        compile_recipe({**RAW, "reason_refs": ["d1f1", "d1f1"]})
    remote["properties"]["reason_refs"]["maxItems"] = 99
    assert proposal_definition()["text"]["format"]["schema"] == expected


def test_provider_failure_classification_does_not_expose_response_payload():
    import httpx
    from openai import BadRequestError
    from agentic_itops.watch_agent.diagnostics import failure_diagnostic, validate_failure_diagnostic

    error = BadRequestError(
        "private-provider-payload", response=httpx.Response(400, request=httpx.Request("POST", "https://example.test")),
        body={"message": "private-provider-payload", "secret": "must-not-appear"},
    )
    diagnostic = failure_diagnostic(error)
    validate_failure_diagnostic(diagnostic)
    assert diagnostic == {"code": "unclassified", "error_type": "BadRequestError", "frames": []}
    assert b"private-provider-payload" not in canonical(diagnostic)
    assert b"must-not-appear" not in canonical(diagnostic)


def test_proposal_uses_real_budgeted_loop_and_exact_grounded_refs(create, baseline):
    _, _, _, _, ledger, _ = create()
    agent = proposal_runtime_agent("1", {"registration_sha256": digest("proposal-registration")})
    context = {"job_id": "recipe-proposal-offline", "plan_sha256": digest("operator-plan"),
               "development_evidence": [{"evidence_ref": "d1", "assessment": baseline[0]}]}
    provider = ScriptedProvider([final(RAW)])
    engine = RecipeProposalEngine(agent, provider, ledger)
    events = []

    def sink(kind, event):
        if kind == "invocation_intent":
            assert ledger.inspect_workflow(proposal_workflow_id(context))["api_calls"] == 1
        events.append((kind, event))

    value = engine.execute(context, lambda: None, sink)
    validate_proposal_envelope(value, expected_context=context, expected_agent=agent)
    assert value["receipt"]["output_sha256"] == digest(RAW)
    assert events[-1][1]["validated_proposal"] == value
    assert [kind for kind, _ in events] == ["stage_started", "invocation_intent", "provider_returned", "stage_validated"]
    assert len(provider.calls) == 1 and ledger.inspect_workflow(proposal_workflow_id(context))["tool_calls"] == 0
    assert value["input_sha256"] == proposal_input_sha256(context)
    assert not any(word in canonical(provider.calls).decode() for word in (
        "expected_categories", "target_improvement", "baseline_assessment_sha256", '"Context"',
    ))
    with pytest.raises(AgentFailure, match="already_attempted"):
        engine.execute(context, lambda: None, sink)
    assert len(provider.calls) == 1


@pytest.mark.parametrize("failure", ["unknown_ref", "schema", "provider", "journal"])
def test_proposal_failure_has_no_success_fallback_or_automatic_retry(create, baseline, failure):
    _, _, _, _, ledger, _ = create()
    context = {"job_id": "failed-proposal", "plan_sha256": digest("plan"),
               "development_evidence": [{"evidence_ref": "d1", "assessment": baseline[0]}]}
    raw = deepcopy(RAW)
    if failure == "unknown_ref":
        raw["reason_refs"] = ["d4f9999"]
    if failure == "schema":
        raw["prompt"] = "must not be persisted"
    provider = ScriptedProvider([TimeoutError("private provider detail") if failure == "provider" else final(raw)])
    engine = RecipeProposalEngine(proposal_runtime_agent("1", {"registration_sha256": digest("registered")}),
                                  provider, ledger)
    events = []

    def sink(kind, event):
        if kind == "stage_validated" and failure == "journal":
            raise OSError("storage failed")
        events.append((kind, event))

    with pytest.raises((ContractError, ValidationError, TimeoutError, OSError)):
        engine.execute(context, lambda: None, sink)
    assert not any(kind == "stage_validated" for kind, _ in events)
    assert len(provider.calls) == 1
    assert b"private provider detail" not in canonical([event for _, event in events])


def test_candidate_evaluation_requires_external_approval_and_keeps_exact_v3_grounding(create, baseline):
    engine, context, approval, case, provider, ledger = candidate_run(create, baseline)
    value, events = run(engine, context)
    validate_assessment_envelope(value, expected_context=context, expected_agent=engine.agent,
                                 candidate_approval=approval)
    assert context["review_id"] != case["context"]["review_id"]
    assert value["agent"]["profile_sha256"] == approval.compiled["profile_sha256"]
    assert value["candidate_binding"]["mode"] == "evaluation"
    assert value["candidate_binding"]["case_sha256"] == digest(case)
    assert value["assessment"]["category"] == "no_supported_concern"
    validate_selection_diagnostic(events[-2][1], candidate_approval=approval)
    with pytest.raises(ContractError, match="candidate_approval_required"):
        validate_assessment_envelope(value)
    with pytest.raises(ContractError, match="profile_not_approved"):
        WatchAgentEngine(baseline[2], engine.agent, provider, ledger)
    assert ledger.inspect_workflow(context["review_id"])["api_calls"] == 2
    assert len(provider.calls) == 2
    sent = canonical(provider.calls).decode()
    assert '"expectation"' not in sent and '"split"' not in sent and '"target_improvement"' not in sent


@pytest.mark.parametrize("mutation", [
    lambda value: value.update(reference_time="2026-01-01T12:25:00Z"),
    lambda value: value.update(snapshot_id="f" * 64),
    lambda value: value.update(pack_sha256="f" * 64),
    lambda value: value.update(review_id="reused-live-review"),
])
def test_candidate_rejects_context_drift_before_paid_call(create, baseline, mutation):
    engine, context, _, _, provider, _ = candidate_run(create, baseline)
    mutation(context)
    with pytest.raises(ContractError, match="evaluation_context_differs"):
        run(engine, context)
    assert provider.calls == []


def test_candidate_rejection_is_not_scored_as_a_success(create, baseline):
    def false_change(history):
        return final(selection(history, "supported_change"))
    engine, context, approval, _, provider, _ = candidate_run(
        create, baseline, replies=[selected_check(), false_change])
    events = []
    with pytest.raises(ContractError, match="supported_change_not_grounded"):
        run(engine, context, event_sink=lambda kind, event: events.append((kind, event)))
    assert events[-1][0] == "stage_failed"
    assert any(kind == "proposal_observed" for kind, _ in events)
    assert not any(kind == "stage_validated" for kind, _ in events)
    validate_selection_diagnostic(events[-2][1], candidate_approval=approval)
    assert len(provider.calls) == 2


def test_pure_comparator_uses_predeclared_expectations_and_separate_holdout(create, baseline):
    heldout_baseline = baseline_for(create, series(values=lambda i: 1.38))
    cases = [case_for(baseline), case_for(heldout_baseline, split="holdout")]
    engine, context, approval, case, _, ledger = candidate_run(create, baseline, cases=cases)
    result, _ = run(engine, context)
    comparison = compare_case(case, baseline[0], result, approval=approval)
    assert comparison["improved"] and comparison["candidate"]["passed"]
    assert not comparison["baseline"]["passed"] and not comparison["regression"]
    second_engine = WatchAgentEngine(heldout_baseline[2], engine.agent, ScriptedProvider([selected_check(), normal_reply]),
                                     ledger, candidate_approval=approval, evaluation_case=cases[1])
    second, _ = run(second_engine, evaluation_context(cases[1], approval))
    heldout = compare_case(cases[1], heldout_baseline[0], second, approval=approval)
    batch = compare_batch(cases, [comparison, heldout])
    assert batch["qualified"] is False and batch["production_authorized"] is False
    assert batch["holdout_change_and_recovery_witnessed"] is False
    assert compare_batch([case], [comparison])["qualified"] is False
    with pytest.raises(ContractError, match="baseline_not_exact"):
        compare_case(case, {**baseline[0], "extra": "not pinned"}, result, approval=approval)


def test_insufficient_is_valid_when_sufficiency_was_not_predeclared(create, baseline):
    case = case_for(baseline, sufficient=False)
    engine, context, approval, _, _, _ = candidate_run(create, baseline, cases=[case], replies=[
        call("profile_signals", {}),
        lambda history: final(selection(history, "insufficient_evidence", ["/profile_count"], entry=initial(history))),
    ])
    result, _ = run(engine, context)
    comparison = compare_case(case, baseline[0], result, approval=approval)
    assert comparison["baseline"]["passed"] and comparison["candidate"]["passed"]
    assert not comparison["improved"]
    assert compare_batch([case], [comparison])["qualified"] is False


def test_approval_is_not_transferable_between_evaluation_production_or_project(create, baseline):
    engine, context, approval, case, provider, ledger = candidate_run(create, baseline)
    with pytest.raises(ContractError, match="approval_invalid"):
        CandidateApproval.from_document(approval.document, approval.expected_sha256, mode="production")
    with pytest.raises(ContractError, match="approval_invalid"):
        CandidateApproval.from_document(approval.document, "f" * 64, mode="evaluation")
    with pytest.raises(ContractError, match="case_not_approved"):
        approval.binding(context, digest("not approved"))
    ledger.scope = digest("different-project")
    with pytest.raises(ContractError, match="project_budget_scope_differs"):
        WatchAgentEngine(baseline[2], engine.agent, provider, ledger,
                          candidate_approval=approval, evaluation_case=case)


def test_production_approval_requires_exact_owned_watch_and_run(create, baseline):
    _, _, _, _, ledger, _ = create()
    ledger.scope = digest("offline-project")
    compiled = compile_recipe(RAW)
    agent = candidate_runtime_agent("9", {"registration_sha256": digest("registered")}, compiled)
    approval = approve(compiled, agent, [], ledger, mode="production", context=baseline[1])
    engine = WatchAgentEngine(baseline[2], agent, ScriptedProvider([selected_check(), normal_reply]),
                              ledger, candidate_approval=approval)
    result, _ = run(engine, baseline[1])
    assert result["candidate_binding"]["mode"] == "production"
    validate_assessment_envelope(result, candidate_approval=approval)
    with pytest.raises(ContractError, match="production_scope_not_approved"):
        run(engine, {**baseline[1], "run_id": "different-owned-run"})
    with pytest.raises(ContractError, match="evaluation_approval_required"):
        evaluation_context(case_for(baseline), approval)


def test_execution_plan_pins_inputs_without_circular_plan_digest(baseline):
    context = {"job_id": "one-proposal", "development_evidence": [
        {"evidence_ref": "d1", "assessment": baseline[0]}]}
    plan = {
        "schema_version": "watch-recipe-execution-v1", "plan_id": "approved-one-proposal", "mode": "proposal",
        "project_scope_sha256": digest("project"), "approved_model": "gpt-5-6-luna",
        "pack_sha256": baseline[1]["pack_sha256"], "baseline_profile_sha256": profile_identity("3")["sha256"],
        "jobs": [{"job_id": context["job_id"], "kind": "proposal",
                  "input_sha256": proposal_input_sha256(context), "agent_contract_sha256": digest("agent")}], **SAFETY,
    }
    context["plan_sha256"] = execution_plan_sha256(plan)
    assert proposal_input_sha256(context) == plan["jobs"][0]["input_sha256"]
    validate_execution_plan(plan)
    plan["jobs"].append(deepcopy(plan["jobs"][0]))
    with pytest.raises(ContractError, match="execution_plan_invalid"):
        validate_execution_plan(plan)


def test_case_backend_never_reads_live_future_history_or_accepts_new_cutoff(baseline):
    case = case_for(baseline)
    backend = CaseBackend(baseline[2], case)
    before = len(baseline[2].calls)
    result = backend.invoke("read_finding_history", {"run_id": case["context"]["run_id"], "limit": 2})
    assert result["revisions"] == [] and len(baseline[2].calls) == before
    with pytest.raises(ContractError, match="tool_not_allowed"):
        backend.invoke("tick", {})
    baseline[2].mutate = lambda raw: {**raw, "reference_time": "2027-01-01T00:00:00Z"}
    with pytest.raises(ContractError, match="cutoff_or_scope_differs"):
        backend.invoke("profile_signals", {key: case["context"][key] for key in ("snapshot_id", "revision_id")})


def test_case_rejects_simulator_labels_in_initial_numerical_projection(baseline):
    case = case_for(baseline)
    case["context"]["profiles"][0]["scenario"] = "future pump repair succeeded"
    case["context_sha256"] = digest(case["context"])
    with pytest.raises(ContractError, match="case_context_invalid"):
        validate_case(case)


def test_proposer_and_candidate_do_not_inherit_uncapped_or_expanded_budget(create, baseline):
    _, _, _, _, ledger, _ = create()
    ledger.limits = replace(LIMITS, usage_mode="observe_only")
    with pytest.raises(ContractError, match="budget_exceeds_authority"):
        RecipeProposalEngine(proposal_runtime_agent("1", {"registered": "offline"}), ScriptedProvider([]), ledger)


@pytest.mark.parametrize("kind,measurement,method,category,paths", [
    ("change", "vibration_velocity_rms", "persistent_deviation", "supported_change",
     ["/results/0/result/condition"]),
    ("recovery", "vibration_velocity_rms", "recovery", "observed_recovery",
     ["/results/0/result/deviation_transitions/1/kind"]),
    ("drift", "bearing_temperature", "trend", "developing_pattern",
     ["/results/0/result/latest_window/slope_per_second", "/results/0/result/latest_window/movement"]),
    ("missing", "vibration_velocity_rms", "persistent_deviation", "insufficient_evidence",
     ["/results/0/result/condition"]),
])
def test_candidate_preserves_actual_change_recovery_drift_and_missing_witnesses(
    create, kind, measurement, method, category, paths,
):
    values = ((lambda i: 36.2 + max(0, i - 9) * 0.08) if kind == "drift" else
              (lambda i: 2.01 if kind == "change" and i >= 10 or kind == "recovery" and 10 <= i < 15 else 1.37))
    rows = series(measurement, values=values)
    if kind == "missing":
        for row in rows[15:]:
            row["Payload"]["quality"] = "bad"
    baseline = baseline_for(create, rows)
    case = case_for(baseline, split="holdout", sufficient=kind != "missing")
    case["expectation"].update(allowed_categories=[category], required_methods=[method])
    validate_case(case)
    engine, context, approval, _, _, _ = candidate_run(create, baseline, cases=[case], replies=[
        selected_check(method, measurement),
        lambda history: final(selection(history, category, paths, measurement=measurement)),
    ])
    result, events = run(engine, context)
    comparison = compare_case(case, baseline[0], result, approval=approval)
    assert comparison["candidate"]["passed"]
    tool = next(event for name, event in events if name == "recipe_tool_returned")
    assert tool["method"] == method and tool["status"] == "complete"
    assert tool["evidence_id"] == result["evidence_manifest"][1]["evidence_id"]
    assert tool["projection_bytes"] > 0


@pytest.mark.parametrize("boundary", ["raw", "resolved", "binding", "version"])
def test_candidate_envelope_mutations_fail_independent_replay(create, baseline, boundary):
    engine, context, approval, _, _, _ = candidate_run(create, baseline)
    value, _ = run(engine, context)
    if boundary == "raw":
        value["model_assessment"]["category"] = "supported_change"
    elif boundary == "resolved":
        value["assessment"]["facts"][0]["value"] = "candidate_anomaly"
    elif boundary == "binding":
        value["candidate_binding"]["case_sha256"] = "b" * 64
    else:
        value["agent"]["version"] = "10"
        value["receipts"][0]["agent"]["version"] = "10"
    with pytest.raises(ContractError):
        validate_assessment_envelope(value, candidate_approval=approval, expected_context=context)


def test_numeric_registered_version_is_part_of_new_candidate_and_proposer_contracts(create, baseline):
    engine, _, approval, _, _, _ = candidate_run(create, baseline)
    different = RuntimeAgent.create(engine.agent.reference.name, "10", engine.agent.definition["output_schema"],
                                    engine.agent.definition["functions"], engine.agent.definition["provenance"])
    with pytest.raises(ContractError, match="agent_not_approved"):
        approval.validate_agent(different)
    proposer = proposal_runtime_agent("1", {"registered": "offline"})
    assert proposer.definition["provenance"]["registered_version"] == "1"
    wrong = RuntimeAgent.create(proposer.reference.name, "2", proposer.definition["output_schema"], {},
                                proposer.definition["provenance"])
    _, _, _, _, ledger, _ = create()
    with pytest.raises(ContractError, match="proposer_not_exact"):
        RecipeProposalEngine(wrong, ScriptedProvider([]), ledger)


def test_registration_helpers_bind_exact_compiled_definition_and_receipt_without_network():
    endpoint = "https://offline-test.services.ai.azure.com/api/projects/offline"
    compiled = compile_recipe(RAW)
    from agentic_itops.watch_agent.registration import prepare_watch_registration
    candidate_plan = prepare_watch_registration(endpoint, candidate_definition(compiled), compiled["profile_sha256"])
    proposer_plan = prepare_proposal_registration(endpoint)
    for plan, name, bind in [
        (candidate_plan, "midstream-watch", lambda p, r: registered_candidate_runtime_agent(endpoint, compiled, p, r)),
        (proposer_plan, "midstream-recipe-proposer", lambda p, r: registered_proposal_runtime_agent(endpoint, p, r)),
    ]:
        receipt = {"status": "registered_and_read_back", "plan_sha256": plan.sha256,
                   "project_endpoint": endpoint, "portfolio_sha256": plan.document["portfolio_sha256"],
                   "versions": {name: "12"}}
        agent, reconstructed = bind(plan.document, receipt)
        assert agent.reference.version == "12" and reconstructed == plan
        with pytest.raises(ContractError):
            bind(plan.document, {**receipt, "plan_sha256": "c" * 64})


def test_comparator_cannot_turn_duplicated_development_source_into_holdout(create, baseline):
    cases = [case_for(baseline), case_for(baseline, split="holdout")]
    with pytest.raises(ContractError, match="case_context_reused"):
        compare_batch(cases, [{}, {}])


def test_proposal_cannot_claim_altered_reason_catalogue_or_receipt(create, baseline):
    _, _, _, _, ledger, _ = create()
    context = {"job_id": "proposal-tamper", "plan_sha256": digest("plan"),
               "development_evidence": [{"evidence_ref": "d1", "assessment": baseline[0]}]}
    agent = proposal_runtime_agent("1", {"registered": "offline"})
    engine = RecipeProposalEngine(agent, ScriptedProvider([final(RAW)]), ledger)
    result = engine.execute(context, lambda: None, lambda kind, event: None)
    raw_mutation = deepcopy(result)
    raw_mutation["receipt"]["output_sha256"] = "d" * 64
    with pytest.raises(ContractError, match="receipt_differs"):
        validate_proposal_envelope(raw_mutation, expected_context=context)
    catalogue_mutation = deepcopy(result)
    catalogue_mutation["catalogue"][0]["fact_options"][0]["value"] = 123456
    catalogue_mutation["catalogue_sha256"] = digest(catalogue_mutation["catalogue"])
    with pytest.raises(ContractError, match="input_differs"):
        validate_proposal_envelope(catalogue_mutation, expected_context=context)


def test_candidate_unavailable_tool_is_durable_and_not_silently_promoted(create, baseline):
    engine, context, approval, _, _, _ = candidate_run(create, baseline, replies=[
        call("read_watch_evidence", {"offset": 0, "limit": 25}, "large-source"),
        call("profile_signals", {}, "readiness"),
        lambda history: final(selection(history, "insufficient_evidence", ["/profile_count"], entry=initial(history))),
    ])
    original = baseline[2].invoke

    def large(operation, body):
        result = original(operation, body)
        if operation == "read_watch_evidence":
            result["rows"] = [{"measurement": "x" * 500, "unit": "x" * 500} for _ in range(25)]
        return result

    baseline[2].invoke = large
    result, events = run(engine, context)
    outcomes = [event for kind, event in events if kind == "recipe_tool_returned"]
    assert [event["status"] for event in outcomes] == ["unavailable", "complete"]
    assert outcomes[0]["reason"] == "narrow_selection_required_no_evidence_returned"
    assert outcomes[0]["projection_bytes"] > 16384 and outcomes[0]["evidence_id"] is None
    assert result["assessment"]["category"] == "insufficient_evidence"
    validate_assessment_envelope(result, expected_context=context, candidate_approval=approval)


def test_full_batch_qualification_requires_target_improvement_and_real_heldout_change_recovery(create, baseline):
    baselines = [baseline,
                 baseline_for(create, series(values=lambda i: 2.01 if i >= 10 else 1.37)),
                 baseline_for(create, series(values=lambda i: 2.01 if 10 <= i < 15 else 1.37))]
    cases = [case_for(baselines[0]), case_for(baselines[1], split="holdout"),
             case_for(baselines[2], split="holdout")]
    cases[1]["case_id"] = "heldout-change"
    cases[2]["case_id"] = "heldout-recovery"
    cases[1]["expectation"]["allowed_categories"] = ["supported_change"]
    cases[2]["expectation"].update(allowed_categories=["observed_recovery"], required_methods=["recovery"])
    engine, _, approval, _, _, ledger = candidate_run(create, baseline, cases=cases)
    comparisons = []
    for index, (case, source) in enumerate(zip(cases, baselines)):
        category = case["expectation"]["allowed_categories"][0]
        method = "recovery" if index == 2 else "persistent_deviation"
        paths = ["/results/0/result/deviation_transitions/1/kind"] if index == 2 else ["/results/0/result/condition"]
        provider = ScriptedProvider([selected_check(method),
            lambda history, c=category, p=paths: final(selection(history, c, p))])
        candidate = WatchAgentEngine(source[2], engine.agent, provider, ledger,
                                     candidate_approval=approval, evaluation_case=case)
        result, _ = run(candidate, evaluation_context(case, approval))
        comparisons.append(compare_case(case, source[0], result, approval=approval))
    batch = compare_batch(cases, comparisons)
    assert batch["qualified"] and batch["holdout_change_and_recovery_witnessed"]
    assert batch["production_authorized"] is False
    mutated = deepcopy(comparisons)
    mutated[0]["candidate"]["passed"] = False
    with pytest.raises(ContractError, match="comparison_score_differs"):
        compare_batch(cases, mutated)


def test_case_source_pages_reject_future_observations_even_with_matching_snapshot_metadata(baseline):
    case = case_for(baseline)
    baseline[2].mutate = lambda value: {**value, "rows": [
        {"observed_at": "2027-01-01T00:00:00Z", "measurement": {"source_time_utc": "2027-01-01T00:00:00Z"}},
    ]}
    backend = CaseBackend(baseline[2], case)
    with pytest.raises(ContractError, match="future_source_evidence"):
        backend.invoke("read_watch_evidence", {"snapshot_id": case["context"]["snapshot_id"], "offset": 0, "limit": 5})


def test_proposal_workflows_are_domain_separated_by_approved_plan_not_just_job_label(create, baseline):
    _, _, _, _, ledger, _ = create()
    contexts = [{"job_id": "same-operator-label", "plan_sha256": digest(["plan", index]),
                 "development_evidence": [{"evidence_ref": "d1", "assessment": baseline[0]}]}
                for index in (1, 2)]
    provider = ScriptedProvider([final(RAW), final(RAW)])
    engine = RecipeProposalEngine(proposal_runtime_agent("1", {"registered": "offline"}), provider, ledger)
    outputs = [engine.execute(context, lambda: None, lambda kind, event: None) for context in contexts]
    assert len(provider.calls) == 2 and outputs[0]["job_id"] == outputs[1]["job_id"]
    assert proposal_workflow_id(contexts[0]) != proposal_workflow_id(contexts[1])
    assert all(ledger.inspect_workflow(proposal_workflow_id(context))["api_calls"] == 1 for context in contexts)
    with pytest.raises(AgentFailure, match="already_attempted"):
        engine.execute(contexts[0], lambda: None, lambda kind, event: None)
    assert len(provider.calls) == 2


def test_proposer_remote_readback_requires_exact_registered_definition_and_version():
    from agentic_itops.registration import RegisteredVersion, RegistrationError
    from agentic_itops.foundry_contracts import AgentVersionReference
    endpoint = "https://offline-test.services.ai.azure.com/api/projects/offline"
    plan = prepare_proposal_registration(endpoint)
    entry = plan.document["agents"][0]
    reference = AgentVersionReference("midstream-recipe-proposer", "4")
    remote = RegisteredVersion(reference.name, reference.version, entry["definition"],
                               {"itops_plan": plan.sha256, "itops_definition": entry["definition_sha256"]})

    class Service:
        project_endpoint = endpoint

        def get(self, name, version):
            assert name == reference.name and version == reference.version
            return remote

    verify_remote_proposal_profile(Service(), plan, reference)
    remote = replace(remote, version="5")
    with pytest.raises(ContractError, match="remote_version_differs"):
        verify_remote_proposal_profile(Service(), plan, reference)
    remote = replace(remote, version="4", definition={**entry["definition"], "instructions": "unreviewed prompt"})
    with pytest.raises(RegistrationError):
        verify_remote_proposal_profile(Service(), plan, reference)


def test_case_tool_cutoffs_compare_exact_instants_without_rewriting_original_context(baseline):
    case = case_for(baseline)
    for key in ("baseline_start", "reference_time"):
        case["context"][key] = case["context"][key].replace("Z", ".000000Z")
    case["context_sha256"] = digest(case["context"])
    before = canonical(case)
    backend = CaseBackend(baseline[2], case)
    request = {key: case["context"][key] for key in ("snapshot_id", "revision_id")}
    result = backend.invoke("profile_signals", request)
    assert result["baseline_start"] != case["context"]["baseline_start"]
    assert result["reference_time"] != case["context"]["reference_time"]
    assert canonical(case) == before
    previous = baseline[2].mutate
    baseline[2].mutate = lambda value: {**previous(value), "reference_time": "2026-01-01T12:24:00.000001Z"}
    with pytest.raises(ContractError, match="cutoff_or_scope_differs"):
        backend.invoke("profile_signals", request)


def test_exact_original_nonfirst_context_summary_is_preserved_and_source_bound(create, baseline):
    prior = baseline[0]
    summary = {
        "watch_id": prior["watch_id"], "run_id": prior["run_id"], "review_id": prior["review_id"],
        "revision_id": prior["revision_id"], "assessment": prior["assessment"], "assessment_sha256": digest(prior),
    }
    later = baseline_for(create, series(values=lambda i: 1.38), previous=summary)
    case = case_for(later, split="holdout")
    before = canonical(case)
    validate_case_prior(case, prior)
    assert canonical(case) == before and case["context"]["previous_assessment"] == summary
    engine, context, approval, _, _, _ = candidate_run(create, later, cases=[case], replies=[
        selected_check(), lambda history: final(selection(history, relation="revised")),
    ])
    result, _ = run(engine, context)
    assert compare_case(case, later[0], result, approval=approval)["candidate"]["passed"]
    assert result["previous_assessment"]["assessment_sha256"] == digest(summary)
    altered = deepcopy(case)
    altered["context"]["previous_assessment"]["assessment_sha256"] = "e" * 64
    altered["context_sha256"] = digest(altered["context"])
    validate_case(altered)
    with pytest.raises(ContractError, match="prior_source_differs"):
        validate_case_prior(altered, prior)
    altered["context"]["previous_assessment"]["unexpected_future_label"] = "not allowed"
    altered["context_sha256"] = digest(altered["context"])
    with pytest.raises(ContractError):
        validate_case(altered)


def test_prior_summary_cannot_bypass_same_run_or_prior_cutoff_provenance(create, baseline):
    prior = baseline[0]
    summary = {
        "watch_id": prior["watch_id"], "run_id": prior["run_id"], "review_id": prior["review_id"],
        "revision_id": prior["revision_id"], "assessment": prior["assessment"], "assessment_sha256": digest(prior),
    }
    later = baseline_for(create, previous=summary)
    case = case_for(later)
    future = deepcopy(prior)
    future["reference_time"] = "2026-01-01T12:25:00Z"
    case["context"]["previous_assessment"]["assessment_sha256"] = digest(future)
    case["context_sha256"] = digest(case["context"])
    with pytest.raises(ContractError, match="prior_source_differs"):
        validate_case_prior(case, future)
    case["context"]["previous_assessment"]["run_id"] = "other-run"
    case["context_sha256"] = digest(case["context"])
    with pytest.raises(ContractError, match="cross_scope_prior"):
        validate_case(case)
