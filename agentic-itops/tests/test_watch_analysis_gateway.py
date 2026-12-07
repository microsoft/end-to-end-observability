from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest
from agentic_itops.review import Principal, SQLiteReviewRepository, create_app
from agentic_itops.review.contracts import ReviewError
from agentic_itops.service_backends import OVERLAY
from agentic_itops.service_watch_analysis import (
    MAX_RESPONSE_BYTES, REQUEST_SCHEMAS, TOOL_OPERATIONS, VERSION,
    RemoteWatchAnalysis, WorkerAnalysisService, configure_review_analysis,
    create_analysis_gateway, create_review_analysis_gateway, register_analysis_routes, tool_spec, validate_request,
)

OID = "00000000-0000-0000-0000-000000000001"
OTHER = "00000000-0000-0000-0000-000000000002"
SNAPSHOT = "b" * 64
BUILD = {"version": "running-build-v1", "state": "verified", "service": "worker",
         "content_sha256": "a" * 64, "captured_at_utc": "2026-09-19T14:00:00Z", "reason": None}


def envelope(operation="status", body=None):
    body = {} if body is None else body
    return {**OVERLAY, "analysis_service_version": VERSION, "operation": operation,
            "request_sha256": digest(body), "data": {"status": "paused"},
            "worker_build": deepcopy(BUILD)}


@pytest.mark.parametrize("operation,body", [
    ("status", {"workspace_id": OID}), ("findings", {"run_id": "../other"}),
    ("read_watch_evidence", {"snapshot_id": SNAPSHOT, "offset": -1}),
    ("read_watch_evidence", {"snapshot_id": SNAPSHOT, "limit": 101}),
    ("read_watch_evidence", {"snapshot_id": SNAPSHOT, "limit": True}),
    ("read_watch_evidence", {"snapshot_id": SNAPSHOT, "url": "https://other"}),
    ("run_analytical_check", {"snapshot_id": SNAPSHOT, "method": "python"}),
    ("run_analytical_check", {"snapshot_id": SNAPSHOT, "method": "trend", "threshold": 0}),
    ("run_analytical_check", {"snapshot_id": SNAPSHOT, "method": "trend", "left_signal_key": SNAPSHOT}),
    ("run_analytical_check", {"snapshot_id": SNAPSHOT, "method": "signal_comparison",
                              "left_signal_key": SNAPSHOT, "right_signal_key": SNAPSHOT}),
    ("read_finding_history", {"run_id": OID, "limit": 21}),
    ("advance", {}), ("status", []),
])
def test_invalid_analytical_requests_fail_closed(operation, body):
    with pytest.raises(ContractError):
        validate_request(operation, body)


def test_worker_authorizes_before_state_or_build_reads():
    auth, backend, build = Mock(), Mock(), Mock()
    auth.authenticate.side_effect = ReviewError("unauthorized", 401)
    service = WorkerAnalysisService(auth, backend, build_probe=build)
    with pytest.raises(ReviewError):
        service.invoke({}, "status", {})
    backend.invoke.assert_not_called()
    backend.tick.assert_not_called()
    build.assert_not_called()


def test_worker_binds_request_and_does_not_advance_analysis():
    auth, backend = Mock(), Mock()
    backend.invoke.return_value = {"status": "paused"}
    service = WorkerAnalysisService(auth, backend, build_probe=lambda: BUILD)
    value = service.invoke({"Authorization": "test-only"}, "status", {})
    auth.authenticate.assert_called_once_with({"Authorization": "test-only"}, "Worker.Invoke")
    assert value.pop("server_time").endswith("Z")
    assert value == envelope()
    backend.tick.assert_not_called()


def test_worker_failure_is_explicit_and_redacted(caplog):
    backend = Mock()
    backend.invoke.side_effect = RuntimeError("private connection details must not appear")
    service = WorkerAnalysisService(Mock(), backend, build_probe=lambda: BUILD)
    with pytest.raises(ReviewError, match="watch_analysis_unavailable"):
        service.invoke({}, "status", {})
    assert "watch_analysis_read_failed" in caplog.text
    assert "private connection" not in caplog.text


