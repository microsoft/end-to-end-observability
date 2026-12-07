from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace

import pytest

from agentic_itops.consumer.budget import BudgetExceeded, BudgetLedger, BudgetLimits
from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json
from agentic_itops.foundry_contracts import AgentVersionReference
from agentic_itops.review.search_delivery import BudgetLedgerEmbeddingGate
from agentic_itops.watch_agent.budget import watch_budget
from agentic_itops.watch_reactive import executor
from tests.test_watch_agent_budget import prior


def embedding_source(**changes):
    return asdict(replace(
        prior(), policy_version="legacy-query-embedding-v1", pricing_reference="approved embedding rates",
        model_context_tokens=8192, max_output_tokens=1,
        input_nanodollars_per_token=20, output_nanodollars_per_token=20,
        monthly_nanodollars=10000000, workflow_tokens=32772, api_calls=8,
        **changes))


def parent_limits(original=None):
    original = prior() if original is None else original
    watch = watch_budget(original)
    authority = SimpleNamespace(monthly_policy_sha256=watch.sha256,
                                monthly_limit_nanodollars=watch.monthly_nanodollars)
    return executor.shared_limits(asdict(watch), {"budget": asdict(original)}, authority, 155)


@pytest.mark.parametrize("mode", ["observe_only", "enforced"])
def test_reactive_derivation_preserves_original_bytes_policy_and_pricing(mode):
    source = embedding_source(usage_mode=mode)
    original = deepcopy(source)
    raw = json.dumps(source, indent=2) + "\n"
    env = {"ITOPS_EMBEDDING_BUDGET_JSON": raw}
    source_hash = BudgetLimits.parse(source).sha256
    document = strict_json(env["ITOPS_EMBEDDING_BUDGET_JSON"])
    limits = executor.reactive_embedding_limits(document, parent_limits())
    assert document == original
    assert env["ITOPS_EMBEDDING_BUDGET_JSON"] == raw
    assert source == original and BudgetLimits.parse(source).sha256 == source_hash
    assert BudgetLimits.parse(source).usage_mode == mode
    assert limits.caps_enforced and limits.usage_mode == "enforced"
    assert limits.policy_version == executor.REACTIVE_EMBEDDING_POLICY_VERSION
    assert limits.sha256 != source_hash
    assert limits.monthly_nanodollars == 9900000000
    assert limits.api_calls == 3 and limits.deadline_seconds == 150
    overridden = {"policy_version", "usage_mode", "monthly_nanodollars", "api_calls", "deadline_seconds"}
    assert {key: value for key, value in asdict(limits).items() if key not in overridden} == {
        key: value for key, value in original.items() if key not in overridden}
    assert limits.reserved_nanodollars == BudgetLimits.parse(source).reserved_nanodollars
    assert executor.reactive_embedding_limits(source, parent_limits()) == limits
    assert BudgetLimits.parse(asdict(limits)) == limits


def test_smaller_source_call_bound_remains_and_deadline_follows_parent():
    source = {**embedding_source(), "api_calls": 1, "deadline_seconds": 20}
    limits = executor.reactive_embedding_limits(source, parent_limits())
    assert limits.api_calls == 1 and limits.deadline_seconds == parent_limits().deadline_seconds


@pytest.mark.parametrize("mutation", [
    {"usage_mode": "unknown"}, {"usage_mode": None}, {"api_calls": True},
    {"input_nanodollars_per_token": 0}, {"output_nanodollars_per_token": -1},
    {"pricing_reference": ""}, {"monthly_nanodollars": 0},
    {"max_output_tokens": 8192}, {"deadline_seconds": 0}, {"extra": "not-approved"},
])
def test_invalid_source_policy_rejects_without_repair_or_mutation(mutation):
    document = {**embedding_source(), **mutation}
    before = deepcopy(document)
    with pytest.raises(ContractError):
        executor.reactive_embedding_limits(document, parent_limits())
    assert document == before


@pytest.mark.parametrize("document", [None, [], {}, {"usage_mode": "observe_only"}])
def test_incomplete_source_policy_rejects(document):
    with pytest.raises(ContractError):
        executor.reactive_embedding_limits(document, parent_limits())


@pytest.mark.parametrize("mode,version", [
    ("observe_only", "watch-reactive-bounded-v1"), ("enforced", "unapproved-parent"),
])
def test_parent_must_be_the_enforced_reactive_budget(mode, version):
    with pytest.raises(ContractError, match="enforced_reactive_parent_budget_required"):
        executor.reactive_embedding_limits(
            embedding_source(), replace(parent_limits(), usage_mode=mode, policy_version=version))


