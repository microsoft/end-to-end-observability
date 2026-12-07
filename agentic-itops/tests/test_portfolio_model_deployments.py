"""Card M-02 (release r33): the portfolio model deployment as a checked parameter. Offline only.

C1 one read-only accept set with ledger-rate floors, on both paid paths; C2 the reactive output
ceiling from the approved budget; C4 the per-call time limit; C5 the postmortem window; C7 the
bindings and packaging tools.
"""
from dataclasses import asdict, replace
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentic_itops.consumer import responses
from agentic_itops.consumer.budget import BudgetLedger, BudgetLimits
from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json
from agentic_itops.consumer.responses import AgentEngine, RuntimeAgent
from agentic_itops.registration import PORTFOLIO_MODEL_DEPLOYMENTS, portfolio_model_decision
from agentic_itops.service_backends import deployment_bindings
from agentic_itops.watch_agent.budget import validate_watch_budget, watch_budget
from agentic_itops.watch_reactive import executor
from agentic_itops.watch_reactive.runner import WatchReactiveRunner
from tests.test_consumer_budget import LIMITS
from tests.test_consumer_responses import EMPTY, SCHEMA, message
from tests.test_watch_agent_budget import prior

LUNA, SOL_61, SOL_62 = "gpt-5-6-luna", "gpt-6-1-sol", "gpt-6-2-sol"
LUNA_RATES, SOL_RATES = (550, 1980), (5500, 16500)
DIFFERS = "watch_reactive_registered_project_differs"
UNDER_FLOOR = "watch_reactive_registered_model_rates_below_floor"
ENDPOINT = "https://unit-project.services.ai.azure.com/api/projects/itops"


def budget(rates, **changes):
    return replace(prior(), input_nanodollars_per_token=rates[0], output_nanodollars_per_token=rates[1], **changes)


# C1: the accept set and its decision.

def test_one_read_only_accept_set_names_each_portfolio_deployment_and_its_rate_floor():
    assert dict(PORTFOLIO_MODEL_DEPLOYMENTS) == {LUNA: LUNA_RATES, SOL_61: SOL_RATES, SOL_62: SOL_RATES}
    with pytest.raises(TypeError):
        PORTFOLIO_MODEL_DEPLOYMENTS["gpt-4o"] = SOL_RATES
    with pytest.raises(TypeError):
        del PORTFOLIO_MODEL_DEPLOYMENTS[LUNA]
    assert not any(hasattr(PORTFOLIO_MODEL_DEPLOYMENTS, name)
                   for name in ("update", "pop", "popitem", "clear", "setdefault"))
    assert all(type(floor) is tuple for floor in PORTFOLIO_MODEL_DEPLOYMENTS.values())


@pytest.mark.parametrize("deployment,rates,decision", [
    (LUNA, LUNA_RATES, "approved"), (LUNA, SOL_RATES, "approved"),
    (SOL_61, SOL_RATES, "approved"), (SOL_62, SOL_RATES, "approved"), (SOL_61, (9000, 20000), "approved"),
    (LUNA, (549, 1980), "rates_below_floor"), (LUNA, (550, 1979), "rates_below_floor"),
    (SOL_61, LUNA_RATES, "rates_below_floor"), (SOL_62, LUNA_RATES, "rates_below_floor"),
    (SOL_61, (5499, 16500), "rates_below_floor"), (SOL_62, (5500, 16499), "rates_below_floor"),
    ("gpt-4o", SOL_RATES, "deployment_not_approved"), ("gpt-6-3-sol", SOL_RATES, "deployment_not_approved"),
    ("GPT-6-1-SOL", SOL_RATES, "deployment_not_approved"), (" gpt-6-1-sol", SOL_RATES, "deployment_not_approved"),
    (None, SOL_RATES, "deployment_not_approved"), ([SOL_61], SOL_RATES, "deployment_not_approved"),
])
def test_decision_requires_an_approved_deployment_and_both_rates_at_its_floor(deployment, rates, decision):
    assert portfolio_model_decision(deployment, budget(rates)) == decision


