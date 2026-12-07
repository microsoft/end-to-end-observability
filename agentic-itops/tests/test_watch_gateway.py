"""Watch UI authorization and dependency failures; no cloud/model calls."""
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from agentic_itops.consumer.contracts import ContractError
from agentic_itops.review import Principal, SQLiteReviewRepository, create_app
from agentic_itops.review.contracts import ReviewError
from agentic_itops.service_watch import (
    RemoteWatchStatus, WorkerWatchService, configure_review_watch, flag, register_watch_routes,
)

OID = "00000000-0000-0000-0000-000000000001"
OTHER = "00000000-0000-0000-0000-000000000002"


@pytest.fixture
def portal(request):
    class Auth:
        def authenticate(self, request):
            identity = request.headers.get("Test-Identity")
            if identity is None:
                raise ReviewError("authentication required", 401)
            return Principal(identity, frozenset({"Viewer"}))
    repository = SQLiteReviewRepository()
    app = create_app(
        {"TESTING": True, "TEST_AUTHENTICATOR": Auth(),
         "PUBLIC_ORIGIN": "https://review.example", "SECRET_KEY": "test-only-secret" * 4},
        repository=repository,
    )
    remote = Mock()
    remote.read.return_value = {"watch_id": "midstream", "runs": [], "state": "waiting"}
    register_watch_routes(app, remote, getattr(request, "param", [OID]),
                          build_probe=lambda: {"state": "verified"})
    yield app.test_client(), remote
    repository.close()


