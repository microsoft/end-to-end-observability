"""Real local retained-source integration; no cloud calls or actual model spending."""
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import timedelta
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json
from agentic_itops.consumer.storage_contract import IntegrityConflict
from agentic_itops.watch_agent.contracts import profile_identity
from agentic_itops.watch_agent.budget import watch_budget
from agentic_itops.watch_agent.engine import WatchAgentEngine
from agentic_itops.watch_recipes.compiler import candidate_runtime_agent, compile_recipe
from agentic_itops.watch_recipes.config import WatchRecipeConfig
from agentic_itops.watch_recipes.contracts import SAFETY
from agentic_itops.watch_recipes.evaluation import CaseBackend
from agentic_itops.watch_recipes.proposal import (
    RecipeProposalEngine, proposal_input_sha256, proposal_runtime_agent,
    prepare_proposal_registration, registered_proposal_runtime_agent,
)
from agentic_itops.watch_recipes.runner import WatchRecipeRunner
from agentic_itops.watch_recipes.runtime import (
    RecipeInputs, RuntimeArtifacts, WatchRecipeBackend, FoundryRecipeExecutor, create_backend,
)
from agentic_itops.watch_recipes.store import SQLiteWatchRecipeStore
from tests.test_watch_agent_engine import ScriptedProvider, final
from tests.test_watch_agent_integration import (
    RUN, ShortSelectingProvider, integrated, integrated_v3, analysis_setup, collector_setup,
)
from tests.test_watch_recipe_core import RAW, approve
from tests.test_watch_recipes_store import recipe_store


def old_state(store):
    with closing(sqlite3.connect(store.path)) as connection:
        names = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Watch%' AND name NOT LIKE 'WatchRecipe%'")]
        return digest({name: sorted([canonical(list(row)).decode() for row in connection.execute(f'SELECT * FROM "{name}"')])
                       for name in names})


def write_pinned(artifacts, value, sha=None):
    sha = sha or digest(value)
    directory = artifacts.root / "watch-recipes"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{sha}.json").write_bytes(canonical(value))
    return sha


def plan_for(h, job, mode):
    return {
        "schema_version": "watch-recipe-execution-v1", "plan_id": "operator-approved-offline",
        "mode": mode, "project_scope_sha256": h.ledger.scope, "approved_model": "gpt-5-6-luna",
        "pack_sha256": h.analysis_config.pack_identity, "baseline_profile_sha256": profile_identity("3")["sha256"],
        "jobs": [job], **SAFETY,
    }


@pytest.fixture
def retained_source(integrated_v3, recipe_store):
    h = integrated_v3
    h.ingest(0, 15)
    h.provider.plans.append("normal")
    completed = h.runner.tick()
    assert completed["status"] == "available"
    with h.store.transaction() as cursor:
        original = h.store._context(cursor, completed["review_id"])
    assessment = h.store.read_assessment(h.config, RUN)["assessment"]
    root = recipe_store[-1]
    artifacts = RuntimeArtifacts(root)
    store = SQLiteWatchRecipeStore(h.store.path, h.analysis_runner.evidence, clock=lambda: h.clock[0])
    store.bootstrap_schema()
    return SimpleNamespace(h=h, store=store, artifacts=artifacts, root=root,
                           original=original, assessment=assessment, before=old_state(store))


def proposal_setup(source):
    h = source.h
    agent = proposal_runtime_agent("1", {"registration_sha256": digest("offline-proposer")})
    context = {"job_id": digest(["proposal", source.assessment["review_id"]]), "plan_sha256": "0" * 64,
               "development_evidence": [{"evidence_ref": "d1", "assessment": source.assessment}]}
    input_sha = proposal_input_sha256(context)
    plan = plan_for(h, {"job_id": context["job_id"], "kind": "proposal",
                       "input_sha256": input_sha, "agent_contract_sha256": digest(agent.definition)}, "proposal")
    context["plan_sha256"] = digest(plan)
    write_pinned(source.artifacts, context, input_sha)
    config = WatchRecipeConfig.from_document(h.analysis_config, plan, digest(plan), h.ledger.scope, enabled=True)
    inputs = RecipeInputs(config, source.store, h.backend, source.artifacts, agent, h.ledger)
    provider = ScriptedProvider([final(RAW)])
    engine = RecipeProposalEngine(agent, provider, h.ledger)

    def execute(pinned, guard, sink):
        def journal(kind, event):
            if kind == "stage_validated":
                event = {**event, "validated_result": event["validated_proposal"]}
                event.pop("validated_proposal")
            sink(kind, event)
        return engine.execute(pinned["engine_context"], guard, journal)

    runner = WatchRecipeRunner(config, source.store, execute, prepare=inputs.prepare,
                               validate_result=inputs.validate_result, compare=inputs.compare)
    return config, inputs, provider, runner, execute


