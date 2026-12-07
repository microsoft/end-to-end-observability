from dataclasses import asdict, dataclass

from ..consumer.contracts import ContractError, digest, utc
from ..watch_outputs.config import WatchOutputsConfig
from ..watch_outputs.contracts import is_hash


def require(condition, code):
    if not condition:
        raise ContractError("watch_reactive_" + code)


@dataclass(frozen=True)
class ReactiveAuthority:
    activation_id: str
    build_sha256: str
    scope_sha256: str
    output_identity: str
    pack_sha256: str
    not_before: str
    expires_at: str
    enrollment_watermark: str
    monthly_limit_nanodollars: int
    monthly_policy_sha256: str

    def __post_init__(self):
        require(all(is_hash(getattr(self, name)) for name in (
            "activation_id", "build_sha256", "scope_sha256", "output_identity",
            "pack_sha256", "monthly_policy_sha256")), "authority_hash_invalid")
        start, end, watermark = map(utc, (
            self.not_before, self.expires_at, self.enrollment_watermark))
        require(0 < (end - start).total_seconds() <= 86400
                and start <= watermark < end
                and (start.year, start.month) == (end.year, end.month),
                "authority_window_invalid")
        require(type(self.monthly_limit_nanodollars) is int
                and 0 < self.monthly_limit_nanodollars <= 10 ** 15, "monthly_cap_invalid")

    @property
    def identity(self):
        return digest(asdict(self))


@dataclass(frozen=True)
class WatchReactiveConfig:
    output_config: WatchOutputsConfig
    enabled: bool = False
    execution_enabled: bool = False
    authority: ReactiveAuthority | None = None
    max_per_activation: int = 2
    max_per_hour: int = 2
    cooldown_seconds: int = 300
    freshness_seconds: int = 120
    lease_seconds: int = 180
    max_per_tick: int = 2
    max_response_bytes: int = 126976

    def __post_init__(self):
        require(isinstance(self.output_config, WatchOutputsConfig), "output_config_invalid")
        require(type(self.enabled) is bool and type(self.execution_enabled) is bool, "flags_invalid")
        for name, low, high in (
            ("max_per_activation", 1, 24), ("max_per_hour", 1, 4),
            ("cooldown_seconds", 60, 86400), ("freshness_seconds", 1, 1800),
            ("lease_seconds", 30, 1800), ("max_per_tick", 1, 4),
            ("max_response_bytes", 4096, 126976),
        ):
            value = getattr(self, name)
            require(type(value) is int and low <= value <= high, "bounds_invalid")
        if self.authority is not None:
            authority = self.authority
            require(isinstance(authority, ReactiveAuthority), "authority_invalid")
            require(authority.scope_sha256 == digest(self.output_config.scope.document())
                    and authority.output_identity == self.output_config.identity
                    and authority.pack_sha256 == self.output_config.analysis_config.pack_identity,
                    "authority_scope_differs")
        require(not self.enabled or self.authority is not None, "authority_required")

    @property
    def watch_id(self):
        return self.output_config.watch_id

    @property
    def identity(self):
        return digest({"authority": self.authority.identity if self.authority else None,
                       **{name: getattr(self, name) for name in (
                           "max_per_activation", "max_per_hour", "cooldown_seconds",
                           "freshness_seconds", "lease_seconds")}})

    def authorized(self, now, *, paid=False):
        return bool(self.enabled and (not paid or self.execution_enabled) and self.authority
                    and utc(self.authority.not_before) <= utc(now) < utc(self.authority.expires_at))
