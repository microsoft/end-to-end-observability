"""Notification authority is distinct from unsendable historical output previews."""
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from ..consumer.contracts import ContractError, digest, utc
from ..watch_outputs.config import WatchOutputsConfig
from ..watch_outputs.contracts import is_hash


def require(condition, code):
    if not condition:
        raise ContractError("watch_notifications_" + code)


def endpoint_identity(endpoint):
    require(type(endpoint) is str and 0 < len(endpoint) <= 4096, "endpoint_invalid")
    try:
        url = urlsplit(endpoint)
        port = url.port
    except ValueError:
        raise ContractError("watch_notifications_endpoint_invalid") from None
    require(url.scheme == "https" and url.hostname and port in (None, 443)
            and not url.username and not url.password and not url.fragment
            and url.path not in ("", "/") and not any(c.isspace() for c in endpoint),
            "endpoint_invalid")
    require((url.hostname.endswith(".logic.azure.com")
             or url.hostname.endswith(".api.powerplatform.com"))
            and "/workflows/" in url.path and "/triggers/" in url.path
            and url.path.endswith("/invoke"), "workflow_endpoint_required")
    # The full endpoint (including signature query) is bound without publishing it.
    return digest(endpoint)


@dataclass(frozen=True)
class NotificationAuthority:
    approval_id: str
    build_sha256: str
    scope_sha256: str
    output_identity: str
    destination_id: str
    endpoint_sha256: str
    not_before: str
    expires_at: str
    auth_mode: str
    policy_version: str = "synthetic-material-v1"
    tenant_id: str | None = None
    managed_identity_client_id: str | None = None
    principal_object_id: str | None = None

    def __post_init__(self):
        require(all(is_hash(getattr(self, key)) for key in (
            "approval_id", "build_sha256", "scope_sha256", "output_identity",
            "destination_id", "endpoint_sha256")), "authority_identity_invalid")
        require(self.policy_version == "synthetic-material-v1", "policy_unsupported")
        require(self.auth_mode in ("oauth_managed_identity", "anonymous_signed_callback"),
                "auth_mode_required")
        identities = (self.tenant_id, self.managed_identity_client_id, self.principal_object_id)
        if self.auth_mode == "oauth_managed_identity":
            for value in identities:
                try:
                    valid = type(value) is str and str(UUID(value)) == value
                except ValueError:
                    valid = False
                require(valid, "oauth_identity_invalid")
        else:
            require(all(value is None for value in identities), "anonymous_identity_forbidden")
        require(0 < (utc(self.expires_at) - utc(self.not_before)).total_seconds() <= 86400,
                "authority_window_invalid")

    @property
    def identity(self):
        return digest(self.document())

    def document(self):
        return dict(self.__dict__)

    @property
    def auth_identity(self):
        return digest({key: getattr(self, key) for key in (
            "auth_mode", "tenant_id", "managed_identity_client_id", "principal_object_id")})


@dataclass(frozen=True)
class WatchNotificationsConfig:
    output_config: WatchOutputsConfig
    enabled: bool = False
    sender_enabled: bool = False
    authority: NotificationAuthority | None = None
    endpoint: str | None = field(default=None, repr=False)
    running_build_sha256: str | None = None
    reconciliation_authority_sha256: str | None = None
    max_attempts: int = 3
    cooldown_seconds: int = 300
    freshness_seconds: int = 120
    lease_seconds: int = 60
    retry_seconds: int = 30
    max_per_tick: int = 4
    max_response_bytes: int = 126976

    def __post_init__(self):
        require(isinstance(self.output_config, WatchOutputsConfig), "output_config_invalid")
        require(type(self.enabled) is bool and type(self.sender_enabled) is bool, "flags_invalid")
        require(not self.sender_enabled or self.enabled, "sender_requires_admission")
        require(self.reconciliation_authority_sha256 is None
                or is_hash(self.reconciliation_authority_sha256), "operator_authority_invalid")
        for name, low, high in (
            ("max_attempts", 1, 5), ("cooldown_seconds", 1, 86400),
            ("freshness_seconds", 1, 600), ("lease_seconds", 30, 300),
            ("retry_seconds", 1, 300), ("max_per_tick", 1, 16),
            ("max_response_bytes", 4096, 126976),
        ):
            value = getattr(self, name)
            require(type(value) is int and low <= value <= high, "bounds_invalid")
        if self.authority is not None:
            require(isinstance(self.authority, NotificationAuthority), "authority_invalid")
            require(self.authority.scope_sha256 == digest(self.output_config.scope.document())
                    and self.authority.output_identity == self.output_config.identity,
                    "authority_scope_differs")
        if self.enabled:
            require(self.authority is not None and self.endpoint is not None, "destination_unavailable")
            require(endpoint_identity(self.endpoint) == self.authority.endpoint_sha256,
                    "destination_differs")
            if self.authority.auth_mode == "anonymous_signed_callback":
                signatures = parse_qs(urlsplit(self.endpoint).query).get("sig", [])
                require(len(signatures) == 1 and bool(signatures[0]), "anonymous_signature_required")
            require(is_hash(self.running_build_sha256)
                    and self.running_build_sha256 == self.authority.build_sha256, "build_differs")

    @property
    def watch_id(self):
        return self.output_config.watch_id

    @property
    def identity(self):
        return digest({"authority": self.authority.identity if self.authority else None,
                       "cooldown_seconds": self.cooldown_seconds, "max_attempts": self.max_attempts,
                       "freshness_seconds": self.freshness_seconds})

    def authorized(self, at):
        return bool(self.enabled and self.authority
                    and utc(self.authority.not_before) <= utc(at) < utc(self.authority.expires_at))