def test_watch_requires_authentication_and_explicit_viewer(portal):
    client, remote = portal
    for path in ("/watch", "/api/watch"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Test-Identity": OTHER}).status_code == 403
    remote.read.assert_not_called()


def test_watch_page_is_read_only_and_uses_existing_security_headers(portal):
    client, remote = portal
    page = client.get("/watch", headers={"Test-Identity": OID})
    assert page.status_code == 200
    assert b"Collection status is not equipment health" in page.data
    assert "nonce-" in page.headers["Content-Security-Policy"]
    assert page.headers["Cache-Control"] == "no-store"
    remote.read.assert_not_called()
    response = client.get("/api/watch", headers={"Test-Identity": OID})
    assert response.status_code == 200 and response.json["watch_id"] == "midstream"
    assert client.post("/api/watch", headers={"Test-Identity": OID}).status_code == 405


def test_dependency_failure_is_explicit_not_empty_success(portal, caplog):
    client, remote = portal
    remote.read.side_effect = RuntimeError("offline")
    response = client.get("/api/watch", headers={"Test-Identity": OID})
    assert response.status_code == 503
    assert response.json["error"] == "watch_status_unavailable"
    assert "watch_status_failed" in caplog.text


@pytest.mark.parametrize("viewers", [None, {}, "", ["*"], [OID, OID], ["00000000-0000-0000-0000-000000000000"]])
def test_invalid_watch_entitlements_fail_startup(viewers):
    with pytest.raises(ContractError):
        register_watch_routes(Mock(), Mock(), viewers)


@pytest.mark.parametrize("portal", [[]], indirect=True)
def test_explicit_empty_viewer_list_starts_and_denies_all_watch_reads(portal):
    from agentic_itops.service_watch_analysis import register_analysis_routes
    client, remote = portal
    analytical = Mock()
    paths = ["/watch", "/api/watch"]
    for feature in ("analysis", "agent", "outputs", "reactive", "notifications", "recipes"):
        register_analysis_routes(client.application, analytical, [],
                                 prefix="/api/watch/" + feature, endpoint_prefix="deny_" + feature,
                                 ui_flag="WATCH_" + feature.upper() + "_UI_ENABLED")
        paths.append("/api/watch/" + feature + "/status")
    for path in paths:
        assert client.get(path).status_code == 401
        denied = client.get(path, headers={"Test-Identity": OID})
        assert denied.status_code == 403 and b"watch scope forbidden" in denied.data
        assert client.get(path, headers={"Test-Identity": OTHER}).status_code == 403
    remote.read.assert_not_called()
    analytical.invoke.assert_not_called()


def test_feature_disabled_never_constructs_status_dependencies():
    app = Mock()
    configure_review_watch(app, {})
    app.add_url_rule.assert_not_called()
    assert not flag({}, "ITOPS_WATCH_ENABLED")
    with pytest.raises(ContractError):
        flag({"ITOPS_WATCH_ENABLED": "yes"}, "ITOPS_WATCH_ENABLED")


@pytest.mark.parametrize("response", [
    httpx.Response(401), httpx.Response(503),
    httpx.Response(200, json={}), httpx.Response(200, content=b"not-json"),
])
def test_remote_refuses_worker_errors_or_invalid_envelopes(response):
    credential = Mock()
    credential.get_token.return_value = SimpleNamespace(token="test-only")
    client = httpx.Client(transport=httpx.MockTransport(lambda request: response))
    remote = RemoteWatchStatus(
        "https://worker.example", "api://00000000-0000-0000-0000-000000000001/.default",
        credential, client,
    )
    with pytest.raises(ReviewError):
        remote.read()


def test_worker_status_checks_service_role_before_reading_state():
    auth, runner, store, build = Mock(), Mock(), Mock(), Mock()
    service = WorkerWatchService(auth, runner, store, SimpleNamespace(watch_id="watch"), build_probe=build)
    auth.authenticate.side_effect = ReviewError("service authentication required", 401)
    with pytest.raises(ReviewError):
        service.read({})
    store.status.assert_not_called()
    build.assert_not_called()
    runner.tick.assert_not_called()


def test_worker_status_does_not_advance_watch_or_legacy_jobs():
    auth, runner, store = Mock(), Mock(), Mock()
    store.status.return_value = {"status": "paused", "runs": []}
    service = WorkerWatchService(
        auth, runner, store, SimpleNamespace(watch_id="watch"),
        build_probe=lambda: {"state": "verified"})
    value = service.read({"Authorization": "test"})
    auth.authenticate.assert_called_once_with({"Authorization": "test"}, "Worker.Invoke")
    assert value["execution_allowed"] is False and value["status"] == "paused"
    runner.tick.assert_not_called()


def test_timer_is_disabled_by_default_and_uses_only_watch_factory(monkeypatch):
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "services" / "worker" / "function_app.py"
    spec = importlib.util.spec_from_file_location("watch_test_host", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    watch, paid, legacy = Mock(), Mock(), Mock()
    monkeypatch.setattr(module, "create_worker_watch", lambda: watch)
    monkeypatch.setattr(module, "create_worker_service", paid)
    monkeypatch.setattr(module, "create_worker_model_free_service", legacy)
    functions = {item.get_function_name(): item.get_user_function() for item in module.app.get_functions()}
    monkeypatch.delenv("ITOPS_WATCH_ENABLED", raising=False)
    functions["watch_observe"](SimpleNamespace(past_due=False))
    watch.tick.assert_not_called()
    monkeypatch.setenv("ITOPS_WATCH_ENABLED", "true")
    functions["watch_observe"](SimpleNamespace(past_due=False))
    watch.tick.assert_called_once()
    paid.assert_not_called()
    legacy.assert_not_called()


def test_watch_factory_uses_source_authority_without_incident_or_sql_startup(monkeypatch):
    import json
    from datetime import datetime, timezone
    from agentic_itops import hosting, service_runtime, watch
    from agentic_itops.consumer import sql_connect
    from agentic_itops.consumer.contracts import ProducerScope
    from agentic_itops.service_watch import create_worker_watch

    producer = ProducerScope(
        "/subscriptions/00000000-0000-0000-0000-000000000003/resourceGroups/test/"
        "providers/Microsoft.OperationalInsights/workspaces/test")
    authority = SimpleNamespace(scope=SimpleNamespace(producer=producer, surfaces=("midstream",)),
                                workspace_id=OTHER)
    parsed = Mock(return_value=authority)
    monkeypatch.setattr(service_runtime.RuntimeConfiguration, "parse", parsed)
    monkeypatch.setattr(service_runtime, "_document", lambda *args: {"source": "approved"})
    monkeypatch.setattr(service_runtime, "_identity", lambda *args, **kwargs: Mock())
    monkeypatch.setattr(service_runtime, "_evidence", lambda *args: Mock())
    monkeypatch.setattr(hosting, "verify_sql_native_runtime", lambda: {})
    connection = Mock(side_effect=AssertionError("startup may not query or migrate SQL"))
    monkeypatch.setattr(sql_connect, "managed_identity_sql_factory", lambda *args: connection)
    legacy, paid = Mock(), Mock()
    monkeypatch.setattr(service_runtime, "create_worker_model_free_service", legacy)
    monkeypatch.setattr(service_runtime, "create_worker_service", paid)
    environment = {
        "ITOPS_WATCH_ENABLED": "false",
        "ITOPS_WATCH_CONFIG_JSON": json.dumps({
            "watch_id": "midstream", "version": "1",
            "activated_at": datetime.now(timezone.utc).isoformat(),
        }),
        "ITOPS_SQL_SERVER": "test.database.windows.net", "ITOPS_SQL_DATABASE": "test",
        "AZURE_CLIENT_ID": OID, "ENTRA_TENANT_ID": OTHER,
        "ENTRA_AUDIENCE": "api://00000000-0000-0000-0000-000000000003",
        "ITOPS_SERVICE_CALLERS_JSON": json.dumps([{
            "oid": OID, "client_id": OTHER, "roles": ["Worker.Invoke"],
        }]),
    }
    service = create_worker_watch(environment)
    assert isinstance(service.runner, watch.WatchRunner)
    assert service.config.producer == producer and not service.config.enabled
    parsed.assert_called_once_with({"source": "approved"}, allow_expired=True)
    connection.assert_not_called()
    legacy.assert_not_called()
    paid.assert_not_called()
    environment["ITOPS_WATCH_CONFIG_JSON"] = json.dumps({
        "watch_id": "midstream", "version": "1", "activated_at": "2026-01-01T00:00:00Z",
        "workspace_id": OID,
    })
    with pytest.raises(ContractError):
        create_worker_watch(environment)
