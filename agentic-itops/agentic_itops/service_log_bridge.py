"""Read-only Foundry gateway; Log Analytics remains behind the private worker."""
from __future__ import annotations

import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from flask import Flask, request

from .consumer.contracts import ContractError, canonical, digest, strict_json
from .consumer.logs import AzureLogsTransport, WindowTooLarge
from .hosting import _required
from .release_identity import running_build_diagnostic, validate_running_build
from .review.contracts import ReviewError
from .service_auth import ServiceAuthenticator, application_token_scope, request_document
from .service_backends import OVERLAY


VERSION = "log-to-agent-v1"
MAX_RESPONSE_BYTES = 128 * 1024
IDENTITY_READ_TIMEOUT = 30
OPERATIONS = frozenset({"catalog", "query"})
LOGGER = logging.getLogger(__name__)


def bridge_enabled(environment):
    value = environment.get("ITOPS_LOG_BRIDGE_ENABLED", "false")
    if value not in ("true", "false"):
        raise ContractError("log bridge enablement must be explicitly true or false")
    return value == "true"


def _build(service):
    value = validate_running_build(running_build_diagnostic(service=service))
    if value["state"] != "verified":
        raise ReviewError("log_bridge_build_not_verified", 503)
    return value


class WorkerLogBridgeService:
    def __init__(self, auth, bridge, *, build_probe=None):
        self.auth, self.bridge = auth, bridge
        self.build_probe = build_probe or (lambda: _build("worker"))

    def invoke(self, headers, operation, body):
        from azure.core.exceptions import ClientAuthenticationError, ServiceRequestError, ServiceResponseError

        actor = self.auth.authenticate(headers, "Worker.Invoke")
        if operation not in OPERATIONS:
            raise ContractError("unknown read-only log operation")
        build = self.build_probe()
        try:
            result = getattr(self.bridge, operation)(body)
        except (ClientAuthenticationError, ServiceRequestError, ServiceResponseError) as exc:
            LOGGER.warning("log_source_identity_failed error=%s", type(exc).__name__)
            raise ReviewError("log_source_identity_unavailable", 503) from exc
        document = {**result, **OVERLAY, "bridge_version": VERSION, "worker_build": build}
        if len(canonical(document)) > MAX_RESPONSE_BYTES:
            raise WindowTooLarge("log evidence exceeds the gateway response bound")
        LOGGER.info("log_bridge_read actor=%s operation=%s request_sha256=%s status=%s",
                    actor, operation, digest(body), document.get("status"))
        return document


