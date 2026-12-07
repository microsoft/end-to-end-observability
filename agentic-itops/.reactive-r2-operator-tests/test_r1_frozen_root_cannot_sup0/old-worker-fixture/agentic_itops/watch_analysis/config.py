"""Analysis-only policy; source authority is exclusively the M1 watch policy."""
from dataclasses import dataclass

from ..consumer.contracts import ContractError, digest
from ..watch.config import WatchConfig


@dataclass(frozen=True)
class WatchAnalysisConfig:
    watch_config: WatchConfig
    enabled: bool = False
    pack: object = None
    max_rows: int = 2000
    max_run_span_seconds: int = 7200
    max_events_per_tick: int = 200
    max_runs_per_tick: int = 4
    max_blob_reads_per_tick: int = 8
    max_evidence_bytes_per_tick: int = 32_000_000
    max_snapshot_bytes: int = 4_000_000
    max_result_bytes: int = 2_000_000
    max_response_bytes: int = 2_000_000
    max_history: int = 50
    lease_seconds: int = 300
    tick_seconds: int = 120
    retry_seconds: int = 30
    max_retry_seconds: int = 900
    analysis_watch_id: str | None = None

    def __post_init__(self):
        if not isinstance(self.watch_config, WatchConfig) or type(self.enabled) is not bool:
            raise ContractError("watch_analysis_policy_invalid")
        from .pack import WatchPack
        from . import validate_watch_pack
        if self.pack is None:
            object.__setattr__(self, "pack", WatchPack())
        validate_watch_pack(watch_id=self.watch_id, source_watch_id=self.source_watch_id, pack=self.pack)
        bounds = {
            "max_rows": (1, 2000), "max_run_span_seconds": (1, 7200),
            "max_events_per_tick": (1, 2000), "max_runs_per_tick": (1, 32),
            "max_blob_reads_per_tick": (1, 32),
            "max_evidence_bytes_per_tick": (1024, 64_000_000),
            "max_snapshot_bytes": (1024, 4_000_000), "max_result_bytes": (1024, 2_000_000),
            "max_response_bytes": (1024, 2_000_000), "max_history": (1, 100),
            "lease_seconds": (120, 900), "tick_seconds": (1, 240),
            "retry_seconds": (1, 300), "max_retry_seconds": (30, 3600),
        }
        for name, (low, high) in bounds.items():
            if type(getattr(self, name)) is not int or not low <= getattr(self, name) <= high:
                raise ContractError("watch_analysis_bound_invalid")
        if self.tick_seconds >= self.lease_seconds - 15 or self.retry_seconds > self.max_retry_seconds:
            raise ContractError("watch_analysis_budget_invalid")

    @property
    def watch_id(self):
        return self.analysis_watch_id if self.analysis_watch_id is not None else self.source_watch_id

    @property
    def source_watch_id(self):
        return self.watch_config.watch_id

    @property
    def producer(self):
        return self.watch_config.producer

    @property
    def identity(self):
        # Tuning work budgets or pausing never invalidates retained artifacts.
        if self.watch_id != self.source_watch_id:
            return digest(["watch-analysis-policy-v2", self.watch_id, self.source_watch_id,
                           self.watch_config.identity])
        return digest(["watch-analysis-policy-v1", self.watch_config.identity])

    @property
    def pack_identity(self):
        return self.pack.sha256
