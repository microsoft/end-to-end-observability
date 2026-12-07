from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from agentic_itops.consumer.contracts import ContractError, canonical
from agentic_itops.consumer.logs import IncompleteQuery
from agentic_itops.review.contracts import ReviewError
from agentic_itops.service_auth import ServiceAuthenticator
from agentic_itops.service_log_bridge import (
    MAX_RESPONSE_BYTES, VERSION, RemoteLogBridge, WorkerLogBridgeService, bridge_enabled, create_gateway_app,
)
from agentic_itops.service_backends import OVERLAY


TENANT = "11111111-1111-1111-1111-111111111111"
OID = "22222222-2222-2222-2222-222222222222"
CLIENT = "33333333-3333-3333-3333-333333333333"
BUILD = {"version": "running-build-v1", "state": "verified", "service": "worker",
         "content_sha256": "a" * 64, "captured_at_utc": "2026-09-19T14:00:00Z", "reason": None}
RESULT = {"schema_version": "log-bridge-catalog-v1", "status": "no_data",
          "bridge_version": VERSION, "worker_build": BUILD, **OVERLAY}


class Auth:
    def __init__(self, role):
        self.role = role

    def authenticate(self, headers, role):
        if headers.get("Authorization") != "Bearer unit-only":
            raise ReviewError("service authentication required", 401)
        if role != self.role:
            raise ReviewError("service caller is not authorized", 403)
        return OID


def test_bridge_is_optional_and_invalid_enablement_fails_explicitly():
    assert not bridge_enabled({})
    assert not bridge_enabled({"ITOPS_LOG_BRIDGE_ENABLED": "false"})
    assert bridge_enabled({"ITOPS_LOG_BRIDGE_ENABLED": "true"})
    with pytest.raises(ContractError):
        bridge_enabled({"ITOPS_LOG_BRIDGE_ENABLED": "yes"})


def test_worker_authenticates_before_reading_or_calling_log_source():
    calls = []
    bridge = SimpleNamespace(catalog=lambda body: calls.append(body) or {
        "schema_version": "log-bridge-catalog-v1", "status": "no_data"})
    service = WorkerLogBridgeService(Auth("Worker.Invoke"), bridge, build_probe=lambda: BUILD)
    with pytest.raises(ReviewError):
        service.invoke({}, "catalog", {})
    assert not calls
    result = service.invoke({"Authorization": "Bearer unit-only"}, "catalog", {"surface": "midstream"})
    assert result == RESULT
    with pytest.raises(ContractError):
        service.invoke({"Authorization": "Bearer unit-only"}, "reasoning", {})
    assert len(calls) == 1


def test_worker_does_not_turn_source_failure_into_no_data():
    def query(body):
        raise IncompleteQuery("partial result")
    service = WorkerLogBridgeService(Auth("Worker.Invoke"), SimpleNamespace(query=query), build_probe=lambda: BUILD)
    with pytest.raises(IncompleteQuery):
        service.invoke({"Authorization": "Bearer unit-only"}, "query", {})


def remote(handler):
    scopes = []
    credential = SimpleNamespace(get_token=lambda scope: scopes.append(scope) or SimpleNamespace(token="private-unit"))
    return RemoteLogBridge("https://unit-worker.azurewebsites.net", "api://" + CLIENT + "/.default",
                           credential, httpx.Client(transport=httpx.MockTransport(handler))), scopes


def test_remote_uses_own_identity_fixed_worker_route_no_redirect_and_verified_response():
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=RESULT)
    client, scopes = remote(handler)
    assert client.invoke("catalog", {"surface": "midstream"}) == RESULT
    assert scopes == ["api://" + CLIENT + "/.default"]
    assert str(requests[0].url) == "https://unit-worker.azurewebsites.net/api/log-evidence/catalog"
    assert requests[0].headers["Authorization"] == "Bearer private-unit"
    with pytest.raises(ContractError):
        client.invoke("../work/reasoning", {})
    assert len(requests) == 1


