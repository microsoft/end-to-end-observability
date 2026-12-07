"""Observation-only watch hosting; never constructs an incident or model runtime."""
from __future__ import annotations

import logging
import os
from pathlib import Path
from uuid import UUID

import httpx
from flask import g, render_template

from .consumer.contracts import ContractError, canonical, strict_json
from .hosting import _required
from .review.contracts import ReviewError
from .service_backends import OVERLAY
from .service_log_bridge import MAX_RESPONSE_BYTES, RemoteLogBridge, _build

LOGGER = logging.getLogger(__name__)
VERSION = "continuous-watch-m1-v1"


def flag(environment, name):
    value = environment.get(name, "false")
    if value not in ("true", "false"):
        raise ContractError(f"{name} must be explicitly true or false")
    return value == "true"


class RemoteWatchStatus(RemoteLogBridge):
    def read(self):
        from azure.core.exceptions import ClientAuthenticationError, ServiceRequestError, ServiceResponseError
        try:
            token = self.credential.get_token(self.token_scope).token
            content = bytearray()
            with self.client.stream(
                "GET", self.origin + "/api/watch/status",
                headers={"Authorization": "Bearer " + token},
                timeout=60, follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    LOGGER.warning("watch_status_worker_failed status=%s", response.status_code)
                    raise ReviewError("watch_status_unavailable", 503)
                for chunk in response.iter_bytes():
                    if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise ReviewError("watch_status_response_too_large", 502)
                    content.extend(chunk)
        except (ClientAuthenticationError, ServiceRequestError, ServiceResponseError, httpx.HTTPError) as exc:
            LOGGER.warning("watch_status_dependency_failed type=%s", type(exc).__name__)
            raise ReviewError("watch_status_unavailable", 503) from exc
        from .release_identity import validate_running_build
        try:
            value = strict_json(bytes(content))
            if (not isinstance(value, dict) or value.get("watch_service_version") != VERSION
                    or value.get("schema_version") != "watch-status-v1"
                    or value.get("status") not in {
                        "paused", "waiting", "error", "delayed", "running", "catching_up", "observing"}
                    or not isinstance(value.get("runs"), list)
                    or type(value.get("enabled")) is not bool
                    or any(type(value.get(key)) is not type(expected) or value.get(key) != expected
                           for key, expected in OVERLAY.items())):
                raise ContractError("invalid watch status envelope")
            build = validate_running_build(value.get("worker_build"))
            if build["state"] != "verified" or build["service"] != "worker":
                raise ContractError("unverified watch worker")
        except (ContractError, ValueError, TypeError) as exc:
            LOGGER.warning("watch_status_contract_failed type=%s", type(exc).__name__)
            raise ReviewError("invalid_watch_status_response", 502) from exc
        return value


def register_watch_routes(app, remote, viewers, *, build_probe=None):
    if not isinstance(viewers, list) or len(viewers) > 100:
        raise ContractError("explicit bounded watch viewer list required")
    try:
        allowed = frozenset(str(UUID(value)) for value in viewers)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ContractError("watch viewers must be explicit Entra object UUIDs") from exc
    if len(allowed) != len(viewers) or str(UUID(int=0)) in allowed:
        raise ContractError("watch viewer identities must be nonzero and unique")
    build_probe = build_probe or (lambda: _build("review"))
    from .watch_authz_audit import announce, authorize as audited
    policy = announce(allowed, "watch")

    def authorize():
        # The parent Flask app has already signature-verified Entra and review roles.
        audited(allowed, policy, "watch")

    def page():
        authorize()
        return render_template("watch.html", nonce=g.csp_nonce)

    def status():
        authorize()
        try:
            document = {**remote.read(), "gateway_build": build_probe()}
            return app.response_class(canonical(document), mimetype="application/json")
        except ReviewError:
            raise
        except Exception as exc:
            LOGGER.error("watch_status_failed type=%s", type(exc).__name__)
            raise ReviewError("watch_status_unavailable", 503) from exc

    app.add_url_rule("/watch", "watch_page", page, methods=["GET"])
    app.add_url_rule("/api/watch", "watch_status", status, methods=["GET"])
    app.config["WATCH_UI_ENABLED"] = True


def configure_review_watch(app, environment):
    if not flag(environment, "ITOPS_WATCH_UI_ENABLED"):
        return
    from .service_runtime import _identity
    remote = RemoteWatchStatus(
        _required(environment, "ITOPS_WORKER_ORIGIN"),
        _required(environment, "ITOPS_WORKER_TOKEN_SCOPE"),
        _identity(environment, read_timeout=30),
        httpx.Client(transport=httpx.HTTPTransport(retries=0)),
    )
    register_watch_routes(
        app, remote, strict_json(_required(environment, "ITOPS_WATCH_VIEWERS_JSON")))


class WorkerWatchService:
    def __init__(self, auth, runner, store, config, *, build_probe=None):
        self.auth, self.runner, self.store, self.config = auth, runner, store, config
        self.build_probe = build_probe or (lambda: _build("worker"))

    def read(self, headers):
        actor = self.auth.authenticate(headers, "Worker.Invoke")
        build = self.build_probe()
        try:
            value = self.store.status(self.config)
        except Exception as exc:
            LOGGER.error("watch_state_read_failed type=%s", type(exc).__name__)
            raise ReviewError("watch_state_unavailable", 503) from exc
        document = {**value, **OVERLAY, "watch_service_version": VERSION, "worker_build": build}
        if len(canonical(document)) > MAX_RESPONSE_BYTES:
            raise ReviewError("watch_status_response_too_large", 502)
        LOGGER.info("watch_status_read actor=%s watch=%s status=%s",
                    actor, self.config.watch_id, value["status"])
        return document

    def tick(self):
        self.build_probe()
        try:
            result = self.runner.tick()
        except Exception as exc:
            LOGGER.error("watch_tick_failed watch=%s type=%s", self.config.watch_id, type(exc).__name__)
            raise
        LOGGER.info("watch_tick watch=%s status=%s completed=%s",
                    self.config.watch_id, result["status"], result["completed"])
        return result


def load_watch_configuration(environment, *, root=None):
    from .service_runtime import RuntimeConfiguration, _document
    from .watch import WatchConfig

    enabled = flag(environment, "ITOPS_WATCH_ENABLED")
    raw = _required(environment, "ITOPS_WATCH_CONFIG_JSON")
    if len(raw.encode("utf-8")) > 8192:
        raise ContractError("watch configuration exceeds its bound")
    values = strict_json(raw)
    required = {"watch_id", "version", "activated_at"}
    optional = {
        "overlap_seconds", "max_slice_seconds", "max_batches_per_tick", "max_rows",
        "max_response_bytes", "lease_seconds", "retry_seconds", "max_retry_seconds",
        "reconciliation_seconds", "visibility_delay_seconds", "stale_seconds", "max_run_span_seconds",
    }
    if not isinstance(values, dict) or not required <= values.keys() or values.keys() - required - optional:
        raise ContractError("watch configuration fields differ from the approved contract")
    authority = RuntimeConfiguration.parse(
        _document(environment, "ITOPS_RUNTIME_CONFIG_PATH", Path(root or Path.cwd())), allow_expired=True)
    if "midstream" not in authority.scope.surfaces:
        raise ContractError("Midstream is outside the worker source authority")
    return WatchConfig(
        **values, producer=authority.scope.producer, workspace_id=authority.workspace_id, enabled=enabled)


def create_worker_watch(environment=None, *, root=None):
    from .consumer.logs import AzureLogsTransport
    from .consumer.sql_connect import managed_identity_sql_factory
    from .hosting import verify_sql_native_runtime
    from .service_auth import ServiceAuthenticator
    from .service_runtime import _evidence, _identity
    from .watch import SqlServerWatchStore, WatchRunner, WatchSource

    environment = os.environ if environment is None else environment
    config = load_watch_configuration(environment, root=root)
    verify_sql_native_runtime()
    factory = managed_identity_sql_factory(
        _required(environment, "ITOPS_SQL_SERVER"), _required(environment, "ITOPS_SQL_DATABASE"),
        _required(environment, "AZURE_CLIENT_ID"))
    store = SqlServerWatchStore(factory)
    credential = _identity(environment, read_timeout=30)
    source = WatchSource(config.producer, config.workspace_id, AzureLogsTransport(
        credential, httpx.Client(transport=httpx.HTTPTransport(retries=0))))
    auth = ServiceAuthenticator(
        _required(environment, "ENTRA_TENANT_ID"), _required(environment, "ENTRA_AUDIENCE"),
        strict_json(_required(environment, "ITOPS_SERVICE_CALLERS_JSON")))
    return WorkerWatchService(
        auth, WatchRunner(config, store, _evidence(environment, credential), source), store, config)