def seeded_ledgers(tmp_path, *, original=None):
    original = prior() if original is None else original
    watch = watch_budget(original)
    clock = [datetime(2026, 9, 22, 16, tzinfo=timezone.utc)]
    path = tmp_path / "shared-budget.db"
    factory = lambda: sqlite3.connect(path)
    scope = digest("https://unit.services.ai.azure.com/api/projects/unit")
    def ledger(limits):
        return BudgetLedger(factory, limits, scope, dialect="sqlite-local-test", clock=lambda: clock[0])
    existing = ledger(watch)
    existing.migrate()
    existing.open_workflow("retained-watch")
    existing.reserve("retained-watch", "retained-uncertain", AgentVersionReference("midstream-watch", "1"),
                     digest("retained-input"))
    existing.settle("retained-uncertain")
    chat = ledger(parent_limits(original))
    embedding = ledger(executor.reactive_embedding_limits(embedding_source(), chat.limits))
    return SimpleNamespace(existing=existing, chat=chat, embedding=embedding, factory=factory,
                           clock=clock, path=path)


def test_embedding_uses_existing_month_and_retains_unknown_charges_and_call_cap(tmp_path):
    item = seeded_ledgers(tmp_path)
    before = item.existing.inspect_month()
    old_workflow = item.existing.inspect_workflow("retained-watch")
    item.chat.open_workflow("reactive-parent")
    gate = BudgetLedgerEmbeddingGate(
        item.embedding, workflow_id="reactive-parent",
        parent_remaining_seconds=lambda: item.chat.remaining_seconds("reactive-parent"))
    for index in range(3):
        reservation = gate.reserve(
            operation_id=f"query-{index}", request_sha256=digest(["query", index]), input_tokens_upper_bound=10)
        gate.settle(reservation, input_tokens=None)
    after = item.existing.inspect_month()
    assert after["accounted_nanodollars"] == before["accounted_nanodollars"] + 3 * item.embedding.limits.reserved_nanodollars
    assert after["stored_limit_nanodollars"] == before["stored_limit_nanodollars"] == 9900000000
    assert item.existing.inspect_workflow("retained-watch") == old_workflow
    assert item.embedding.inspect_workflow(gate.workflow_id)["call_states"] == {"unknown": 3}
    with pytest.raises(BudgetExceeded):
        gate.reserve(operation_id="fourth-query", request_sha256=digest("fourth"), input_tokens_upper_bound=10)
    assert item.existing.inspect_month() == after
    with sqlite3.connect(item.path) as connection:
        assert connection.execute(
            "SELECT scope_key,month_key,limit_nanos,accounted_nanos FROM itops_runtime_month").fetchall() == [
                (item.chat.scope, "2026-09", 9900000000, after["accounted_nanodollars"])]
    assert item.embedding.scope == item.chat.scope == item.existing.scope
    assert item.embedding.monthly_limit_amendment is None
    assert item.embedding.usage_authorization is None


def test_embedding_cannot_create_extra_headroom_when_shared_month_is_full(tmp_path):
    limit = watch_budget(prior()).reserved_nanodollars + BudgetLimits.parse(embedding_source()).reserved_nanodollars - 1
    item = seeded_ledgers(tmp_path, original=replace(prior(), monthly_nanodollars=limit))
    before = item.existing.inspect_month()
    item.embedding.open_workflow("reactive-embedding")
    with pytest.raises(BudgetExceeded):
        item.embedding.reserve(
            "reactive-embedding", "query", AgentVersionReference("embedding", "1"), digest("input"))
    assert item.existing.inspect_month() == before
    assert item.embedding.limits.monthly_nanodollars == limit
    assert item.existing.inspect_workflow("retained-watch")["call_states"] == {"unknown": 1}


def test_late_embedding_still_obeys_original_parent_absolute_deadline(tmp_path):
    item = seeded_ledgers(tmp_path)
    item.chat.open_workflow("reactive-parent")
    item.clock[0] += timedelta(seconds=140)
    gate = BudgetLedgerEmbeddingGate(
        item.embedding, workflow_id="reactive-parent",
        parent_remaining_seconds=lambda: item.chat.remaining_seconds("reactive-parent"))
    ticket = gate.reserve(operation_id="late-query", request_sha256=digest("query"), input_tokens_upper_bound=10)
    assert ticket.timeout_seconds == 10
    gate.settle(ticket, input_tokens=None)
    before = item.existing.inspect_month()
    item.clock[0] += timedelta(seconds=10)
    with pytest.raises(BudgetExceeded, match="deadline expired"):
        gate.reserve(operation_id="expired-query", request_sha256=digest("expired"), input_tokens_upper_bound=10)
    assert item.existing.inspect_month() == before