@pytest.mark.parametrize("status,expected", [(302, 502), (401, 502), (403, 502), (422, 422), (413, 413), (500, 502)])
def test_private_errors_remain_errors_without_forwarding_private_details(status, expected):
    client, _ = remote(lambda request: httpx.Response(
        status, json={"error": "private details"}, headers={"Location": "https://wrong.example"}))
    with pytest.raises(ReviewError) as exc:
        client.invoke("query", {})
    assert exc.value.status == expected
    assert "private details" not in str(exc.value)


@pytest.mark.parametrize("content", [
    b"not json", canonical([]), canonical({}),
    canonical({**RESULT, "execution_allowed": True}),
    canonical({**RESULT, "worker_build": {**BUILD, "service": "review"}}),
    canonical({**RESULT, "worker_build": {**BUILD, "state": "unverified", "reason": "source_changed"}}),
    b"x" * (MAX_RESPONSE_BYTES + 1),
], ids=["malformed", "array", "missing", "unsafe", "wrong-service", "unverified", "oversized"])
def test_remote_rejects_invalid_unsafe_or_oversized_evidence(content):
    client, _ = remote(lambda request: httpx.Response(200, content=content))
    with pytest.raises(ReviewError) as exc:
        client.invoke("query", {})
    assert exc.value.status == 502


def test_gateway_restricts_calls_to_readonly_operations_and_preserves_caching_guards():
    calls = []
    remote = SimpleNamespace(invoke=lambda operation, body: calls.append((operation, body)) or RESULT)
    app = create_gateway_app(Auth("Logs.Read"), remote, build_probe=lambda: {**BUILD, "service": "review"})
    client = app.test_client()
    assert client.post("/catalog", json={}).status_code == 401
    assert not calls
    headers = {"Authorization": "Bearer unit-only"}
    assert client.post("/reasoning", json={}, headers=headers).status_code == 404
    assert client.post("/catalog", data=b"[" + b" " * 4200, headers=headers).status_code == 413
    assert not calls
    response = client.post("/catalog", json={"surface": "midstream"}, headers=headers)
    assert response.status_code == 200
    assert response.json["gateway_build"]["service"] == "review"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert calls == [("catalog", {"surface": "midstream"})]


def test_gateway_byte_bound_includes_running_build_envelopes():
    result = {**RESULT, "padding": ""}
    result["padding"] = "x" * (MAX_RESPONSE_BYTES - len(canonical(result)))
    assert len(canonical(result)) == MAX_RESPONSE_BYTES
    app = create_gateway_app(
        Auth("Logs.Read"), SimpleNamespace(invoke=lambda operation, body: result),
        build_probe=lambda: {**BUILD, "service": "review"})
    response = app.test_client().post("/catalog", json={}, headers={"Authorization": "Bearer unit-only"})
    assert response.status_code == 413


def test_logs_read_token_cannot_project_results_or_invoke_worker():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    auth = ServiceAuthenticator(TENANT, CLIENT,
                               [{"oid": OID, "client_id": CLIENT, "roles": ["Logs.Read"]}],
                               key_resolver=lambda token: key.public_key())
    now = int(datetime.now(timezone.utc).timestamp())
    claims = {"iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "aud": CLIENT,
              "tid": TENANT, "oid": OID, "azp": CLIENT, "idtyp": "app", "roles": ["Logs.Read"],
              "iat": now - 10, "nbf": now - 10, "exp": now + 600}
    headers = {"Authorization": "Bearer " + jwt.encode(claims, key, algorithm="RS256")}
    assert auth.authenticate(headers, "Logs.Read") == OID
    for role in ("Worker.Invoke", "Results.Project", "Publisher.Invoke", "Tools.Invoke"):
        with pytest.raises(ReviewError) as exc:
            auth.authenticate(headers, role)
        assert exc.value.status == 403


