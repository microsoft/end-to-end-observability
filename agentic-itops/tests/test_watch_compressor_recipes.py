"""Offline named-baseline recipe contracts; no live registration or model calls."""
from copy import deepcopy

import pytest
from jsonschema import ValidationError

from agentic_itops.consumer.contracts import ContractError, canonical, digest
from agentic_itops.watch_agent.binding import previous_assessment_summary
from agentic_itops.watch_agent.contracts import COMPRESSOR_PROFILE_NAME, profile_contract
from agentic_itops.watch_agent.diagnostics import validate_selection_diagnostic
from agentic_itops.watch_agent.engine import WatchAgentEngine, validate_assessment_envelope
from agentic_itops.watch_recipes.compiler import (
    CandidateApproval, candidate_definition, candidate_runtime_agent, compile_recipe,
    registered_candidate_runtime_agent, validate_compiled,
)
from agentic_itops.watch_recipes.contracts import (
    MODEL, SAFETY, compressor_baseline_binding, validate_execution_plan,
    validate_offline_execution_plan,
)
from agentic_itops.watch_recipes.evaluation import (
    CaseBackend, compare_batch, compare_case, evaluation_context, validate_case, validate_case_prior,
)
from tests.test_watch_agent_engine import ScriptedProvider, call, create, final, initial, run
from tests.test_watch_agent_v2 import selected_check
from tests.test_watch_agent_v3 import selection
from tests.test_watch_compressor_agent import answer, compressor_engine
from tests.test_watch_compressor_math import VIBRATION, mixed_rows
from tests.test_watch_recipe_core import RAW


def make_case(envelope, context, *, prior=None, case_id="compressor-development"):
    key = next(item["series_key"] for item in context["profiles"] if item["measurement"] == VIBRATION)
    return {
        "schema_version": "watch-recipe-case-v2", "case_id": case_id,
        "baseline_binding": compressor_baseline_binding(), "offline_only": True,
        "split": "development", "source_kind": "offline_fixture", "target_improvement": True,
        "context": deepcopy(context), "context_sha256": digest(context),
        "baseline_assessment_sha256": digest(envelope), "prior_envelope": deepcopy(prior),
        "expectation": {"allowed_categories": ["no_supported_concern"], "sufficiency_required": True,
                        "required_signal_keys": [key], "required_methods": ["persistent_deviation"]},
        **SAFETY,
    }


def approve(compiled, agent, cases):
    document = {
        "schema_version": "watch-recipe-approval-v2", "approval_id": "offline-compressor-candidate",
        "mode": "evaluation", "project_scope_sha256": digest("offline-project"), "offline_only": True,
        "baseline_binding": compressor_baseline_binding(), "pack_sha256": compressor_baseline_binding()["pack_sha256"],
        "candidate_profile_sha256": compiled["profile_sha256"], "recipe_sha256": compiled["recipe_sha256"],
        "definition_sha256": digest(candidate_definition(compiled, offline=True)), "agent_contract_sha256": digest(agent.definition),
        "agent_version": agent.reference.version, "model": MODEL, "compiled": compiled,
        "case_sha256s": [digest(case) for case in cases], "watch_id": None, "run_id": None, **SAFETY,
    }
    return CandidateApproval.from_document(document, digest(document), mode="evaluation")


def run_candidate(create, retained, case, *, approval=None, agent=None, replies=None):
    compiled = compile_recipe(RAW, baseline_binding=compressor_baseline_binding())
    agent = agent or candidate_runtime_agent("91", {"offline_fixture_sha256": digest("candidate")}, compiled)
    approval = approval or approve(compiled, agent, [case])
    _, _, _, _, ledger, _ = create()
    ledger.scope = approval.document["project_scope_sha256"]
    provider = ScriptedProvider(replies or [selected_check("persistent_deviation", VIBRATION), answer])
    engine = WatchAgentEngine(retained[2], agent, provider, ledger, candidate_approval=approval, evaluation_case=case)
    context = evaluation_context(case, approval)
    envelope, events = run(engine, context)
    validate_assessment_envelope(envelope, expected_context=context, expected_agent=agent, candidate_approval=approval)
    validate_assessment_envelope(envelope, candidate_approval=approval)
    diagnostic = next(value for kind, value in events if kind == "proposal_observed")
    validate_selection_diagnostic(diagnostic, candidate_approval=approval, expected_context=context)
    assert any(kind == "recipe_tool_returned" for kind, _ in events)
    assert ledger.inspect_workflow(context["review_id"])["api_calls"] == 2
    assert ledger.inspect_workflow(context["review_id"])["tool_calls"] == 1
    return envelope, approval, provider


