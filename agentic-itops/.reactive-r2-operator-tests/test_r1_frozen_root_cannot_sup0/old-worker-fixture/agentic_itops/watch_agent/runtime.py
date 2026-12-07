"""Lazy Foundry execution and model-free, source-bound assessment reads."""
from dataclasses import MISSING, fields
from pathlib import Path

from ..consumer.budget import BudgetLedger, BudgetLimits
from ..consumer.contracts import ContractError, canonical, digest, strict_json, utc
from ..consumer.responses import OpenAIResponsesTransport
from ..hosting import _required
from ..registration import FoundryVersionService, project_endpoint
from ..release_identity import require_running_build
from ..service_watch import flag
from .budget import MAX_HISTORY_BYTES, validate_watch_budget
from .config import WatchAgentConfig
from .engine import WatchAgentEngine
from .registration import registered_runtime_agent, verify_remote_watch_profile
from .runner import WatchAgentRunner
from .store import SqlServerWatchAgentStore


def load_configuration(environment, analysis_config):
    raw = _required(environment, "ITOPS_WATCH_AGENT_CONFIG_JSON")
    if len(raw.encode("utf-8")) > 8192:
        raise ContractError("watch_agent_configuration_too_large")
    value = strict_json(raw)
    configurable = {field.name: field for field in fields(WatchAgentConfig)
                    if field.name not in {"analysis_config", "enabled"}}
    required = {name for name, field in configurable.items()
                if field.default is MISSING and field.default_factory is MISSING}
    if type(value) is not dict or value.keys() - configurable.keys() or not required <= value.keys():
        raise ContractError("watch_agent_configuration_fields_invalid")
    return WatchAgentConfig(
        analysis_config=analysis_config, enabled=flag(environment, "ITOPS_WATCH_AGENT_ENABLED"),
        **{**value, "activated_at": utc(value["activated_at"])},
    )


class DeadlineTransport:
    def __init__(self, transport, guard):
        if not callable(getattr(guard, "remaining_seconds", None)):
            raise ContractError("watch_agent_remaining_deadline_required")
        self.transport, self.guard = transport, guard

    def respond(self, agent, history, max_output_tokens, timeout_seconds):
        self.guard()
        remaining = min(timeout_seconds, self.guard.remaining_seconds())
        if remaining <= 0:
            raise TimeoutError("watch_agent_deadline_exceeded")
        return self.transport.respond(agent, history, max_output_tokens, remaining)


class FoundryWatchExecutor:
    def __init__(self, environment, root, analysis, agent, plan, ledger):
        self.environment, self.root, self.analysis = environment, root, analysis
        self.agent, self.plan, self.ledger = agent, plan, ledger

    def __call__(self, context, guard, event_sink):
        if not flag(self.environment, "ITOPS_WATCH_AGENT_ENABLED"):
            raise ContractError("watch_agent_paid_admission_disabled")
        expected_build = _required(self.environment, "ITOPS_WATCH_AGENT_BUILD_SHA256")

        def paid_guard():
            guard()
            require_running_build(expected_build, service="worker", root=self.root)

        remaining = getattr(guard, "remaining_seconds", None)
        if not callable(remaining):
            raise ContractError("watch_agent_remaining_deadline_required")
        paid_guard.remaining_seconds = remaining
        paid_guard()
        from azure.ai.projects import AIProjectClient
        from ..service_runtime import _identity

        credential = _identity(self.environment, read_timeout=15)
        with AIProjectClient(
            endpoint=self.plan.document["project_endpoint"], credential=credential, retry_total=0,
            connection_timeout=5, read_timeout=min(15, remaining()),
        ) as project:
            verify_remote_watch_profile(FoundryVersionService(project), self.plan, self.agent.reference)
            paid_guard()
            with project.get_openai_client() as client:
                transport = DeadlineTransport(OpenAIResponsesTransport(
                    client, final_response_required=lambda: (
                        self.ledger.inspect_workflow(context["review_id"])["api_calls"]
                        >= self.ledger.limits.api_calls),
                ), paid_guard)
                return WatchAgentEngine(
                    self.analysis, self.agent, transport, self.ledger,
                    max_history_bytes=MAX_HISTORY_BYTES,
                ).execute(context, paid_guard, event_sink)


