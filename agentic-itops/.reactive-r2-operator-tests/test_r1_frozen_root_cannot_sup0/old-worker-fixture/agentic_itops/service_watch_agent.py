"""Protected read-only assessment views; model execution has no public trigger."""
from __future__ import annotations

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

VERSION = "watch-agent-views-v1"
REQUEST_SCHEMAS = {
    "status": _schema({}),
    "assessments": _schema({"run_id": RUN, "limit": {"type": "integer", "minimum": 1, "maximum": 20}}),
    "assessment": _schema({"review_id": HASH}, ("review_id",)),
    "history": _schema({"run_id": RUN, "limit": {"type": "integer", "minimum": 1, "maximum": 20}}, ("run_id",)),
}
VALIDATORS = {name: Draft202012Validator(schema) for name, schema in REQUEST_SCHEMAS.items()}


def validate_request(operation, body):
    if (operation not in VALIDATORS or type(body) is not dict
            or len(canonical(body)) > 4096 or not VALIDATORS[operation].is_valid(body)):
        raise ContractError("invalid_watch_agent_request")
    return body


class WorkerWatchAgentService(WorkerAnalysisService):
    version = VERSION
    version_field = "agent_service_version"
    validate = staticmethod(validate_request)
    error_prefix = "watch_agent"


class RemoteWatchAgent(RemoteWatchAnalysis):
    version = VERSION
    version_field = "agent_service_version"
    validate = staticmethod(validate_request)
    worker_path = "/api/watch/agent/"
    error_prefix = "watch_agent"


def configure_review_watch_agent(app, environment):
    if not flag(environment, "ITOPS_WATCH_AGENT_UI_ENABLED"):
        return
    if not app.config.get("WATCH_UI_ENABLED"):
        raise ContractError("agent assessment view requires the authorized watch page")
    from .service_runtime import _identity
    from .watch_scopes import COMPRESSOR, configured_watch_ids

    credential = _identity(environment, read_timeout=30)
    remote = RemoteWatchAgent(
        _required(environment, "ITOPS_WORKER_ORIGIN"),
        _required(environment, "ITOPS_WORKER_TOKEN_SCOPE"),
        credential,
        httpx.Client(transport=httpx.HTTPTransport(retries=0)),
    )
    scoped = {}
    if (COMPRESSOR in configured_watch_ids(environment)
            and environment.get("ITOPS_WATCH_COMPRESSOR_AGENT_CONFIG_JSON")):
        scoped[COMPRESSOR] = RemoteWatchAgent(
            _required(environment, "ITOPS_WORKER_ORIGIN"),
            _required(environment, "ITOPS_WORKER_TOKEN_SCOPE"), credential,
            httpx.Client(transport=httpx.HTTPTransport(retries=0)), watch_id=COMPRESSOR)
    register_analysis_routes(
        app, remote, strict_json(_required(environment, "ITOPS_WATCH_VIEWERS_JSON")),
        validate=validate_request, prefix="/api/watch/agent",
        endpoint_prefix="watch_agent", ui_flag="WATCH_AGENT_UI_ENABLED",
        scoped_remotes=scoped,
    )


def create_worker_watch_agent(environment=None, *, root=None, watch_id=None):
    from .watch_agent.runtime import create_backend

    environment = os.environ if environment is None else environment
    auth = ServiceAuthenticator(
        _required(environment, "ENTRA_TENANT_ID"), _required(environment, "ENTRA_AUDIENCE"),
        strict_json(_required(environment, "ITOPS_SERVICE_CALLERS_JSON")),
    )
    from .watch_scopes import select_environment
    selected, _ = select_environment(environment, watch_id, capability="agent")
    backend = create_backend(environment, root=root, watch_id=selected)
    return WorkerWatchAgentService(auth, backend, watch_id=selected)
