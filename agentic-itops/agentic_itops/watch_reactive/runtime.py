"""Default-off factory; historical reads need neither model clients nor live approval."""
from dataclasses import fields, replace
from pathlib import Path

from jsonschema import Draft202012Validator

from ..consumer.contracts import ContractError, canonical, strict_json
from ..hosting import _required, verify_sql_native_runtime
from ..release_identity import require_running_build
from ..service_watch import flag
from ..watch_outputs.contracts import SAFETY
from ..watch_outputs.runtime import load_configuration as output_configuration
from ..watch_scopes import COMPRESSOR, select_environment
from .config import ReactiveAuthority, WatchReactiveConfig, require
from .runner import WatchReactiveRunner
from .store import SqlServerWatchReactiveStore

HASH = {"type": "string", "pattern": "^[a-f0-9]{64}$"}
PAGE = {"type": "integer", "minimum": 1, "maximum": 20}
REQUEST_SCHEMAS = {
    name: {"type": "object", "properties": properties, "additionalProperties": False,
           "required": required}
    for name, properties, required in (
        ("status", {}, []),
        ("investigations", {"case_id": HASH, "after": HASH, "limit": PAGE}, []),
        ("read_investigation", {"investigation_id": HASH, "after": HASH, "limit": PAGE},
         ["investigation_id"]),
    )
}


def validate_request(operation, body):
    require(operation in REQUEST_SCHEMAS and type(body) is dict
            and len(canonical(body)) <= 4096
            and Draft202012Validator(REQUEST_SCHEMAS[operation]).is_valid(body), "request_invalid")


def load_configuration(environment, *, root=None, watch_id=None):
    selected, _ = select_environment(environment, watch_id, capability="agent")
    output = output_configuration(environment, root=root, watch_id=watch_id)
    prefix = "ITOPS_WATCH_COMPRESSOR_REACTIVE" if selected == COMPRESSOR else "ITOPS_WATCH_REACTIVE"
    raw = environment.get(prefix + "_CONFIG_JSON", "{}")
    require(type(raw) is str and len(raw.encode("utf-8")) <= 8192, "configuration_too_large")
    value = strict_json(raw)
    allowed = {field.name for field in fields(WatchReactiveConfig)} - {
        "output_config", "enabled", "execution_enabled", "max_response_bytes"}
    require(type(value) is dict and not value.keys() - allowed, "configuration_fields_invalid")
    value = dict(value)
    configured = bool(value)
    authority = value.pop("authority", None)
    if authority is not None:
        require(type(authority) is dict and set(authority) == {
            field.name for field in fields(ReactiveAuthority)}, "authority_fields_invalid")
        authority = ReactiveAuthority(**authority)
    return WatchReactiveConfig(
        output, enabled=configured and flag(environment, "ITOPS_WATCH_REACTIVE_ENABLED"),
        execution_enabled=flag(environment, "ITOPS_WATCH_REACTIVE_EXECUTION_ENABLED"),
        authority=authority, **value)


class WatchReactiveBackend:
    def __init__(self, config, store=None, runner=None):
        self.config, self.store = config, store
        self.runner = runner or WatchReactiveRunner(config, store)

    def tick(self, *, stages=(), model_free=None):
        if stages or model_free is not None:
            return self.runner.coordinated_tick(stages, model_free)
        return self.runner.tick()

    def invoke(self, operation, body):
        from ..service_log_bridge import MAX_RESPONSE_BYTES
        validate_request(operation, body)
        config = replace(self.config, max_response_bytes=min(
            self.config.max_response_bytes, MAX_RESPONSE_BYTES - 4096))
        if self.store is None:
            if operation == "read_investigation":
                raise KeyError("unknown_watch_reactive_investigation")
            return {"watch_id": config.watch_id, "status": "disabled_unqueried",
                    "enabled": config.enabled, "execution_enabled": config.execution_enabled,
                    "persisted_state_loaded": False, "current_admission_authorized": False,
                    "current_execution_authorized": False, "investigations": [],
                    "next": None, "truncated": False, **SAFETY}
        if operation == "status":
            return self.store.status(config)
        if operation == "investigations":
            return self.store.investigations(config, body.get("case_id"), body.get("after"),
                                              body.get("limit", 10))
        return self.store.read_investigation(config, body["investigation_id"],
                                             body.get("after"), body.get("limit", 10))


def create_backend(environment, *, root=None, watch_id=None):
    root = Path(root) if root is not None else Path(__file__).resolve().parents[2]
    config = load_configuration(environment, root=root, watch_id=watch_id)
    # Retaining an expired explicit policy permits historical model-free reads.
    # With no runtime authority configured, even SQL remains unqueried.
    if config.authority is None:
        return WatchReactiveBackend(config)
    from ..consumer.sql_connect import managed_identity_sql_factory
    from .executor import FoundryReactiveExecutor
    verify_sql_native_runtime()
    factory = managed_identity_sql_factory(
        _required(environment, "ITOPS_SQL_SERVER"), _required(environment, "ITOPS_SQL_DATABASE"),
        _required(environment, "AZURE_CLIENT_ID"))
    store = SqlServerWatchReactiveStore(factory)
    executor = FoundryReactiveExecutor(environment, root, store)
    projector = review_projector(environment)
    runner = WatchReactiveRunner(
        config, store, executor,
        configuration=lambda: load_configuration(environment, root=root, watch_id=watch_id),
        build_guard=lambda active: require_running_build(
            active.authority.build_sha256, service="worker", root=root),
        projector=projector,
        # Post-closure postmortems belong to the same review integration.
        postmortems=(lambda active, guard: executor.postmortems(active, guard, projector=projector))
        if projector is not None else None)
    return WatchReactiveBackend(config, store, runner)


def review_projector(environment):
    """Optional worker->review registration of completed investigations (revision 1)."""
    if not flag(environment, "ITOPS_WATCH_REACTIVE_REVIEW_PROJECTION_ENABLED"):
        return None
    import httpx
    from ..service_projection import RemoteResultProjector
    from ..service_runtime import _identity
    projector = RemoteResultProjector(
        _required(environment, "ITOPS_REVIEW_ORIGIN"), _required(environment, "ITOPS_PROJECTION_AUDIENCE"),
        _identity(environment, read_timeout=30), httpx.Client(transport=httpx.HTTPTransport(retries=0)),
        token_scope=_required(environment, "ITOPS_PROJECTION_TOKEN_SCOPE"))
    return projector.project_reactive