def evaluation_setup(source):
    h = source.h
    signal = next(item["series_key"] for item in source.original["profiles"]
                  if item["measurement"] == "vibration_velocity_rms")
    case = {
        "schema_version": "watch-recipe-case-v1", "case_id": "normal-development", "split": "development",
        "source_kind": "retained_synthetic_capture", "target_improvement": True,
        "context": source.original, "context_sha256": digest(source.original),
        "baseline_assessment_sha256": digest(source.assessment),
        "expectation": {"allowed_categories": ["no_supported_concern"], "sufficiency_required": True,
                        "required_signal_keys": [signal], "required_methods": ["persistent_deviation"]}, **SAFETY,
    }
    compiled = compile_recipe(RAW)
    agent = candidate_runtime_agent("9", {"registration_sha256": digest("offline-candidate")}, compiled)
    approval = approve(compiled, agent, [case], h.ledger)
    plan = plan_for(h, {"job_id": "candidate-normal", "kind": "evaluation",
                       "case_sha256": digest(case), "candidate_profile_sha256": compiled["profile_sha256"],
                       "approval_sha256": approval.expected_sha256,
                       "agent_contract_sha256": digest(agent.definition)}, "evaluation")
    write_pinned(source.artifacts, case)
    write_pinned(source.artifacts, approval.document)
    config = WatchRecipeConfig.from_document(h.analysis_config, plan, digest(plan), h.ledger.scope, enabled=True)
    inputs = RecipeInputs(config, source.store, h.backend, source.artifacts, agent, h.ledger)
    provider = ShortSelectingProvider("3")
    provider.plans.append("normal")

    def execute(pinned, guard, sink):
        engine = WatchAgentEngine(CaseBackend(h.backend, case), agent, provider, h.ledger,
                                  candidate_approval=approval, evaluation_case=case)

        def journal(kind, event):
            if kind == "stage_validated":
                event = {**event, "validated_result": event["validated_assessment"]}
                event.pop("validated_assessment")
            sink(kind, event)
        return engine.execute(pinned["engine_context"], guard, journal)

    runner = WatchRecipeRunner(config, source.store, execute, prepare=inputs.prepare,
                               validate_result=inputs.validate_result, compare=inputs.compare)
    return config, inputs, provider, runner, execute, case, approval


def test_real_retained_proposal_uses_shared_ledger_and_never_modifies_live_state(retained_source):
    source = retained_source
    config, inputs, provider, runner, _ = proposal_setup(source)
    outcome = runner.tick()
    assert outcome["status"] == "available"
    job = source.store.read_job(config, outcome["job_id"])
    assert job["artifact"]["model_proposal"] == RAW
    assert job["artifact"]["compiled"] == compile_recipe(RAW)
    assert old_state(source.store) == source.before
    backend = WatchRecipeBackend(config, source.store, runner, source.h.ledger)
    view = backend.invoke("job", {"job_id": outcome["job_id"]})
    assert view["budget"]["api_calls"] == 1 and view["budget"]["tool_calls"] == 0
    assert view["artifact"]["receipt"]["output_sha256"] == digest(RAW)
    assert view["historical_context"] is None and len(view["development_contexts"]) == 1
    assert view["development_contexts"][0]["snapshot_id"] == source.original["snapshot_id"]
    assert view["development_contexts"][0]["split"] == "development"
    assert backend.invoke("plans", {})["plans"][0]["kind"] == "proposal"
    assert runner.tick()["processed"] == 0 and len(provider.calls) == 1
    assert inputs.config.scope_sha256 == config.scope_sha256


def test_real_historical_candidate_cutoff_labels_and_live_state_are_isolated(retained_source):
    source = retained_source
    config, inputs, provider, runner, _, case, approval = evaluation_setup(source)
    source.h.clock[0] += timedelta(days=1)
    outcome = runner.tick()
    assert outcome["status"] == "available", [
        source.store.read_artifact(config, event["artifact"]).get("failure_diagnostic")
        for event in source.store.events(config, outcome["job_id"]) if event["kind"] == "stage_failed"]
    assert len(provider.calls) == 2
    job = source.store.read_job(config, outcome["job_id"])
    value = job["artifact"]
    assert value["candidate_binding"]["approval_sha256"] == approval.expected_sha256
    assert value["reference_time"] == case["context"]["reference_time"]
    assert value["review_id"] != case["context"]["review_id"]
    assert value["assessment"]["category"] == "no_supported_concern"
    assert old_state(source.store) == source.before


