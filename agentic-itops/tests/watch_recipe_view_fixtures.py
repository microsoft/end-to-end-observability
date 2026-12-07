"""Actual facade projections over deterministic fake outcomes, never live evidence."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import shutil
import sqlite3
from uuid import uuid4

from agentic_itops.consumer.budget import BudgetLedger
from agentic_itops.consumer.contracts import digest
from agentic_itops.consumer.evidence import LocalEvidenceStore
from agentic_itops.watch_recipes.compiler import compile_recipe
from agentic_itops.watch_recipes.contracts import SAFETY
from agentic_itops.watch_recipes.runtime import WatchRecipeBackend
from agentic_itops.watch_recipes.proposal import proposal_workflow_id
from agentic_itops.watch_agent.contracts import profile_identity
from agentic_itops.watch_recipes.store import SQLiteWatchRecipeStore
from tests.test_log_bridge import START
from tests.test_watch_recipe_core import RAW
from tests.test_watch_recipes_store import StoreConfig, event_chain
from tests.test_watch_agent_integration import LIMITS


class NoRun:
    def tick(self):
        raise AssertionError("public view invoked execution")


def recipe_view_fixtures(*, kind="evaluation", state="available", seeded=True, compared=True):
    """Return real .data values keyed by status/plans/plan/job/comparison.

    Includes result IDs under ``ids``. State supports available/failed/uncertain/pending;
    unseeded detail values are None (their actual HTTP routes return 404). All source
    IDs/artifacts are fictional test data. The fixture intentionally does not prove
    model grounding; tests/test_watch_recipes_runtime.py covers that independently.
    """
    if kind not in ("proposal", "evaluation") or state not in ("available", "failed", "uncertain", "pending"):
        raise ValueError("unsupported recipe view fixture")
    root = Path(".test-data") / ("recipe-view-" + uuid4().hex)
    root.mkdir(parents=True)
    try:
        store = SQLiteWatchRecipeStore(root / "state.db", LocalEvidenceStore(root), clock=lambda: START)
        store.bootstrap_schema()
        ledger = BudgetLedger(
            lambda: sqlite3.connect(store.path, isolation_level=None), LIMITS,
            digest("offline-recipe-fixture-project"), dialect="sqlite-local-test", clock=lambda: START)
        ledger.migrate()
        job_descriptor = ({"job_id": "normal-development", "kind": "proposal",
                           "input_sha256": digest("fixture-input"), "agent_contract_sha256": digest("fixture-agent")}
                          if kind == "proposal" else
                          {"job_id": "normal-development", "kind": "evaluation",
                           "case_sha256": digest("fixture-case"), "agent_contract_sha256": digest("fixture-agent"),
                           "candidate_profile_sha256": compile_recipe(RAW)["profile_sha256"],
                           "approval_sha256": digest("fixture-approval")})
        plan = {
            "schema_version": "watch-recipe-execution-v1", "plan_id": "fictional-read-only-recipe-views",
            "mode": kind, "project_scope_sha256": ledger.scope, "approved_model": "gpt-5-6-luna",
            "baseline_profile_sha256": profile_identity("3")["sha256"],
            "pack_sha256": digest("fixture-pack"), "jobs": [job_descriptor], **SAFETY,
        }
        config = StoreConfig(digest(plan), mode=kind)
        backend = WatchRecipeBackend(config, store, NoRun(), ledger)
        result = {"ids": {"plan_id": config.plan_id, "job_id": None}}
        if seeded:
            store.seed(config, plan, [{"case_id": "normal-development"}],
                       {"authority": "offline_fixture", "production_authorized": False})
            lease = store.acquire(config)
            job = store.claim(config, lease) if state != "pending" else None
            if job:
                context = {"engine_context": {
                    "review_id": digest("fixture-review"), "job_id": "fixture-proposal",
                    "plan_sha256": config.plan_id, "development_evidence": [],
                    "snapshot_id": digest("fixture-snapshot"), "revision_id": digest("fixture-revision"),
                    "pack_sha256": plan["pack_sha256"], "reference_time": "2026-01-01T12:15:00Z",
                    "run_id": "fixture-run"},
                    "declared_job": {"kind": kind},
                    "case": {"source_kind": "offline_fixture", "split": "development"}}
                workflow = proposal_workflow_id(context["engine_context"]) if kind == "proposal" else digest("fixture-review")
                ledger.open_workflow(workflow)
                reference = store.put_artifact(config, context)
                store.append_event(config, lease, job["job_id"], "input_pinned", {"context_reference": reference})
                if state == "available":
                    artifact = ({
                        "schema_version": "watch-recipe-proposal-result-v1", "job_id": "fixture-proposal",
                        "plan_sha256": config.plan_id, "model_proposal": RAW,
                        "compiled": compile_recipe(RAW), "catalogue": [], **SAFETY,
                    } if kind == "proposal" else {
                        "schema_version": "watch-agent-assessment-v3", "review_id": digest("fixture-review"),
                        "agent": {"name": "midstream-watch", "version": "9",
                                  "profile_sha256": compile_recipe(RAW)["profile_sha256"]},
                        "assessment": {"category": "no_supported_concern", "scope_signal_keys": [digest("signal")],
                                       "facts": [], "interpretations": [], "alternatives": [], "gaps": [
                                           "causation_not_established", "no_engineering_limit_assessed"],
                                       "previous_assessment_relation": "none"}, **SAFETY,
                    })
                    events = event_chain(config, store, lease, job, artifact)
                    store.complete(config, lease, job["job_id"], artifact, validated_event_id=events[-1]["event_id"])
                else:
                    if state == "uncertain":
                        store.append_event(config, lease, job["job_id"], "invocation_intent",
                                           {"invocation_id": "fixture-unknown"})
                    store.fail(config, lease, job["job_id"])
                if kind == "evaluation" and compared:
                    passed = state == "available"
                    scores = {"passed": passed, "checks": {"category": passed, "scope": passed},
                              "category": "no_supported_concern", "scope_signal_keys": [digest("signal")],
                              "methods": ["persistent_deviation"], "fact_count": 1,
                              "assessment_sha256": digest("fictional-score")}
                    store.record_comparison(config, lease, {
                        "schema_version": "watch-recipe-plan-comparison-v1", "plan_id": config.plan_id,
                        "cases": [{"case_id": "normal-development", "case_sha256": digest("case"),
                                   "job_id": job["job_id"], "state": state,
                                   "error": None if passed else "execution_failed",
                                   "budget": ledger.inspect_workflow(workflow, include_dispatches=True),
                                   "historical_context": {
                                       **{key: context["engine_context"][key] for key in (
                                           "snapshot_id", "revision_id", "pack_sha256", "reference_time", "run_id")},
                                       **context["case"]},
                                   "development_contexts": [],
                                   "elapsed_seconds": 1,
                                   "comparison": {
                                       "schema_version": "watch-recipe-comparison-v1", "case_id": "normal-development",
                                       "split": "development", "source_kind": "offline_fixture",
                                       "target_improvement": True, "baseline": scores, "candidate": scores,
                                       "regression": False, "improved": False, **SAFETY,
                                   } if passed else None}],
                        "batch": {"schema_version": "watch-recipe-batch-comparison-v1", "qualified": False,
                                  "decision": "reject_or_incomplete", "case_count": 1,
                                  "production_authorized": False, **SAFETY},
                        "production_authorized": False, **SAFETY,
                    })
            store.release(config, lease)
            result["ids"]["job_id"] = store.read_plan(config, config.plan_id)["jobs"][0]["job_id"]
        result.update(status=backend.invoke("status", {}), plans=backend.invoke("plans", {"limit": 10}),
                      plan=None, job=None, comparison=None)
        if seeded:
            result.update(plan=backend.invoke("plan", {"plan_id": config.plan_id}),
                          job=backend.invoke("job", {"job_id": result["ids"]["job_id"]}),
                          comparison=backend.invoke("comparison", {"plan_id": config.plan_id}))
        return result
    finally:
        shutil.rmtree(root)


def positive_recipe_view_fixtures():
    """Generate full validated proposal/candidate views through the real local pipeline.

    Source observations and model responses are fictional, deterministic test data.
    M1 ingestion, M2 analytics, original M3 assessment, recipe engines, durable
    journals, shared accounting, and public projections are the actual code paths.
    All SQLite/filesystem resources stay inside the project and are cleaned up.
    """
    from tests.test_watch_core import setup as collector_setup
    from tests.test_watch_analysis_store import analysis_setup
    from tests.test_watch_agent_integration import integrated, integrated_v3
    from tests.test_watch_recipes_runtime import retained_source, proposal_setup, evaluation_setup
    from tests.test_watch_recipes_store import recipe_store

    def capture(source, setup, *, compare):
        config, _, provider, runner = setup[:4]
        outcome = runner.tick()
        if outcome["status"] != "available":
            raise AssertionError(f"positive offline fixture failed: {outcome['status']}")
        if compare:
            assert runner.tick()["comparison_created"]
        backend = WatchRecipeBackend(config, source.store, runner, source.h.ledger)
        return {
            "ids": {"plan_id": config.plan_id, "job_id": outcome["job_id"]},
            "status": backend.invoke("status", {}),
            "plans": backend.invoke("plans", {"limit": 20}),
            "plan": backend.invoke("plan", {"plan_id": config.plan_id}),
            "job": backend.invoke("job", {"job_id": outcome["job_id"]}),
            "comparison": backend.invoke("comparison", {"plan_id": config.plan_id}),
        }

    with ExitStack() as stack:
        collector = stack.enter_context(contextmanager(collector_setup.__wrapped__)())
        analysis = analysis_setup.__wrapped__(collector)
        live = integrated_v3.__wrapped__(integrated.__wrapped__(analysis))
        resources = stack.enter_context(contextmanager(recipe_store.__wrapped__)())
        source = retained_source.__wrapped__(live, resources)
        proposal = capture(source, proposal_setup(source), compare=False)
        evaluation = capture(source, evaluation_setup(source), compare=True)
        return {
            "fixture_provenance": "offline_generated_synthetic_capture_fake_provider_no_azure",
            "proposal": proposal, "evaluation": evaluation,
        }
