from copy import deepcopy
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qsl

import httpx
import pytest

from agentic_itops.consumer.contracts import ContractError, digest
from agentic_itops.review import Principal, SQLiteReviewRepository, create_app
from agentic_itops.review.contracts import ReviewError
from agentic_itops.service_backends import OVERLAY
from agentic_itops.service_watch_analysis import MAX_RESPONSE_BYTES, register_analysis_routes
from agentic_itops.service_watch_reactive import (
    VERSION, RemoteWatchReactive, WorkerWatchReactiveService, _LazyBackend,
    configure_review_watch_reactive, create_worker_watch_reactive, validate_request,
)
from agentic_itops.watch_scopes import COMPRESSOR, PUMP, enabled_watch
from tests.test_watch_analysis_gateway import BUILD, OID, OTHER


def envelope(watch=PUMP, operation="status", body=None):
    return {**OVERLAY, "watch_id": watch, "reactive_service_version": VERSION,
            "operation": operation, "request_sha256": digest(body or {}),
            "worker_build": deepcopy(BUILD), "data": {"watch_id": watch, "status": "disabled"}}


@pytest.mark.parametrize("operation,body", [
    ("trigger", {}), ("execute", {}), ("retry", {}), ("tick", {}), ("reconcile", {}),
    ("accept", {}), ("status", {"enabled": True}), ("status", {"execution_enabled": True}),
    ("investigations", {"limit": True}), ("investigations", {"limit": 21}),
    ("investigations", {"after": "bad"}), ("investigations", {"case_id": "A" * 64}),
    ("read_investigation", {}), ("read_investigation", {"investigation_id": "a" * 64, "limit": 0}),
    ("read_investigation", {"investigation_id": "a" * 64, "watch_id": PUMP}), ("status", []),
])
def test_request_is_closed_read_only_and_bounded(operation, body):
    with pytest.raises(ContractError):
        validate_request(operation, body)


@pytest.mark.parametrize("operation,body", [
    ("status", {}), ("investigations", {}),
    ("investigations", {"case_id": "a" * 64, "after": "b" * 64, "limit": 20}),
    ("read_investigation", {"investigation_id": "c" * 64, "after": "d" * 64, "limit": 1}),
])
def test_valid_bounded_requests(operation, body):
    assert validate_request(operation, body) == body


def test_factory_is_lazy_and_unauthorized_reads_cannot_initialize_backend(monkeypatch):
    auth = Mock()
    auth.authenticate.side_effect = ReviewError("denied", 403)
    monkeypatch.setattr("agentic_itops.service_watch_reactive.ServiceAuthenticator", lambda *args: auth)
    service = create_worker_watch_reactive({
        "ENTRA_TENANT_ID": OID, "ENTRA_AUDIENCE": OTHER, "ITOPS_SERVICE_CALLERS_JSON": "{}",
        "ITOPS_WATCH_AGENT_CONFIG_JSON": "{}"})
    factory = Mock(side_effect=AssertionError("must not construct backend"))
    service.backend.factory = factory
    service.build_probe = Mock()
    with pytest.raises(ReviewError):
        service.invoke({}, "status", {})
    factory.assert_not_called()
    service.build_probe.assert_not_called()
    assert service.backend.backend is None


def test_invalid_authorized_request_also_leaves_backend_unconstructed():
    factory = Mock()
    service = WorkerWatchReactiveService(Mock(), _LazyBackend(factory, PUMP),
                                        watch_id=PUMP, build_probe=lambda: BUILD)
    with pytest.raises(ContractError):
        service.invoke({}, "execute", {})
    factory.assert_not_called()


def test_lazy_read_requires_role_and_never_ticks_or_initializes_twice():
    backend, auth = Mock(), Mock()
    backend.config.watch_id = COMPRESSOR
    backend.invoke.return_value = {"watch_id": COMPRESSOR, "status": "disabled"}
    factory = Mock(return_value=backend)
    service = WorkerWatchReactiveService(auth, _LazyBackend(factory, COMPRESSOR),
                                        watch_id=COMPRESSOR, build_probe=lambda: BUILD)
    for _ in range(2):
        assert service.invoke({}, "status", {})["reactive_service_version"] == VERSION
    auth.authenticate.assert_called_with({}, "Worker.Invoke")
    factory.assert_called_once_with()
    backend.tick.assert_not_called()


@pytest.mark.parametrize("data,code", [
    ({"watch_id": PUMP, "large": "x" * MAX_RESPONSE_BYTES}, 413),
    ({"status": "disabled"}, 502),
])
def test_worker_response_ceilings_and_exact_scope(data, code):
    backend = Mock()
    backend.config.watch_id = PUMP
    backend.invoke.return_value = data
    service = WorkerWatchReactiveService(Mock(), backend, watch_id=PUMP, build_probe=lambda: BUILD)
    with pytest.raises(ReviewError) as error:
        service.invoke({}, "status", {})
    assert error.value.status == code