def test_later_retained_context_keeps_original_bounded_prior_summary(retained_source):
    source = retained_source
    source.h.ingest(15, 21)
    source.h.provider.plans.append("normal")
    completed = source.h.runner.tick()
    assert completed["status"] == "available"
    with source.h.store.transaction() as cursor:
        source.original = source.h.store._context(cursor, completed["review_id"])
    source.assessment = source.h.store.read_assessment(source.h.config, RUN)["assessment"]
    assert set(source.original["previous_assessment"]) == {
        "watch_id", "run_id", "review_id", "revision_id", "assessment", "assessment_sha256"}
    source.before = old_state(source.store)
    config, _, provider, runner, _, case, _ = evaluation_setup(source)
    result = runner.tick()
    assert result["status"] == "available"
    stored = source.store.read_job(config, result["job_id"])["artifact"]
    assert stored["assessment"]["previous_assessment_relation"] == "consistent"
    assert case["context_sha256"] == digest(source.original)
    assert len(provider.calls) == 2 and old_state(source.store) == source.before
    backend = WatchRecipeBackend(config, source.store, runner, source.h.ledger)
    public_job = backend.invoke("job", {"job_id": result["job_id"]})
    assert public_job["historical_context"] == {
        **{key: source.original[key] for key in ("snapshot_id", "revision_id", "pack_sha256",
                                               "reference_time", "run_id")},
        "source_kind": "retained_synthetic_capture", "split": "development",
    }
    assert public_job["development_contexts"] == []
    public_plan = backend.invoke("plan", {"plan_id": config.plan_id})
    assert public_plan["authority"]["baseline_profile_sha256"] == profile_identity("3")["sha256"]
    assert public_plan["authority"]["candidate_profile_sha256s"] == [compile_recipe(RAW)["profile_sha256"]]
    wire = canonical(provider.calls)
    for forbidden in (b"allowed_categories", b"target_improvement", b"baseline_assessment_sha256", b"expectation"):
        assert forbidden not in wire
    assert runner.tick()["comparison_created"]
    comparison = source.store.read_comparison(config, config.plan_id)["comparison"]
    assert comparison["cases"][0]["comparison"]["candidate"]["passed"]
    assert comparison["cases"][0]["budget"]["api_calls"] == 2
    assert comparison["batch"]["qualified"] is False
    assert comparison["batch"]["production_authorized"] is False
    assert old_state(source.store) == source.before


@pytest.mark.parametrize("mode", ["proposal", "evaluation"])
def test_real_recipe_validated_recovery_never_repeats_paid_invocation(retained_source, mode):
    source = retained_source
    setup = proposal_setup(source) if mode == "proposal" else evaluation_setup(source)
    config, inputs, provider, _, execute = setup[:5]

    def interrupted(pinned, guard, sink):
        def journal(kind, event):
            sink(kind, event)
            if kind == "stage_validated":
                source.h.clock[0] += timedelta(seconds=config.lease_seconds + 1)
        return execute(pinned, guard, journal)

    runner = WatchRecipeRunner(config, source.store, interrupted, prepare=inputs.prepare,
                               validate_result=inputs.validate_result)
    assert runner.tick()["status"] == "superseded"
    before = len(provider.calls)
    assert runner.tick()["recovered"]
    assert len(provider.calls) == before
    assert old_state(source.store) == source.before


@pytest.mark.parametrize("change", ["context", "baseline", "source", "case_file", "production_approval"])
def test_runtime_rejects_changed_pins_before_paid_call(retained_source, change):
    source = retained_source
    config, inputs, provider, runner, _, case, approval = evaluation_setup(source)
    if change == "case_file":
        (source.artifacts.root / "watch-recipes" / f"{digest(case)}.json").write_bytes(b'{"wrong":true}')
    else:
        modified = deepcopy(case)
        doc = approval.document
        if change == "context":
            modified["context"]["trigger"] = "change"
            modified["context_sha256"] = digest(modified["context"])
        elif change == "baseline":
            modified["baseline_assessment_sha256"] = "e" * 64
        elif change == "source":
            modified["context"]["source_policy_identity"] = "e" * 64
            modified["context_sha256"] = digest(modified["context"])
        else:
            doc.update(mode="production", case_sha256s=[], watch_id=case["context"]["watch_id"],
                       run_id=case["context"]["run_id"])
        doc["case_sha256s"] = [digest(modified)] if change != "production_approval" else []
        job = config.plan["jobs"][0]
        job.update(case_sha256=digest(modified), approval_sha256=digest(doc))
        plan = {**config.plan, "jobs": [job]}
        write_pinned(source.artifacts, modified)
        write_pinned(source.artifacts, doc)
        config = WatchRecipeConfig.from_document(source.h.analysis_config, plan, digest(plan),
                                                source.h.ledger.scope, enabled=True)
        inputs = RecipeInputs(config, source.store, source.h.backend, source.artifacts, inputs.agent, source.h.ledger)
        runner = WatchRecipeRunner(config, source.store, runner.execute, prepare=inputs.prepare,
                                   validate_result=inputs.validate_result)
    assert runner.tick()["status"] == "failed"
    assert provider.calls == [] and old_state(source.store) == source.before


