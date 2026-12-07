"""Scoped delivery receipts, separate from historical previews and human workflow."""
import logging
import os

import httpx
from jsonschema import Draft202012Validator

from .consumer.contracts import ContractError, canonical, strict_json
from .hosting import _required
from .service_auth import ServiceAuthenticator
from .service_watch import flag
from .service_watch_analysis import (
    HASH, RemoteWatchAnalysis, WorkerAnalysisService, _schema, register_analysis_routes,
)

LOGGER = logging.getLogger(__name__)
VERSION = "watch-notification-views-v1"
LIMIT = {"type": "integer", "minimum": 1, "maximum": 20}
REQUEST_SCHEMAS = {
    "status": _schema({}),
    "outbox": _schema({"case_id": HASH, "after": HASH, "limit": LIMIT}),
    "read_delivery": _schema({"delivery_id": HASH, "after": HASH, "limit": LIMIT}, ("delivery_id",)),
}
VALIDATORS = {key: Draft202012Validator(value) for key, value in REQUEST_SCHEMAS.items()}


def validate_request(operation, body):
    if (operation not in VALIDATORS or type(body) is not dict or len(canonical(body)) > 4096
            or not VALIDATORS[operation].is_valid(body)):
        raise ContractError("invalid_watch_notifications_request")
    return body


class WorkerWatchNotificationsService(WorkerAnalysisService):
    version = VERSION
    version_field = "notification_service_version"
    validate = staticmethod(validate_request)
    error_prefix = "watch_notifications"

    def tick(self):
        self.build_probe()
        result = self.backend.tick()
        LOGGER.info("watch_notifications_tick status=%s", result.get("status"))
        return result


class RemoteWatchNotifications(RemoteWatchAnalysis):
    version = VERSION
    version_field = "notification_service_version"
    validate = staticmethod(validate_request)
    worker_path = "/api/watch/notifications/"
    error_prefix = "watch_notifications"


def configure_review_watch_notifications(app, environment):
    if not flag(environment, "ITOPS_WATCH_NOTIFICATIONS_UI_ENABLED"):
        return
    if not app.config.get("WATCH_UI_ENABLED"):
        raise ContractError("notification receipts require the authorized watch page")
    from .service_runtime import _identity
    from .watch_scopes import PUMP, configured_watch_ids

    credential = _identity(environment, read_timeout=30)
    remotes = {watch_id: RemoteWatchNotifications(
        _required(environment, "ITOPS_WORKER_ORIGIN"), _required(environment, "ITOPS_WORKER_TOKEN_SCOPE"),
        credential, httpx.Client(transport=httpx.HTTPTransport(retries=0)), watch_id=watch_id)
        for watch_id in configured_watch_ids(environment)}
    register_analysis_routes(
        app, remotes[PUMP], strict_json(_required(environment, "ITOPS_WATCH_VIEWERS_JSON")),
        validate=validate_request, prefix="/api/watch/notifications", endpoint_prefix="watch_notifications",
        ui_flag="WATCH_NOTIFICATIONS_UI_ENABLED",
        scoped_remotes={key: value for key, value in remotes.items() if key != PUMP})


def create_worker_watch_notifications(environment=None, *, root=None, watch_id=None):
    from .watch_notifications.runtime import create_backend
    from .watch_scopes import select_environment

    environment = os.environ if environment is None else environment
    selected, _ = select_environment(environment, watch_id, capability="agent")
    auth = ServiceAuthenticator(
        _required(environment, "ENTRA_TENANT_ID"), _required(environment, "ENTRA_AUDIENCE"),
        strict_json(_required(environment, "ITOPS_SERVICE_CALLERS_JSON")))
    return WorkerWatchNotificationsService(
        auth, create_backend(environment, root=root, watch_id=selected), watch_id=selected)
