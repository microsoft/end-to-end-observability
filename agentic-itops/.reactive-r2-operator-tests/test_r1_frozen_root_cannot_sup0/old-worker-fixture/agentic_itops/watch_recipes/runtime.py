"""Packaged operator authority, retained-only inputs, and lazy isolated Foundry work."""
from copy import deepcopy
from pathlib import Path

from ..consumer.budget import BudgetLedger, BudgetLimits
from ..consumer.contracts import ContractError, canonical, digest, strict_json, utc
from ..consumer.responses import OpenAIResponsesTransport
from ..consumer.storage_contract import IntegrityConflict
from ..hosting import _required
from ..registration import FoundryVersionService, _check_version, project_endpoint
from ..release_identity import require_running_build
from ..service_watch import flag
from ..watch_agent.budget import MAX_HISTORY_BYTES, validate_watch_budget
from ..watch_agent.engine import WatchAgentEngine, validate_assessment_envelope
from ..watch_agent.runtime import DeadlineTransport
from .compiler import CandidateApproval, registered_candidate_runtime_agent
from .config import WatchRecipeConfig
from .contracts import SAFETY, hash_value, require_budget
from .evaluation import CaseBackend, compare_batch, compare_case, evaluation_context, validate_case
from .proposal import (
    RecipeProposalEngine, proposal_catalogue, proposal_input_sha256,
    proposal_workflow_id, registered_proposal_runtime_agent, validate_proposal_envelope,
)
from .runner import WatchRecipeRunner
from .store import SqlServerWatchRecipeStore


class RuntimeArtifacts:
    def __init__(self, root):
        self.root = Path(root) / ".runtime"

    def named(self, name, *, maximum=512000):
        path = self.root / name
        if path.stat().st_size > maximum:
            raise ContractError("watch_recipe_runtime_artifact_too_large")
        return strict_json(path.read_bytes())

    def pinned(self, sha256, *, proposal=False):
        if not hash_value(sha256):
            raise ContractError("watch_recipe_artifact_pin_invalid")
        value = self.named(Path("watch-recipes") / f"{sha256}.json")
        actual = proposal_input_sha256(value) if proposal else digest(value)
        if actual != sha256:
            raise IntegrityConflict("watch_recipe_packaged_artifact_differs")
        return value


def job_details(config, store, ledger, job):
    event = next((item for item in job["events"] if item["kind"] == "input_pinned"), None)
    if event is None:
        return {"budget": {"status": "not_admitted"}, "historical_context": None, "development_contexts": []}
    reference = store.read_artifact(config, event["artifact"])["context_reference"]
    pinned = store.read_artifact(config, reference)
    context = pinned["engine_context"]
    proposal = pinned["declared_job"]["kind"] == "proposal"
    workflow = proposal_workflow_id(context) if proposal else context["review_id"]
    fields = ("snapshot_id", "revision_id", "pack_sha256", "reference_time", "run_id")
    if proposal:
        historical = None
        development = [
            {**{key: item["assessment"][key] for key in fields},
             "source_kind": "retained_synthetic_capture", "split": "development"}
            for item in context["development_evidence"]
        ]
    else:
        historical = {**{key: context[key] for key in fields},
                      **{key: pinned["case"][key] for key in ("source_kind", "split")}}
        development = []
    return {"budget": ledger.inspect_workflow(workflow, include_dispatches=True),
            "historical_context": historical, "development_contexts": development}


def job_accounting(config, store, ledger, job):
    return job_details(config, store, ledger, job)["budget"]


