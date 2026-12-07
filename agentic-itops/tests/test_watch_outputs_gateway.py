from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from agentic_itops.consumer.contracts import ContractError, digest
from agentic_itops.review import Principal, SQLiteReviewRepository, create_app
from agentic_itops.review.contracts import ReviewError
from agentic_itops.service_backends import OVERLAY
from agentic_itops.service_watch import register_watch_routes
from agentic_itops.service_watch_analysis import register_analysis_routes
from agentic_itops.service_watch_outputs import (
    VERSION, RemoteWatchOutputs, WorkerWatchOutputsService, configure_review_watch_outputs, validate_request,
)
from agentic_itops.watch_scopes import COMPRESSOR, PUMP, configure_watch_catalog, enabled_watch
from tests.test_watch_analysis_gateway import BUILD, OID, OTHER
from tests.test_watch_scope_portal import scope_catalog, scope_bootstrap


def envelope(watch=COMPRESSOR, operation="status", body=None):
    return {**OVERLAY, "watch_id": watch, "output_service_version": VERSION, "operation": operation,
            "request_sha256": digest(body or {}), "worker_build": deepcopy(BUILD),
            "data": {"watch_id": watch, "status": "paused", "case": {"case_id": "a" * 64}}}


@pytest.mark.parametrize("operation,body", [
    ("status", {"workspace_id": OID}), ("cases", {"limit": 21}), ("cases", {"limit": True}),
    ("cases", {"after": "next"}), ("read_case", {}), ("read_case", {"case_id": "a" * 64, "run_id": OID}),
    ("read_case", {"case_id": "a" * 64, "assessment_after": "next"}),
    ("notification_previews", {"send": True}), ("acknowledge", {"case_id": "a" * 64}),
    ("close", {}), ("dispatch", {}), ("tick", {}), ("status", []),
])
def test_output_api_has_no_mutation_or_authority_override(operation, body):
    with pytest.raises(ContractError):
        validate_request(operation, body)


def test_worker_denies_before_build_or_store_reads():
    auth, backend, build = Mock(), Mock(), Mock()
    auth.authenticate.side_effect = ReviewError("denied", 403)
    service = WorkerWatchOutputsService(auth, backend, build_probe=build)
    with pytest.raises(ReviewError):
        service.invoke({}, "status", {})
    backend.invoke.assert_not_called()
    backend.tick.assert_not_called()
    build.assert_not_called()


def test_read_requires_worker_role_and_cannot_invoke_projector():
    backend = Mock()
    backend.config.watch_id = COMPRESSOR
    backend.invoke.return_value = {"watch_id": COMPRESSOR, "status": "paused"}
    auth = Mock()
    service = WorkerWatchOutputsService(auth, backend, watch_id=COMPRESSOR, build_probe=lambda: BUILD)
    result = service.invoke({}, "status", {})
    assert result["output_service_version"] == VERSION
    auth.authenticate.assert_called_once_with({}, "Worker.Invoke")
    backend.tick.assert_not_called()


def test_remote_echo_is_required_for_compressor_and_failure_has_no_healthy_fallback():
    document = envelope(PUMP)
    credential = Mock()
    credential.get_token.return_value = SimpleNamespace(token="offline")
    remote = RemoteWatchOutputs(
        "https://worker.example", f"api://{OID}/.default", credential,
        httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=document))),
        watch_id=COMPRESSOR)
    with pytest.raises(ReviewError, match="invalid_watch_outputs_response"):
        remote.invoke("status", {})


@pytest.fixture
def portal(monkeypatch):
    class Auth:
        def authenticate(self, request):
            identity = request.headers.get("Test-Identity")
            if identity is None:
                raise ReviewError("unauthorized", 401)
            return Principal(identity, frozenset({"Viewer"}))
    repository = SQLiteReviewRepository()
    app = create_app({"TESTING": True, "TEST_AUTHENTICATOR": Auth(),
                      "PUBLIC_ORIGIN": "https://review.example", "SECRET_KEY": "offline" * 12},
                     repository=repository)
    remotes = {watch: Mock() for watch in (PUMP, COMPRESSOR)}
    for watch, remote in remotes.items():
        remote.invoke.side_effect = lambda operation, body, watch=watch: envelope(watch, operation, body)
    register_analysis_routes(
        app, remotes[PUMP], [OID], validate=validate_request, prefix="/api/watch/outputs",
        endpoint_prefix="watch_outputs", ui_flag="WATCH_OUTPUTS_UI_ENABLED",
        build_probe=lambda: {**BUILD, "service": "review"},
        scoped_remotes={COMPRESSOR: remotes[COMPRESSOR]})
    register_watch_routes(app, Mock(), [OID])
    monkeypatch.setattr("agentic_itops.watch_scopes.scope_catalog", lambda environment: scope_catalog())
    configure_watch_catalog(app, {"ITOPS_WATCH_ANALYSIS_CONFIG_JSON": "offline-fixture"})
    yield app.test_client(), remotes
    repository.close()


def test_human_routes_enforce_auth_scope_and_read_only(portal):
    client, remotes = portal
    path = "/api/watch/outputs?watch_id=" + COMPRESSOR
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Test-Identity": OTHER}).status_code == 403
    response = client.get(path, headers={"Test-Identity": OID})
    assert response.status_code == 200
    assert response.json["data"]["watch_id"] == COMPRESSOR
    assert response.headers["Cache-Control"] == "no-store"
    remotes[PUMP].invoke.assert_not_called()
    assert client.post(path, headers={"Test-Identity": OID}).status_code == 405
    assert client.get("/api/watch/outputs/send", headers={"Test-Identity": OID}).status_code == 422


@pytest.mark.parametrize("query", ["watch_id=other", "watch_id=" + COMPRESSOR + "&watch_id=" + PUMP,
                                   "limit=1&limit=2", "workspace_id=arbitrary"])
def test_selector_and_query_failure_is_explicit(portal, query):
    client, remotes = portal
    assert client.get("/api/watch/outputs?" + query, headers={"Test-Identity": OID}).status_code in (404, 422)
    assert all(not remote.invoke.called for remote in remotes.values())


@pytest.mark.parametrize("watch_id", [PUMP, COMPRESSOR])
def test_case_deep_link_has_same_human_gate_and_exact_scope(portal, watch_id):
    client, remotes = portal
    path = "/watch?watch_id=" + watch_id + "&case_id=" + "a" * 64 + "#outputs"
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Test-Identity": OTHER}).status_code == 403
    response = client.get(path, headers={"Test-Identity": OID})
    assert response.status_code == 200
    assert scope_bootstrap(response.get_data(as_text=True))["selected_watch_id"] == watch_id
    assert all(not remote.invoke.called for remote in remotes.values())
    assert client.post(path, headers={"Test-Identity": OID}).status_code == 405
    assert client.get("/watch/outputs/" + "a" * 64, headers={"Test-Identity": OID}).status_code == 404
    assert client.get("/watch?watch_id=unregistered&case_id=" + "a" * 64,
                      headers={"Test-Identity": OID}).status_code == 404


def test_default_off_does_not_mount_or_construct_read_runtime():
    app = Mock()
    configure_review_watch_outputs(app, {})
    assert app.mock_calls == []
    assert enabled_watch({}, "outputs") is None
    environment = {"ITOPS_WATCH_OUTPUTS_ENABLED": "true", "ITOPS_WATCH_COMPRESSOR_ANALYSIS_CONFIG_JSON": '{"configured":true}'}
    assert enabled_watch(environment, "outputs", previous=PUMP) == COMPRESSOR
    assert enabled_watch(environment, "outputs", previous=COMPRESSOR) == PUMP