def test_executor_wires_derived_embedding_ledger_before_any_credential_or_provider(tmp_path, monkeypatch):
    from agentic_itops import service_runtime
    from agentic_itops.review.search_delivery import SearchServiceSettings
    from agentic_itops.service_search import approved_search_binding

    item = seeded_ledgers(tmp_path)
    original, watch = prior(), watch_budget(prior())
    runtime_dir = tmp_path / ".runtime"
    runtime_dir.mkdir()
    (runtime_dir / "watch-agent-budget.json").write_bytes(canonical(asdict(watch)))
    source = embedding_source()
    env = {
        "ITOPS_PROJECT_ENDPOINT": "https://unit.services.ai.azure.com/api/projects/unit",
        "ITOPS_EMBEDDING_BUDGET_JSON": json.dumps(source, indent=2) + "\n",
        "ITOPS_EMBEDDING_BUDGET_SCOPE": "legacy-separate-scope-must-not-be-used",
    }
    before_env, before_month = deepcopy(env), item.existing.inspect_month()
    ledgers, events = [], []
    def ledger(factory, limits, scope):
        assert factory is item.factory and scope == item.chat.scope
        value = BudgetLedger(factory, limits, scope, dialect="sqlite-local-test", clock=lambda: item.clock[0])
        ledgers.append(value)
        return value
    monkeypatch.setattr(executor, "BudgetLedger", ledger)
    monkeypatch.setattr(service_runtime, "_document", lambda *args: {"budget": asdict(original)})
    monkeypatch.setattr(executor, "compile_portfolio", lambda *args, **kwargs: SimpleNamespace(
        content_sha256=digest("portfolio"),
        bindings_json=canonical({"search": {"search_knowledge": approved_search_binding("snapshot")}})))
    monkeypatch.setattr(executor, "RegistrationPlan", lambda *args: SimpleNamespace(
        sha256=digest("registration"), document={
            "project_endpoint": env["ITOPS_PROJECT_ENDPOINT"], "model_deployment": "gpt-5-6-luna",
            "sampling": "model_defaults"}))
    monkeypatch.setattr(executor, "bind_registered_runtime_agents", lambda *args: {})
    monkeypatch.setattr(SearchServiceSettings, "from_environment", lambda *args: SimpleNamespace(snapshot_id="snapshot"))
    monkeypatch.setattr(service_runtime, "_identity", lambda *args, **kwargs: pytest.fail("credential construction"))
    class StopBeforeProvider(Exception):
        pass
    def event(config, claim, kind, document):
        events.append((kind, document))
        raise StopBeforeProvider()
    config = SimpleNamespace(
        authority=SimpleNamespace(monthly_policy_sha256=watch.sha256,
                                  monthly_limit_nanodollars=watch.monthly_nanodollars),
        lease_seconds=180)
    candidate = {"source": {"producer_key": "unit", "run_id": "run"}}
    store = SimpleNamespace(connection_factory=item.factory, event=event)
    with pytest.raises(StopBeforeProvider):
        executor.FoundryReactiveExecutor(env, tmp_path, store)(
            config, {"candidate_sha256": digest(candidate)}, candidate, lambda: 150)
    assert env == before_env and item.existing.inspect_month() == before_month
    assert len(ledgers) == 2 and ledgers[1].scope == ledgers[0].scope
    assert ledgers[1].limits == executor.reactive_embedding_limits(source, ledgers[0].limits)
    assert events[0][0] == "runtime_bound"
    diagnostic = events[0][1]
    assert diagnostic["embedding_source_policy_sha256"] == BudgetLimits.parse(source).sha256
    assert diagnostic["embedding_policy_sha256"] == ledgers[1].limits.sha256
    assert diagnostic["embedding_policy_version"] == executor.REACTIVE_EMBEDDING_POLICY_VERSION
    assert diagnostic["embedding_usage_mode"] == "enforced"
    assert diagnostic["embedding_monthly_scope"] == diagnostic["budget_project_scope"]