@pytest.mark.parametrize("fields", [
    {"input_nanodollars_per_token": 9000.0, "output_nanodollars_per_token": 20000},
    {"input_nanodollars_per_token": 9000, "output_nanodollars_per_token": float("nan")},
    {"input_nanodollars_per_token": float("inf"), "output_nanodollars_per_token": 20000},
    {"input_nanodollars_per_token": True, "output_nanodollars_per_token": 20000},
    {"input_nanodollars_per_token": 9000, "output_nanodollars_per_token": False},
    {"input_nanodollars_per_token": None, "output_nanodollars_per_token": 20000},
    {"input_nanodollars_per_token": "9000", "output_nanodollars_per_token": 20000},
    {"output_nanodollars_per_token": 20000}, {"input_nanodollars_per_token": 9000}, {},
])
@pytest.mark.parametrize("deployment", [LUNA, SOL_61, SOL_62])
def test_decision_counts_a_rate_only_when_it_is_exactly_an_int(deployment, fields):
    assert portfolio_model_decision(deployment, SimpleNamespace(**fields)) == "rates_below_floor"


def test_decision_with_no_budget_refuses_and_plain_int_rates_are_enough():
    assert portfolio_model_decision(SOL_61, None) == "rates_below_floor"
    assert portfolio_model_decision("gpt-4o", None) == "deployment_not_approved"
    assert portfolio_model_decision(SOL_61, SimpleNamespace(
        input_nanodollars_per_token=5500, output_nanodollars_per_token=16500)) == "approved"


# C1 on the reactive paid path (the demo's): the real claim up to its runtime_bound event.

class RuntimeBound(Exception):
    pass


def reactive_claim(tmp_path, monkeypatch, deployment, rates, **plan_changes):
    from agentic_itops import service_runtime
    from agentic_itops.review.search_delivery import SearchServiceSettings
    from agentic_itops.service_search import approved_search_binding
    from tests.test_watch_reactive_embedding_budget import embedding_source, seeded_ledgers
    original = budget(rates)
    watch = watch_budget(original)
    item = seeded_ledgers(tmp_path, original=original)
    (tmp_path / ".runtime").mkdir()
    (tmp_path / ".runtime" / "watch-agent-budget.json").write_bytes(canonical(asdict(watch)))
    endpoint = "https://unit.services.ai.azure.com/api/projects/unit"
    env = {"ITOPS_PROJECT_ENDPOINT": endpoint, "ITOPS_EMBEDDING_BUDGET_JSON": json.dumps(embedding_source())}
    monkeypatch.setattr(executor, "BudgetLedger", lambda factory, limits, scope: BudgetLedger(
        factory, limits, scope, dialect="sqlite-local-test", clock=lambda: item.clock[0]))
    monkeypatch.setattr(service_runtime, "_document", lambda *args: {"budget": asdict(original)})
    monkeypatch.setattr(executor, "compile_portfolio", lambda *args, **kwargs: SimpleNamespace(
        content_sha256=digest("portfolio"),
        bindings_json=canonical({"search": {"search_knowledge": approved_search_binding("snapshot")}})))
    document = {"project_endpoint": endpoint, "model_deployment": deployment, "sampling": "model_defaults",
                **plan_changes}
    monkeypatch.setattr(executor, "RegistrationPlan", lambda *args: SimpleNamespace(
        sha256=digest("registration"), document=document))
    bound, events = [], []
    monkeypatch.setattr(executor, "bind_registered_runtime_agents", lambda *args: bound.append(args) or {})
    monkeypatch.setattr(SearchServiceSettings, "from_environment",
                        lambda *args: SimpleNamespace(snapshot_id="snapshot"))
    monkeypatch.setattr(service_runtime, "_identity", lambda *args, **kwargs: pytest.fail("credential construction"))

    def event(config, claim, kind, value):
        events.append(kind)
        raise RuntimeBound()
    config = SimpleNamespace(lease_seconds=180, authority=SimpleNamespace(
        monthly_policy_sha256=watch.sha256, monthly_limit_nanodollars=watch.monthly_nanodollars))
    candidate = {"source": {"producer_key": "unit", "run_id": "run"}}
    store = SimpleNamespace(connection_factory=item.factory, event=event)

    def run():
        executor.FoundryReactiveExecutor(env, tmp_path, store)(
            config, {"candidate_sha256": digest(candidate)}, candidate, lambda: 150)
    return run, bound, events


