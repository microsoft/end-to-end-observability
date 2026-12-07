"""Private, independently authorized, model-free reactive audit reads."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import os
import re
from uuid import UUID

from .consumer.contracts import ContractError, canonical, digest, strict_json
from .consumer.storage_contract import IntegrityConflict
from .hosting import _required
from .registration import project_endpoint
from .review.contracts import ReviewError
from .service_auth import ServiceAuthenticator
from .service_watch import flag
from .service_watch_analysis import _build, MAX_RESPONSE_BYTES
from .watch_outputs.contracts import SAFETY
from .watch_scopes import PUMP, COMPRESSOR
from .watch_reactive_audit import CHUNK_BYTES, MAX_EXPORT_BYTES

VERSION = "watch-reactive-audit-v1"
LOGGER = logging.getLogger(__name__)


def require(condition, reason):
    if not condition:
        raise ContractError("watch_reactive_audit_" + reason)


def instant(value):
    require(isinstance(value, str), "invalid_time")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(result.tzinfo is not None, "invalid_time")
    return result.astimezone(timezone.utc)


def is_hash(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


@dataclass(frozen=True)
class AuditPolicy:
    document: dict
    not_before: datetime
    expires_at: datetime
    sha256: str
    project_scope: str
    month: str

    @classmethod
    def parse(cls, raw, environment):
        require(len(raw.encode("utf-8")) <= 8192, "policy_too_large")
        value = strict_json(raw)
        require(type(value) is dict and set(value) == {
            "schema_version", "audit_id", "caller_object_ids", "watch_ids", "not_before", "expires_at",
            "build_sha256", "project_scope", "month"} and value["schema_version"] == VERSION, "invalid_policy")
        require(is_hash(value["audit_id"]) and is_hash(value["build_sha256"]), "invalid_policy_identity")
        for key in ("caller_object_ids", "watch_ids"):
            require(type(value[key]) is list and 1 <= len(value[key]) <= 4
                    and all(type(item) is str for item in value[key])
                    and len(set(value[key])) == len(value[key]), "invalid_policy_scope")
        require(set(value["watch_ids"]) <= {PUMP, COMPRESSOR}, "invalid_policy_scope")
        require(all(str(UUID(item)) == item and UUID(item).int != 0 for item in value["caller_object_ids"]),
                "invalid_caller")
        start, end = instant(value["not_before"]), instant(value["expires_at"])
        require(timedelta(0) < end - start <= timedelta(hours=1), "invalid_window")
        scope = digest(project_endpoint(_required(environment, "ITOPS_PROJECT_ENDPOINT")))
        require(value["project_scope"] == scope and isinstance(value["month"], str)
                and re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", value["month"]), "invalid_project_month")
        return cls(value, start, end, digest(value), scope, value["month"])


def validate_request(operation, body):
    require(operation in {"lineage", "ledger", "decisions"} and type(body) is dict
            and len(canonical(body)) <= 4096, "invalid_request")
    allowed = {"watch_id", "offset", "content_sha256"} | ({"investigation_id"} if operation == "lineage" else set())
    require(not set(body) - allowed and body.get("watch_id") in (PUMP, COMPRESSOR), "invalid_scope")
    if operation == "lineage":
        require(is_hash(body.get("investigation_id")), "invalid_investigation")
    offset = body.get("offset", 0)
    require(type(offset) is int and 0 <= offset < MAX_EXPORT_BYTES and offset % CHUNK_BYTES == 0,
            "invalid_offset")
    require(("content_sha256" not in body or is_hash(body["content_sha256"]))
            and (offset == 0 or "content_sha256" in body), "unbound_cursor")


class WorkerReactiveAudit:
    def __init__(self, auth, environment, *, backend_factory, build_probe=None, clock=None):
        self.auth, self.environment, self.backend_factory = auth, environment, backend_factory
        self.build_probe = build_probe or (lambda: _build("worker"))
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def invoke(self, headers, operation, body):
        actor = self.auth.authenticate(headers, "Worker.Invoke")
        if not flag(self.environment, "ITOPS_WATCH_REACTIVE_AUDIT_ENABLED"):
            raise ReviewError("watch_reactive_audit_disabled", 404)
        validate_request(operation, body)
        policy = AuditPolicy.parse(_required(self.environment, "ITOPS_WATCH_REACTIVE_AUDIT_CONFIG_JSON"),
                                   self.environment)
        if actor not in policy.document["caller_object_ids"] or body["watch_id"] not in policy.document["watch_ids"]:
            raise ReviewError("watch_reactive_audit_forbidden", 403)
        if not policy.not_before <= self.clock() < policy.expires_at:
            raise ReviewError("watch_reactive_audit_expired", 403)
        build = self.build_probe()
        if (build.get("state") != "verified" or build.get("service") != "worker"
                or build.get("content_sha256") != policy.document["build_sha256"]):
            raise ReviewError("watch_reactive_audit_build_differs", 403)
        try:
            data = self.backend_factory().read(operation, body, policy)
        except (ContractError, IntegrityConflict, ReviewError):
            raise
        except Exception as exc:
            LOGGER.error("watch_reactive_audit_read_failed type=%s", type(exc).__name__)
            raise ReviewError("watch_reactive_audit_unavailable", 503) from exc
        if not policy.not_before <= self.clock() < policy.expires_at:
            raise ReviewError("watch_reactive_audit_expired", 403)
        final_build = self.build_probe()
        if (not flag(self.environment, "ITOPS_WATCH_REACTIVE_AUDIT_ENABLED")
                or AuditPolicy.parse(_required(self.environment, "ITOPS_WATCH_REACTIVE_AUDIT_CONFIG_JSON"),
                                     self.environment).sha256 != policy.sha256
                or final_build.get("state") != "verified" or final_build.get("service") != "worker"
                or final_build.get("content_sha256") != policy.document["build_sha256"]):
            raise ReviewError("watch_reactive_audit_authority_changed", 403)
        document = {"audit_service_version": VERSION, "audit_id": policy.document["audit_id"],
                    "audit_policy_sha256": policy.sha256, "actor_object_id": actor, "operation": operation,
                    "watch_id": body["watch_id"], "request_sha256": digest(body), "worker_build": build,
                    "data": data, **SAFETY}
        if len(canonical(document)) > MAX_RESPONSE_BYTES:
            raise ReviewError("watch_reactive_audit_response_too_large", 413)
        LOGGER.info("watch_reactive_audit_read actor=%s operation=%s request_sha256=%s",
                    actor, operation, digest(body))
        return document


def create_worker_reactive_audit(environment=None):
    environment = os.environ if environment is None else environment
    auth = ServiceAuthenticator(_required(environment, "ENTRA_TENANT_ID"), _required(environment, "ENTRA_AUDIENCE"),
                                strict_json(_required(environment, "ITOPS_SERVICE_CALLERS_JSON")))

    def backend():
        from .consumer.sql_connect import managed_identity_sql_factory
        from .watch_reactive_audit import SqlReactiveAudit
        client, database = _required(environment, "AZURE_CLIENT_ID"), _required(environment, "ITOPS_SQL_DATABASE")
        return SqlReactiveAudit(managed_identity_sql_factory(_required(environment, "ITOPS_SQL_SERVER"),
                                                             database, client), client, database)

    return WorkerReactiveAudit(auth, environment, backend_factory=backend)
