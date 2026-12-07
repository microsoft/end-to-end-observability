from dataclasses import asdict

import pytest

from agentic_itops.consumer.budget import BudgetLimits
from agentic_itops.consumer.contracts import ContractError
from agentic_itops.watch_agent.budget import watch_budget, validate_watch_budget


def prior():
    return BudgetLimits(
        policy_version="existing", pricing_reference="existing approved rates",
        model_context_tokens=1050000, max_output_tokens=8192,
        input_nanodollars_per_token=550, output_nanodollars_per_token=1980,
        monthly_nanodollars=9900000000, workflow_tokens=2000000,
        api_calls=23, tool_calls=16, deadline_seconds=180, usage_mode="observe_only",
    )


def test_watch_never_inherits_observe_only_or_increases_monthly_authority():
    original = prior()
    limits = watch_budget(original)
    assert limits.usage_mode == "enforced"
    assert limits.monthly_nanodollars == original.monthly_nanodollars
    assert (limits.api_calls, limits.tool_calls, limits.deadline_seconds) == (3, 6, 90)
    assert limits.reserved_nanodollars == 88309760
    assert validate_watch_budget(asdict(limits), original) == limits


@pytest.mark.parametrize("field,value", [
    ("monthly_nanodollars", 10000000000), ("usage_mode", "observe_only"),
    ("api_calls", 4), ("tool_calls", 7), ("deadline_seconds", 91),
    ("model_context_tokens", 1050000), ("input_nanodollars_per_token", 1),
    ("workflow_tokens", 2000000), ("max_output_tokens", 9000),
])
def test_altered_autonomous_budget_requires_a_new_reviewed_policy(field, value):
    original = prior()
    document = {**asdict(watch_budget(original)), field: value}
    with pytest.raises(ContractError):
        validate_watch_budget(document, original)


def test_smaller_existing_monthly_cap_remains_smaller():
    original = BudgetLimits(**{**asdict(prior()), "monthly_nanodollars": 1000000000})
    assert watch_budget(original).monthly_nanodollars == 1000000000
