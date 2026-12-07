"""Authenticated, bounded numerical watch tools; no incident or model execution."""
from __future__ import annotations

import logging
import os
from copy import deepcopy
from datetime import datetime, timezone
from typing import Protocol
from urllib.parse import urlsplit

import httpx
from flask import Flask, g, request
from jsonschema import Draft202012Validator

from .consumer.contracts import ContractError, canonical, digest, iso, strict_json
from .consumer.storage_contract import IntegrityConflict, LostLease
from .hosting import _required
from .release_identity import validate_running_build
from .review.contracts import ReviewError
from .service_auth import ServiceAuthenticator, request_document
from .service_backends import OVERLAY
from .service_log_bridge import MAX_RESPONSE_BYTES, RemoteLogBridge, _build
from .service_watch import flag

LOGGER = logging.getLogger(__name__)
VERSION = "watch-analytics-tools-v1"
HASH = {"type": "string", "pattern": "^[a-f0-9]{64}$"}
RUN = {"type": "string", "pattern": "^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$"}
METHODS = ("persistent_deviation", "trend", "signal_comparison", "recovery")


def _schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


REQUEST_SCHEMAS = {
    "status": _schema({}),
    "findings": _schema({"run_id": RUN}),
    "read_watch_evidence": _schema({
        "snapshot_id": HASH, "offset": {"type": "integer", "minimum": 0, "maximum": 1999},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
    }, ("snapshot_id",)),
    "profile_signals": _schema({"snapshot_id": HASH, "revision_id": HASH}, ("snapshot_id", "revision_id")),
    "run_analytical_check": _schema({
        "snapshot_id": HASH, "revision_id": HASH, "method": {"type": "string", "enum": list(METHODS)},
        "signal_key": HASH, "left_signal_key": HASH, "right_signal_key": HASH,
    }, ("snapshot_id", "revision_id", "method")),
    "read_finding_history": _schema({
        "run_id": RUN, "limit": {"type": "integer", "minimum": 1, "maximum": 20},
    }, ("run_id",)),
}
TOOL_OPERATIONS = frozenset(REQUEST_SCHEMAS) - {"status", "findings"}
VALIDATORS = {name: Draft202012Validator(schema) for name, schema in REQUEST_SCHEMAS.items()}


def tool_spec(gateway_origin):
    origin = urlsplit(gateway_origin)
    if (origin.scheme != "https" or not origin.hostname or origin.username or origin.password
            or origin.port or origin.path or origin.query or origin.fragment
            or gateway_origin != "https://" + origin.hostname):
        raise ContractError("exact analytical gateway HTTPS origin required")
    descriptions = {
        "read_watch_evidence": "Read a bounded page of neutral measurements from one immutable watch snapshot.",
        "profile_signals": "Recompute signal quality, cadence, coverage and reference readiness at an immutable revision.",
        "run_analytical_check": "Run a supported numerical method against an immutable snapshot, revision cutoff and pinned recipe. "
            "Results are reference changes, not verified equipment faults or physical causes.",
        "read_finding_history": "Read bounded findings/revisions for one approved Midstream run, including snapshot and revision IDs "
            "needed by the other tools. Obtain run IDs through the existing approved log catalog.",
    }
    paths = {}
    for operation in sorted(TOOL_OPERATIONS):
        paths["/agent-tools/watch/" + operation] = {"post": {
            "operationId": operation, "description": descriptions[operation],
            "requestBody": {"required": True, "content": {"application/json": {
                "schema": deepcopy(REQUEST_SCHEMAS[operation])}}},
            "responses": {
                "200": {"description": "Bounded, evidence-grounded numerical result with synthetic-use restrictions.",
                        "content": {"application/json": {"schema": {"type": "object",
                            "required": ["analysis_service_version", "operation", "request_sha256", "data",
                                         "worker_build", "gateway_build", "IsSynthetic", "OperationalUse", "execution_allowed"],
                            "properties": {
                                "analysis_service_version": {"type": "string", "enum": [VERSION]},
                                "operation": {"type": "string", "enum": [operation]},
                                "request_sha256": deepcopy(HASH), "data": {"type": "object"},
                                "worker_build": {"type": "object"}, "gateway_build": {"type": "object"},
                                "IsSynthetic": {"type": "boolean", "enum": [True]},
                                "OperationalUse": {"type": "string", "enum": ["prohibited"]},
                                "execution_allowed": {"type": "boolean", "enum": [False]},
                            }}}}},
                "401": {"description": "Managed identity authentication required."},
                "403": {"description": "Caller or watch scope not authorized."},
                "404": {"description": "Requested immutable snapshot or history is not available."},
                "409": {"description": "Evidence integrity or revision conflict; not a healthy result."},
                "413": {"description": "Narrow the evidence page or signal selection."},
                "422": {"description": "Unsupported or invalid analytical request."},
                "503": {"description": "Analysis dependency unavailable; never interpret as no anomaly."},
            },
        }}
    return {
        "openapi": "3.0.3", "info": {"title": "Read-only Midstream watch analytics", "version": "1.0.0"},
        "servers": [{"url": gateway_origin}], "paths": paths,
        "components": {"securitySchemes": {"entra": {
            "type": "http", "scheme": "bearer", "bearerFormat": "JWT"}}},
        "security": [{"entra": []}],
    }


