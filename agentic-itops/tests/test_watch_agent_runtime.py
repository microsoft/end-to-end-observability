from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest
from agentic_itops.watch_agent.budget import watch_budget
from agentic_itops.watch_agent.contracts import PROFILE_VERSION, profile_definition, profile_identity
from agentic_itops.watch_agent.registration import (
    MODEL_DEPLOYMENT, prepare_watch_registration, registered_runtime_agent,
)
from agentic_itops.watch_agent.runtime import DeadlineTransport, WatchAgentBackend, create_backend
from tests.test_watch_agent_budget import prior
from tests.test_watch_analysis_store import analysis_setup
from tests.test_watch_core import setup as collector_setup

ENDPOINT = "https://unit.services.ai.azure.com/api/projects/watch"


def factory_fixture(tmp_path, monkeypatch, analysis_setup, profile_version=PROFILE_VERSION):
    analysis_config = analysis_setup[0]
    identity = profile_identity(profile_version)["sha256"]
    plan = prepare_watch_registration(
        ENDPOINT, profile_definition(MODEL_DEPLOYMENT, profile_version=profile_version), identity)
    receipt = {
        "status": "registered_and_read_back", "plan_sha256": plan.sha256,
        "portfolio_sha256": identity, "project_endpoint": ENDPOINT,
        "versions": {"midstream-watch": "1"},
    }
    agent, _ = registered_runtime_agent(ENDPOINT, plan.document, receipt)
    directory = tmp_path / ".runtime"
    directory.mkdir()
    for name, value in (
        ("watch-agent-registration-plan.json", plan.document),
        ("watch-agent-registration-receipt.json", receipt),
        ("watch-agent-budget.json", asdict(watch_budget(prior()))),
        ("runtime.json", {"budget": asdict(prior())}),
    ):
        (directory / name).write_bytes(canonical(value))
    config = {
        "policy_id": "watch-agent-unit", "version": "1", "activated_at": "2026-09-20T03:00:00Z",
        "agent_name": "midstream-watch", "agent_version": "1",
        "contract_sha256": digest(agent.definition), "profile_sha256": identity,
        "approved_pack_sha256": analysis_config.pack_identity,
    }
    environment = {
        "ITOPS_PROJECT_ENDPOINT": ENDPOINT,
        "ITOPS_RUNTIME_CONFIG_PATH": str(directory / "runtime.json"),
        "ITOPS_WATCH_AGENT_CONFIG_JSON": canonical(config).decode(),
    }
    factory = Mock(side_effect=AssertionError("construction must not open SQL"))
    analysis = SimpleNamespace(config=analysis_config, store=SimpleNamespace(connection_factory=factory))
    monkeypatch.setattr("agentic_itops.watch_analysis.runtime.create_backend", lambda *a, **kw: analysis)
    return environment, factory


@pytest.mark.parametrize("profile_version", ["1", "2", "3"])
def test_factory_and_disabled_tick_do_not_construct_models_or_open_sql(
        tmp_path, monkeypatch, analysis_setup, profile_version):
    environment, factory = factory_fixture(tmp_path, monkeypatch, analysis_setup, profile_version)
    model = Mock(side_effect=AssertionError("model construction is execution-only"))
    monkeypatch.setattr("azure.ai.projects.AIProjectClient", model)
    backend = create_backend(environment, root=tmp_path)
    assert backend.tick()["status"] == "paused"
    assert backend.ledger.scope == digest(ENDPOINT)
    assert backend.ledger.limits.usage_mode == "enforced"
    model.assert_not_called()
    factory.assert_not_called()


@pytest.mark.parametrize("field,value", [
    ("enabled", True), ("agent_version", "latest"), ("contract_sha256", "0" * 64),
    ("approved_pack_sha256", "0" * 64), ("profile_sha256", "0" * 64),
])
def test_factory_rejects_approval_drift_before_any_sql_or_model(tmp_path, monkeypatch, analysis_setup, field, value):
    import json
    environment, factory = factory_fixture(tmp_path, monkeypatch, analysis_setup)
    config = json.loads(environment["ITOPS_WATCH_AGENT_CONFIG_JSON"])
    environment["ITOPS_WATCH_AGENT_CONFIG_JSON"] = canonical({**config, field: value}).decode()
    with pytest.raises(ContractError):
        create_backend(environment, root=tmp_path)
    factory.assert_not_called()


@pytest.mark.parametrize("profile_version,other_version", [
    (version, other) for version in ("1", "2", "3") for other in ("1", "2", "3") if version != other
])
def test_known_but_different_profile_pin_cannot_authorize_registered_contract(
        tmp_path, monkeypatch, analysis_setup, profile_version, other_version):
    import json

    environment, factory = factory_fixture(tmp_path, monkeypatch, analysis_setup, profile_version)
    config = json.loads(environment["ITOPS_WATCH_AGENT_CONFIG_JSON"])
    config["profile_sha256"] = profile_identity(other_version)["sha256"]
    environment["ITOPS_WATCH_AGENT_CONFIG_JSON"] = canonical(config).decode()
    with pytest.raises(ContractError, match="runtime_contract_not_approved"):
        create_backend(environment, root=tmp_path)
    factory.assert_not_called()


def test_provider_timeout_uses_remaining_tick_time_not_a_fresh_ninety_seconds():
    guard, transport = Mock(), Mock()
    guard.remaining_seconds.return_value = 7.5
    adapter = DeadlineTransport(transport, guard)
    adapter.respond("agent", [], 8192, 90)
    guard.assert_called_once()
    transport.respond.assert_called_once_with("agent", [], 8192, 7.5)
    guard.remaining_seconds.return_value = 0
    with pytest.raises(TimeoutError):
        adapter.respond("agent", [], 8192, 90)
    assert transport.respond.call_count == 1


def test_read_views_never_execute_and_preserve_prior_available_metadata():
    config, store, runner, ledger = Mock(), Mock(), Mock(), Mock()
    store.list_assessments.return_value = {
        "assessments": [{"latest": {"review_id": "a" * 64, "state": "failed"},
                         "available": {"review_id": "b" * 64, "state": "available"}}],
        "truncated": False,
    }
    backend = WatchAgentBackend(config, store, runner, ledger)
    value = backend.invoke("assessments", {})
    assert value["assessments"][0]["state"] == "failed"
    assert value["assessments"][0]["previous_available"]["review_id"] == "b" * 64
    store.read_review.return_value = {"review_id": "a" * 64}
    assert backend.invoke("assessment", {"review_id": "a" * 64}) == {"review_id": "a" * 64}
    store.read_review.assert_called_once_with(config, "a" * 64, include_events=False)
    runner.tick.assert_not_called()
