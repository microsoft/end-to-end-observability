"""Finite recipe choices and externally pinned, non-executable batch manifests."""
import re

from jsonschema import Draft202012Validator

from ..consumer.contracts import ContractError, canonical, digest
from ..watch_agent.contracts import COMPRESSOR_PROFILE_NAME, COMPRESSOR_PROFILE_VERSION, profile_identity

MODEL = "gpt-5-6-luna"
SAFETY = {"IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False}
HASH = {"type": "string", "pattern": "^[a-f0-9]{64}$"}
KEY = {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,128}$"}


def obj(fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def enum(*values):
    return {"type": "string", "enum": list(values)}


STRATEGY_SCHEMA = obj({
    "check_order": enum("deviation_first", "trend_first", "comparison_first"),
    "signal_selection": enum("affected_then_ready", "ready_covered"),
    "source_page_limit": {"type": "integer", "enum": [5, 10]},
    "profile_policy": enum("reuse_initial", "refresh_if_uncertain"),
    "recovery_policy": enum("explicit_check"),
})
PROPOSAL_SCHEMA = obj({
    "strategy": STRATEGY_SCHEMA,
    "reason_refs": {"type": "array", "minItems": 1, "maxItems": 8, "uniqueItems": True,
                    "items": {"type": "string", "pattern": "^d[1-4]f[1-9][0-9]{0,3}$"}},
})
PLAN_SCHEMA = obj({
    "schema_version": {"const": "watch-recipe-execution-v1"},
    "plan_id": KEY, "mode": enum("proposal", "evaluation"),
    "project_scope_sha256": HASH, "approved_model": {"const": MODEL}, "pack_sha256": HASH,
    "baseline_profile_sha256": HASH,
    "jobs": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"oneOf": [
        obj({"job_id": KEY, "kind": {"const": "proposal"}, "input_sha256": HASH,
             "agent_contract_sha256": HASH}),
        obj({"job_id": KEY, "kind": {"const": "evaluation"}, "case_sha256": HASH,
             "candidate_profile_sha256": HASH, "approval_sha256": HASH, "agent_contract_sha256": HASH}),
    ]}},
    **{key: {"const": value} for key, value in SAFETY.items()},
})


def validate(value, schema, code, *, max_bytes=65536):
    if len(canonical(value)) > max_bytes or not Draft202012Validator(schema).is_valid(value):
        raise ContractError(code)


def hash_value(value):
    return type(value) is str and re.fullmatch("[a-f0-9]{64}", value) is not None


def compressor_baseline_binding():
    """One allowlisted offline baseline; not a live recipe routing alias."""
    from ..watch_analysis import CompressorPack
    return {
        "schema_version": "watch-recipe-baseline-v2",
        "profile_name": COMPRESSOR_PROFILE_NAME, "profile_version": COMPRESSOR_PROFILE_VERSION,
        "profile_sha256": profile_identity(COMPRESSOR_PROFILE_VERSION, profile_name=COMPRESSOR_PROFILE_NAME)["sha256"],
        "pack_sha256": CompressorPack().sha256,
        "watch_id": "midstream-compressor-v1", "source_watch_id": "midstream-observations-v1",
    }


def validate_baseline_binding(binding):
    if type(binding) is not dict or canonical(binding) != canonical(compressor_baseline_binding()):
        raise ContractError("watch_recipe_baseline_binding_invalid")


OFFLINE_PLAN_SCHEMA = obj({
    **PLAN_SCHEMA["properties"],
    "schema_version": {"const": "watch-recipe-offline-execution-v2"},
    "mode": {"const": "evaluation"}, "offline_only": {"const": True},
    "baseline_binding": {"type": "object"},
})


def validate_offline_execution_plan(plan):
    """Pure offline manifest validation; live validate_execution_plan remains v1-only."""
    validate(plan, OFFLINE_PLAN_SCHEMA, "watch_recipe_offline_execution_plan_invalid")
    validate_baseline_binding(plan["baseline_binding"])
    binding = plan["baseline_binding"]
    if (plan["pack_sha256"] != binding["pack_sha256"]
            or plan["baseline_profile_sha256"] != binding["profile_sha256"]
            or len({job["job_id"] for job in plan["jobs"]}) != len(plan["jobs"])
            or any(job["kind"] != "evaluation" for job in plan["jobs"])):
        raise ContractError("watch_recipe_offline_execution_plan_invalid")


def validate_execution_plan(plan):
    validate(plan, PLAN_SCHEMA, "watch_recipe_execution_plan_invalid")
    if (plan["baseline_profile_sha256"] != profile_identity("3")["sha256"]
            or len({job["job_id"] for job in plan["jobs"]}) != len(plan["jobs"])
            or any(job["kind"] != plan["mode"] for job in plan["jobs"])):
        raise ContractError("watch_recipe_execution_plan_invalid")


def execution_plan_sha256(plan):
    validate_execution_plan(plan)
    return digest(plan)


def require_budget(ledger):
    from ..consumer.budget import BudgetLedger
    if not isinstance(ledger, BudgetLedger):
        raise ContractError("watch_recipe_budget_required")
    limits = ledger.limits
    if (not limits.caps_enforced or limits.monthly_nanodollars > 9_900_000_000
            or limits.api_calls > 3 or limits.tool_calls > 6 or limits.deadline_seconds > 90
            or limits.model_context_tokens > 131072 or limits.max_output_tokens > 8192
            or limits.workflow_tokens > 3 * (131072 + 8192)):
        raise ContractError("watch_recipe_budget_exceeds_authority")
