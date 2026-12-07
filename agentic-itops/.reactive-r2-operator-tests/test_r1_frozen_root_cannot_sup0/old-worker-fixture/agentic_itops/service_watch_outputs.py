"""Scoped read-only case APIs. No model gateway, human mutation or sender route."""
import logging
import os

import httpx
from jsonschema import Draft202012Validator

from .consumer.contracts import ContractError, canonical, strict_json
from .hosting import _required
from .service_auth import ServiceAuthenticator
from .service_watch import flag
from .service_watch_analysis import (
    HASH, RUN, RemoteWatchAnalysis, WorkerAnalysisService, _schema, register_analysis_routes,
)

LOGGER = logging.getLogger(__name__)
VERSION = "watch-output-views-v1"
LIMIT = {"type": "integer", "minimum": 1, "maximum": 20}
REQUEST_SCHEMAS = {
    "status": _schema({}),
    "cases": _schema({"run_id": RUN, "after": HASH, "limit": LIMIT}),
    "read_case": _schema({"case_id": HASH, "limit": LIMIT, "assessment_after": HASH}, ("case_id",)),
    "notification_previews": _schema({"case_id": HASH, "after": HASH, "limit": LIMIT}),
}
VALIDATORS = {key: Draft202012Validator(value) for key, value in REQUEST_SCHEMAS.items()}


def validate_request(operation, body):
    if (operation not in VALIDATORS or type(body) is not dict or len(canonical(body)) > 4096
            or not VALIDATORS[operation].is_valid(body)):
        raise ContractError("invalid_watch_outputs_request")
    return body


class WorkerWatchOutputsService(WorkerAnalysisService):
    version = VERSION
    version_field = "output_service_version"
    validate = staticmethod(validate_request)
    error_prefix = "watch_outputs"

    def tick(self):
        self.build_probe()
        result = self.backend.tick()
        LOGGER.info("watch_outputs_tick status=%s", result.get("status"))
        return result


class RemoteWatchOutputs(RemoteWatchAnalysis):
    version = VERSION
    version_field = "output_service_version"
    validate = staticmethod(validate_request)
    worker_path = "/api/watch/outputs/"
    error_prefix = "watch_outputs"


def configure_review_watch_outputs(app, environment):
    if not flag(environment, "ITOPS_WATCH_OUTPUTS_UI_ENABLED"):
        return
    if not app.config.get("WATCH_UI_ENABLED"):
        raise ContractError("output view requires the authorized watch page")
    from .service_runtime import _identity
    from .watch_scopes import PUMP, configured_watch_ids

    credential = _identity(environment, read_timeout=30)
    remotes = {watch_id: RemoteWatchOutputs(
        _required(environment, "ITOPS_WORKER_ORIGIN"), _required(environment, "ITOPS_WORKER_TOKEN_SCOPE"),
        credential, httpx.Client(transport=httpx.HTTPTransport(retries=0)), watch_id=watch_id)
        for watch_id in configured_watch_ids(environment)}
    viewers = strict_json(_required(environment, "ITOPS_WATCH_VIEWERS_JSON"))
    register_analysis_routes(
        app, remotes[PUMP], viewers, validate=validate_request,
        prefix="/api/watch/outputs", endpoint_prefix="watch_outputs", ui_flag="WATCH_OUTPUTS_UI_ENABLED",
        scoped_remotes={key: value for key, value in remotes.items() if key != PUMP})


def create_worker_watch_outputs(environment=None, *, root=None, watch_id=None):
    from .watch_outputs.runtime import create_backend
    from .watch_scopes import select_environment
    environment = os.environ if environment is None else environment
    selected, _ = select_environment(environment, watch_id, capability="agent")
    auth = ServiceAuthenticator(
        _required(environment, "ENTRA_TENANT_ID"), _required(environment, "ENTRA_AUDIENCE"),
        strict_json(_required(environment, "ITOPS_SERVICE_CALLERS_JSON")))
    return WorkerWatchOutputsService(
        auth, create_backend(environment, root=root, watch_id=selected), watch_id=selected)