@pytest.mark.parametrize("mutation", [
    lambda value: value.update(execution_allowed=True),
    lambda value: value.update(operation="findings"),
    lambda value: value.update(request_sha256="0" * 64),
    lambda value: value.update(data=[]),
    lambda value: value["worker_build"].update(service="review"),
    lambda value: value.update(analysis_service_version="future"),
])
def test_remote_rejects_unbound_or_unsafe_responses(mutation):
    value = envelope()
    mutation(value)
    credential = Mock()
    credential.get_token.return_value = SimpleNamespace(token="test-only")
    remote = RemoteWatchAnalysis("https://worker.example", f"api://{OID}/.default", credential,
        httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=value))))
    with pytest.raises(ReviewError):
        remote.invoke("status", {})


def test_remote_valid_request_uses_exact_private_path():
    credential = Mock()
    credential.get_token.return_value = SimpleNamespace(token="test-only")
    def transport(request):
        assert request.url == "https://worker.example/api/watch/analysis/status"
        assert request.method == "POST" and request.content == b"{}"
        return httpx.Response(200, json=envelope())
    remote = RemoteWatchAnalysis("https://worker.example", f"api://{OID}/.default", credential,
                                httpx.Client(transport=httpx.MockTransport(transport)))
    assert remote.invoke("status", {}) == envelope()
    with pytest.raises(ContractError):
        remote.invoke("status", {"sql": "select 1"})
    assert credential.get_token.call_count == 1


@pytest.fixture
def portal():
    class Auth:
        def authenticate(self, request):
            identity = request.headers.get("Test-Identity")
            if identity is None:
                raise ReviewError("authentication required", 401)
            return Principal(identity, frozenset({"Viewer"}))
    repository = SQLiteReviewRepository()
    app = create_app({"TESTING": True, "TEST_AUTHENTICATOR": Auth(),
                      "PUBLIC_ORIGIN": "https://review.example", "SECRET_KEY": "test-only" * 8},
                     repository=repository)
    remote = Mock()
    remote.invoke.return_value = envelope()
    register_analysis_routes(app, remote, [OID], build_probe=lambda: {**BUILD, "service": "review"})
    yield app.test_client(), remote
    repository.close()


def test_portal_uses_exact_viewer_acl_and_only_read_only_routes(portal):
    client, remote = portal
    path = "/api/watch/analysis"
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Test-Identity": OTHER}).status_code == 403
    remote.invoke.assert_not_called()
    response = client.get(path, headers={"Test-Identity": OID})
    assert response.status_code == 200 and response.json["data"]["status"] == "paused"
    assert response.headers["Cache-Control"] == "no-store"
    assert client.post(path, headers={"Test-Identity": OID}).status_code == 405


def test_portal_rejects_unknown_and_duplicate_parameters(portal):
    client, remote = portal
    headers = {"Test-Identity": OID}
    for query in ("?workspace_id=" + OID, "?limit=1&limit=2", "?limit=abc"):
        assert client.get("/api/watch/analysis" + query, headers=headers).status_code == 422
    remote.invoke.assert_not_called()


def test_feature_disabled_does_not_construct_gateway():
    app = Mock()
    configure_review_analysis(app, {})
    app.add_url_rule.assert_not_called()


def test_native_gateway_uses_existing_log_read_role_without_new_model_calls():
    auth, remote = Mock(), Mock()
    body = {"snapshot_id": SNAPSHOT, "revision_id": "c" * 64}
    remote.invoke.return_value = envelope("profile_signals", body)
    app = create_analysis_gateway(auth, remote, build_probe=lambda: {**BUILD, "service": "review"})
    client = app.test_client()
    response = client.post("/profile_signals", json=body)
    assert response.status_code == 200
    assert auth.authenticate.call_args.args[1] == "Logs.Read"
    assert client.post("/status", json={}).status_code == 404
    assert client.get("/profile_signals").status_code == 405
    auth.authenticate.side_effect = ReviewError("unauthorized", 401)
    assert client.post("/profile_signals", json=body).status_code == 401
    assert remote.invoke.call_count == 1


def test_native_gateway_refuses_broadened_service_roles_before_identity_construction(monkeypatch):
    import json
    from agentic_itops import service_runtime

    identity = Mock(side_effect=AssertionError("identity must not be constructed"))
    monkeypatch.setattr(service_runtime, "_identity", identity)
    environment = {
        "ITOPS_WATCH_ANALYSIS_TOOLS_ENABLED": "true",
        "ENTRA_TENANT_ID": OID, "ITOPS_PROJECTION_AUDIENCE": OTHER,
        "ITOPS_LOG_BRIDGE_CALLERS_JSON": json.dumps([{
            "oid": OID, "client_id": OTHER, "roles": ["Logs.Read", "Worker.Invoke"],
        }]),
    }
    with pytest.raises(ContractError, match="only the read-only log role"):
        create_review_analysis_gateway(environment)
    identity.assert_not_called()


