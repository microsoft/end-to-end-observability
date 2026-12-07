from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from flask import Flask, g
from werkzeug.datastructures import MultiDict

from agentic_itops.consumer.contracts import ContractError
from agentic_itops.review.contracts import ReviewError
from agentic_itops.service_watch_analysis import (
    RemoteWatchAnalysis, WorkerAnalysisService, register_analysis_routes,
)
from agentic_itops.watch_scopes import (
    COMPRESSOR, PUMP, configure_watch_catalog, configured_watch_ids, enabled_watch, parse_watch_id,
    query_watch_id, scope_catalog, select_environment, validate_response_scope,
)
from tests.test_watch_analysis_gateway import BUILD, OID, envelope

CONFIGURED = '{"approved_pack_sha256":"' + "b" * 64 + '"}'


def scoped_envelope(watch_id, operation="status", body=None):
    return {**envelope(operation, body), "watch_id": watch_id}


@pytest.mark.parametrize("value", ["", "../pump", "x" * 97, [], 3])
def test_malformed_selection(value):
    with pytest.raises(ContractError):
        parse_watch_id(value)


def test_registry_closed_and_legacy_default():
    assert parse_watch_id() == PUMP
    assert configured_watch_ids({}) == (PUMP,)
    for raw in ("", "{}", " { } "):
        assert configured_watch_ids({"ITOPS_WATCH_COMPRESSOR_ANALYSIS_CONFIG_JSON": raw}) == (PUMP,)
    for raw in ("[]", "null", "{", "x" * 8193):
        with pytest.raises(ContractError):
            configured_watch_ids({"ITOPS_WATCH_COMPRESSOR_ANALYSIS_CONFIG_JSON": raw})
    with pytest.raises(KeyError):
        parse_watch_id("other")
    with pytest.raises(KeyError):
        select_environment({}, COMPRESSOR)
    with pytest.raises(KeyError):
        select_environment({"ITOPS_WATCH_COMPRESSOR_ANALYSIS_CONFIG_JSON": CONFIGURED},
                           COMPRESSOR, capability="recipe")
    with pytest.raises(ContractError):
        query_watch_id(MultiDict([("watch_id", PUMP), ("watch_id", COMPRESSOR)]))
    with pytest.raises(ContractError):
        query_watch_id({"watch_id": PUMP},
                       url=f"https://worker/api/watch/agent?watch_id={PUMP}&watch_id={COMPRESSOR}")


def test_environment_selection_never_inherits_pump_admission_or_mutates_input():
    environment = {
        "ITOPS_WATCH_AGENT_ENABLED": "true",
        "ITOPS_WATCH_AGENT_CONFIG_JSON": "pump",
        "ITOPS_WATCH_AGENT_BUILD_SHA256": "pump-build",
        "ITOPS_WATCH_CONFIG_JSON": "unchanged-source",
        "ITOPS_WATCH_COMPRESSOR_ANALYSIS_CONFIG_JSON": CONFIGURED,
    }
    before = dict(environment)
    _, selected = select_environment(environment, COMPRESSOR)
    assert environment == before
    assert selected["ITOPS_WATCH_CONFIG_JSON"] == "unchanged-source"
    assert selected["ITOPS_WATCH_ANALYSIS_CONFIG_JSON"] == CONFIGURED
    assert "ITOPS_WATCH_AGENT_ENABLED" not in selected
    assert "ITOPS_WATCH_AGENT_CONFIG_JSON" not in selected
    assert "ITOPS_WATCH_AGENT_BUILD_SHA256" not in selected


def test_single_runner_timer_slots_are_fair_and_independently_gated():
    environment = {
        "ITOPS_WATCH_COMPRESSOR_ANALYSIS_CONFIG_JSON": CONFIGURED,
        "ITOPS_WATCH_ANALYSIS_ENABLED": "true",
        "ITOPS_WATCH_COMPRESSOR_ANALYSIS_ENABLED": "true",
        "ITOPS_WATCH_COMPRESSOR_AGENT_ENABLED": "true",
    }
    now = datetime(2026, 9, 20, tzinfo=timezone.utc)
    assert {enabled_watch(environment, "analysis", now=now + timedelta(minutes=i))
            for i in range(2)} == {PUMP, COMPRESSOR}
    assert enabled_watch(environment, "analysis", now=now, previous=PUMP) == COMPRESSOR
    assert enabled_watch(environment, "analysis", now=now + timedelta(minutes=2),
                         previous=COMPRESSOR) == PUMP
    assert enabled_watch(environment, "agent", now=now) == COMPRESSOR
    assert enabled_watch({}, "analysis", now=now) is None
    environment["ITOPS_WATCH_ANALYSIS_ENABLED"] = "false"
    assert enabled_watch(environment, "analysis", now=now) == COMPRESSOR


