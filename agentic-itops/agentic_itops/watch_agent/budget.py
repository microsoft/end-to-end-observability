"""Conservative autonomous limits inside the existing project's monthly ledger."""
from dataclasses import asdict

from ..consumer.budget import BudgetLimits
from ..consumer.contracts import ContractError

MAX_HISTORY_BYTES = 65536
MAX_PROFILE_BYTES = 32768


def watch_budget(approved_chat_budget: BudgetLimits) -> BudgetLimits:
    if approved_chat_budget.model_context_tokens < 131072 or approved_chat_budget.max_output_tokens < 8192:
        raise ContractError("approved model configuration does not cover the bounded watch context")
    return BudgetLimits(
        policy_version="watch-agent-bounded-v1",
        pricing_reference=approved_chat_budget.pricing_reference,
        model_context_tokens=131072,
        max_output_tokens=8192,
        input_nanodollars_per_token=approved_chat_budget.input_nanodollars_per_token,
        output_nanodollars_per_token=approved_chat_budget.output_nanodollars_per_token,
        monthly_nanodollars=approved_chat_budget.monthly_nanodollars,
        workflow_tokens=3 * (131072 + 8192),
        api_calls=3, tool_calls=6, deadline_seconds=90, usage_mode="enforced",
    )


def validate_watch_budget(document: dict, approved_chat_budget: BudgetLimits) -> BudgetLimits:
    limits = BudgetLimits.parse(document)
    expected = watch_budget(approved_chat_budget)
    if asdict(limits) != asdict(expected):
        raise ContractError("watch budget differs from the bounded, shared-monthly-authority policy")
    return limits