class RecipeInputs:
    def __init__(self, config, store, analysis, artifacts, agent, ledger):
        self.config, self.store, self.analysis = config, store, analysis
        self.artifacts, self.agent, self.ledger = artifacts, agent, ledger

    def _retained(self, review_id):
        if not hash_value(review_id):
            raise ContractError("watch_recipe_retained_review_invalid")
        prefix = "dbo." if self.store.sql_server else ""
        with self.store.transaction() as cursor:
            cursor.execute(
                f"SELECT c.body,c.body_sha256,a.body,a.body_sha256 "
                f"FROM {prefix}WatchAgentContexts c JOIN {prefix}WatchAgentAssessments a ON a.review_id=c.review_id "
                f"JOIN {prefix}WatchAgentReviews r ON r.review_id=c.review_id "
                "WHERE c.review_id=? AND r.watch_id=? AND r.state='available'",
                (review_id, self.config.analysis_config.watch_config.watch_id))
            row = cursor.fetchone()
        if row is None:
            raise ContractError("watch_recipe_original_assessment_required")
        context, artifact = strict_json(row[0]), strict_json(row[2])
        if digest(context) != row[1] or digest(artifact) != row[3]:
            raise IntegrityConflict("watch_recipe_original_artifact_corrupt")
        assessment = artifact["assessment"]
        validate_assessment_envelope(assessment, expected_context=context)
        prior = context["previous_assessment"]
        if prior is not None:
            if not hash_value(prior.get("review_id")):
                raise ContractError("watch_recipe_previous_identity_invalid")
            with self.store.transaction() as cursor:
                cursor.execute(f"SELECT body,body_sha256 FROM {prefix}WatchAgentAssessments WHERE review_id=?",
                               (prior["review_id"],))
                previous = cursor.fetchone()
            if previous is None:
                raise ContractError("watch_recipe_previous_artifact_missing")
            previous_artifact = strict_json(previous[0])
            if digest(previous_artifact) != previous[1]:
                raise IntegrityConflict("watch_recipe_previous_artifact_corrupt")
            envelope = previous_artifact["assessment"]
            validate_assessment_envelope(envelope)
            expected_prior = {
                "watch_id": envelope["watch_id"], "run_id": envelope["run_id"],
                "review_id": envelope["review_id"], "revision_id": envelope["revision_id"],
                "assessment": envelope["assessment"], "assessment_sha256": digest(envelope),
            }
            if (prior != expected_prior or envelope["watch_id"] != context["watch_id"]
                    or envelope["run_id"] != context["run_id"] or envelope["pack_sha256"] != context["pack_sha256"]
                    or utc(envelope["reference_time"]) > utc(context["reference_time"])):
                raise IntegrityConflict("watch_recipe_previous_context_not_exact")
        self._source(context)
        return context, assessment

    def _source(self, context):
        config = self.config.analysis_config
        if (context["watch_id"] != config.watch_config.watch_id
                or context["source_policy_identity"] != config.watch_config.identity
                or context["pack_sha256"] != config.pack_identity):
            raise ContractError("watch_recipe_source_authority_differs")
        snapshot, revision, result = self.analysis._replay({
            "snapshot_id": context["snapshot_id"], "revision_id": context["revision_id"]})
        if (snapshot["run_id"] != context["run_id"] or snapshot["producer_key"] != config.producer.key
                or context["profiles"] != result["profiles"] or context["findings"] != result["findings"]
                or context["evidence_sha256"] != result["evidence_sha256"]
                or utc(context["reference_time"]) != utc(revision["reference_time"])
                or utc(context["baseline_start"]) != utc(result["baseline_start"])):
            raise IntegrityConflict("watch_recipe_historical_input_differs")

    def prepare(self, descriptor, job_id, guard):
        declared = descriptor["job"]
        if declared not in self.config.plan["jobs"] or descriptor["case_id"] != declared["job_id"]:
            raise ContractError("watch_recipe_job_not_approved")
        guard()
        if declared["kind"] == "proposal":
            context = self.artifacts.pinned(declared["input_sha256"], proposal=True)
            if context["plan_sha256"] != self.config.plan_id or context["job_id"] != declared["job_id"]:
                raise ContractError("watch_recipe_proposal_plan_differs")
            proposal_catalogue(context)
            for item in context["development_evidence"]:
                original_context, assessment = self._retained(item["assessment"]["review_id"])
                if canonical(assessment) != canonical(item["assessment"]):
                    raise IntegrityConflict("watch_recipe_development_assessment_differs")
                guard()
            approval = case = baseline = None
        else:
            case = self.artifacts.pinned(declared["case_sha256"])
            validate_case(case)
            if case["source_kind"] != "retained_synthetic_capture":
                raise ContractError("watch_recipe_paid_fixture_execution_forbidden")
            original_context, baseline = self._retained(case["context"]["review_id"])
            if original_context != case["context"] or digest(baseline) != case["baseline_assessment_sha256"]:
                raise IntegrityConflict("watch_recipe_baseline_input_not_exact")
            approval = self.artifacts.pinned(declared["approval_sha256"])
            capability = self._approval(declared, approval)
            context = evaluation_context(case, capability)
        guard()
        return {
            "schema_version": "watch-recipe-pinned-input-v1", "job_id": job_id,
            "plan_sha256": self.config.plan_id, "declared_job": declared,
            "engine_context": context, "case": case, "baseline": baseline, "approval": approval,
        }

    def _approval(self, declared, document):
        capability = CandidateApproval.from_document(document, declared["approval_sha256"], mode="evaluation")
        capability.validate_agent(self.agent)
        if (document["project_scope_sha256"] != self.config.project_scope_sha256
                or document["pack_sha256"] != self.config.analysis_config.pack_identity
                or document["candidate_profile_sha256"] != declared["candidate_profile_sha256"]
                or document["agent_contract_sha256"] != declared["agent_contract_sha256"]):
            raise ContractError("watch_recipe_candidate_authority_differs")
        return capability

    def validate_result(self, job, pinned, result):
        if (pinned["job_id"] != job["job_id"] or pinned["plan_sha256"] != self.config.plan_id
                or pinned["declared_job"] not in self.config.plan["jobs"]):
            raise IntegrityConflict("watch_recipe_pinned_job_differs")
        context, declared = pinned["engine_context"], pinned["declared_job"]
        if declared["agent_contract_sha256"] != digest(self.agent.definition):
            raise ContractError("watch_recipe_agent_contract_differs")
        if declared["kind"] == "proposal":
            if proposal_input_sha256(context) != declared["input_sha256"]:
                raise IntegrityConflict("watch_recipe_proposal_input_differs")
            validate_proposal_envelope(result, expected_context=context, expected_agent=self.agent)
        else:
            if digest(pinned["case"]) != declared["case_sha256"]:
                raise IntegrityConflict("watch_recipe_case_pin_differs")
            approval = self._approval(declared, pinned["approval"])
            if context != evaluation_context(pinned["case"], approval):
                raise IntegrityConflict("watch_recipe_evaluation_context_differs")
            validate_assessment_envelope(result, expected_context=context, expected_agent=self.agent,
                                         candidate_approval=approval)

    def compare(self, plan, outcomes):
        if digest(plan) != self.config.plan_id or len(outcomes) != len(plan["jobs"]):
            raise ContractError("watch_recipe_comparison_scope_differs")
        comparisons, cases, rows = [], [], []
        for declared, outcome in zip(plan["jobs"], outcomes, strict=True):
            case = self.artifacts.pinned(declared["case_sha256"])
            cases.append(case)
            row = {"case_id": case["case_id"], "case_sha256": digest(case), "job_id": outcome["job_id"],
                   "state": outcome["state"], "error": outcome["error"], "comparison": None,
                   **job_details(self.config, self.store, self.ledger, outcome),
                   "elapsed_seconds": ((utc(outcome["finished_at"]) - utc(outcome["started_at"])).total_seconds()
                                       if outcome["finished_at"] and outcome["started_at"] else None)}
            if outcome["state"] == "available":
                events = self.store.events(self.config, outcome["job_id"])
                input_event = next(item for item in events if item["kind"] == "input_pinned")
                reference = self.store.read_artifact(self.config, input_event["artifact"])["context_reference"]
                pinned = self.store.read_artifact(self.config, reference)
                self.validate_result(outcome, pinned, outcome["artifact"])
                approval = self._approval(declared, pinned["approval"])
                result = compare_case(case, pinned["baseline"], outcome["artifact"], approval=approval)
                comparisons.append(result)
                row["comparison"] = result
            rows.append(row)
        batch = compare_batch(cases, comparisons) if len(comparisons) == len(cases) else {
            "schema_version": "watch-recipe-batch-comparison-v1", "qualified": False,
            "decision": "reject_or_incomplete", "case_count": len(cases),
            "production_authorized": False, **SAFETY,
        }
        return {"schema_version": "watch-recipe-plan-comparison-v1", "plan_id": self.config.plan_id,
                "cases": rows, "batch": batch, "production_authorized": False, **SAFETY}