@pytest.mark.parametrize("deployment,rates", [
    (LUNA, LUNA_RATES), (LUNA, SOL_RATES), (SOL_61, SOL_RATES), (SOL_62, SOL_RATES), (SOL_62, (9000, 20000)),
])
def test_reactive_claim_binds_an_approved_deployment_at_or_above_its_floor(tmp_path, monkeypatch, deployment, rates):
    run, bound, events = reactive_claim(tmp_path, monkeypatch, deployment, rates)
    with pytest.raises(RuntimeBound):
        run()
    assert len(bound) == 1 and events == ["runtime_bound"]


@pytest.mark.parametrize("deployment,rates,plan_changes,code", [
    (SOL_61, LUNA_RATES, {}, UNDER_FLOOR), (SOL_62, LUNA_RATES, {}, UNDER_FLOOR),
    (SOL_61, (5500, 16499), {}, UNDER_FLOOR), (LUNA, (549, 1980), {}, UNDER_FLOOR),
    ("gpt-4o", SOL_RATES, {}, DIFFERS), ("gpt-6-3-sol", LUNA_RATES, {}, DIFFERS),
    (SOL_61, SOL_RATES, {"sampling": "source"}, DIFFERS), (SOL_61, LUNA_RATES, {"sampling": "source"}, DIFFERS),
    (SOL_61, SOL_RATES, {"project_endpoint": "https://other.services.ai.azure.com/api/projects/unit"}, DIFFERS),
    (SOL_61, LUNA_RATES, {"project_endpoint": "https://other.services.ai.azure.com/api/projects/unit"}, DIFFERS),
])
def test_reactive_claim_refuses_before_binding(tmp_path, monkeypatch, deployment, rates, plan_changes, code):
    run, bound, events = reactive_claim(tmp_path, monkeypatch, deployment, rates, **plan_changes)
    with pytest.raises(ContractError, match=f"^{code}$"):
        run()
    assert bound == [] and events == []


# C1 on the HTTP paid path: the real worker factory over the offline doubles of the r32 factory test.

def registration(deployment, *, sampling="model_defaults"):
    from agentic_itops.portfolio import compile_portfolio
    from agentic_itops.registration import prepare_registration
    from agentic_itops.runtime import AGENTS
    from tests.test_application_integration import ROOT, portfolio
    bindings = strict_json(portfolio().bindings_json)
    bindings["models"] = {reference: deployment for reference in bindings["models"]}
    compiled = compile_portfolio(ROOT, bindings, mode="trusted_dispatch")
    plan = prepare_registration(compiled, ENDPOINT, deployment, sampling=sampling)
    receipt = {
        "schema_version": 1, "status": "registered_and_read_back", "project_endpoint": ENDPOINT,
        "plan_sha256": plan.sha256, "portfolio_sha256": compiled.content_sha256,
        "versions": {name: str(index + 1) for index, name in enumerate(AGENTS)},
        "live_acceptance": False, "execution_allowed": False}
    return strict_json(compiled.bindings_json), plan, receipt