class WatchAgentBackend:
    def __init__(self, config, store, runner, ledger):
        self.config, self.store, self.runner, self.ledger = config, store, runner, ledger

    def tick(self):
        return self.runner.tick()

    def invoke(self, operation, body):
        from ..service_watch_agent import validate_request

        validate_request(operation, body)
        config = self.config
        if operation == "status":
            return {
                **self.store.status(config),
                "source_watch_id": config.analysis_config.source_watch_id,
                "agent_name": config.agent_name, "agent_version": config.agent_version,
                "profile_sha256": config.profile_sha256, "approved_pack_sha256": config.approved_pack_sha256,
                "interval_seconds": config.interval_seconds, "deadline_seconds": config.deadline_seconds,
                "budget": self.ledger.inspect_month(),
                "budget_scope": "existing_project_monthly_ledger_not_a_separate_allowance",
                "review_limits": {"provider_calls": self.ledger.limits.api_calls,
                                  "tool_calls": self.ledger.limits.tool_calls,
                                  "workflow_tokens": self.ledger.limits.workflow_tokens,
                                  "usage_mode": self.ledger.limits.usage_mode},
            }
        if operation == "assessments":
            value = self.store.list_assessments(config, body.get("run_id"), body.get("limit", 10))
            return {**value, "assessments": [
                {**item["latest"], "previous_available": item["available"]}
                for item in value["assessments"]]}
        if operation == "history":
            return self.store.read_history(config, body["run_id"], body.get("limit", 10))
        value = self.store.read_review(config, body["review_id"], include_events=False)
        if value is None:
            raise KeyError("unknown_watch_review")
        return value


def create_backend(environment, *, root=None, watch_id=None):
    from ..service_runtime import _document
    from ..watch_analysis.runtime import create_backend as create_analysis_backend
    from ..watch_scopes import COMPRESSOR, require_compressor_admission, select_environment

    root = Path(root) if root is not None else Path(__file__).resolve().parents[2]
    selected, selected_environment = select_environment(environment, watch_id, capability="agent")
    analysis = (create_analysis_backend(environment, root=root) if watch_id is None else
                create_analysis_backend(environment, root=root, watch_id=selected))
    config = load_configuration(selected_environment, analysis.config)
    if selected == COMPRESSOR:
        prior_config = strict_json(_required(environment, "ITOPS_WATCH_AGENT_CONFIG_JSON"))
        if config.max_reviews_per_hour > prior_config.get("max_reviews_per_hour", 18):
            raise ContractError("watch_agent_shared_hourly_authority_exceeded")
    endpoint = project_endpoint(_required(environment, "ITOPS_PROJECT_ENDPOINT"))

    def artifact(name):
        path = root / ".runtime" / name
        try:
            if path.stat().st_size > 131072:
                raise ContractError("watch_agent_runtime_artifact_too_large")
            return strict_json(path.read_bytes())
        except OSError:
            raise ContractError("watch_agent_runtime_artifact_unavailable") from None

    artifact_prefix = "watch-compressor-agent" if selected == COMPRESSOR else "watch-agent"
    agent, plan = registered_runtime_agent(
        endpoint, artifact(artifact_prefix + "-registration-plan.json"),
        artifact(artifact_prefix + "-registration-receipt.json"))
    if (config.agent_name != agent.reference.name or config.agent_version != agent.reference.version
            or config.contract_sha256 != digest(agent.definition)
            or config.profile_sha256 != agent.definition["provenance"]["profile_sha256"]):
        raise ContractError("watch_agent_runtime_contract_not_approved")
    prior = _document(environment, "ITOPS_RUNTIME_CONFIG_PATH", root)
    if type(prior) is not dict or "budget" not in prior:
        raise ContractError("watch_agent_existing_budget_authority_missing")
    limits = validate_watch_budget(artifact("watch-agent-budget.json"), BudgetLimits.parse(prior["budget"]))
    factory = analysis.store.connection_factory
    ledger = BudgetLedger(factory, limits, digest(endpoint))
    store = SqlServerWatchAgentStore(factory)
    executor = FoundryWatchExecutor(selected_environment, root, analysis, agent, plan, ledger)
    guard = (lambda: require_compressor_admission(environment, selected)) if selected == COMPRESSOR else None
    runner = WatchAgentRunner(config, store, analysis.store, executor, admission_guard=guard)
    return WatchAgentBackend(config, store, runner, ledger)
