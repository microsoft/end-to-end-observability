"""Real registered PortfolioRuntime over original-bound immutable Watch evidence."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import logging
from types import SimpleNamespace

from ..consumer.budget import BudgetLedger, BudgetLimits
from ..consumer.contracts import canonical, digest, iso, strict_json, utc
from ..consumer.responses import OpenAIResponsesTransport
from ..consumer.storage_contract import EvidenceRef
from ..hosting import _required
from ..portfolio import compile_portfolio
from ..registration import (
    RegistrationPlan, bind_registered_runtime_agents, portfolio_model_decision, project_endpoint)
from ..runtime import PortfolioRuntime
from ..service_backends import OVERLAY as SAFETY_OVERLAY, EvidenceBackends, TrustedDispatch
from ..watch_agent.budget import validate_watch_budget
from .config import require


REACTIVE_EMBEDDING_POLICY_VERSION = "watch-reactive-embedding-bounded-v1"
LOGGER = logging.getLogger(__name__)


def guarded_http_client(guard, *, timeout_seconds=15, transport=None):
    import httpx2
    return httpx2.Client(
        timeout=timeout_seconds, follow_redirects=False, trust_env=False, transport=transport,
        event_hooks={"request": [lambda request: guard()]})


REACTIVE_CONTEXT_TOKENS = 262144


def shared_limits(watch_document, runtime_document, authority, lease_seconds):
    approved = BudgetLimits.parse(runtime_document["budget"])
    # The approved budget sets the reactive output ceiling; reasoning tokens count against it.
    require(8192 <= approved.max_output_tokens <= 65536, "output_ceiling_out_of_range")
    watch = validate_watch_budget(watch_document, approved)
    require(watch.caps_enforced and watch.sha256 == authority.monthly_policy_sha256
            and watch.monthly_nanodollars == authority.monthly_limit_nanodollars,
            "existing_monthly_authority_differs")
    # Multi-tool RCA histories outgrow the 131k single-watch-agent context; the
    # approved chat model budget still caps the reactive context.
    reactive = replace(watch, policy_version="watch-reactive-bounded-v1",
                       model_context_tokens=min(approved.model_context_tokens, REACTIVE_CONTEXT_TOKENS),
                       max_output_tokens=approved.max_output_tokens,
                       api_calls=40, tool_calls=40,
                       deadline_seconds=min(1740, lease_seconds - 5))
    return replace(reactive, workflow_tokens=40 * reactive.reserved_tokens)


def reactive_embedding_limits(embedding_document: dict, parent_limits: BudgetLimits) -> BudgetLimits:
    """Enforce reactive-only limits without rewriting the approved legacy policy.

    Pricing and token bounds remain original-bound. The monthly limit belongs
    to the existing project ledger, not the legacy embedding allowance.
    The deadline follows the parent investigation: the postmortem retrieves
    after the core stages, well past a short legacy window. WorkflowKnowledge
    still fences each embedding by the parent time remaining, and the call
    cap bounds spend.
    """
    approved = BudgetLimits.parse(embedding_document)
    require(isinstance(parent_limits, BudgetLimits) and parent_limits.caps_enforced
            and parent_limits.policy_version == "watch-reactive-bounded-v1",
            "enforced_reactive_parent_budget_required")
    return replace(
        approved, policy_version=REACTIVE_EMBEDDING_POLICY_VERSION, usage_mode="enforced",
        monthly_nanodollars=parent_limits.monthly_nanodollars,
        api_calls=min(3, approved.api_calls),
        deadline_seconds=parent_limits.deadline_seconds)


class CandidateEvidence:
    def __init__(self, claim, candidate):
        self.document = canonical(candidate)
        # Content-addressed like blob evidence so review can register the
        # result; the immutable candidate itself stays in reactive SQL.
        self.reference = EvidenceRef(
            "evidence/" + digest(candidate) + ".json", digest(candidate), len(self.document))
        require(self.reference.sha256 == claim["candidate_sha256"], "candidate_identity_differs")

    def read(self, reference):
        require(reference == self.reference, "evidence_reference_outside_case")
        return self.document


class PinnedEvidenceBackends(EvidenceBackends):
    def __init__(self, candidate, *, lifecycle_workflow_id=None):
        super().__init__(candidate["source"]["producer_key"], candidate["source"]["run_id"])
        self.candidate_sha256 = digest(candidate)
        provenance = candidate["watch_provenance"]
        self.workflow_id = digest(["watch-reactive-investigation-v1", digest([
            "watch-reactive-decision-v1", candidate["watch_provenance"]["watch_id"],
            provenance["case_id"], provenance["case_revision_id"]])])
        # The post-closure postmortem runs under its own budget workflow.
        self.workflow_ids = {self.workflow_id, lifecycle_workflow_id} - {None}

    def call(self, operation, context):
        require(digest(context.candidate) == self.candidate_sha256, "tool_candidate_substituted")
        require(context.workflow_id in self.workflow_ids, "tool_workflow_substituted")
        asset = context.candidate.get("asset_context")
        if operation == "getResourceContext" and asset is not None:
            candidate = context.candidate
            return {"status": "found", "found": True, "target": candidate["target"]["id"],
                    "source": candidate["source"], "resources": [asset],
                    "criticality": asset["criticality"], "environment": asset["environment"],
                    "coverage": "trusted_synthetic_asset_register_not_ARM", **SAFETY_OVERLAY}
        result = super().call(operation, context)
        if operation == "normalizeSignals":
            result["report"].update(status="automatic_watch_case_investigation",
                                    trigger_provenance=context.candidate["watch_provenance"])
        if operation == "runKqlQuery":
            result["query_authority"] = "immutable_watch_snapshot_original_accepted_observations"
        return result


class LogJournal:
    """Journal for post-closure work that holds no reactive case claim.

    The durable budget ledger still records every paid call; stage events go
    to worker telemetry instead of a (finished) investigation journal.
    """

    def __init__(self, store):
        self.connection_factory = store.connection_factory

    def event(self, config, claim, kind, event):
        error = event.get("error") if isinstance(event, dict) else None
        LOGGER.info("watch_reactive_postmortem_event watch_id=%s kind=%s error=%s",
                    config.watch_id, kind, f"{type(error).__name__}: {str(error)[:600]}" if error else None)

    def sink(self, kind, event):
        error = event.get("error")
        LOGGER.warning("watch_reactive_postmortem_%s error=%s", kind,
                       f"{type(error).__name__}: {str(error)[:600]}" if error else None)

    def call_intent(self, config, claim, kind, fingerprint):
        return None

    def call_finished(self, config, claim, call_id):
        return None


class JournalTransport:
    BYTES_PER_TOKEN = 3

    def __init__(self, transport, store, config, claim, guard, *, input_bound=None, definitions=None):
        self.transport, self.store, self.config, self.claim, self.guard = (
            transport, store, config, claim, guard)
        self.input_bound, self.definitions = input_bound, definitions

    def respond(self, agent, history, max_output_tokens, timeout_seconds):
        remaining = self.guard()
        if self.input_bound is not None:
            definition = self.definitions[agent.reference.name]
            # JSON context averages ~3.5-4 bytes/token; 3 keeps a conservative estimate
            # without rejecting later portfolio stages. Provider usage is still checked on settle.
            estimated = (len(canonical(history)) + len(canonical(definition))) // self.BYTES_PER_TOKEN
            require(estimated + 4096 + max_output_tokens
                    <= self.input_bound, "complete_context_exceeds_conservative_byte_token_bound")
        intent = self.store.call_intent(self.config, self.claim, "model",
                                       digest([agent.reference.extra_body(), history, max_output_tokens]))
        # Closing the SQL transaction before credential/provider calls is mandatory.
        self.guard()
        result = self.transport.respond(agent, history, max_output_tokens,
                                        min(timeout_seconds, remaining))
        self.store.call_finished(self.config, self.claim, intent)
        return result


class FoundryReactiveExecutor:
    def __init__(self, environment, root, store):
        self.environment, self.root, self.store = environment, root, store

    def __call__(self, config, claim, candidate, guard):
        def analyze(runtime, evidence):
            return runtime.analyze(
                claim["investigation_id"], evidence.reference,
                producer_key=candidate["source"]["producer_key"], run_id=candidate["source"]["run_id"],
                analysis_revision=1,
                evidence_retained_until=utc(config.authority.expires_at) + EVIDENCE_RETENTION,
                guard=guard,
                event_sink=lambda kind, event: self.store.event(config, claim, kind, event))
        return self._execute(config, claim, candidate, guard, self.store, analyze)

    def postmortems(self, config, guard, *, repository=None, projector=None):
        """Draft one postmortem for a human-closed reactive incident of this watch.

        The drafter requires a real human closure, so drafting waits for the
        review Close action. The draft is projected through the review app
        (the worker has no review write grants) as revision 2; a human
        accepts it and a KnowledgeReviewer approves publication. One attempt
        per incident: the deterministic workflow budget is never reopened.
        """
        from ..application_jobs import ApplicationJobs
        from ..review import SqlServerReviewRepository
        require(projector is not None, "review_projector_required")
        repository = repository or SqlServerReviewRepository(self.store.connection_factory)
        for incident_id in repository.closed_reactive_incidents():
            revision = repository.get_revision(incident_id, 1)
            result = revision["result"]
            candidate = self.store.investigation_candidate(config, result["workflow_id"])
            if candidate is None:
                continue
            # v2: the v1 workflows drafted but could not register (no worker review grants).
            workflow_id = digest(["watch-reactive-postmortem-v2", result["workflow_id"]])
            if self.store.workflow_opened(workflow_id):
                continue
            closure = ApplicationJobs._closure_receipt(revision)
            reference = EvidenceRef(**result["coverage"]["candidate_evidence"])
            require(digest(candidate) == reference.sha256, "closed_incident_candidate_differs")
            draft = strict_json(canonical(result))
            draft.update(result_id=workflow_id, workflow_id=workflow_id, analysis_revision=2,
                         created_at_utc=iso(datetime.now(timezone.utc)))
            draft.pop("postmortem_draft", None)
            draft["stage_results"][POSTMORTEM] = {"status": "not-triggered", "triggered": False}
            journal = LogJournal(self.store)
            final = self._execute(
                config, {"candidate_sha256": reference.sha256, "investigation_id": result["workflow_id"]},
                candidate, guard, journal,
                lambda runtime, evidence: draft_postmortem(
                    runtime, draft, candidate, evidence.reference, guard, journal.sink, closure=closure),
                workflow_id=workflow_id)
            if "postmortem_draft" not in final:
                return {"status": "postmortem_incomplete", "incident_id": incident_id}
            registered = projector(final, candidate)
            return {"status": "postmortem_drafted", "incident_id": incident_id,
                    "analysis_revision": 2, "etag": registered["etag"]}
        return None

    def _execute(self, config, claim, candidate, guard, journal, work, *, workflow_id=None):
        from ..service_runtime import _document, _identity
        from ..review import SqlServerReviewRepository
        from ..review.search_delivery import (
            ManagedIdentityEmbedding, SearchServiceSettings)
        from ..service_search import WorkflowKnowledge, approved_search_binding
        from azure.ai.projects import AIProjectClient

        guard()
        env, root = self.environment, self.root
        endpoint = project_endpoint(_required(env, "ITOPS_PROJECT_ENDPOINT"))
        original = _document(env, "ITOPS_RUNTIME_CONFIG_PATH", root)
        watch_path = root / ".runtime" / "watch-agent-budget.json"
        require(watch_path.stat().st_size <= 8192, "budget_artifact_too_large")
        limits = shared_limits(strict_json(watch_path.read_bytes()), original,
                               config.authority, config.lease_seconds)
        ledger = BudgetLedger(self.store.connection_factory, limits, digest(endpoint))
        period = ledger.ensure_month_limit()
        require(period["stored_limit_nanodollars"] == limits.monthly_nanodollars,
                "existing_monthly_ledger_required")
        portfolio = compile_portfolio(
            root, _document(env, "ITOPS_BINDINGS_PATH", root), mode="trusted_dispatch")
        plan = RegistrationPlan(canonical(_document(env, "ITOPS_REGISTRATION_PLAN_PATH", root)).decode())
        require(plan.document["project_endpoint"] == endpoint, "registered_project_differs")
        decision = portfolio_model_decision(plan.document["model_deployment"], limits)
        require(decision != "deployment_not_approved"
                and plan.document["sampling"] == "model_defaults", "registered_project_differs")
        require(decision == "approved", "registered_model_rates_below_floor")
        agents = bind_registered_runtime_agents(
            portfolio, plan, _document(env, "ITOPS_REGISTRATION_RECEIPT_PATH", root))
        scope = candidate["source"]
        # Exact source authority is derived only after the SQL-fenced case claim.
        # Never construct wildcard/dynamic scopes during disabled/read-only startup.
        search_env = {**env, "ITOPS_SEARCH_SCOPES_JSON": canonical([{
            "producer_key": scope["producer_key"], "run_id": scope["run_id"]}]).decode()}
        settings = SearchServiceSettings.from_environment(search_env)
        bindings = strict_json(portfolio.bindings_json)
        require(bindings["search"]["search_knowledge"] == approved_search_binding(settings.snapshot_id),
                "registered_search_binding_differs")
        embedding_document = strict_json(_required(env, "ITOPS_EMBEDDING_BUDGET_JSON"))
        embedding_limits = reactive_embedding_limits(embedding_document, limits)
        embedding_ledger = BudgetLedger(
            self.store.connection_factory, embedding_limits, ledger.scope)
        journal.event(config, claim, "runtime_bound", {
            "portfolio_sha256": portfolio.content_sha256, "registration_plan_sha256": plan.sha256,
            "agent_versions": {name: agent.reference.version for name, agent in agents.items()},
            "budget_project_scope": ledger.scope, "budget_policy_sha256": limits.sha256,
            "existing_monthly_policy_sha256": config.authority.monthly_policy_sha256,
            "monthly_limit_nanodollars": limits.monthly_nanodollars,
            "embedding_monthly_scope": embedding_ledger.scope,
            "embedding_source_policy_sha256": BudgetLimits.parse(embedding_document).sha256,
            "embedding_policy_sha256": embedding_limits.sha256,
            "embedding_policy_version": embedding_limits.policy_version,
            "embedding_usage_mode": embedding_limits.usage_mode,
            "candidate_sha256": claim["candidate_sha256"], "execution_allowed": False,
        })
        guard()
        credential = _identity(env, read_timeout=10)
        exact_scope = SimpleNamespace(
            producer=SimpleNamespace(key=scope["producer_key"]), run_id=scope["run_id"])
        store, active, held, paid_guard = journal, config, claim, guard

        class GuardedEmbedding(ManagedIdentityEmbedding):
            def __init__(self, *args, **kwargs):
                kwargs["http_client"] = guarded_http_client(
                    paid_guard, timeout_seconds=settings.timeout_seconds)
                super().__init__(*args, **kwargs)
                token_provider = self.token_provider

                def guarded_token():
                    token = token_provider()
                    paid_guard()
                    return token
                self.token_provider = guarded_token

            def embed(self, text, *, operation_id):
                paid_guard()
                intent = store.call_intent(active, held, "embedding", digest([operation_id, text]))
                paid_guard()
                value = super().embed(text, operation_id=operation_id)
                store.call_finished(active, held, intent)
                return value

        domain_key = (scope["producer_key"], scope["domain"])
        knowledge = WorkflowKnowledge(
            settings, credential, SqlServerReviewRepository(self.store.connection_factory),
            embedding_ledger, exact_scope, parent_ledger=ledger, embedding_type=GuardedEmbedding,
            domain=scope["domain"] if domain_key in settings.domain_sources else None)
        evidence = CandidateEvidence(claim, candidate)
        local = PinnedEvidenceBackends(candidate, lifecycle_workflow_id=workflow_id)

        def search(context):
            guard()
            return knowledge(context)

        def tools(agent, operation, context):
            guard()
            return local.call(operation, context)

        try:
            guard()
            with AIProjectClient(endpoint=endpoint, credential=credential, retry_total=0,
                                 connection_timeout=5, read_timeout=min(15, guard())) as project:
                # SDK request hooks run after token acquisition, closing the
                # expiry window between authentication and paid HTTP dispatch.
                with project.get_openai_client(http_client=guarded_http_client(guard)) as client:
                    transport = JournalTransport(OpenAIResponsesTransport(client), journal,
                                                 config, claim, guard,
                                                 input_bound=limits.model_context_tokens,
                                                 definitions={entry["name"]: entry["definition"]
                                                              for entry in plan.document["agents"]})
                    runtime = PortfolioRuntime(
                        agents, transport, ledger, evidence, original["gate_policy"],
                        TrustedDispatch(portfolio, tools, search),
                        knowledge_guard=knowledge.guard, before_paid_call=guard,
                        citation_retries=1)
                    return work(runtime, evidence)
        finally:
            credential.close()


# Reactive SQL evidence rows are immutable (no-delete), so approved lessons may
# outlive the 24 h source authority that produced them.
EVIDENCE_RETENTION = timedelta(days=30)
POSTMORTEM = "postmortem-drafter"


def draft_postmortem(runtime, result, candidate, reference, guard, event_sink, *, closure=None):
    """Draft the knowledge postmortem for a reactive investigation.

    With ``closure`` (the authoritative human Close receipt) the drafter runs
    against a closed review; without it, as an unpublished pre-review draft.
    The draft is AI-authored and unpublished. Knowledge publication still
    requires human acceptance and a separate KnowledgeReviewer approval.
    A failed draft never downgrades the completed investigation.
    """
    from jsonschema import ValidationError
    from ..consumer.budget import BudgetExceeded
    from ..consumer.responses import AgentFailure
    from ..portfolio_schemas import PortfolioError
    from ..result_identity import bind_result_identity
    from ..review.contracts import digest as review_digest

    incident = {key: value for key, value in candidate.items() if key != "observations"}
    incident["observation_count"] = len(candidate.get("observations", ()))
    lifecycle = result.get("observed_lifecycle", "unknown")
    payload = {
        "source": result["source"], "incident": incident, "prior_result": result,
        "review_state": "closed" if closure is not None else "pending_human_review",
        "savings_estimate_supported": False,
        "closure_basis": ("observed_recovery" if lifecycle in {"recovery_observed", "resolved"}
                          else "administrative_closure"), **SAFETY_OVERLAY}
    if closure is not None:
        payload.update(
            closure_receipt_id=closure["receipt_id"], closure_receipt_sha256=digest(closure),
            human_closure={
                "authorized_by": "authenticated human reviewer (review app Close action)",
                "action": closure["action"], "review_state": closure["review_state"],
                "reason": closure["reason"], "closed_at_utc": closure["created_at_utc"],
                "analysis_revision": closure["analysis_revision"],
                "execution_status": closure["execution_status"]})
    receipts = []
    try:
        output = runtime.run_lifecycle_stage(
            POSTMORTEM, result["workflow_id"], payload,
            {item["evidence_id"] for item in result["evidence_refs"]}, guard=guard,
            candidate=candidate, receipt_sink=receipts.append, event_sink=event_sink,
            prereview=closure is None)
    except (AgentFailure, BudgetExceeded, PortfolioError, ValidationError) as exc:
        event_sink("postmortem_failed", {"error": exc})
        return result
    guard()
    completed = output["status"] == "completed"
    result["stage_results"][POSTMORTEM] = {
        "status": "completed" if completed else "incomplete", "triggered": True, "output": output,
        "agent_version": runtime.agents[POSTMORTEM].reference.version,
        "evidence_refs": [item["source_id"] for item in output["citations"]]}
    result["coverage"].setdefault("provider_receipts", []).extend(receipts[0]["provider_receipts"])
    retained = {ref["evidence_id"]: utc(ref["retained_until_utc"]) for ref in result["evidence_refs"]}
    for document_id, document in receipts[0]["knowledge"].items():
        if document_id not in retained:
            result["evidence_refs"].append({
                "evidence_id": document_id, "sha256": document["sha256"], "verified": True,
                "retained_until_utc": iso(min(min(retained.values()), utc(document["retained_until_utc"])))})
        result["knowledge_dependencies"] = sorted(
            set(result.get("knowledge_dependencies", [])) | {document["publication_id"]})
    if completed:
        text = canonical(output).decode()
        result["postmortem_draft"] = {
            "draft_id": result["workflow_id"], "text": text, "sha256": review_digest(text),
            "authorship": {"kind": "ai"},
            "applicability": "synthetic energy utilities; operational use prohibited"}
    bind_result_identity(result, candidate, reference)
    return result