def worker_service(tmp_path, monkeypatch, deployment, rates, *, sampling="model_defaults"):
    import azure.ai.projects
    import agentic_itops.service_runtime as hosting
    from tests.test_application_integration import CLIENT, OID, ROOT, TENANT, configuration, integrated
    f = integrated(tmp_path)
    bindings, plan, receipt = registration(deployment, sampling=sampling)
    config = configuration(f)
    config["budget"].update(input_nanodollars_per_token=rates[0], output_nanodollars_per_token=rates[1])
    environment = {
        "AZURE_CLIENT_ID": CLIENT, "ITOPS_SQL_SERVER": "unit.database.windows.net", "ITOPS_SQL_DATABASE": "itops",
        "ENTRA_TENANT_ID": TENANT, "ENTRA_AUDIENCE": CLIENT,
        "ITOPS_SERVICE_CALLERS_JSON": json.dumps([{"oid": OID, "client_id": CLIENT, "roles": ["Worker.Invoke"]}]),
        "ITOPS_PROJECT_ENDPOINT": ENDPOINT, "ITOPS_TOOLS_ORIGIN": "https://itops-unit-tools.azurewebsites.net",
        "ITOPS_TOOLS_AUDIENCE": CLIENT, "ITOPS_REVIEW_ORIGIN": "https://unit-review.azurewebsites.net",
        "ITOPS_PROJECTION_AUDIENCE": CLIENT, "ITOPS_TOOLS_TOKEN_SCOPE": "api://" + CLIENT + "/.default",
        "ITOPS_PROJECTION_TOKEN_SCOPE": "api://" + CLIENT + "/.default",
        "ITOPS_EMBEDDING_BUDGET_JSON": json.dumps(config["budget"])}
    for name, value in {"ITOPS_RUNTIME_CONFIG_PATH": config, "ITOPS_BINDINGS_PATH": bindings,
                        "ITOPS_REGISTRATION_PLAN_PATH": plan.document,
                        "ITOPS_REGISTRATION_RECEIPT_PATH": receipt}.items():
        path = tmp_path / (name + ".json")
        path.write_bytes(canonical(value))
        environment[name] = str(path)
    monkeypatch.setattr(hosting, "_identity", lambda env: object())
    monkeypatch.setattr(hosting, "_evidence", lambda env, identity: f.runtime.evidence)
    monkeypatch.setattr(hosting, "verify_sql_native_runtime", lambda: None)
    monkeypatch.setattr(hosting, "managed_identity_sql_factory",
                        lambda *args: lambda: sqlite3.connect(tmp_path / "unused.db"))
    projects = []

    class Project:
        def __init__(self, **kwargs):
            projects.append(kwargs)

        def get_openai_client(self):
            return object()
    monkeypatch.setattr(azure.ai.projects, "AIProjectClient", Project)

    class Search:
        def __call__(self, context):
            raise AssertionError("factory must never invoke Search")

        def guard(self, context):
            raise AssertionError("factory must never query SQL eligibility")

    def build():
        return hosting.create_worker_service(environment, root=ROOT, search_factory=lambda *args: Search())
    return build, projects, receipt


@pytest.mark.parametrize("deployment,rates", [(LUNA, LUNA_RATES), (LUNA, SOL_RATES), (SOL_61, SOL_RATES),
                                              (SOL_62, SOL_RATES)])
def test_http_paid_path_binds_an_approved_deployment_at_or_above_its_floor(tmp_path, monkeypatch, deployment, rates):
    build, projects, receipt = worker_service(tmp_path, monkeypatch, deployment, rates)
    service = build()
    assert {name: agent.reference.version for name, agent in service.jobs.runtime.agents.items()} == receipt["versions"]
    assert (service.jobs.runtime.ledger.limits.input_nanodollars_per_token,
            service.jobs.runtime.ledger.limits.output_nanodollars_per_token) == rates
    assert len(projects) == 1


@pytest.mark.parametrize("deployment,rates,sampling", [
    (SOL_61, LUNA_RATES, "model_defaults"), (SOL_62, LUNA_RATES, "model_defaults"),
    (LUNA, (550, 1979), "model_defaults"), ("gpt-7-0-nova", SOL_RATES, "model_defaults"),
    (SOL_61, SOL_RATES, "source"),
])
def test_http_paid_path_refuses_before_any_client(tmp_path, monkeypatch, deployment, rates, sampling):
    build, projects, _ = worker_service(tmp_path, monkeypatch, deployment, rates, sampling=sampling)
    with pytest.raises(ContractError, match="approved portfolio deployment whose rate floor"):
        build()
    assert projects == []


