from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json
from agentic_itops.watch_analysis import CompressorPack
from agentic_itops.watch_agent.contracts import (
    COMPRESSOR_PROFILE_NAME, profile_definition, profile_identity,
)
from agentic_itops.watch_agent.registration import (
    MODEL_DEPLOYMENT, prepare_watch_registration, registered_runtime_agent,
)
from agentic_itops.watch_agent.runtime import create_backend
from agentic_itops.watch_scopes import COMPRESSOR, PUMP
from tests.test_watch_agent_runtime import ENDPOINT, factory_fixture
from tests.test_watch_analysis_store import analysis_setup
from tests.test_watch_core import setup as collector_setup


def compressor_factory(tmp_path, monkeypatch, analysis_setup):
    environment, connection = factory_fixture(tmp_path, monkeypatch, analysis_setup)
    definition = profile_definition(MODEL_DEPLOYMENT, profile_version="1", profile_name=COMPRESSOR_PROFILE_NAME)
    identity = profile_identity("1", profile_name=COMPRESSOR_PROFILE_NAME)["sha256"]
    plan = prepare_watch_registration(ENDPOINT, definition, identity, profile_name=COMPRESSOR_PROFILE_NAME)
    receipt = {
        "status": "registered_and_read_back", "plan_sha256": plan.sha256,
        "portfolio_sha256": identity, "project_endpoint": ENDPOINT,
        "versions": {COMPRESSOR_PROFILE_NAME: "37"},
    }
    agent, _ = registered_runtime_agent(ENDPOINT, plan.document, receipt)
    root = tmp_path / ".runtime"
    (root / "watch-compressor-agent-registration-plan.json").write_bytes(canonical(plan.document))
    (root / "watch-compressor-agent-registration-receipt.json").write_bytes(canonical(receipt))
    config = strict_json(environment["ITOPS_WATCH_AGENT_CONFIG_JSON"])
    config.update(agent_name=COMPRESSOR_PROFILE_NAME, agent_version="37",
                  contract_sha256=digest(agent.definition), profile_sha256=identity,
                  approved_pack_sha256=CompressorPack().sha256)
    environment.update(
        ITOPS_WATCH_COMPRESSOR_ANALYSIS_CONFIG_JSON=canonical({
            "approved_pack_sha256": CompressorPack().sha256}).decode(),
        ITOPS_WATCH_COMPRESSOR_AGENT_CONFIG_JSON=canonical(config).decode(),
        ITOPS_WATCH_AGENT_ENABLED="true",
    )
    analysis = analysis_setup[0]
    compressor = replace(
        analysis, watch_config=replace(analysis.watch_config, watch_id=PUMP),
        analysis_watch_id=COMPRESSOR, pack=CompressorPack())
    backend = SimpleNamespace(config=compressor, store=SimpleNamespace(connection_factory=connection))
    monkeypatch.setattr("agentic_itops.watch_analysis.runtime.create_backend", lambda *a, **kw: backend)
    return environment, connection


def test_compressor_factory_uses_separate_artifacts_shared_budget_and_disabled_gate(
        tmp_path, monkeypatch, analysis_setup):
    environment, connection = compressor_factory(tmp_path, monkeypatch, analysis_setup)
    original = dict(environment)
    provider = Mock(side_effect=AssertionError("read construction must not create providers"))
    monkeypatch.setattr("azure.ai.projects.AIProjectClient", provider)
    backend = create_backend(environment, root=tmp_path, watch_id=COMPRESSOR)
    assert environment == original
    assert backend.config.watch_id == COMPRESSOR
    assert backend.config.analysis_config.source_watch_id == PUMP
    assert backend.config.agent_name == COMPRESSOR_PROFILE_NAME
    assert backend.config.agent_version == "37"
    assert backend.tick()["status"] == "paused"
    assert backend.ledger.scope == digest(ENDPOINT)
    connection.assert_not_called()
    provider.assert_not_called()


@pytest.mark.parametrize("failure", ["receipt_missing", "pump_profile", "raised_hourly_cap"])
def test_compressor_factory_fails_closed_before_io(
        tmp_path, monkeypatch, analysis_setup, failure):
    environment, connection = compressor_factory(tmp_path, monkeypatch, analysis_setup)
    if failure == "receipt_missing":
        (tmp_path / ".runtime" / "watch-compressor-agent-registration-receipt.json").unlink()
    else:
        config = strict_json(environment["ITOPS_WATCH_COMPRESSOR_AGENT_CONFIG_JSON"])
        config.update({"profile_sha256": profile_identity("3")["sha256"]} if failure == "pump_profile"
                      else {"max_reviews_per_hour": 19})
        environment["ITOPS_WATCH_COMPRESSOR_AGENT_CONFIG_JSON"] = canonical(config).decode()
    with pytest.raises(ContractError):
        create_backend(environment, root=tmp_path, watch_id=COMPRESSOR)
    connection.assert_not_called()


@pytest.mark.parametrize("expiry", [None, "invalid", "2000-01-01T00:00:00Z"])
def test_read_factory_ignores_execution_expiry_but_tick_rejects_before_io(
        tmp_path, monkeypatch, analysis_setup, expiry):
    environment, connection = compressor_factory(tmp_path, monkeypatch, analysis_setup)
    environment["ITOPS_WATCH_COMPRESSOR_AGENT_ENABLED"] = "true"
    if expiry is not None:
        environment["ITOPS_WATCH_COMPRESSOR_AGENT_EXPIRES_AT"] = expiry
    backend = create_backend(environment, root=tmp_path, watch_id=COMPRESSOR)
    backend.store.read_history = Mock(return_value={"history": []})
    assert backend.invoke("history", {"run_id": "00000000-0000-0000-0000-000000000093"}) == {"history": []}
    with pytest.raises(ContractError, match="activation_expir"):
        backend.tick()
    connection.assert_not_called()