class FoundryRecipeExecutor:
    def __init__(self, environment, root, config, analysis, agent, registration, ledger):
        self.environment, self.root, self.config = environment, root, config
        self.analysis, self.agent, self.registration, self.ledger = analysis, agent, registration, ledger

    def __call__(self, pinned, guard, sink):
        if not flag(self.environment, "ITOPS_WATCH_RECIPE_ENABLED"):
            raise ContractError("watch_recipe_paid_admission_disabled")
        build = _required(self.environment, "ITOPS_WATCH_RECIPE_BUILD_SHA256")

        def paid_guard():
            guard()
            if (not flag(self.environment, "ITOPS_WATCH_RECIPE_ENABLED")
                    or _required(self.environment, "ITOPS_WATCH_RECIPE_PLAN_SHA256") != self.config.plan_id
                    or _required(self.environment, "ITOPS_WATCH_RECIPE_BUILD_SHA256") != build):
                raise ContractError("watch_recipe_authority_changed")
            require_running_build(build, service="worker", root=self.root)

        paid_guard.remaining_seconds = guard.remaining_seconds
        paid_guard()
        from azure.ai.projects import AIProjectClient
        from ..service_runtime import _identity

        context = pinned["engine_context"]
        is_proposal = pinned["declared_job"]["kind"] == "proposal"
        workflow_id = proposal_workflow_id(context) if is_proposal else context["review_id"]
        credential = _identity(self.environment, read_timeout=15)
        with AIProjectClient(
            endpoint=self.registration.document["project_endpoint"], credential=credential, retry_total=0,
            connection_timeout=5, read_timeout=min(15, guard.remaining_seconds()),
        ) as project:
            service = FoundryVersionService(project)
            entry = self.registration.document["agents"][0]
            version = service.get(self.agent.reference.name, self.agent.reference.version)
            if version.version != self.agent.reference.version or service.project_endpoint != self.registration.document["project_endpoint"]:
                raise ContractError("watch_recipe_remote_version_differs")
            _check_version(version, entry, {
                "itops_plan": self.registration.sha256, "itops_definition": entry["definition_sha256"],
            })
            paid_guard()

            def journal(kind, event):
                clean = deepcopy(event)
                expected = {
                    "agent": self.agent.reference.name, "agent_version": self.agent.reference.version,
                    "contract_sha256": digest(self.agent.definition),
                }
                expected.update(
                    {"job_id": context["job_id"], "plan_sha256": self.config.plan_id} if is_proposal else
                    {key: context[key] for key in ("review_id", "watch_id", "run_id", "snapshot_id",
                                                  "revision_id", "pack_sha256")})
                if any(key in clean and clean[key] != value for key, value in expected.items()):
                    raise ContractError("watch_recipe_event_scope_differs")
                if kind == "stage_validated":
                    key = "validated_proposal" if is_proposal else "validated_assessment"
                    if key not in clean:
                        raise ContractError("watch_recipe_complete_envelope_required")
                    clean["validated_result"] = clean.pop(key)
                sink(kind, clean)

            with project.get_openai_client() as client:
                transport = DeadlineTransport(OpenAIResponsesTransport(
                    client, final_response_required=lambda: (
                        self.ledger.inspect_workflow(workflow_id)["api_calls"] >= self.ledger.limits.api_calls),
                ), paid_guard)
                if is_proposal:
                    return RecipeProposalEngine(self.agent, transport, self.ledger).execute(context, paid_guard, journal)
                approval = CandidateApproval.from_document(
                    pinned["approval"], pinned["declared_job"]["approval_sha256"], mode="evaluation")
                backend = CaseBackend(self.analysis, pinned["case"])
                return WatchAgentEngine(
                    backend, self.agent, transport, self.ledger, max_history_bytes=MAX_HISTORY_BYTES,
                    candidate_approval=approval, evaluation_case=pinned["case"],
                ).execute(context, paid_guard, journal)


