"""Only an exact packaged operator plan may authorize isolated recipe work."""
from dataclasses import dataclass

from ..consumer.contracts import ContractError, canonical, digest, strict_json
from .contracts import validate_execution_plan


@dataclass(frozen=True)
class WatchRecipeConfig:
    analysis_config: object
    plan_bytes: bytes
    approved_plan_sha256: str
    project_scope_sha256: str
    enabled: bool = False
    lease_seconds: int = 180
    deadline_seconds: int = 90
    max_cases: int = 8
    max_events: int = 64
    max_event_bytes: int = 128000
    max_artifact_bytes: int = 4000000
    max_response_bytes: int = 256000

    def __post_init__(self):
        if type(self.plan_bytes) is not bytes or len(self.plan_bytes) > 65536 or type(self.enabled) is not bool:
            raise ContractError("watch_recipe_configuration_invalid")
        plan = self.plan
        validate_execution_plan(plan)
        if (digest(plan) != self.approved_plan_sha256
                or plan["project_scope_sha256"] != self.project_scope_sha256
                or plan["pack_sha256"] != self.analysis_config.pack_identity):
            raise ContractError("watch_recipe_operator_plan_not_approved")
        for name, low, high in (
            ("lease_seconds", 150, 300), ("deadline_seconds", 1, 90), ("max_cases", 1, 8),
            ("max_events", 8, 64), ("max_event_bytes", 128000, 128000),
            ("max_artifact_bytes", 128000, 4000000), ("max_response_bytes", 4096, 256000),
        ):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ContractError("watch_recipe_configuration_bounds_invalid")
        if len(plan["jobs"]) > self.max_cases:
            raise ContractError("watch_recipe_case_bound")

    @classmethod
    def from_document(cls, analysis_config, plan, approved_sha256, project_scope_sha256, **bounds):
        return cls(analysis_config, canonical(plan), approved_sha256, project_scope_sha256, **bounds)

    @property
    def plan(self):
        return strict_json(self.plan_bytes)

    @property
    def plan_id(self):
        return self.approved_plan_sha256

    @property
    def mode(self):
        return self.plan["mode"]

    @property
    def scope_sha256(self):
        return digest(["watch-recipes-v1", self.analysis_config.watch_config.identity, self.project_scope_sha256])

    @property
    def cases(self):
        return [{"case_id": job["job_id"], "job": job} for job in self.plan["jobs"]]

    @property
    def approval(self):
        return {
            "schema_version": "watch-recipe-execution-authority-v1",
            "execution_plan_sha256": self.plan_id, "mode": self.mode,
            "project_scope_sha256": self.project_scope_sha256,
            "baseline_profile_sha256": self.plan["baseline_profile_sha256"],
            "pack_sha256": self.plan["pack_sha256"],
            "agent_contract_sha256s": sorted({job["agent_contract_sha256"] for job in self.plan["jobs"]}),
            "candidate_approval_sha256s": sorted({job["approval_sha256"] for job in self.plan["jobs"]
                                                if job["kind"] == "evaluation"}),
            "authority": "packaged_operator_plan_environment_sha256",
            "production_activation": False,
        }