def test_sol_plan_differs_from_the_luna_plan_only_in_each_definition_model():
    _, luna, _ = registration(LUNA)
    _, sol, _ = registration(SOL_61)
    varying = ("model_deployment", "portfolio_sha256", "agents")
    assert {key: value for key, value in luna.document.items() if key not in varying} == {
        key: value for key, value in sol.document.items() if key not in varying}
    assert (luna.document["model_deployment"], sol.document["model_deployment"]) == (LUNA, SOL_61)
    for before, after in zip(luna.document["agents"], sol.document["agents"], strict=True):
        assert (before["definition"]["model"], after["definition"]["model"]) == (LUNA, SOL_61)
        assert {**after["definition"], "model": LUNA} == before["definition"]
        assert {key: value for key, value in after.items() if key not in ("definition", "definition_sha256")} == {
            key: value for key, value in before.items() if key not in ("definition", "definition_sha256")}


# C2: the reactive output ceiling follows the approved budget.

R32_BUDGET = {  # r32's runtime.json budget (card M-01 3.2); the pricing text is a stand-in
    "policy_version": "us93-phase-c-r18-chat-total200-20260924-v1",
    "pricing_reference": "stand-in for r32's approved Luna DataZone pricing reference",
    "model_context_tokens": 1050000, "max_output_tokens": 8192,
    "input_nanodollars_per_token": 550, "output_nanodollars_per_token": 1980,
    "monthly_nanodollars": 200000000000, "workflow_tokens": 2000000,
    "api_calls": 23, "tool_calls": 16, "deadline_seconds": 180, "usage_mode": "enforced"}


def r32_shared_limits(watch_document, runtime_document, authority, lease_seconds):
    """r32's derivation (watch_reactive/executor.py:34-46 of r32), kept here as the reference."""
    approved = BudgetLimits.parse(runtime_document["budget"])
    watch = validate_watch_budget(watch_document, approved)
    assert (watch.caps_enforced and watch.sha256 == authority.monthly_policy_sha256
            and watch.monthly_nanodollars == authority.monthly_limit_nanodollars)
    reactive = replace(watch, policy_version="watch-reactive-bounded-v1",
                       model_context_tokens=min(approved.model_context_tokens, 262144),
                       api_calls=40, tool_calls=40, deadline_seconds=min(1740, lease_seconds - 5))
    return replace(reactive, workflow_tokens=40 * reactive.reserved_tokens)


def reactive_inputs(**changes):
    approved = BudgetLimits(**{**R32_BUDGET, **changes})
    watch = watch_budget(approved)
    authority = SimpleNamespace(monthly_policy_sha256=watch.sha256, monthly_limit_nanodollars=watch.monthly_nanodollars)
    return asdict(watch), {"budget": asdict(approved)}, authority


@pytest.mark.parametrize("lease", [155, 1700, 1800])
def test_r32_budget_gives_todays_reactive_limits_field_for_field(lease):
    inputs = reactive_inputs()
    limits, today = executor.shared_limits(*inputs, lease), r32_shared_limits(*inputs, lease)
    assert asdict(limits) == asdict(today) and limits == today
    assert limits.sha256 == today.sha256
    assert (limits.max_output_tokens, limits.workflow_tokens, limits.reserved_nanodollars) == (
        8192, 10813440, 160399360)


R32_RUNTIME = (Path(__file__).resolve().parents[1] / ".build" / "watch-reactive" / "r32-agent-instructions"
               / "operator-worker-root" / ".runtime")


@pytest.mark.skipif(not all((R32_RUNTIME / name).is_file() for name in ("runtime.json", "watch-agent-budget.json")),
                    reason="the r32 package root is not present")
def test_r32_real_budget_files_give_r32s_reactive_policy_hash():
    # Read-only. Only the two budget objects are used; a failure reports a boolean, never file content.
    watch_document = strict_json((R32_RUNTIME / "watch-agent-budget.json").read_bytes())
    runtime_document = {"budget": strict_json((R32_RUNTIME / "runtime.json").read_bytes())["budget"]}
    watch = BudgetLimits.parse(watch_document)
    authority = SimpleNamespace(monthly_policy_sha256=watch.sha256, monthly_limit_nanodollars=watch.monthly_nanodollars)
    matches = executor.shared_limits(watch_document, runtime_document, authority, 1700).sha256.startswith(
        "ced7c6d7e9560705")
    assert matches is True


