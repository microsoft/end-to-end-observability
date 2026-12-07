"""Explicit, versioned observation-only policy, independent of incident approvals."""
from dataclasses import dataclass
from datetime import datetime
import re
from uuid import UUID

from ..consumer.contracts import ContractError, ProducerScope, digest, iso, utc


@dataclass(frozen=True)
class WatchConfig:
    watch_id: str
    version: str
    activated_at: datetime
    producer: ProducerScope
    workspace_id: str
    enabled: bool = True
    surfaces: tuple[str, ...] = ("midstream",)
    overlap_seconds: int = 300
    max_slice_seconds: int = 900
    max_batches_per_tick: int = 4
    max_rows: int = 2000
    max_response_bytes: int = 4_000_000
    lease_seconds: int = 300
    retry_seconds: int = 30
    max_retry_seconds: int = 900
    reconciliation_seconds: int = 3600
    visibility_delay_seconds: int = 60
    stale_seconds: int = 600
    max_run_span_seconds: int = 7200

    def __post_init__(self):
        for field in ("watch_id", "version"):
            if type(getattr(self, field)) is not str or not re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", getattr(self, field)):
                raise ContractError("watch_policy_identifier_invalid")
        if not isinstance(self.producer, ProducerScope):
            raise ContractError("watch_producer_required")
        try:
            workspace = UUID(self.workspace_id)
            if not workspace.int:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise ContractError("watch_workspace_invalid") from None
        object.__setattr__(self, "workspace_id", str(workspace))
        object.__setattr__(self, "activated_at", utc(self.activated_at))
        if type(self.enabled) is not bool or self.surfaces != ("midstream",):
            raise ContractError("watch_only_midstream_supported")
        bounds = {
            "overlap_seconds": (300, 300), "max_slice_seconds": (1, 900),
            "max_batches_per_tick": (1, 32), "max_rows": (1, 5000),
            "max_response_bytes": (1024, 8_000_000), "lease_seconds": (120, 900),
            "retry_seconds": (1, 300), "max_retry_seconds": (30, 3600),
            "reconciliation_seconds": (60, 86400), "visibility_delay_seconds": (0, 300),
            "stale_seconds": (60, 3600), "max_run_span_seconds": (1, 7200),
        }
        for field, (low, high) in bounds.items():
            value = getattr(self, field)
            if type(value) is not int or not low <= value <= high:
                raise ContractError("watch_policy_bound_invalid")
        if self.retry_seconds > self.max_retry_seconds:
            raise ContractError("watch_retry_bound_invalid")

    def document(self):
        return {
            **{key: value for key, value in vars(self).items()
               if key not in ("enabled", "producer", "activated_at", "surfaces")},
            "activated_at": iso(self.activated_at), "surfaces": list(self.surfaces),
            "producer_key": self.producer.key,
            "workspace_resource_id": self.producer.workspace_resource_id,
            "schema_version": "watch-policy-v1",
        }

    @property
    def identity(self):
        return digest(self.document())