@pytest.fixture
def retained(compressor_engine):
    engine, context, backend, *_ = compressor_engine(replies=[selected_check("persistent_deviation", VIBRATION), answer])
    envelope, _ = run(engine, context)
    backend.mutate = lambda document: {
        **document, **{key: context[key] for key in ("baseline_start", "reference_time")},
    }
    return envelope, context, backend


def test_versioned_compilation_preserves_exact_v1_and_named_v2_is_deterministic():
    legacy = compile_recipe(RAW)
    assert digest(legacy) == "849ff99acbefa79740e33cc2f351e747389c2006bab0043d41723f2e62974668"
    assert legacy["profile_sha256"] == "3f70436121f3cd3fd07ed7b0341543e3786e05b11303b6cf63285c7e9f6bcae6"
    assert digest(candidate_definition(legacy)) == "d8e41c971799b4f1be81d05425b5570e55108001f8f6befa430bcea5cfaffac3"
    binding = compressor_baseline_binding()
    compiled = compile_recipe(RAW, baseline_binding=binding)
    assert compiled == compile_recipe({**RAW, "reason_refs": ["d3f9"]}, baseline_binding=binding)
    validate_compiled(compiled)
    assert compiled["schema_version"] == "watch-compiled-recipe-v2"
    assert compiled["recipe"]["schema_version"] == "watch-strategy-recipe-v2"
    assert compiled["offline_only"] is True
    profile = profile_contract("1", profile_name=COMPRESSOR_PROFILE_NAME)
    assert compiled["output_schema"] == profile["output_schema"]
    assert compiled["functions"] == profile["functions"]
    assert compiled["instructions"].startswith(profile["instructions"])
    assert "co_observed_speed_change" not in canonical(compiled).decode()
    from azure.ai.projects.models import PromptAgentDefinition
    assert PromptAgentDefinition(candidate_definition(compiled, offline=True)).as_dict() == candidate_definition(compiled, offline=True)
    with pytest.raises(ContractError, match="offline_definition_requires_opt_in"):
        candidate_definition(compiled)
    changed = deepcopy(RAW)
    changed["strategy"]["check_order"] = "trend_first"
    assert compile_recipe(changed, baseline_binding=binding)["profile_sha256"] != compiled["profile_sha256"]


@pytest.mark.parametrize("key", ["profile_name", "profile_version", "profile_sha256", "pack_sha256", "watch_id", "source_watch_id"])
def test_unapproved_named_bindings_cannot_compile(key):
    binding = compressor_baseline_binding()
    binding[key] = "wrong"
    with pytest.raises(ContractError, match="baseline_binding"):
        compile_recipe(RAW, baseline_binding=binding)


@pytest.mark.parametrize("key", ["instructions", "functions", "output_schema", "base_profile_sha256", "baseline_binding", "offline_only"])
def test_candidate_mutations_fail_recompilation(key):
    compiled = compile_recipe(RAW, baseline_binding=compressor_baseline_binding())
    compiled[key] = None
    with pytest.raises(ContractError):
        candidate_definition(compiled, offline=True)


def test_real_named_candidate_approval_is_offline_only_and_has_no_registration_path(retained):
    compiled = compile_recipe(RAW, baseline_binding=compressor_baseline_binding())
    agent = candidate_runtime_agent("91", {"offline_fixture_sha256": digest("scripted-provider")}, compiled)
    assert agent.reference.name == COMPRESSOR_PROFILE_NAME and agent.reference.version == "91"
    case = make_case(*retained[:2])
    approval = approve(compiled, agent, [case])
    assert approval.offline_only and approval.baseline_binding == compressor_baseline_binding()
    approval.validate_agent(agent)
    context = evaluation_context(case, approval)
    assert context["review_id"] != case["context"]["review_id"]
    assert {key: value for key, value in context.items() if key != "review_id"} == {
        key: value for key, value in case["context"].items() if key != "review_id"}
    assert approval.binding(context, digest(case))["schema_version"] == "watch-recipe-assessment-binding-v2"
    for field in ("watch_id", "pack_sha256"):
        with pytest.raises(ContractError):
            approval.binding({**context, field: "wrong"}, digest(case))
    with pytest.raises(ContractError, match="case_not_approved"):
        approval.binding(context, digest("another-case"))
    with pytest.raises(ContractError, match="offline_registration_forbidden"):
        registered_candidate_runtime_agent("unused", compiled, {}, {})
    from scripts.register_watch_recipe import registration_plan
    with pytest.raises(ContractError, match="offline_definition_requires_opt_in"):
        registration_plan("candidate", "https://unit.services.ai.azure.com/api/projects/watch", compiled)
    for mutate in (
        lambda doc: doc.update(mode="production", case_sha256s=[], watch_id=context["watch_id"], run_id=context["run_id"]),
        lambda doc: doc.update(offline_only=False),
        lambda doc: doc.update(pack_sha256="0" * 64),
        lambda doc: doc.update(baseline_binding={}),
    ):
        doc = approval.document
        mutate(doc)
        with pytest.raises(ContractError):
            CandidateApproval.from_document(doc, digest(doc), mode=doc["mode"])
    legacy = approval.document
    legacy["schema_version"] = "watch-recipe-approval-v1"
    del legacy["baseline_binding"], legacy["offline_only"]
    with pytest.raises(ContractError, match="offline_approval_required"):
        CandidateApproval.from_document(legacy, digest(legacy), mode="evaluation")


