"""Model-free backend. Disabled construction/reads require no database or network."""
from dataclasses import MISSING, fields, replace

from ..consumer.contracts import ContractError, strict_json
from ..hosting import _required, verify_sql_native_runtime
from ..release_identity import require_running_build
from ..service_watch import flag
from ..watch_outputs.runtime import load_configuration as output_configuration
from ..watch_outputs.contracts import SAFETY
from ..watch_scopes import COMPRESSOR, select_environment
from .config import NotificationAuthority, WatchNotificationsConfig, require
from .runner import WatchNotificationsRunner
from .store import SqlServerWatchNotificationsStore, _NotificationStore
from .teams import TeamsWorkflowsAdapter


def load_configuration(environment, *, root=None, watch_id=None):
    resolved, selected = select_environment(environment, watch_id, capability="agent")
    output = output_configuration(environment, root=root, watch_id=watch_id)
    enabled = flag(environment, "ITOPS_WATCH_NOTIFICATIONS_ENABLED")
    sender = flag(environment, "ITOPS_WATCH_NOTIFICATION_SEND_ENABLED")
    prefix = "ITOPS_WATCH_COMPRESSOR_NOTIFICATIONS" if resolved == COMPRESSOR else "ITOPS_WATCH_NOTIFICATIONS"
    raw = selected.get(prefix + "_CONFIG_JSON", "{}")
    require(type(raw) is str and len(raw.encode("utf-8")) <= 8192, "configuration_too_large")
    value = strict_json(raw)
    allowed = {"authority", "max_attempts", "cooldown_seconds", "freshness_seconds",
               "lease_seconds", "retry_seconds", "max_per_tick", "reconciliation_authority_sha256"}
    require(type(value) is dict and not value.keys() - allowed, "configuration_fields_invalid")
    value = dict(value)
    authority = value.pop("authority", None)
    if authority is not None:
        declared = {field.name for field in fields(NotificationAuthority)}
        required = {field.name for field in fields(NotificationAuthority) if field.default is MISSING}
        require(type(authority) is dict and not authority.keys() - declared and required <= authority.keys(),
                "authority_fields_invalid")
        authority = NotificationAuthority(**authority)
    return WatchNotificationsConfig(
        output, enabled=enabled, sender_enabled=sender, authority=authority,
        endpoint=selected.get(prefix + "_WORKFLOW_URL") or None,
        running_build_sha256=environment.get("ITOPS_WATCH_NOTIFICATIONS_BUILD_SHA256"),
        **value)


class WatchNotificationsBackend:
    def __init__(self, config, store=None, runner=None):
        self.config, self.store = config, store
        self.runner = runner or WatchNotificationsRunner(config, store, None)

    def tick(self):
        return {**self.runner.tick(), **SAFETY}

    def invoke(self, operation, body):
        from ..service_watch_analysis import MAX_RESPONSE_BYTES
        from ..service_watch_notifications import validate_request
        validate_request(operation, body)
        config = replace(self.config, max_response_bytes=min(
            self.config.max_response_bytes, MAX_RESPONSE_BYTES - 4096))
        if operation == "status":
            return self.store.status(config) if self.store else _NotificationStore.unavailable(config)
        if self.store is None:
            if operation == "outbox":
                return {"watch_id": config.watch_id, "outbox": [], "next": None, "truncated": False,
                        "status": "disabled", **SAFETY}
            raise KeyError("unknown_watch_notification_delivery")
        if operation == "outbox":
            return self.store.list_outbox(config, body.get("case_id"),
                                          after=body.get("after"), limit=body.get("limit", 10))
        if operation == "read_delivery":
            return self.store.read_delivery(config, body["delivery_id"],
                                            after=body.get("after"), limit=body.get("limit", 10))
        raise ContractError("watch_notifications_operation_invalid")


def create_backend(environment, *, root=None, watch_id=None):
    config = load_configuration(environment, root=root, watch_id=watch_id)
    if not config.enabled:
        return WatchNotificationsBackend(config)
    from ..consumer.sql_connect import managed_identity_sql_factory
    verify_sql_native_runtime()
    connections = managed_identity_sql_factory(
        _required(environment, "ITOPS_SQL_SERVER"), _required(environment, "ITOPS_SQL_DATABASE"),
        _required(environment, "AZURE_CLIENT_ID"))
    store = SqlServerWatchNotificationsStore(connections)
    runner = WatchNotificationsRunner(
        config, store, TeamsWorkflowsAdapter(),
        configuration=lambda: load_configuration(environment, root=root, watch_id=watch_id),
        build_guard=lambda active: require_running_build(
            active.authority.build_sha256, service="worker", root=root))
    return WatchNotificationsBackend(config, store, runner)