def test_native_response_bound_includes_both_build_envelopes():
    auth, remote = Mock(), Mock()
    body = {"snapshot_id": SNAPSHOT, "revision_id": "c" * 64}
    value = envelope("profile_signals", body)
    value["data"]["padding"] = "x" * MAX_RESPONSE_BYTES
    remote.invoke.return_value = value
    app = create_analysis_gateway(auth, remote, build_probe=lambda: {**BUILD, "service": "review"})
    assert app.test_client().post("/profile_signals", json=body).status_code == 413


def test_openapi_matches_exact_runtime_request_schemas():
    spec = tool_spec("https://review.example")
    assert {path.removeprefix("/agent-tools/watch/") for path in spec["paths"]} == TOOL_OPERATIONS
    for operation in TOOL_OPERATIONS:
        post = spec["paths"]["/agent-tools/watch/" + operation]["post"]
        assert post["operationId"] == operation
        assert post["requestBody"]["content"]["application/json"]["schema"] == REQUEST_SCHEMAS[operation]
    with pytest.raises(ContractError):
        tool_spec("http://review.example")
    assert "sql" not in canonical(spec).decode().lower()


def test_analytical_timer_is_independent_and_disabled_without_runtime_construction(monkeypatch):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "services" / "worker" / "function_app.py"
    spec = importlib.util.spec_from_file_location("analysis_timer_host_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    analysis, collection, paid, legacy, outputs = Mock(), Mock(), Mock(), Mock(), Mock()
    factory = Mock(return_value=analysis)
    monkeypatch.setattr(module, "create_worker_analysis", factory)
    monkeypatch.setattr(module, "create_worker_watch", collection)
    monkeypatch.setattr(module, "create_worker_service", paid)
    monkeypatch.setattr(module, "create_worker_model_free_service", legacy)
    monkeypatch.setattr(module, "create_worker_watch_outputs", outputs)
    indexed = module.app.get_functions()
    functions = {item.get_function_name(): item.get_user_function() for item in indexed}
    schedules = {
        item.get_function_name(): binding.get_dict_repr()["schedule"]
        for item in indexed for binding in item.get_bindings()
        if binding.get_dict_repr().get("type") == "timerTrigger"
    }
    assert schedules == {"watch_analyze": "30 * * * * *", "watch_observe": "0 * * * * *",
                         "watch_assess": "45 * * * * *", "watch_recipe_evaluate": "15 * * * * *",
                         "watch_project_outputs": "45 * * * * *",
                         "watch_deliver_notifications": "25 * * * * *",
                         "watch_investigate_reactive": "20 * * * * *"}
    monkeypatch.delenv("ITOPS_WATCH_ANALYSIS_ENABLED", raising=False)
    monkeypatch.setenv("ITOPS_WATCH_ENABLED", "true")
    functions["watch_analyze"](SimpleNamespace(past_due=False))
    factory.assert_not_called()
    monkeypatch.setenv("ITOPS_WATCH_ANALYSIS_ENABLED", "true")
    functions["watch_analyze"](SimpleNamespace(past_due=False))
    analysis.tick.assert_called_once()
    collection.assert_not_called()
    paid.assert_not_called()
    legacy.assert_not_called()
    outputs.assert_not_called()


def test_analytical_view_renders_without_changing_collection_view():
    from flask import Flask, render_template
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "agentic_itops" / "review" / "templates"
    app = Flask("analysis-view-test", template_folder=str(root))
    with app.test_request_context():
        old = render_template("watch.html", nonce="test-only")
        app.config["WATCH_ANALYSIS_UI_ENABLED"] = True
        new = render_template("watch.html", nonce="test-only")
    assert "watch-analysis.js" not in old
    assert "No anomaly detection" in old
    assert "watch-analysis.js" in new
    assert "Numerical monitoring" in new and "No AI interpretation" in new
    assert 'id="request-status"' in new and 'id="analysis-request-status"' in new