def test_offline_execution_manifest_cannot_enter_live_plan_validator(retained):
    compiled = compile_recipe(RAW, baseline_binding=compressor_baseline_binding())
    agent = candidate_runtime_agent("91", {}, compiled)
    case = make_case(*retained[:2])
    approval = approve(compiled, agent, [case])
    plan = {
        "schema_version": "watch-recipe-offline-execution-v2", "plan_id": "offline-only",
        "mode": "evaluation", "project_scope_sha256": approval.document["project_scope_sha256"],
        "approved_model": MODEL, "pack_sha256": compiled["baseline_binding"]["pack_sha256"],
        "baseline_profile_sha256": compiled["base_profile_sha256"],
        "baseline_binding": compiled["baseline_binding"], "offline_only": True,
        "jobs": [{"job_id": "one-offline-case", "kind": "evaluation", "case_sha256": digest(case),
                  "candidate_profile_sha256": compiled["profile_sha256"],
                  "approval_sha256": approval.expected_sha256, "agent_contract_sha256": digest(agent.definition)}],
        **SAFETY,
    }
    validate_offline_execution_plan(plan)
    with pytest.raises(ContractError, match="execution_plan_invalid"):
        validate_execution_plan(plan)
    changed = deepcopy(plan)
    changed["baseline_profile_sha256"] = compile_recipe(RAW)["base_profile_sha256"]
    with pytest.raises(ContractError):
        validate_offline_execution_plan(changed)


def test_case_keeps_exact_retained_context_and_rejects_cross_scope_or_pump_baseline(retained):
    envelope, context, backend = retained
    case = make_case(envelope, context)
    validate_case(case)
    assert digest(case["context"]) == digest(context)
    for field in ("watch_id", "pack_sha256"):
        wrong = deepcopy(case)
        wrong["context"][field] = "0" * 64
        wrong["context_sha256"] = digest(wrong["context"])
        with pytest.raises(ContractError):
            validate_case(wrong)
    wrong = deepcopy(case)
    pump = next(item["series_key"] for item in context["profiles"] if item["measurement"] == "speed")
    wrong["expectation"]["required_signal_keys"] = [pump]
    with pytest.raises(ContractError, match="expectation_scope_invalid"):
        validate_case(wrong)
    adapter = CaseBackend(backend, case)
    body = {"snapshot_id": context["snapshot_id"], "revision_id": context["revision_id"]}
    assert adapter.invoke("profile_signals", body)["evidence_sha256"] == context["evidence_sha256"]
    backend.mutate = lambda document: {**document, "reference_time": "2026-01-01T12:25:00Z",
                                      "baseline_start": context["baseline_start"]}
    with pytest.raises(ContractError, match="cutoff_or_scope"):
        adapter.invoke("profile_signals", body)