def test_reactive_output_ceiling_follows_the_approved_sol_budget():
    inputs = reactive_inputs(max_output_tokens=32768, input_nanodollars_per_token=5500,
                             output_nanodollars_per_token=16500, monthly_nanodollars=600000000000)
    limits = executor.shared_limits(*inputs, 1700)
    assert (limits.model_context_tokens, limits.max_output_tokens, limits.reserved_tokens) == (262144, 32768, 294912)
    assert limits.workflow_tokens == 11796480
    assert limits.reserved_nanodollars == 1982464000
    assert (limits.api_calls, limits.tool_calls, limits.deadline_seconds) == (40, 40, 1695)
    assert limits.monthly_nanodollars == 600000000000 and limits.policy_version == "watch-reactive-bounded-v1"
    watch = BudgetLimits.parse(inputs[0])
    assert (watch.model_context_tokens, watch.max_output_tokens, watch.workflow_tokens) == (131072, 8192, 417792)


@pytest.mark.parametrize("ceiling", [8192, 65536])
def test_reactive_output_ceiling_bounds_are_inclusive(ceiling):
    assert executor.shared_limits(*reactive_inputs(max_output_tokens=ceiling), 1700).max_output_tokens == ceiling


@pytest.mark.parametrize("ceiling", [1, 8191, 65537, 1049999])
def test_reactive_output_ceiling_outside_8192_to_65536_is_refused(ceiling):
    watch_document, runtime_document, authority = reactive_inputs()
    runtime_document["budget"]["max_output_tokens"] = ceiling
    with pytest.raises(ContractError, match="^watch_reactive_output_ceiling_out_of_range$"):
        executor.shared_limits(watch_document, runtime_document, authority, 1700)


def test_reactive_request_bound_counts_the_approved_output_ceiling():
    agent = SimpleNamespace(reference=SimpleNamespace(name="rca-investigator", extra_body=lambda: {}))
    inner = Mock()
    inner.respond.return_value = {"ok": True}
    transport = executor.JournalTransport(inner, Mock(), Mock(), {"investigation_id": "x"}, lambda: 60,
                                          input_bound=262144, definitions={"rca-investigator": {}})
    empty = len(canonical([{"type": "message", "role": "user", "content": ""}])) + len(canonical({}))

    def history(estimated_tokens):
        return [{"type": "message", "role": "user", "content": "a" * (3 * estimated_tokens - empty)}]
    # (history bytes + definition bytes) // 3 + 4096 + 32768 <= 262144 admits at most 225,280 tokens.
    assert transport.respond(agent, history(225280), 32768, 30) == {"ok": True}
    with pytest.raises(ContractError, match="complete_context_exceeds_conservative_byte_token_bound"):
        transport.respond(agent, history(225281), 32768, 30)
    assert transport.respond(agent, history(225281), 8192, 30) == {"ok": True}
    assert inner.respond.call_count == 2


# C4: the per-call time limit, through the engine with a transport that records its timeout.

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)


def provider_timeouts(tmp_path, deadline_seconds):
    path = tmp_path / "engine.db"
    ledger = BudgetLedger(lambda: sqlite3.connect(path, timeout=10, isolation_level=None),
                          replace(LIMITS, monthly_nanodollars=100000, deadline_seconds=deadline_seconds),
                          "test", dialect="sqlite-local-test", clock=lambda: NOW)
    ledger.migrate()
    ledger.open_workflow("workflow")
    agent = RuntimeAgent.create("ops-orchestrator", "3", SCHEMA, {"read_evidence": EMPTY},
                                {"portfolio_sha256": "a" * 64})
    seen = []

    class Transport:
        def respond(self, agent, history, max_output_tokens, timeout_seconds):
            seen.append(timeout_seconds)
            return message()
    engine = AgentEngine({"ops-orchestrator": agent}, Transport(), ledger, "workflow",
                         lambda *args: {"status": "complete"}, lambda name, value: None, lambda: None)
    assert engine.invoke("ops-orchestrator", {"evidence": "bounded"})["summary"]
    return seen


