from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from agentic_itops.consumer.contracts import ContractError, digest
from agentic_itops.review import Principal, SQLiteReviewRepository, create_app
from agentic_itops.review.contracts import ReviewError
from agentic_itops.service_backends import OVERLAY
from agentic_itops.service_watch_analysis import register_analysis_routes
from agentic_itops.service_watch_notifications import (
    VERSION, RemoteWatchNotifications, WorkerWatchNotificationsService,
    configure_review_watch_notifications, validate_request,
)
from agentic_itops.watch_scopes import COMPRESSOR, PUMP, enabled_watch
from tests.test_watch_analysis_gateway import BUILD, OID, OTHER


def envelope(watch, operation="status", body=None):
    return {**OVERLAY, "watch_id": watch, "notification_service_version": VERSION,
            "operation": operation, "request_sha256": digest(body or {}),
            "worker_build": deepcopy(BUILD), "data": {"watch_id": watch, "status": "disabled"}}


@pytest.mark.parametrize("operation,body", [
    ("send", {}), ("reconcile", {}), ("retry", {}), ("tick", {}),
    ("status", {"enabled": True}), ("status", {"destination": "unapproved"}),
    ("outbox", {"limit": True}), ("outbox", {"limit": 21}), ("outbox", {"after": "bad"}),
    ("read_delivery", {}), ("read_delivery", {"delivery_id": "a" * 64, "posted": True}),
    ("read_delivery", {"delivery_id": "a" * 64, "limit": 0}), ("status", []),
])
def test_reads_cannot_grant_delivery_or_reconcile(operation, body):
    with pytest.raises(ContractError):
        validate_request(operation, body)


def test_unauthorized_worker_read_cannot_initialize_delivery():
    auth, backend, probe = Mock(), Mock(), Mock()
    auth.authenticate.side_effect = ReviewError("denied", 403)
    service = WorkerWatchNotificationsService(auth, backend, build_probe=probe)
    with pytest.raises(ReviewError):
        service.invoke({}, "status", {})
    backend.invoke.assert_not_called()
    backend.tick.assert_not_called()
    probe.assert_not_called()


def test_worker_receipt_read_never_ticks_sender():
    auth, backend = Mock(), Mock()
    backend.config.watch_id = COMPRESSOR
    backend.invoke.return_value = {"watch_id": COMPRESSOR, "status": "disabled"}
    result = WorkerWatchNotificationsService(
        auth, backend, build_probe=lambda: BUILD, watch_id=COMPRESSOR).invoke({}, "status", {})
    auth.authenticate.assert_called_once_with({}, "Worker.Invoke")
    backend.tick.assert_not_called()
    assert result["notification_service_version"] == VERSION


def test_remote_rejects_foreign_scope():
    credential = Mock()
    credential.get_token.return_value = SimpleNamespace(token="offline")
    client = httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json=envelope(PUMP))))
    remote = RemoteWatchNotifications(
        "https://worker.example", f"api://{OID}/.default", credential, client, watch_id=COMPRESSOR)
    with pytest.raises(ReviewError, match="invalid_watch_notifications_response"):
        remote.invoke("status", {})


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
        app, remotes[PUMP], [OID], validate=validate_request, prefix="/api/watch/notifications",
        endpoint_prefix="watch_notifications", ui_flag="WATCH_NOTIFICATIONS_UI_ENABLED",
        build_probe=lambda: {**BUILD, "service": "review"}, scoped_remotes={COMPRESSOR: remotes[COMPRESSOR]})
    yield app.test_client(), remotes
    repository.close()


def test_human_reads_are_scoped_authorized_and_nonmutating(portal):
    client, remotes = portal
    path = "/api/watch/notifications?watch_id=" + COMPRESSOR
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Test-Identity": OTHER}).status_code == 403
    response = client.get(path, headers={"Test-Identity": OID})
    assert response.status_code == 200
    assert response.json["data"]["watch_id"] == COMPRESSOR
    assert response.headers["Cache-Control"] == "no-store"
    remotes[PUMP].invoke.assert_not_called()
    assert client.post(path, headers={"Test-Identity": OID}).status_code == 405
    assert client.get("/api/watch/notifications/send", headers={"Test-Identity": OID}).status_code == 422


@pytest.mark.parametrize("query", [
    "watch_id=unknown", f"watch_id={PUMP}&watch_id={COMPRESSOR}", "limit=1&limit=2", "destination=other",
])
def test_invalid_selectors_are_rejected_before_remote(portal, query):
    client, remotes = portal
    assert client.get("/api/watch/notifications?" + query,
                      headers={"Test-Identity": OID}).status_code in (404, 422)
    assert all(not remote.invoke.called for remote in remotes.values())


def test_visibility_default_off_is_independent_of_sender():
    app = Mock()
    configure_review_watch_notifications(app, {})
    assert app.mock_calls == []
    assert enabled_watch({}, "notifications") is None
    environment = {"ITOPS_WATCH_NOTIFICATIONS_ENABLED": "true",
                   "ITOPS_WATCH_NOTIFICATION_SEND_ENABLED": "false",
                   "ITOPS_WATCH_COMPRESSOR_ANALYSIS_CONFIG_JSON": '{"configured":true}'}
    assert enabled_watch(environment, "notifications", previous=PUMP) == COMPRESSOR
    assert enabled_watch(environment, "notifications", previous=COMPRESSOR) == PUMP
    environment["ITOPS_WATCH_NOTIFICATIONS_ENABLED"] = "false"
    environment["ITOPS_WATCH_NOTIFICATIONS_UI_ENABLED"] = "true"
    assert enabled_watch(environment, "notifications") is None