def test_case_requires_exact_prior_envelope_scope_and_cutoff(retained, compressor_engine):
    prior, context, _ = retained
    summary = previous_assessment_summary(
        prior, expected_watch_id=context["watch_id"], expected_run_id=context["run_id"],
        expected_pack_sha256=context["pack_sha256"], expected_profile_sha256=prior["agent"]["profile_sha256"],
        reference_time=context["reference_time"])
    engine, next_context, *_ = compressor_engine(previous=summary, replies=[
        selected_check("persistent_deviation", VIBRATION), lambda history: answer(history, relation="consistent")])
    envelope, _ = run(engine, next_context)
    case = make_case(envelope, next_context, prior=prior)
    validate_case_prior(case, prior)
    no_proof = deepcopy(case)
    no_proof["prior_envelope"] = None
    with pytest.raises(ContractError, match="prior_source_required"):
        validate_case(no_proof)
    changed = deepcopy(case)
    changed["context"]["previous_assessment"]["pack_sha256"] = "0" * 64
    changed["context_sha256"] = digest(changed["context"])
    with pytest.raises(ContractError):
        validate_case(changed)
    future = deepcopy(case)
    future["context"]["reference_time"] = "2026-01-01T12:23:00Z"
    future["context_sha256"] = digest(future["context"])
    with pytest.raises(ContractError, match="previous_scope"):
        validate_case(future)
    with pytest.raises(ContractError, match="prior_source_differs"):
        validate_case_prior(case, None)


def test_genuine_named_candidate_comparison_requires_capability_and_exact_baseline(create, retained):
    case = make_case(*retained[:2])
    candidate, approval, provider = run_candidate(create, retained, case)
    result = compare_case(case, retained[0], candidate, approval=approval)
    assert result["schema_version"] == "watch-recipe-comparison-v2" and result["offline_only"] is True
    assert result["baseline"]["passed"] and result["candidate"]["passed"]
    assert not result["regression"] and not result["improved"]
    assert candidate["agent"]["profile_sha256"] == approval.compiled["profile_sha256"]
    assert candidate["agent"]["profile_sha256"] != retained[0]["agent"]["profile_sha256"]
    assert candidate["candidate_binding"]["baseline_binding"] == compressor_baseline_binding()
    assert not any(key in canonical(provider.calls).decode() for key in (
        "allowed_categories", "sufficiency_required", "target_improvement", "prior_envelope", "baseline_assessment_sha256",
    ))
    with pytest.raises(ContractError, match="candidate_approval_required"):
        validate_assessment_envelope(candidate)
    for field in ("watch_id", "pack_sha256"):
        changed = deepcopy(candidate)
        changed[field] = "0" * 64
        with pytest.raises(ContractError):
            compare_case(case, retained[0], changed, approval=approval)
    for field in ("name", "profile_sha256"):
        changed = deepcopy(candidate)
        changed["agent"][field] = "midstream-watch" if field == "name" else "0" * 64
        with pytest.raises(ContractError):
            validate_assessment_envelope(changed, candidate_approval=approval)
    changed = deepcopy(retained[0])
    changed["agent"]["profile_sha256"] = compile_recipe(RAW)["base_profile_sha256"]
    wrong_case = {**case, "baseline_assessment_sha256": digest(changed)}
    with pytest.raises(ContractError, match="baseline_not_exact"):
        compare_case(wrong_case, changed, candidate, approval=approval)


def test_offline_candidate_cannot_use_normal_engine_or_unapproved_project(create, retained):
    case = make_case(*retained[:2])
    compiled = compile_recipe(RAW, baseline_binding=compressor_baseline_binding())
    agent = candidate_runtime_agent("91", {}, compiled)
    approval = approve(compiled, agent, [case])
    _, _, _, _, ledger, _ = create()
    provider = ScriptedProvider([])
    with pytest.raises(ContractError, match="profile_not_approved"):
        WatchAgentEngine(retained[2], agent, provider, ledger)
    with pytest.raises(ContractError, match="project_budget_scope_differs"):
        WatchAgentEngine(retained[2], agent, provider, ledger, candidate_approval=approval, evaluation_case=case)
    ledger.scope = approval.document["project_scope_sha256"]
    changed = deepcopy(case)
    changed["case_id"] = "not-approved"
    with pytest.raises(ContractError, match="case_not_approved"):
        WatchAgentEngine(retained[2], agent, provider, ledger, candidate_approval=approval, evaluation_case=changed)
    assert provider.calls == []


@pytest.mark.parametrize("violation", ["speed_alternative", "unsupported_status", "false_recovery", "wrong_signal"])
def test_offline_candidate_does_not_weaken_grounding(create, retained, violation):
    case = make_case(*retained[:2])
    def invalid(history):
        value = selection(history, measurement=VIBRATION)
        if violation == "speed_alternative":
            value["alternatives"][0]["code"] = "co_observed_speed_change"
        elif violation == "unsupported_status":
            value["alternatives"][0].update(code="reference_change", status="supported")
        elif violation == "false_recovery":
            value["category"] = "observed_recovery"
        else:
            value["scope_signal_keys"] = ["s999"]
        return final(value)
    with pytest.raises((ContractError, ValidationError)):
        run_candidate(create, retained, case, replies=[selected_check("persistent_deviation", VIBRATION), invalid])


