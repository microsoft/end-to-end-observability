import ast
import json
from pathlib import Path

import pytest

from agentic_itops.review.diagnostics import AGENT_GUARD_REASONS, failure_diagnostic
from agentic_itops.runtime import SPECIALIST_ORDER


def diagnostic(message, code="AgentFailure"):
    return failure_diagnostic({"status": "failed", "error_code": code, "error_message": message})


@pytest.mark.parametrize("reason", sorted(AGENT_GUARD_REASONS))
def test_exact_runtime_guard_roundtrips_worker_storage_without_raw_text(reason):
    message = json.dumps("AgentFailure: " + reason, ensure_ascii=True)[1:-1]
    assert diagnostic(message) == {
        "status": "classified", "error_code": "AgentFailure", "reason": reason,
        "diagnostic_basis": "exact_runtime_guard_message",
    }


def test_all_current_literal_engine_and_runtime_guards_are_explicitly_classified():
    root = Path(__file__).resolve().parents[1] / "agentic_itops"
    literals = set()
    for path in (root / "runtime.py", root / "consumer" / "responses.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)
                    and isinstance(node.exc.func, ast.Name) and node.exc.func.id == "AgentFailure"
                    and node.exc.args and isinstance(node.exc.args[0], ast.Constant)
                    and isinstance(node.exc.args[0].value, str)):
                literals.add(node.exc.args[0].value)
    assert literals == AGENT_GUARD_REASONS


@pytest.mark.parametrize("stages", [[], list(SPECIALIST_ORDER), ["incident-comms"]])
@pytest.mark.parametrize("gate", [True, False])
def test_only_known_ordered_progress_metadata_is_returned(stages, gate):
    result = diagnostic(
        "AgentFailure: coordinator finished before all specialist/gate stages: "
        f"missing_stages={','.join(stages) or 'none'}; gate_receipt_present={gate}")
    assert result == {
        "status": "classified", "error_code": "AgentFailure",
        "reason": "coordinator finished before all specialist/gate stages",
        "diagnostic_basis": "bounded_runtime_progress_message",
        "remaining_specialist_stages": stages, "gate_receipt_present": gate,
    }


@pytest.mark.parametrize("value", [
    None, [], {}, True, 42, "", "AgentFailure: private-value",
    "AgentFailure: agent requested an unbound function private-value",
    "AgentFailure: agent requested an unbound function\nprivate-value",
    "AgentFailure: agent requested an unbound function\\nprivate-value",
    "private-value AgentFailure: agent requested an unbound function",
    "AgentFailure: " + "private-value" * 1000,
    "AgentFailure: coordinator finished before all specialist/gate stages: "
    "missing_stages=private-value; gate_receipt_present=True",
    "AgentFailure: coordinator finished before all specialist/gate stages: "
    "missing_stages=incident-comms,incident-comms; gate_receipt_present=True",
    "AgentFailure: coordinator finished before all specialist/gate stages: "
    "missing_stages=incident-comms,runbook-memory; gate_receipt_present=True",
    "AgentFailure: coordinator finished before all specialist/gate stages: "
    "missing_stages=none; gate_receipt_present=private-value",
])
def test_unrecognized_or_augmented_messages_are_never_reflected(value):
    result = diagnostic(value)
    assert result == {"status": "unclassified_failure", "error_code": "AgentFailure"}
    assert "private-value" not in json.dumps(result)


def test_literal_message_cannot_override_error_class_or_nonfailed_state():
    message = "AgentFailure: agent requested an unbound function"
    assert diagnostic(message, "ValidationError") == {
        "status": "unclassified_failure", "error_code": "ValidationError"}
    assert failure_diagnostic({"status": "completed", "error_code": "AgentFailure",
                               "error_message": message}) == {"status": "not_failed"}