def test_recipe_config_freezes_exact_operator_plan_and_source(retained_source):
    source = retained_source
    config, *_ = proposal_setup(source)
    original = config.plan
    original["jobs"][0]["input_sha256"] = "f" * 64
    assert config.plan != original
    for fields in ({"approved_plan_sha256": "f" * 64}, {"project_scope_sha256": "f" * 64},
                   {"deadline_seconds": 91}, {"lease_seconds": 149}, {"max_cases": 9}):
        with pytest.raises(ContractError):
            replace(config, **fields)
    assert replace(config, enabled=False).enabled is False


def test_read_operations_never_seed_execute_or_initialize_provider(retained_source):
    source = retained_source
    config, _, provider, _, _ = proposal_setup(source)

    class Forbidden:
        def tick(self):
            raise AssertionError("reads invoked runner")

    backend = WatchRecipeBackend(config, source.store, Forbidden(), source.h.ledger)
    assert backend.invoke("status", {})["seeded"] is False
    assert backend.invoke("plans", {})["plans"] == []
    with pytest.raises(KeyError):
        backend.invoke("plan", {"plan_id": config.plan_id})
    with pytest.raises(ContractError):
        backend.invoke("run", {})
    assert provider.calls == [] and old_state(source.store) == source.before


def registration_artifacts(source):
    endpoint = "https://offline-project.services.ai.azure.com/api/projects/observability"
    registration = prepare_proposal_registration(endpoint)
    receipt = {
        "status": "registered_and_read_back", "plan_sha256": registration.sha256,
        "project_endpoint": endpoint, "portfolio_sha256": registration.document["portfolio_sha256"],
        "versions": {"midstream-recipe-proposer": "1"},
    }
    agent, _ = registered_proposal_runtime_agent(endpoint, registration.document, receipt)
    plan = plan_for(source.h, {
        "job_id": "factory-proposal", "kind": "proposal", "input_sha256": digest("frozen-input"),
        "agent_contract_sha256": digest(agent.definition),
    }, "proposal")
    plan["project_scope_sha256"] = digest(endpoint)
    source.artifacts.root.mkdir(parents=True, exist_ok=True)
    for name, doc in (
        ("watch-recipe-execution-plan.json", plan),
        ("watch-recipe-registration-plan.json", registration.document),
        ("watch-recipe-registration-receipt.json", receipt),
        ("watch-agent-budget.json", asdict(watch_budget(source.h.ledger.limits))),
    ):
        (source.artifacts.root / name).write_bytes(canonical(doc))
    environment = {
        "ITOPS_PROJECT_ENDPOINT": endpoint, "ITOPS_WATCH_RECIPE_PLAN_SHA256": digest(plan),
        "ITOPS_WATCH_RECIPE_ENABLED": "false",
    }
    return environment, plan, agent, registration


def test_factory_is_model_free_and_does_not_connect_or_seed(retained_source, monkeypatch):
    source = retained_source
    environment, plan, agent, _ = registration_artifacts(source)

    def forbidden(*args, **kwargs):
        raise AssertionError("factory attempted paid/network/storage work")

    monkeypatch.setattr(source.h.analysis_store, "connection_factory", forbidden)
    monkeypatch.setattr("agentic_itops.watch_analysis.runtime.create_backend",
                        lambda *args, **kwargs: source.h.backend)
    monkeypatch.setattr("agentic_itops.service_runtime._document",
                        lambda *args: {"budget": asdict(source.h.ledger.limits)})
    monkeypatch.setattr("azure.ai.projects.AIProjectClient", forbidden)
    backend = create_backend(environment, root=source.root)
    assert backend.config.plan_id == digest(plan) and backend.config.enabled is False
    assert backend.ledger.scope == digest(environment["ITOPS_PROJECT_ENDPOINT"])
    assert backend.runner.execute.agent == agent
    assert backend.tick() == {"status": "paused", "processed": 0}