def test_candidate_preserves_exact_bound_prior_and_rejects_replay_substitution(create, retained, compressor_engine):
    prior, context, _ = retained
    summary = previous_assessment_summary(
        prior, expected_watch_id=context["watch_id"], expected_run_id=context["run_id"],
        expected_pack_sha256=context["pack_sha256"], expected_profile_sha256=prior["agent"]["profile_sha256"],
        reference_time=context["reference_time"])
    engine, next_context, backend, *_ = compressor_engine(previous=summary, replies=[
        selected_check("persistent_deviation", VIBRATION), lambda history: answer(history, relation="consistent")])
    baseline, _ = run(engine, next_context)
    backend.mutate = lambda document: {
        **document, **{key: next_context[key] for key in ("baseline_start", "reference_time")},
    }
    case = make_case(baseline, next_context, prior=prior)
    candidate, approval, _ = run_candidate(create, (baseline, next_context, backend), case, replies=[
        selected_check("persistent_deviation", VIBRATION), lambda history: answer(history, relation="consistent")])
    result = compare_case(case, baseline, candidate, approval=approval)
    assert result["candidate"]["passed"]
    assert candidate["previous_assessment"]["profile_sha256"] == compressor_baseline_binding()["profile_sha256"]
    for field in ("pack_sha256", "profile_sha256", "run_id", "watch_id"):
        changed = deepcopy(candidate)
        changed["previous_assessment"][field] = "0" * 64
        with pytest.raises(ContractError, match="previous_invalid"):
            validate_assessment_envelope(changed, candidate_approval=approval)


def test_four_case_offline_batch_proves_improvement_without_authorizing_production(create, compressor_engine):
    cases, retained_cases, replies = [], [], []
    for index, kind in enumerate(("development", "normal", "change", "recovery")):
        rows = mixed_rows(values=lambda i, kind=kind: 3.7 if (
            kind == "change" and i >= 10 or kind == "recovery" and 10 <= i < 15) else 0.43)
        for row in rows:
            row["EventId"] = digest([kind, row["EventId"]])
        category = {"change": "supported_change", "recovery": "observed_recovery"}.get(kind, "no_supported_concern")
        method = "recovery" if kind == "recovery" else "persistent_deviation"
        paths = ["/results/0/result/deviation_transitions/1/kind"] if kind == "recovery" else ["/results/0/result/condition"]
        candidate_replies = [
            selected_check(method, VIBRATION),
            lambda history, category=category, paths=paths: answer(history, category, paths),
        ]
        baseline_replies = candidate_replies if kind != "development" else [
            call("profile_signals", {}),
            lambda history: final(selection(history, "insufficient_evidence", ["/profile_count"],
                                            entry=initial(history), measurement=VIBRATION)),
        ]
        engine, context, backend, *_ = compressor_engine(rows, baseline_replies)
        envelope, _ = run(engine, context)
        backend.mutate = lambda document, context=context: {
            **document, **{key: context[key] for key in ("baseline_start", "reference_time")},
        }
        case = make_case(envelope, context, case_id="compressor-" + kind)
        case["split"] = "development" if index == 0 else "holdout"
        case["target_improvement"] = index == 0
        case["expectation"].update(allowed_categories=[category], required_methods=[method])
        cases.append(case)
        retained_cases.append((envelope, context, backend))
        replies.append(candidate_replies)
    compiled = compile_recipe(RAW, baseline_binding=compressor_baseline_binding())
    agent = candidate_runtime_agent("91", {}, compiled)
    approval = approve(compiled, agent, cases)
    comparisons = []
    for retained, case, scripted in zip(retained_cases, cases, replies):
        candidate, _, _ = run_candidate(create, retained, case, agent=agent, approval=approval, replies=scripted)
        comparisons.append(compare_case(case, retained[0], candidate, approval=approval))
    batch = compare_batch(cases, comparisons)
    assert batch["qualified"] and batch["holdout_change_and_recovery_witnessed"]
    assert batch["schema_version"] == "watch-recipe-batch-comparison-v2"
    assert batch["decision"] == "offline_candidate_supported_not_authorized"
    assert batch["production_authorized"] is False and batch["execution_allowed"] is False
    assert comparisons[0]["improved"] and not any(row["regression"] for row in comparisons)
    tampered = deepcopy(comparisons)
    tampered[0]["candidate"]["passed"] = False
    with pytest.raises(ContractError, match="score_differs"):
        compare_batch(cases, tampered)
