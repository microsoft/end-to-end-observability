"""Authenticated read-only reactive investigations, independent of paid execution."""
import os
from threading import Lock
from types import SimpleNamespace

import httpx
from jsonschema import Draft202012Validator

from .consumer.contracts import ContractError, strict_json, canonical
from .hosting import _required
from .review.contracts import ReviewError
from .service_auth import ServiceAuthenticator
from .service_watch import flag
from .service_watch_analysis import (
    HASH, RemoteWatchAnalysis, WorkerAnalysisService, _schema, register_analysis_routes,
)

VERSION = "watch-reactive-views-v1"
LIMIT = {"type": "integer", "minimum": 1, "maximum": 20}
REQUEST_SCHEMAS = {
    "status": _schema({}),
    "investigations": _schema({"case_id": HASH, "after": HASH, "limit": LIMIT}),
    "read_investigation": _schema(
        {"investigation_id": HASH, "after": HASH, "limit": LIMIT}, ("investigation_id",)),
}
VALIDATORS = {key: Draft202012Validator(value) for key, value in REQUEST_SCHEMAS.items()}


def validate_request(operation, body):
    if (operation not in VALIDATORS or type(body) is not dict or len(canonical(body)) > 4096
            or not VALIDATORS[operation].is_valid(body)):
        raise ContractError("invalid_watch_reactive_request")
    return body


class _LazyBackend:
    def __init__(self, factory, watch_id):
        self.config = SimpleNamespace(watch_id=watch_id)
        self.factory, self.backend, self.lock = factory, None, Lock()

    def _get(self):
        with self.lock:
            if self.backend is None:
                backend = self.factory()
                if backend.config.watch_id != self.config.watch_id:
                    raise ContractError("watch_backend_scope_differs")
                self.backend = backend
            return self.backend

    def invoke(self, operation, body):
        data = self._get().invoke(operation, body)
        if type(data) is not dict or data.get("watch_id") != self.config.watch_id:
            raise ReviewError("invalid_watch_reactive_result_scope", 502)
        return data

    def tick(self, *, stages=(), model_free=None):
        return self._get().tick(stages=stages, model_free=model_free)


class WorkerWatchReactiveService(WorkerAnalysisService):
    version = VERSION
    version_field = "reactive_service_version"
    validate = staticmethod(validate_request)
    error_prefix = "watch_reactive"

    def tick(self, *, stages=(), model_free=None):
        self.build_probe()
        return self.backend.tick(stages=stages, model_free=model_free)

    def invoke(self, headers, operation, body):
        document = super().invoke(headers, operation, body)
        if self.watch_id is None or document["data"].get("watch_id") != self.watch_id:
            raise ReviewError("invalid_watch_reactive_result_scope", 502)
        return document


class RemoteWatchReactive(RemoteWatchAnalysis):
    version = VERSION
    version_field = "reactive_service_version"
    validate = staticmethod(validate_request)
    worker_path = "/api/watch/reactive/"
    error_prefix = "watch_reactive"

    def invoke(self, operation, body):
        document = super().invoke(operation, body)
        if (document.get("watch_id") != self.watch_id
                or document["data"].get("watch_id") != self.watch_id):
            raise ReviewError("invalid_watch_reactive_response", 502)
        return document


def configure_review_watch_reactive(app, environment):
    if not flag(environment, "ITOPS_WATCH_REACTIVE_UI_ENABLED"):
        return
    if not app.config.get("WATCH_UI_ENABLED"):
        raise ContractError("reactive investigations require the authorized watch page")
    from .service_runtime import _identity
    from .watch_scopes import PUMP, configured_watch_ids

    credential = _identity(environment, read_timeout=30)
    remotes = {watch_id: RemoteWatchReactive(
        _required(environment, "ITOPS_WORKER_ORIGIN"), _required(environment, "ITOPS_WORKER_TOKEN_SCOPE"),
        credential, httpx.Client(transport=httpx.HTTPTransport(retries=0)), watch_id=watch_id)
        for watch_id in configured_watch_ids(environment)}
    register_analysis_routes(
        app, remotes[PUMP], strict_json(_required(environment, "ITOPS_WATCH_VIEWERS_JSON")),
        validate=validate_request, prefix="/api/watch/reactive", endpoint_prefix="watch_reactive",
        ui_flag="WATCH_REACTIVE_UI_ENABLED",
        scoped_remotes={key: value for key, value in remotes.items() if key != PUMP})


def create_worker_watch_reactive(environment=None, *, root=None, watch_id=None):
    from .watch_scopes import select_environment

    environment = dict(os.environ if environment is None else environment)
    selected, _ = select_environment(environment, watch_id, capability="agent")
    auth = ServiceAuthenticator(
        _required(environment, "ENTRA_TENANT_ID"), _required(environment, "ENTRA_AUDIENCE"),
        strict_json(_required(environment, "ITOPS_SERVICE_CALLERS_JSON")))

    def backend():
        from .watch_reactive.runtime import create_backend
        return create_backend(environment, root=root, watch_id=selected)

    return WorkerWatchReactiveService(auth, _LazyBackend(backend, selected), watch_id=selected)