def test_production_gateway_mount_does_not_open_sql_or_bypass_human_auth(monkeypatch):
    from flask import Flask
    from werkzeug.test import Client
    from agentic_itops import service_log_bridge, service_projection, service_runtime

    human = Flask("log-bridge-human-test")
    @human.before_request
    def human_auth():
        return {"error": "human authentication required"}, 401

    def no_sql(*args, **kwargs):
        raise AssertionError("read-only log gateway must not open SQL")

    monkeypatch.setattr(service_projection, "create_review_app", lambda *args, **kwargs: human)
    monkeypatch.setattr(service_projection, "ServiceAuthenticator", lambda *args: Auth("Results.Project"))
    monkeypatch.setattr(service_projection, "managed_identity_sql_factory", lambda *args: no_sql)
    monkeypatch.setattr(service_projection, "_scope_configuration", lambda _: ({}, {}))
    identity_options = []
    monkeypatch.setattr(service_runtime, "_identity", lambda _, **options: identity_options.append(options) or object())
    monkeypatch.setattr(service_runtime, "_evidence", lambda *args: None)
    gateway = create_gateway_app(
        Auth("Logs.Read"), SimpleNamespace(invoke=lambda operation, body: RESULT),
        build_probe=lambda: {**BUILD, "service": "review"})
    monkeypatch.setattr(service_log_bridge, "create_review_log_bridge", lambda *args: gateway)
    environment = {key: "unit" for key in (
        "ITOPS_SQL_SERVER", "ITOPS_SQL_DATABASE", "AZURE_CLIENT_ID", "ENTRA_TENANT_ID",
        "ITOPS_PROJECTION_AUDIENCE", "ITOPS_REVIEW_SCOPES_JSON")}
    environment.update(
        ITOPS_WORKER_ORIGIN="https://worker.example", ITOPS_PUBLISHER_ORIGIN="https://publisher.example",
        ITOPS_WORKER_TOKEN_SCOPE="api://services/.default", ITOPS_PUBLISHER_TOKEN_SCOPE="api://services/.default",
        ITOPS_PROJECTION_CALLERS_JSON="[]", ITOPS_LOG_BRIDGE_ENABLED="true")
    client = Client(service_projection.create_review_service(environment))
    assert identity_options == [{}, {"read_timeout": 30}]
    assert client.post("/agent-tools/logs/catalog", json={}).status_code == 401
    headers = {"Authorization": "Bearer unit-only"}
    assert client.post("/agent-tools/logs/catalog", json={"surface": "midstream"}, headers=headers).status_code == 200
    assert client.get("/", headers=headers).status_code == 401
    environment["ITOPS_LOG_BRIDGE_ENABLED"] = "false"
    disabled = Client(service_projection.create_review_service(environment))
    assert disabled.post("/agent-tools/logs/catalog", json={}, headers=headers).status_code == 401


def test_gateway_identity_timeout_is_logged_dependency_failure_without_worker_request(caplog):
    from azure.core.exceptions import ServiceResponseTimeoutError

    calls = []
    def token(scope):
        calls.append(scope)
        raise ServiceResponseTimeoutError("private token endpoint detail")
    def no_request(request):
        raise AssertionError("failed identity acquisition must not call the worker")
    remote = RemoteLogBridge(
        "https://unit-worker.azurewebsites.net", "api://" + CLIENT + "/.default",
        SimpleNamespace(get_token=token), httpx.Client(transport=httpx.MockTransport(no_request)))
    app = create_gateway_app(
        SimpleNamespace(authenticate=lambda headers, role: OID), remote,
        build_probe=lambda: {**BUILD, "service": "review"})
    response = app.test_client().post("/catalog", json={})
    assert response.status_code == 503
    assert response.json == {"error": "private_log_bridge_identity_unavailable", "execution_allowed": False}
    assert len(calls) == 1
    assert "ServiceResponseTimeoutError" in caplog.text
    assert "private token endpoint detail" not in caplog.text


def test_worker_identity_timeout_remains_an_explicit_error(caplog):
    from azure.core.exceptions import ServiceResponseTimeoutError

    def catalog(body):
        raise ServiceResponseTimeoutError("private token endpoint detail")
    service = WorkerLogBridgeService(
        SimpleNamespace(authenticate=lambda headers, role: OID),
        SimpleNamespace(catalog=catalog), build_probe=lambda: BUILD)
    with pytest.raises(ReviewError) as exc:
        service.invoke({}, "catalog", {})
    assert exc.value.status == 503
    assert str(exc.value) == "log_source_identity_unavailable"
    assert "ServiceResponseTimeoutError" in caplog.text
    assert "private token endpoint detail" not in caplog.text