def validate_request(operation, body):
    if operation not in VALIDATORS or type(body) is not dict:
        raise ContractError("unknown watch analytical operation")
    if len(canonical(body)) > 4096 or not VALIDATORS[operation].is_valid(body):
        raise ContractError("invalid watch analytical request")
    if operation == "run_analytical_check":
        if body["method"] == "signal_comparison":
            if ("signal_key" in body or ("left_signal_key" in body) != ("right_signal_key" in body)
                    or ("left_signal_key" in body and body["left_signal_key"] == body["right_signal_key"])):
                raise ContractError("comparison requires distinct paired signals or the approved pack pairs")
        elif "left_signal_key" in body or "right_signal_key" in body:
            raise ContractError("paired selectors are only valid for signal comparison")
    return body


class AnalysisBackend(Protocol):
    def invoke(self, operation: str, body: dict) -> dict: ...
    def tick(self) -> dict: ...


class WorkerAnalysisService:
    version = VERSION
    version_field = "analysis_service_version"
    validate = staticmethod(validate_request)
    error_prefix = "watch_analysis"

    def __init__(self, auth, backend: AnalysisBackend, *, build_probe=None, watch_id=None):
        self.auth, self.backend = auth, backend
        self.build_probe = build_probe or (lambda: _build("worker"))
        self.watch_id = watch_id
        if watch_id is not None and backend.config.watch_id != watch_id:
            raise ContractError("watch_backend_scope_differs")

    def invoke(self, headers, operation, body):
        actor = self.auth.authenticate(headers, "Worker.Invoke")
        self.validate(operation, body)
        build = self.build_probe()
        try:
            data = self.backend.invoke(operation, body)
        except (ContractError, ReviewError, IntegrityConflict, LostLease, KeyError):
            raise
        except Exception as exc:
            LOGGER.error("%s_read_failed operation=%s type=%s", self.error_prefix, operation, type(exc).__name__)
            raise ReviewError(self.error_prefix + "_unavailable", 503) from exc
        if type(data) is not dict:
            LOGGER.error("%s_invalid_backend_result operation=%s", self.error_prefix, operation)
            raise ReviewError("invalid_" + self.error_prefix + "_result", 502)
        document = {
            self.version_field: self.version, "operation": operation,
            "request_sha256": digest(body), "data": data, "worker_build": build, **OVERLAY,
            "server_time": iso(datetime.now(timezone.utc)),
        }
        if self.watch_id is not None:
            document["watch_id"] = self.watch_id
            from .watch_scopes import validate_response_scope
            validate_response_scope(document, self.watch_id)
        if len(canonical(document)) > MAX_RESPONSE_BYTES:
            raise ReviewError(self.error_prefix + "_response_too_large_narrow_request", 413)
        LOGGER.info("%s_read actor=%s operation=%s request_sha256=%s", self.error_prefix, actor, operation, digest(body))
        return document

    def tick(self):
        self.build_probe()
        try:
            result = self.backend.tick()
        except Exception as exc:
            LOGGER.error("%s_tick_failed type=%s", self.error_prefix, type(exc).__name__)
            raise
        LOGGER.info("watch_analysis_tick status=%s", result.get("status"))
        return result