@pytest.mark.parametrize("change", [
    lambda value: value.pop("watch_id"),
    lambda value: value["data"].pop("watch_id"),
    lambda value: value.update(watch_id=COMPRESSOR),
    lambda value: value.update(request_sha256="b" * 64),
    lambda value: value.update(operation="execute"),
    lambda value: value.update(execution_allowed=True),
    lambda value: value.update(reactive_service_version="other"),
])
def test_remote_rejects_unbound_or_unsafe_envelopes(change):
    document = envelope()
    change(document)
    credential = Mock()
    credential.get_token.return_value = SimpleNamespace(token="offline")
    remote = RemoteWatchReactive(
        "https://worker.example", f"api://{OID}/.default", credential,
        httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=document))),
        watch_id=PUMP)
    with pytest.raises(ReviewError, match="invalid_watch_reactive_response"):
        remote.invoke("status", {})


def test_remote_enforces_stream_ceiling_without_retries():
    credential = Mock()
    credential.get_token.return_value = SimpleNamespace(token="offline")
    calls = []

    def transport(request):
        calls.append(request)
        return httpx.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 1))

    remote = RemoteWatchReactive(
        "https://worker.example", f"api://{OID}/.default", credential,
        httpx.Client(transport=httpx.MockTransport(transport)), watch_id=COMPRESSOR)
    with pytest.raises(ReviewError, match="watch_reactive_response_too_large"):
        remote.invoke("status", {})
    assert len(calls) == 1
    assert calls[0].method == "POST"
    assert str(calls[0].url).endswith("/api/watch/reactive/status?watch_id=" + COMPRESSOR)


def test_enabled_ui_requires_authorized_watch_page_before_identity_construction(monkeypatch):
    identity = Mock(side_effect=AssertionError("identity must remain lazy"))
    monkeypatch.setattr("agentic_itops.service_runtime._identity", identity)
    with pytest.raises(ContractError, match="authorized watch page"):
        configure_review_watch_reactive(SimpleNamespace(config={}), {"ITOPS_WATCH_REACTIVE_UI_ENABLED": "true"})
    identity.assert_not_called()


@pytest.fixture
def portal():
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
        app, remotes[PUMP], [OID], validate=validate_request, prefix="/api/watch/reactive",
        endpoint_prefix="watch_reactive", ui_flag="WATCH_REACTIVE_UI_ENABLED",
        build_probe=lambda: {**BUILD, "service": "review"}, scoped_remotes={COMPRESSOR: remotes[COMPRESSOR]})
    yield app.test_client(), remotes
    repository.close()


@pytest.mark.parametrize("watch_id", [PUMP, COMPRESSOR])
def test_browser_reads_require_authorized_human_and_exact_scope(portal, watch_id):
    client, remotes = portal
    path = "/api/watch/reactive/status?watch_id=" + watch_id
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Test-Identity": OTHER}).status_code == 403
    response = client.get(path, headers={"Test-Identity": OID})
    assert response.status_code == 200
    assert response.json["data"]["watch_id"] == watch_id
    assert response.headers["Cache-Control"] == "no-store"
    remotes[COMPRESSOR if watch_id == PUMP else PUMP].invoke.assert_not_called()
    assert client.post(path, headers={"Test-Identity": OID}).status_code == 405
    assert client.get("/api/watch/reactive/execute", headers={"Test-Identity": OID}).status_code == 422


@pytest.mark.parametrize("query", [
    "watch_id=unknown", f"watch_id={PUMP}&watch_id={COMPRESSOR}", "limit=1&limit=2",
    "case_id=" + "a" * 64 + "&case_id=" + "a" * 64, "limit=true", "limit=00021",
    "after=", "execution_enabled=true",
])
def test_duplicate_or_invalid_selectors_fail_before_remote(portal, query):
    client, remotes = portal
    assert client.get("/api/watch/reactive/investigations?" + query,
                      headers={"Test-Identity": OID}).status_code in (404, 422)
    assert all(not remote.invoke.called for remote in remotes.values())


def test_gateway_aggregate_ceiling(portal):
    client, remotes = portal
    remotes[PUMP].invoke.side_effect = None
    remotes[PUMP].invoke.return_value = {**envelope(), "extra": "x" * MAX_RESPONSE_BYTES}
    assert client.get("/api/watch/reactive/status", headers={"Test-Identity": OID}).status_code == 413


