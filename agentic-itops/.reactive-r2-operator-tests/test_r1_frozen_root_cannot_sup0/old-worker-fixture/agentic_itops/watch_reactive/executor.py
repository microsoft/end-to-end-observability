"""Real registered PortfolioRuntime over original-bound immutable Watch evidence."""
from dataclasses import replace
from types import SimpleNamespace

from ..consumer.budget import BudgetLedger, BudgetLimits
from ..consumer.contracts import canonical, digest, strict_json
from ..consumer.responses import OpenAIResponsesTransport
from ..consumer.storage_contract import EvidenceRef
from ..hosting import _required
from ..portfolio import compile_portfolio
from ..registration import RegistrationPlan, bind_registered_runtime_agents, project_endpoint
from ..runtime import PortfolioRuntime
from ..service_backends import EvidenceBackends, TrustedDispatch
from ..watch_agent.budget import validate_watch_budget
from .config import require


def guarded_http_client(guard, *, timeout_seconds=15, transport=None):
    import httpx2
    return httpx2.Client(
        timeout=timeout_seconds, follow_redirects=False, trust_env=False, transport=transport,
        event_hooks={"request": [lambda request: guard()]})


def shared_limits(watch_document, runtime_document, authority, lease_seconds):
    approved = BudgetLimits.parse(runtime_document["budget"])
    watch = validate_watch_budget(watch_document, approved)
    require(watch.caps_enforced and watch.sha256 == authority.monthly_policy_sha256
            and watch.monthly_nanodollars == authority.monthly_limit_nanodollars,
            "existing_monthly_authority_differs")
    return replace(watch, policy_version="watch-reactive-bounded-v1",
                   api_calls=16, tool_calls=16,
                   workflow_tokens=16 * watch.reserved_tokens,
                   deadline_seconds=min(150, lease_seconds - 5))


class CandidateEvidence:
    def __init__(self, claim, candidate):
        self.document = canonical(candidate)
        self.reference = EvidenceRef(
            "watch-reactive/" + claim["investigation_id"] + "/candidate.json",
            digest(candidate), len(self.document))
        require(self.reference.sha256 == claim["candidate_sha256"], "candidate_identity_differs")

    def read(self, reference):
        require(reference == self.reference, "evidence_reference_outside_case")
        return self.document


class PinnedEvidenceBackends(EvidenceBackends):
    def __init__(self, candidate):
        super().__init__(candidate["source"]["producer_key"], candidate["source"]["run_id"])
        self.candidate_sha256 = digest(candidate)
        provenance = candidate["watch_provenance"]
        self.workflow_id = digest(["watch-reactive-investigation-v1", digest([
            "watch-reactive-decision-v1", candidate["watch_provenance"]["watch_id"],
            provenance["case_id"], provenance["case_revision_id"]])])

    def call(self, operation, context):
        require(digest(context.candidate) == self.candidate_sha256, "tool_candidate_substituted")
        require(context.workflow_id == self.workflow_id, "tool_workflow_substituted")
        result = super().call(operation, context)
        if operation == "normalizeSignals":
            result["report"].update(status="automatic_watch_case_investigation",
                                    trigger_provenance=context.candidate["watch_provenance"])
        if operation == "runKqlQuery":
            result["query_authority"] = "immutable_watch_snapshot_original_accepted_observations"
        return result


class JournalTransport:
    def __init__(self, transport, store, config, claim, guard, *, input_bound=None, definitions=None):
        self.transport, self.store, self.config, self.claim, self.guard = (
            transport, store, config, claim, guard)
        self.input_bound, self.definitions = input_bound, definitions

    def respond(self, agent, history, max_output_tokens, timeout_seconds):
        remaining = self.guard()
        if self.input_bound is not None:
            definition = self.definitions[agent.reference.name]
            require(len(canonical(history)) + len(canonical(definition)) + 4096 + max_output_tokens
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
        period = ledger.inspect_month()
        require(period["stored_limit_nanodollars"] == limits.monthly_nanodollars,
                "existing_monthly_ledger_required")
        portfolio = compile_portfolio(
            root, _document(env, "ITOPS_BINDINGS_PATH", root), mode="trusted_dispatch")
        plan = RegistrationPlan(canonical(_document(env, "ITOPS_REGISTRATION_PLAN_PATH", root)).decode())
        require(plan.document["project_endpoint"] == endpoint
                and plan.document["model_deployment"] == "gpt-5-6-luna"
                and plan.document["sampling"] == "model_defaults", "registered_project_differs")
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
        embedding_limits = BudgetLimits.parse(strict_json(_required(env, "ITOPS_EMBEDDING_BUDGET_JSON")))
        require(embedding_limits.caps_enforced, "enforced_embedding_budget_required")
        # Embeddings retain their pricing, but draw from the SAME monthly project
        # row, never the old separate embedding allowance.
        embedding_limits = replace(
            embedding_limits, monthly_nanodollars=limits.monthly_nanodollars,
            api_calls=min(3, embedding_limits.api_calls),
            deadline_seconds=min(embedding_limits.deadline_seconds, limits.deadline_seconds))
        embedding_ledger = BudgetLedger(
            self.store.connection_factory, embedding_limits, digest(endpoint))
        self.store.event(config, claim, "runtime_bound", {
            "portfolio_sha256": portfolio.content_sha256, "registration_plan_sha256": plan.sha256,
            "agent_versions": {name: agent.reference.version for name, agent in agents.items()},
            "budget_project_scope": ledger.scope, "budget_policy_sha256": limits.sha256,
            "existing_monthly_policy_sha256": config.authority.monthly_policy_sha256,
            "monthly_limit_nanodollars": limits.monthly_nanodollars,
            "embedding_monthly_scope": embedding_ledger.scope,
            "candidate_sha256": claim["candidate_sha256"], "execution_allowed": False,
        })
        guard()
        credential = _identity(env, read_timeout=10)
        exact_scope = SimpleNamespace(
            producer=SimpleNamespace(key=scope["producer_key"]), run_id=scope["run_id"])
        store, active, held, paid_guard = self.store, config, claim, guard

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

        knowledge = WorkflowKnowledge(
            settings, credential, SqlServerReviewRepository(self.store.connection_factory),
            embedding_ledger, exact_scope, parent_ledger=ledger, embedding_type=GuardedEmbedding)
        evidence = CandidateEvidence(claim, candidate)
        local = PinnedEvidenceBackends(candidate)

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
                    transport = JournalTransport(OpenAIResponsesTransport(client), self.store,
                                                 config, claim, guard,
                                                 input_bound=limits.model_context_tokens,
                                                 definitions={entry["name"]: entry["definition"]
                                                              for entry in plan.document["agents"]})
                    runtime = PortfolioRuntime(
                        agents, transport, ledger, evidence, original["gate_policy"],
                        TrustedDispatch(portfolio, tools, search),
                        knowledge_guard=knowledge.guard, before_paid_call=guard)
                    return runtime.analyze(
                        claim["investigation_id"], evidence.reference,
                        producer_key=scope["producer_key"], run_id=scope["run_id"], analysis_revision=1,
                        evidence_retained_until=config.authority.expires_at, guard=guard,
                        event_sink=lambda kind, event: self.store.event(config, claim, kind, event))
        finally:
            credential.close()