class RemoteLogBridge:
    def __init__(self, origin, token_scope, credential, client):
        parsed = urlsplit(origin)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.port or parsed.path or parsed.query or parsed.fragment
                or origin != "https://" + parsed.hostname):
            raise ContractError("exact private worker HTTPS origin required")
        self.origin = origin
        self.token_scope = application_token_scope(token_scope)
        self.credential, self.client = credential, client

    def invoke(self, operation, body):
        from azure.core.exceptions import ClientAuthenticationError, ServiceRequestError, ServiceResponseError

        if operation not in OPERATIONS:
            raise ContractError("unknown read-only log operation")
        try:
            token = self.credential.get_token(self.token_scope).token
        except (ClientAuthenticationError, ServiceRequestError, ServiceResponseError) as exc:
            LOGGER.warning("private_log_bridge_identity_failed error=%s", type(exc).__name__)
            raise ReviewError("private_log_bridge_identity_unavailable", 503) from exc
        content = bytearray()
        try:
            with self.client.stream(
                "POST", self.origin + "/api/log-evidence/" + operation,
                headers={"Authorization": "Bearer " + token},
                json=body, timeout=90, follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    LOGGER.warning("private_log_bridge_failed status=%s operation=%s",
                                   response.status_code, operation)
                    if response.status_code == 422:
                        raise ReviewError("invalid_log_query", 422)
                    if response.status_code == 413:
                        raise ReviewError("log_query_too_large_narrow_window_or_entity", 413)
                    raise ReviewError("private_log_bridge_unavailable", 502)
                for chunk in response.iter_bytes():
                    if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise ReviewError("private_log_bridge_response_too_large", 502)
                    content.extend(chunk)
        except httpx.HTTPError as exc:
            LOGGER.warning("private_log_bridge_transport_failed error=%s", type(exc).__name__)
            raise ReviewError("private_log_bridge_unavailable", 502) from exc
        try:
            value = request_document(bytes(content), maximum=MAX_RESPONSE_BYTES)
            if (value.get("bridge_version") != VERSION
                    or value.get("schema_version") != (
                        "log-bridge-catalog-v1" if operation == "catalog" else "log-bridge-evidence-v1")
                    or value.get("status") not in ("observations_present", "no_data")
                    or any(value.get(key) != expected or type(value.get(key)) is not type(expected)
                           for key, expected in OVERLAY.items())):
                raise ContractError("worker log response safety contract differs")
            build = validate_running_build(value.get("worker_build"))
            if build["state"] != "verified" or build["service"] != "worker":
                raise ContractError("worker log response has no verified worker build")
        except (ContractError, ValueError) as exc:
            LOGGER.warning("private_log_bridge_contract_failed error=%s", type(exc).__name__)
            raise ReviewError("invalid_private_log_bridge_response", 502) from exc
        return value


def create_gateway_app(auth, remote, *, build_probe=None):
    app = Flask("foundry-readonly-log-bridge")
    app.config["MAX_CONTENT_LENGTH"] = 4096
    app.logger.setLevel(logging.INFO)
    build_probe = build_probe or (lambda: _build("review"))

    @app.post("/<operation>")
    def read_logs(operation):
        try:
            actor = auth.authenticate(request.headers, "Logs.Read")
            if operation not in OPERATIONS:
                raise ReviewError("unknown_log_operation", 404)
            build = build_probe()
            body = request_document(request.get_data(), maximum=4096)
            result = remote.invoke(operation, body)
            app.logger.info(
                "foundry_log_bridge actor=%s operation=%s request_sha256=%s status=%s worker_build=%s gateway_build=%s",
                actor, operation, digest(body), result.get("status"),
                result.get("worker_build", {}).get("content_sha256"), build.get("content_sha256"))
            content = canonical({**result, "gateway_build": build})
            if len(content) > MAX_RESPONSE_BYTES:
                raise ReviewError("log_evidence_too_large_narrow_window_or_entity", 413)
            return app.response_class(content, mimetype="application/json")
        except ReviewError as exc:
            return {"error": str(exc), "execution_allowed": False}, exc.status
        except ContractError:
            return {"error": "invalid_log_query", "execution_allowed": False}, 422

    @app.after_request
    def protect(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    return app


def create_worker_log_bridge(environment=None, *, root=None):
    from .log_bridge import LogBridge
    from .service_runtime import RuntimeConfiguration, _document, _identity

    environment = os.environ if environment is None else environment
    if not bridge_enabled(environment):
        raise ReviewError("log_bridge_disabled", 404)
    root = Path(root or Path.cwd())
    # This read-only path uses source access, not an expired model-run approval.
    configuration = RuntimeConfiguration.parse(
        _document(environment, "ITOPS_RUNTIME_CONFIG_PATH", root), allow_expired=True)
    auth = ServiceAuthenticator(
        _required(environment, "ENTRA_TENANT_ID"), _required(environment, "ENTRA_AUDIENCE"),
        strict_json(_required(environment, "ITOPS_SERVICE_CALLERS_JSON")))
    bridge = LogBridge(
        configuration.scope.producer, configuration.workspace_id, configuration.scope.surfaces,
        AzureLogsTransport(_identity(environment, read_timeout=IDENTITY_READ_TIMEOUT),
                           httpx.Client(transport=httpx.HTTPTransport(retries=0))))
    return WorkerLogBridgeService(auth, bridge)


def create_review_log_bridge(environment, credential):
    if not bridge_enabled(environment):
        raise ContractError("disabled log bridge cannot be mounted")
    auth = ServiceAuthenticator(
        _required(environment, "ENTRA_TENANT_ID"), _required(environment, "ITOPS_PROJECTION_AUDIENCE"),
        strict_json(_required(environment, "ITOPS_LOG_BRIDGE_CALLERS_JSON")))
    if any(roles != frozenset({"Logs.Read"}) for roles in auth.callers.values()):
        raise ContractError("Foundry bridge callers must have only the read-only log role")
    remote = RemoteLogBridge(
        _required(environment, "ITOPS_WORKER_ORIGIN"),
        _required(environment, "ITOPS_WORKER_TOKEN_SCOPE"), credential,
        httpx.Client(transport=httpx.HTTPTransport(retries=0)))
    return create_gateway_app(auth, remote)