def test_coordinated_pipeline_survives_startup_catchup_and_missed_slots():
    environment = {
        "ITOPS_WATCH_COMPRESSOR_ANALYSIS_CONFIG_JSON": CONFIGURED,
        "ITOPS_WATCH_ANALYSIS_ENABLED": "true",
        "ITOPS_WATCH_COMPRESSOR_ANALYSIS_ENABLED": "true",
        "ITOPS_WATCH_OUTPUTS_ENABLED": "true",
        "ITOPS_WATCH_REACTIVE_ENABLED": "true",
    }
    start = datetime(2026, 9, 22, 20, 37, tzinfo=timezone.utc)
    slot = int(start.timestamp() // 60)
    histories = {stage: (None, None) for stage in ("analysis", "outputs", "reactive")}
    # Different startup/catchup calls must not permanently invert a downstream scope.
    for stage, seconds in (("analysis", 8), ("outputs", 40), ("reactive", 42),
                           ("outputs", 45), ("reactive", 55)):
        previous, previous_slot = histories[stage]
        selected = enabled_watch(environment, stage, now=start + timedelta(seconds=seconds),
                                 previous=previous, previous_slot=previous_slot)
        histories[stage] = selected, slot
    for minute in range(1, 5):
        scopes = []
        for stage, seconds in (("analysis", 30), ("outputs", 45), ("reactive", 55)):
            previous, previous_slot = histories[stage]
            selected = enabled_watch(environment, stage,
                                     now=start + timedelta(minutes=minute, seconds=seconds),
                                     previous=previous, previous_slot=previous_slot)
            scopes.append(selected)
            histories[stage] = selected, slot + minute
        assert len(set(scopes)) == 1
        assert scopes[0] == (PUMP, COMPRESSOR)[(slot + minute) % 2]
    previous, previous_slot = histories["analysis"]
    selected = enabled_watch(environment, "analysis", now=start + timedelta(minutes=6),
                             previous=previous, previous_slot=previous_slot)
    assert selected != previous
    environment["ITOPS_WATCH_COMPRESSOR_ANALYSIS_ENABLED"] = "false"
    assert enabled_watch(environment, "analysis", now=start + timedelta(minutes=6),
                         previous=COMPRESSOR, previous_slot=slot + 6) == PUMP


@pytest.mark.parametrize("selected,echo,valid", [
    (PUMP, None, True), (PUMP, PUMP, True), (PUMP, COMPRESSOR, False),
    (COMPRESSOR, None, False), (COMPRESSOR, PUMP, False), (COMPRESSOR, COMPRESSOR, True),
])
def test_envelope_scope_binding(selected, echo, valid):
    value = envelope()
    if echo is not None:
        value["watch_id"] = echo
    if valid:
        validate_response_scope(value, selected)
    else:
        with pytest.raises(ContractError):
            validate_response_scope(value, selected)


def test_remote_transports_selection_outside_tool_arguments():
    credential = Mock()
    credential.get_token.return_value = SimpleNamespace(token="offline-test")
    def transport(request):
        assert request.url.params["watch_id"] == COMPRESSOR
        assert request.content == b"{}"
        return httpx.Response(200, json=scoped_envelope(COMPRESSOR))
    remote = RemoteWatchAnalysis("https://worker.example", f"api://{OID}/.default", credential,
                                httpx.Client(transport=httpx.MockTransport(transport)),
                                watch_id=COMPRESSOR)
    assert remote.invoke("status", {})["watch_id"] == COMPRESSOR


def test_worker_rejects_wrong_factory_binding_and_echoes_selected_backend():
    backend = Mock()
    backend.config = SimpleNamespace(watch_id=COMPRESSOR)
    backend.invoke.return_value = {"watch_id": COMPRESSOR, "status": "paused"}
    with pytest.raises(ContractError):
        WorkerAnalysisService(Mock(), backend, watch_id=PUMP)
    service = WorkerAnalysisService(Mock(), backend, watch_id=COMPRESSOR, build_probe=lambda: BUILD)
    assert service.invoke({}, "status", {})["watch_id"] == COMPRESSOR
    backend.tick.assert_not_called()


@pytest.fixture
def scoped_portal():
    app = Flask(__name__)
    @app.before_request
    def principal():
        g.principal = SimpleNamespace(oid=OID)
    @app.errorhandler(ReviewError)
    def error(exc):
        return {"error": str(exc)}, exc.status
    pump, compressor = Mock(), Mock()
    pump.invoke.return_value = envelope()
    compressor.invoke.return_value = scoped_envelope(COMPRESSOR)
    register_analysis_routes(app, pump, [OID], build_probe=lambda: BUILD,
                             scoped_remotes={COMPRESSOR: compressor})
    return app.test_client(), pump, compressor


def test_scoped_get_selection_does_not_enter_operation_body(scoped_portal):
    client, pump, compressor = scoped_portal
    assert client.get("/api/watch/analysis").status_code == 200
    assert client.get(f"/api/watch/analysis?watch_id={COMPRESSOR}").status_code == 200
    pump.invoke.assert_called_once_with("status", {})
    compressor.invoke.assert_called_once_with("status", {})
    for query, status in (("watch_id=other", 404), ("watch_id=", 422),
                          (f"watch_id={PUMP}&watch_id={COMPRESSOR}", 422)):
        assert client.get("/api/watch/analysis?" + query).status_code == status
    assert pump.invoke.call_count == compressor.invoke.call_count == 1
    compressor.invoke.return_value = scoped_envelope(PUMP)
    assert client.get(f"/api/watch/analysis?watch_id={COMPRESSOR}").status_code == 502


def test_catalog_uses_trusted_configuration_not_gate_state(tmp_path, monkeypatch):
    pins = {PUMP: "a" * 64, COMPRESSOR: "b" * 64}
    def load(environment, *, root=None, watch_id=None):
        return SimpleNamespace(watch_id=watch_id, pack_identity=pins[watch_id],
                               pack=SimpleNamespace(pack_id=watch_id, version="1"))
    monkeypatch.setattr("agentic_itops.watch_analysis.runtime.load_configuration", load)
    monkeypatch.setattr("agentic_itops.watch_agent.runtime.load_configuration",
                        lambda environment, analysis: SimpleNamespace(profile_sha256=pins[analysis.watch_id]))
    runtime = tmp_path / ".runtime"
    runtime.mkdir()
    for prefix in ("watch-agent", "watch-compressor-agent"):
        for suffix in ("-registration-plan.json", "-registration-receipt.json"):
            (runtime / (prefix + suffix)).write_text("{}")
    environment = {
        "ITOPS_WATCH_ANALYSIS_CONFIG_JSON": "{}",
        "ITOPS_WATCH_COMPRESSOR_ANALYSIS_CONFIG_JSON": CONFIGURED,
        "ITOPS_WATCH_AGENT_CONFIG_JSON": "{}",
        "ITOPS_WATCH_COMPRESSOR_AGENT_CONFIG_JSON": '{"policy_id":"offline-test"}',
        "ITOPS_WATCH_ANALYSIS_UI_ENABLED": "true",
        "ITOPS_WATCH_AGENT_UI_ENABLED": "true",
        "ITOPS_WATCH_RECIPE_UI_ENABLED": "true",
        "ITOPS_WATCH_AGENT_ENABLED": "false",
        "ITOPS_WATCH_COMPRESSOR_AGENT_ENABLED": "false",
    }
    catalog = scope_catalog(environment, root=tmp_path)
    assert catalog["schema_version"] == "watch-scope-catalog-v1"
    assert catalog["default_watch_id"] == PUMP
    pump, compressor = catalog["scopes"]
    assert pump["agent_profile_sha256"] == pins[PUMP]
    assert compressor["pack_sha256"] == pins[COMPRESSOR]
    assert pump["capabilities"] == {"analysis_read": True, "agent_read": True, "recipe_read": True,
                                    "outputs_read": False, "notifications_read": False, "reactive_read": False}
    assert compressor["capabilities"] == {"analysis_read": True, "agent_read": True, "recipe_read": False,
                                          "outputs_read": False, "notifications_read": False, "reactive_read": False}
    environment["ITOPS_WATCH_REACTIVE_UI_ENABLED"] = "true"
    enabled = scope_catalog(environment, root=tmp_path)["scopes"]
    assert all(item["capabilities"]["reactive_read"] for item in enabled)
    assert enabled[0]["capabilities"]["recipe_read"] is True
    assert enabled[1]["capabilities"]["recipe_read"] is False


def test_legacy_page_selection_has_no_invented_catalog():
    app = Flask(__name__)
    @app.get("/watch", endpoint="watch_page")
    def page():
        values = {}
        app.update_template_context(values)
        return {"catalog_present": "watch_scope_catalog" in values}
    @app.errorhandler(ReviewError)
    def error(exc):
        return {"error": str(exc)}, exc.status
    configure_watch_catalog(app, {})
    client = app.test_client()
    assert client.get("/watch").json == {"catalog_present": False}
    assert client.get(f"/watch?watch_id={PUMP}").status_code == 200
    assert client.get(f"/watch?watch_id={COMPRESSOR}").status_code == 404
    assert client.get("/watch?watch_id=unknown").status_code == 404
    assert client.get("/watch?watch_id=").status_code == 422
    assert client.get(f"/watch?watch_id={PUMP}&watch_id={PUMP}").status_code == 422
    hooks = len(app.before_request_funcs[None])
    processors = len(app.template_context_processors[None])
    configure_watch_catalog(app, {})
    assert len(app.before_request_funcs[None]) == hooks
    assert len(app.template_context_processors[None]) == processors
    assert client.get(f"/watch?watch_id={COMPRESSOR}").status_code == 404
    assert client.get(f"/watch?watch_id={PUMP}&watch_id={PUMP}").status_code == 422


def test_disabled_catalog_does_not_mutate_reused_human_application(monkeypatch):
    app = Flask(__name__)
    hooks = dict(app.before_request_funcs)
    processors = {key: list(value) for key, value in app.template_context_processors.items()}
    catalog = Mock(side_effect=AssertionError("disabled watch must not load configuration"))
    monkeypatch.setattr("agentic_itops.watch_scopes.scope_catalog", catalog)
    environment = {"ITOPS_WATCH_ANALYSIS_CONFIG_JSON": "unused-disabled-configuration"}
    configure_watch_catalog(app, environment)
    assert app.test_client().get("/").status_code == 404
    configure_watch_catalog(app, environment)
    assert app.before_request_funcs == hooks
    assert app.template_context_processors == processors
    assert "WATCH_SCOPE_CATALOG" not in app.config
    assert "watch_scope_catalog" not in app.extensions
    catalog.assert_not_called()


def test_catalog_recomposition_cannot_change_authority_after_requests(monkeypatch):
    from copy import deepcopy

    app = Flask(__name__)
    @app.get("/watch", endpoint="watch_page")
    def page():
        return {"selected": g.selected_watch_id}
    @app.errorhandler(ReviewError)
    def error(exc):
        return {"error": str(exc)}, exc.status
    original = {"schema_version": "watch-scope-catalog-v1", "default_watch_id": PUMP,
                "scopes": [{"watch_id": PUMP}]}
    catalog = Mock(return_value=original)
    monkeypatch.setattr("agentic_itops.watch_scopes.scope_catalog", catalog)
    environment = {"ITOPS_WATCH_ANALYSIS_CONFIG_JSON": "offline-test"}
    configure_watch_catalog(app, environment)
    configure_watch_catalog(app, environment)
    assert app.test_client().get("/watch").json == {"selected": PUMP}
    catalog.return_value = deepcopy(original)
    configure_watch_catalog(app, environment)
    catalog.return_value["scopes"].append({"watch_id": COMPRESSOR})
    with pytest.raises(ContractError, match="requires_new_app"):
        configure_watch_catalog(app, environment)
    assert app.config["WATCH_SCOPE_CATALOG"] == original
    assert app.test_client().get(f"/watch?watch_id={COMPRESSOR}").status_code == 404