class RemoteWatchAnalysis(RemoteLogBridge):
    version = VERSION
    version_field = "analysis_service_version"
    validate = staticmethod(validate_request)
    worker_path = "/api/watch/analysis/"
    error_prefix = "watch_analysis"

    def __init__(self, *args, watch_id=None, **kwargs):
        from .watch_scopes import parse_watch_id
        super().__init__(*args, **kwargs)
        self.watch_id = parse_watch_id(watch_id)

    def invoke(self, operation, body):
        from azure.core.exceptions import ClientAuthenticationError, ServiceRequestError, ServiceResponseError

        self.validate(operation, body)
        from .watch_scopes import PUMP, validate_response_scope
        suffix = "" if self.watch_id == PUMP else "?watch_id=" + self.watch_id
        content = bytearray()
        try:
            token = self.credential.get_token(self.token_scope).token
            with self.client.stream(
                "POST", self.origin + self.worker_path + operation + suffix,
                headers={"Authorization": "Bearer " + token}, json=body,
                timeout=90, follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    LOGGER.warning("%s_worker_failed operation=%s status=%s", self.error_prefix, operation, response.status_code)
                    status = response.status_code if response.status_code in (404, 409, 413, 422) else 503
                    raise ReviewError(self.error_prefix + "_request_failed", status)
                for chunk in response.iter_bytes():
                    if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise ReviewError(self.error_prefix + "_response_too_large", 502)
                    content.extend(chunk)
        except (ClientAuthenticationError, ServiceRequestError, ServiceResponseError, httpx.HTTPError) as exc:
            LOGGER.warning("%s_transport_failed type=%s", self.error_prefix, type(exc).__name__)
            raise ReviewError(self.error_prefix + "_unavailable", 503) from exc
        try:
            value = request_document(bytes(content), maximum=MAX_RESPONSE_BYTES)
            validate_response_scope(value, self.watch_id)
            if (value.get(self.version_field) != self.version or value.get("operation") != operation
                    or value.get("request_sha256") != digest(body) or type(value.get("data")) is not dict
                    or any(type(value.get(key)) is not type(expected) or value.get(key) != expected
                           for key, expected in OVERLAY.items())):
                raise ContractError("watch analysis response binding differs")
            build = validate_running_build(value.get("worker_build"))
            if build["state"] != "verified" or build["service"] != "worker":
                raise ContractError("unverified analytical worker")
        except (ContractError, ValueError, TypeError) as exc:
            LOGGER.warning("%s_contract_failed type=%s", self.error_prefix, type(exc).__name__)
            raise ReviewError("invalid_" + self.error_prefix + "_response", 502) from exc
        return value


def _remote(environment, credential, *, watch_id=None):
    return RemoteWatchAnalysis(
        _required(environment, "ITOPS_WORKER_ORIGIN"),
        _required(environment, "ITOPS_WORKER_TOKEN_SCOPE"), credential,
        httpx.Client(transport=httpx.HTTPTransport(retries=0)), watch_id=watch_id)


def register_analysis_routes(app, remote, allowed_viewers, *, build_probe=None,
                             validate=validate_request, prefix="/api/watch/analysis",
                             endpoint_prefix="watch_analysis", ui_flag="WATCH_ANALYSIS_UI_ENABLED",
                             scoped_remotes=None):
    from uuid import UUID

    if type(allowed_viewers) is not list or len(allowed_viewers) > 100:
        raise ContractError("explicit watch analytical viewers required")
    try:
        allowed = frozenset(str(UUID(value)) for value in allowed_viewers)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ContractError("invalid analytical viewer identity") from exc
    if len(allowed) != len(allowed_viewers) or str(UUID(int=0)) in allowed:
        raise ContractError("analytical viewers must be nonzero and unique")
    build_probe = build_probe or (lambda: _build("review"))
    from .watch_authz_audit import announce, authorize
    policy = announce(allowed, endpoint_prefix)

    def read(operation="status"):
        authorize(allowed, policy, endpoint_prefix)
        body = {}
        for key in request.args:
            if len(request.args.getlist(key)) != 1:
                raise ReviewError("duplicate_" + endpoint_prefix + "_parameter", 422)
            value = request.args[key]
            if key == "watch_id":
                continue
            if key in ("offset", "limit"):
                if not value.isascii() or not value.isdecimal():
                    raise ReviewError("invalid_" + endpoint_prefix + "_parameter", 422)
                value = int(value)
            body[key] = value
        try:
            from .watch_scopes import PUMP, query_watch_id, validate_response_scope
            selected = query_watch_id(request.args)
            selected_remote = remote if selected == PUMP else (scoped_remotes or {}).get(selected)
            if selected_remote is None:
                raise ReviewError("unconfigured_watch_capability", 404)
            validate(operation, body)
            document = {**selected_remote.invoke(operation, body), "gateway_build": build_probe()}
            try:
                validate_response_scope(document, selected)
            except ContractError as exc:
                raise ReviewError("invalid_watch_response_scope", 502) from exc
        except KeyError as exc:
            raise ReviewError("unknown_watch", 404) from exc
        except ContractError as exc:
            raise ReviewError("invalid_" + endpoint_prefix + "_request", 422) from exc
        if len(canonical(document)) > MAX_RESPONSE_BYTES:
            raise ReviewError(endpoint_prefix + "_response_too_large", 413)
        return app.response_class(canonical(document), mimetype="application/json")

    app.add_url_rule(prefix, endpoint_prefix + "_status", read, methods=["GET"])
    app.add_url_rule(prefix + "/<operation>", endpoint_prefix + "_read", read, methods=["GET"])
    app.config[ui_flag] = True


def configure_review_analysis(app, environment):
    if not flag(environment, "ITOPS_WATCH_ANALYSIS_UI_ENABLED"):
        return
    if not app.config.get("WATCH_UI_ENABLED"):
        raise ContractError("analytical view requires the authorized watch page")
    from .service_runtime import _identity

    from .watch_scopes import COMPRESSOR, configured_watch_ids
    credential = _identity(environment, read_timeout=30)
    scoped = {}
    if COMPRESSOR in configured_watch_ids(environment):
        scoped[COMPRESSOR] = _remote(environment, credential, watch_id=COMPRESSOR)
    register_analysis_routes(
        app, _remote(environment, credential),
        strict_json(_required(environment, "ITOPS_WATCH_VIEWERS_JSON")), scoped_remotes=scoped)


def create_analysis_gateway(auth, remote, *, build_probe=None):
    app = Flask("foundry-readonly-watch-analysis")
    app.config["MAX_CONTENT_LENGTH"] = 4096
    build_probe = build_probe or (lambda: _build("review"))

    @app.post("/<operation>")
    def read(operation):
        try:
            auth.authenticate(request.headers, "Logs.Read")
            if operation not in TOOL_OPERATIONS:
                raise ReviewError("unknown_watch_analytical_tool", 404)
            body = request_document(request.get_data(), maximum=4096)
            validate_request(operation, body)
            build = build_probe()
            document = {**remote.invoke(operation, body), "gateway_build": build}
            if len(canonical(document)) > MAX_RESPONSE_BYTES:
                raise ReviewError("watch_analysis_response_too_large", 413)
            return app.response_class(canonical(document), mimetype="application/json")
        except ReviewError as exc:
            return {**OVERLAY, "error": str(exc)}, exc.status
        except ContractError:
            return {**OVERLAY, "error": "invalid_watch_analytical_request"}, 422

    @app.after_request
    def protect(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    return app


def create_review_analysis_gateway(environment):
    if not flag(environment, "ITOPS_WATCH_ANALYSIS_TOOLS_ENABLED"):
        raise ContractError("disabled analytical gateway cannot be mounted")
    from .service_runtime import _identity

    auth = ServiceAuthenticator(
        _required(environment, "ENTRA_TENANT_ID"), _required(environment, "ITOPS_PROJECTION_AUDIENCE"),
        strict_json(_required(environment, "ITOPS_LOG_BRIDGE_CALLERS_JSON")))
    if any(roles != frozenset({"Logs.Read"}) for roles in auth.callers.values()):
        raise ContractError("analytical callers must have only the read-only log role")
    return create_analysis_gateway(auth, _remote(environment, _identity(environment, read_timeout=30)))


def create_worker_analysis(environment=None, *, root=None, watch_id=None):
    from .watch_analysis.runtime import create_backend

    environment = os.environ if environment is None else environment
    auth = ServiceAuthenticator(
        _required(environment, "ENTRA_TENANT_ID"), _required(environment, "ENTRA_AUDIENCE"),
        strict_json(_required(environment, "ITOPS_SERVICE_CALLERS_JSON")))
    from .watch_scopes import select_environment
    selected, _ = select_environment(environment, watch_id)
    backend = create_backend(environment, root=root, watch_id=selected)
    return WorkerAnalysisService(auth, backend, watch_id=selected)
