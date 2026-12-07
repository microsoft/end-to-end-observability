"""Independent, bounded output projection authority; never an AI admission."""
from dataclasses import dataclass

from ..consumer.contracts import ContractError, digest
from ..watch_analysis.config import WatchAnalysisConfig
from ..watch_agent.config import WatchAgentConfig


@dataclass(frozen=True)
class WatchOutputsConfig:
    analysis_config: WatchAnalysisConfig
    enabled: bool = False
    agent_config: WatchAgentConfig | None = None
    max_runs_per_tick: int = 4
    lease_seconds: int = 120
    deadline_seconds: int = 45
    retry_seconds: int = 30
    max_retry_seconds: int = 900
    max_history: int = 20
    max_assessment_history: int = 4
    max_response_bytes: int = 400000
    max_revision_bytes: int = 128000
    freshness_seconds: int = 600

    def __post_init__(self):
        if not isinstance(self.analysis_config, WatchAnalysisConfig) or type(self.enabled) is not bool:
            raise ContractError("watch_outputs_configuration_invalid")
        for key, minimum, maximum in (
            ("max_runs_per_tick", 1, 16), ("lease_seconds", 30, 300), ("deadline_seconds", 1, 90),
            ("retry_seconds", 1, 300), ("max_retry_seconds", 30, 900), ("max_history", 1, 20),
            ("max_assessment_history", 1, 4),
            ("max_response_bytes", 4096, 400000), ("max_revision_bytes", 4096, 128000),
            ("freshness_seconds", 60, 600),
        ):
            value = getattr(self, key)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ContractError("watch_outputs_bounds_invalid")
        if self.deadline_seconds >= self.lease_seconds or self.retry_seconds > self.max_retry_seconds:
            raise ContractError("watch_outputs_lease_or_retry_invalid")
        if self.agent_config is not None and (not isinstance(self.agent_config, WatchAgentConfig)
                or self.agent_config.analysis_config.identity != self.analysis_config.identity):
            raise ContractError("watch_outputs_agent_scope_differs")

    @property
    def watch_id(self):
        return self.analysis_config.watch_id

    @property
    def producer(self):
        return self.analysis_config.producer

    @property
    def identity(self):
        return digest({"schema_version": "watch-outputs-policy-v1", "watch_id": self.watch_id,
                       "analysis_identity": self.analysis_config.identity,
                       "freshness_seconds": self.freshness_seconds})

    @property
    def scope(self):
        from .contracts import OutputScope
        if self.agent_config is None:
            raise ContractError("watch_outputs_agent_identity_not_configured")
        analysis, agent = self.analysis_config, self.agent_config
        return OutputScope(
            self.watch_id, analysis.source_watch_id, self.producer.key,
            analysis.pack.pack_id, analysis.pack.version, analysis.pack_identity,
            agent.agent_name, agent.agent_version, agent.profile_sha256, agent.contract_sha256)