@pytest.mark.parametrize("change", ["plan_pin", "contract", "receipt", "budget"])
def test_factory_rejects_unapproved_authority_without_network(retained_source, monkeypatch, change):
    source = retained_source
    environment, plan, _, _ = registration_artifacts(source)
    monkeypatch.setattr("agentic_itops.watch_analysis.runtime.create_backend",
                        lambda *args, **kwargs: source.h.backend)
    monkeypatch.setattr("agentic_itops.service_runtime._document",
                        lambda *args: {"budget": asdict(source.h.ledger.limits)})
    if change == "plan_pin":
        environment["ITOPS_WATCH_RECIPE_PLAN_SHA256"] = "f" * 64
    elif change == "contract":
        plan["jobs"][0]["agent_contract_sha256"] = "f" * 64
        (source.artifacts.root / "watch-recipe-execution-plan.json").write_bytes(canonical(plan))
        environment["ITOPS_WATCH_RECIPE_PLAN_SHA256"] = digest(plan)
    elif change == "receipt":
        path = source.artifacts.root / "watch-recipe-registration-receipt.json"
        value = strict_json(path.read_bytes())
        value["versions"] = {"unapproved-proposer": "1"}
        path.write_bytes(canonical(value))
    else:
        path = source.artifacts.root / "watch-agent-budget.json"
        value = strict_json(path.read_bytes())
        value["monthly_nanodollars"] += 1
        path.write_bytes(canonical(value))
    with pytest.raises(ContractError):
        create_backend(environment, root=source.root)


def test_foundry_executor_checks_current_build_before_client_or_paid_call(retained_source, monkeypatch):
    source = retained_source
    environment, _, agent, registration = registration_artifacts(source)
    config, inputs, _, _, _ = proposal_setup(source)
    environment.update(ITOPS_WATCH_RECIPE_ENABLED="true", ITOPS_WATCH_RECIPE_PLAN_SHA256=config.plan_id,
                       ITOPS_WATCH_RECIPE_BUILD_SHA256="f" * 64)
    checked = []

    def reject_build(*args, **kwargs):
        checked.append("build")
        raise ContractError("running-build-mismatch")

    def forbid_client(*args, **kwargs):
        raise AssertionError("provider client created before build verification")

    monkeypatch.setattr("agentic_itops.watch_recipes.runtime.require_running_build", reject_build)
    monkeypatch.setattr("azure.ai.projects.AIProjectClient", forbid_client)
    executor = FoundryRecipeExecutor(environment, source.root, config, source.h.backend,
                                    agent, registration, source.h.ledger)

    def guard():
        pass
    guard.remaining_seconds = lambda: 90
    with pytest.raises(ContractError, match="running-build"):
        executor({}, guard, lambda *_: None)
    assert checked == ["build"]


def test_foundry_executor_remote_readback_mismatch_blocks_openai_client(retained_source, monkeypatch):
    source = retained_source
    environment, _, agent, registration = registration_artifacts(source)
    config, *_ = proposal_setup(source)
    environment.update(ITOPS_WATCH_RECIPE_ENABLED="true", ITOPS_WATCH_RECIPE_PLAN_SHA256=config.plan_id,
                       ITOPS_WATCH_RECIPE_BUILD_SHA256="f" * 64)
    calls = []

    class FakeProject:
        def __init__(self, **kwargs):
            calls.append("project")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get_openai_client(self):
            raise AssertionError("model client created without exact version readback")

    class FakeVersions:
        project_endpoint = environment["ITOPS_PROJECT_ENDPOINT"]

        def get(self, name, version):
            calls.append("readback")
            return SimpleNamespace(version="99")

    monkeypatch.setattr("agentic_itops.watch_recipes.runtime.require_running_build", lambda *args, **kwargs: None)
    monkeypatch.setattr("azure.ai.projects.AIProjectClient", FakeProject)
    monkeypatch.setattr("agentic_itops.service_runtime._identity", lambda *args, **kwargs: object())
    monkeypatch.setattr("agentic_itops.watch_recipes.runtime.FoundryVersionService", lambda *_: FakeVersions())
    executor = FoundryRecipeExecutor(environment, source.root, config, source.h.backend,
                                    agent, registration, source.h.ledger)

    def guard():
        pass
    guard.remaining_seconds = lambda: 90
    pinned = {"engine_context": {"job_id": "offline", "plan_sha256": config.plan_id, "development_evidence": []},
              "declared_job": {"kind": "proposal"}}
    with pytest.raises(ContractError, match="remote_version"):
        executor(pinned, guard, lambda *_: None)
    assert calls == ["project", "readback"]
