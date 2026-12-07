"""Explicit agent approval pins; observation authority remains the M2 policy."""
from dataclasses import dataclass
from datetime import datetime
import re

from ..consumer.contracts import ContractError, digest, iso, utc
from ..watch_analysis.config import WatchAnalysisConfig


@dataclass(frozen=True)
class WatchAgentConfig:
    analysis_config: WatchAnalysisConfig
    policy_id: str
    version: str
    activated_at: datetime
    agent_name: str
    agent_version: str
    contract_sha256: str
    profile_sha256: str
    approved_pack_sha256: str
    enabled: bool = False
    interval_seconds: int = 300
    lease_seconds: int = 180
    deadline_seconds: int = 90
    max_reviews_per_tick: int = 1
    max_reviews_per_hour: int = 18
    max_runs_per_tick: int = 16
    freshness_seconds: int = 600
    min_review_spacing_seconds: int = 30
    max_history: int = 20
    max_context_bytes: int = 128_000
    max_assessment_bytes: int = 128_000
    max_response_bytes: int = 256_000
    max_journal_events: int = 64
    retry_seconds: int = 30

    def __post_init__(self):
        if not isinstance(self.analysis_config, WatchAnalysisConfig) or type(self.enabled) is not bool:
            raise ContractError("watch_agent_configuration_invalid")
        for name in ("policy_id", "version", "agent_name", "agent_version"):
            if type(getattr(self, name)) is not str or not re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", getattr(self, name)):
                raise ContractError("watch_agent_pin_invalid")
        for name in ("contract_sha256", "profile_sha256", "approved_pack_sha256"):
            if type(getattr(self, name)) is not str or not re.fullmatch(r"[0-9a-f]{64}", getattr(self, name)):
                raise ContractError("watch_agent_pin_invalid")
        if re.fullmatch(r"[1-9][0-9]{0,127}", self.agent_version) is None:
            raise ContractError("watch_agent_version_invalid")
        if self.approved_pack_sha256 != self.analysis_config.pack_identity:
            raise ContractError("watch_agent_pack_not_approved")
        from .contracts import (
            COMPRESSOR_PROFILE_NAME, PROFILE_NAME, profile_version_for_sha256,
        )
        from ..watch_scopes import COMPRESSOR
        expected_name = COMPRESSOR_PROFILE_NAME if self.watch_id == COMPRESSOR else PROFILE_NAME
        if self.agent_name != expected_name:
            raise ContractError("watch_agent_profile_scope_invalid")
        profile_version_for_sha256(self.profile_sha256, profile_name=expected_name)
        from .binding import validate_profile_binding
        validate_profile_binding(profile_name=self.agent_name, profile_sha256=self.profile_sha256,
                                 watch_id=self.watch_id, pack_sha256=self.approved_pack_sha256)
        object.__setattr__(self, "activated_at", utc(self.activated_at))
        bounds = {
            "interval_seconds": (300, 3600), "lease_seconds": (150, 900),
            "deadline_seconds": (10, 90), "max_reviews_per_tick": (1, 1),
            "max_reviews_per_hour": (1, 60), "max_runs_per_tick": (1, 100),
            "freshness_seconds": (60, 900), "min_review_spacing_seconds": (1, 300),
            "max_history": (1, 100), "max_context_bytes": (1024, 128_000),
            "max_assessment_bytes": (1024, 128_000), "max_response_bytes": (4096, 1_000_000),
            "max_journal_events": (3, 128), "retry_seconds": (1, 300),
        }
        for name, (low, high) in bounds.items():
            if type(getattr(self, name)) is not int or not low <= getattr(self, name) <= high:
                raise ContractError("watch_agent_bound_invalid")
        if self.lease_seconds <= self.deadline_seconds + 30:
            raise ContractError("watch_agent_lease_too_short")

    @property
    def watch_id(self):
        return self.analysis_config.watch_id

    @property
    def producer(self):
        return self.analysis_config.producer

    @property
    def admission_watch_ids(self):
        from ..watch_scopes import WATCH_IDS, PUMP
        if self.watch_id in WATCH_IDS and self.analysis_config.source_watch_id == PUMP:
            return WATCH_IDS
        return (self.watch_id,)

    @property
    def identity(self):
        return digest(["watch-agent-source-v1", self.analysis_config.identity])

    @property
    def profile_identity(self):
        return digest(self.pins())

    def pins(self):
        return {name: getattr(self, name) for name in (
            "agent_name", "agent_version", "contract_sha256", "profile_sha256", "approved_pack_sha256")}

    def document(self):
        return {**self.pins(), "policy_id": self.policy_id, "version": self.version,
                "activated_at": iso(self.activated_at), "interval_seconds": self.interval_seconds,
                "max_reviews_per_hour": self.max_reviews_per_hour,
                "min_review_spacing_seconds": self.min_review_spacing_seconds,
                **{name: getattr(self, name) for name in (
                    "lease_seconds", "deadline_seconds", "max_reviews_per_tick", "max_runs_per_tick",
                    "freshness_seconds", "max_context_bytes", "max_assessment_bytes", "max_journal_events")}}