def test_ui_timer_and_paid_execution_flags_are_independent():
    app = Mock()
    configure_review_watch_reactive(app, {})
    assert app.mock_calls == []
    assert enabled_watch({}, "reactive") is None
    environment = {"ITOPS_WATCH_REACTIVE_ENABLED": "true",
                   "ITOPS_WATCH_REACTIVE_EXECUTION_ENABLED": "false",
                   "ITOPS_WATCH_COMPRESSOR_ANALYSIS_CONFIG_JSON": '{"configured":true}'}
    assert enabled_watch(environment, "reactive", previous=PUMP) == COMPRESSOR
    assert enabled_watch(environment, "reactive", previous=COMPRESSOR) == PUMP
    environment["ITOPS_WATCH_REACTIVE_ENABLED"] = "false"
    environment["ITOPS_WATCH_REACTIVE_UI_ENABLED"] = "true"
    assert enabled_watch(environment, "reactive") is None


def worker_host():
    path = Path(__file__).resolve().parents[1] / "services" / "worker" / "function_app.py"
    spec = importlib.util.spec_from_file_location("reactive_test_worker", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_budget_maintenance_timer_is_default_off_and_never_falls_through(monkeypatch, caplog):
    host = worker_host()
    amendment = Mock(return_value={"status": "verified", "original_rows": "x" * 25000})
    reactive = Mock()
    monkeypatch.setattr(host, "apply_pending_budget_amendment", amendment)
    monkeypatch.setattr(host, "watch_reactive_service", reactive)
    monkeypatch.setattr(host.os, "environ", {})
    timer = host.watch_investigate_reactive.build().get_user_function()
    timer(None)
    amendment.assert_not_called()
    host.os.environ["ITOPS_BUDGET_AMENDMENT_ENABLED"] = "true"
    with pytest.raises(ContractError, match="requires_host_invocation"):
        timer(None)
    amendment.assert_not_called()
    caplog.set_level("INFO")
    timer(None, SimpleNamespace(invocation_id=OID))
    amendment.assert_called_once()
    reactive.assert_not_called()
    import json
    parts = [json.loads(record.message.removeprefix("budget_amendment_receipt "))
             for record in caplog.records if record.message.startswith("budget_amendment_receipt ")]
    assert len(parts) == 3
    assert [part["part"] for part in parts] == [1, 2, 3]
    assert all(part["parts"] == 3 and part["invocation_id"] == OID for part in parts)
    assert json.loads("".join(part["content_json_chunk"] for part in parts)) == amendment.return_value
    amendment.side_effect = RuntimeError("maintenance failure")
    with pytest.raises(RuntimeError, match="maintenance failure"):
        timer(None, SimpleNamespace(invocation_id=OID))
    reactive.assert_not_called()


def test_timer_is_default_off_and_rotates_one_scope_per_tick(monkeypatch):
    from datetime import datetime, timedelta, timezone
    host = worker_host()
    at = [datetime(2026, 9, 22, 12, tzinfo=timezone.utc)]
    monkeypatch.setattr(host, "datetime", SimpleNamespace(now=lambda _: at[0]))
    service = Mock()
    monkeypatch.setattr(host, "watch_reactive_service", service)
    monkeypatch.setattr(host.os, "environ", {})
    timer = host.watch_investigate_reactive.build().get_user_function()
    timer(None)
    service.assert_not_called()
    host.os.environ.update(ITOPS_WATCH_REACTIVE_ENABLED="true",
                           ITOPS_WATCH_REACTIVE_EXECUTION_ENABLED="false",
                           ITOPS_WATCH_COMPRESSOR_ANALYSIS_CONFIG_JSON='{"configured":true}')
    host._previous_watch["reactive"] = COMPRESSOR
    service.return_value.build_probe.return_value = BUILD
    service.return_value.tick.return_value = {"status": "idle", "admitted": 0, "completed": 0}
    context = SimpleNamespace(invocation_id=OID)
    timer(None, context)
    service.assert_called_once_with(PUMP)
    assert service.return_value.tick.call_count == 1
    at[0] += timedelta(minutes=1)
    timer(None, context)
    assert service.call_count == 2
    service.assert_called_with(COMPRESSOR)
    assert service.return_value.tick.call_count == 2


@pytest.mark.parametrize("url,body,expected", [
    (f"?watch_id={PUMP}&watch_id={COMPRESSOR}", b"{}", 422),
    ("?watch_id=unknown", b"{}", 404),
    ("", b'{"limit":1,"limit":2}', 422),
    ("", b"x" * 4097, 422),
], ids=["duplicate-scope", "unknown-scope", "duplicate-body-key", "oversized-body"])
def test_worker_route_rejects_ambiguous_scope_or_body(monkeypatch, url, body, expected):
    import azure.functions as func

    host = worker_host()
    service = Mock()
    monkeypatch.setattr(host, "watch_reactive_service", service)
    req = func.HttpRequest("POST", "https://worker.example/api/watch/reactive/investigations" + url,
                           body=body, params=dict(parse_qsl(url.lstrip("?"))),
                           route_params={"operation": "investigations"})
    response = host.watch_reactive.build().get_user_function()(req)
    assert response.status_code == expected
    service.return_value.invoke.assert_not_called()