class WatchRecipeBackend:
    def __init__(self, config, store, runner, ledger):
        self.config, self.store, self.runner, self.ledger = config, store, runner, ledger

    def tick(self):
        return self.runner.tick()

    def invoke(self, operation, body):
        from ..service_watch_recipes import validate_request
        validate_request(operation, body)
        if operation == "status":
            return {**self.store.status(self.config), "budget": self.ledger.inspect_month(),
                    "budget_scope": "existing_project_monthly_ledger_not_a_separate_allowance"}
        if operation == "plans":
            return self.store.list_plans(self.config, body.get("limit", 10))
        if operation == "plan":
            return self.store.read_plan(self.config, body["plan_id"])
        if operation == "job":
            job = self.store.read_job(self.config, body["job_id"])
            return self.store._bounded(self.config, {
                **job, **job_details(self.config, self.store, self.ledger, job)})
        return self.store.read_comparison(self.config, body["plan_id"])


def create_backend(environment, *, root=None):
    from ..service_runtime import _document
    from ..watch_analysis.runtime import create_backend as create_analysis_backend

    root = Path(root) if root is not None else Path(__file__).resolve().parents[2]
    analysis = create_analysis_backend(environment, root=root)
    artifacts = RuntimeArtifacts(root)
    endpoint = project_endpoint(_required(environment, "ITOPS_PROJECT_ENDPOINT"))
    plan = artifacts.named("watch-recipe-execution-plan.json", maximum=65536)
    config = WatchRecipeConfig.from_document(
        analysis.config, plan, _required(environment, "ITOPS_WATCH_RECIPE_PLAN_SHA256"), digest(endpoint),
        enabled=flag(environment, "ITOPS_WATCH_RECIPE_ENABLED"))
    registration = artifacts.named("watch-recipe-registration-plan.json", maximum=131072)
    receipt = artifacts.named("watch-recipe-registration-receipt.json", maximum=131072)
    if config.mode == "proposal":
        agent, registered_plan = registered_proposal_runtime_agent(endpoint, registration, receipt)
    else:
        approval = artifacts.pinned(plan["jobs"][0]["approval_sha256"])
        agent, registered_plan = registered_candidate_runtime_agent(
            endpoint, approval["compiled"], registration, receipt)
        for job in plan["jobs"]:
            capability = CandidateApproval.from_document(
                artifacts.pinned(job["approval_sha256"]), job["approval_sha256"], mode="evaluation")
            capability.validate_agent(agent)
            if capability.document["project_scope_sha256"] != digest(endpoint):
                raise ContractError("watch_recipe_approval_project_differs")
    if any(job["agent_contract_sha256"] != digest(agent.definition) for job in plan["jobs"]):
        raise ContractError("watch_recipe_runtime_contract_not_approved")
    prior = _document(environment, "ITOPS_RUNTIME_CONFIG_PATH", root)
    if type(prior) is not dict or "budget" not in prior:
        raise ContractError("watch_recipe_existing_budget_authority_missing")
    limits = validate_watch_budget(artifacts.named("watch-agent-budget.json"), BudgetLimits.parse(prior["budget"]))
    factory = analysis.store.connection_factory
    ledger = BudgetLedger(factory, limits, digest(endpoint))
    require_budget(ledger)
    store = SqlServerWatchRecipeStore(factory, analysis.runner.evidence)
    inputs = RecipeInputs(config, store, analysis, artifacts, agent, ledger)
    executor = FoundryRecipeExecutor(environment, root, config, analysis, agent, registered_plan, ledger)
    runner = WatchRecipeRunner(config, store, executor, prepare=inputs.prepare,
                               validate_result=inputs.validate_result, compare=inputs.compare)
    return WatchRecipeBackend(config, store, runner, ledger)