def test_provider_call_limit_is_one_named_constant_of_240_seconds():
    assert responses.PROVIDER_CALL_SECONDS == 240.0


@pytest.mark.parametrize("deadline", [1695, 600, int(responses.PROVIDER_CALL_SECONDS) + 2])
def test_engine_gives_a_call_the_named_limit_while_the_workflow_has_time(tmp_path, deadline):
    assert provider_timeouts(tmp_path, deadline) == [responses.PROVIDER_CALL_SECONDS]


@pytest.mark.parametrize("deadline,expected", [
    (int(responses.PROVIDER_CALL_SECONDS) + 1, responses.PROVIDER_CALL_SECONDS), (180, 179.0), (61, 60.0), (2, 1.0)])
def test_engine_never_gives_a_call_more_than_the_time_left_less_one_second(tmp_path, deadline, expected):
    assert provider_timeouts(tmp_path, deadline) == [expected]


def test_engine_reads_the_named_constant_at_call_time(tmp_path, monkeypatch):
    monkeypatch.setattr(responses, "PROVIDER_CALL_SECONDS", 100.0)
    assert provider_timeouts(tmp_path, 600) == [100.0]


# C5: the postmortem window.

def test_postmortem_window_is_900_seconds():
    assert WatchReactiveRunner.POSTMORTEM_SECONDS == 900


# C7: the tools that build and package for a deployment.

def bindings_for(deployment):
    from tests.test_application_integration import ROOT
    from tests.test_trusted_search_dispatch import trusted_config
    return deployment_bindings(ROOT, tools_origin="https://itops-unit-tools.azurewebsites.net",
                               tools_audience="api://tools", model_deployment=deployment,
                               search_binding=trusted_config()["search"]["search_knowledge"])


@pytest.mark.parametrize("deployment", [LUNA, SOL_61, SOL_62])
def test_bindings_tool_accepts_each_approved_deployment(deployment):
    assert set(bindings_for(deployment)["models"].values()) == {deployment}


@pytest.mark.parametrize("deployment", ["gpt-4o", "gpt-6-3-sol", "GPT-6-1-SOL", "", None, [LUNA]])
def test_bindings_tool_refuses_any_other_deployment(deployment):
    with pytest.raises(ContractError, match="approved portfolio model deployment"):
        bindings_for(deployment)


def packager():
    from tests.test_application_integration import ROOT
    spec = importlib.util.spec_from_file_location(
        "application_packager_m02", ROOT / "scripts" / "package_application_service.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("deployment,rates,accepted", [
    (SOL_61, SOL_RATES, True), (LUNA, SOL_RATES, True), (SOL_61, LUNA_RATES, False), ("gpt-7-0-nova", SOL_RATES, False),
])
def test_worker_packaging_applies_the_accept_set_and_its_rate_floor(tmp_path, deployment, rates, accepted):
    from tests.test_application_integration import configuration, integrated
    bindings, plan, receipt = registration(deployment)
    config = configuration(integrated(tmp_path))
    config["budget"].update(input_nanodollars_per_token=rates[0], output_nanodollars_per_token=rates[1])
    artifacts = {}
    for name, value in (("runtime.json", config), ("bindings.json", bindings),
                        ("registration-plan.json", plan.document), ("registration-receipt.json", receipt)):
        artifacts[name] = tmp_path / name
        artifacts[name].write_bytes(canonical(value))
    archive = tmp_path / "worker.zip"
    if accepted:
        assert packager().package("worker", artifacts, archive)["runtime_enabled"] is True
    else:
        with pytest.raises(ValueError, match="approved portfolio model-default registration"):
            packager().package("worker", artifacts, archive)
        assert not archive.exists()
