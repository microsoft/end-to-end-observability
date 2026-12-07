import pytest

from agentic_itops.consumer.responses import AgentFailure
from tests.test_portfolio_runtime import analyze, setup


def test_stage_events_bind_each_provider_attempt_without_raw_context(tmp_path):
    runtime, transport, reference, scope, _ = setup(tmp_path)
    events = []
    result = analyze(runtime, reference, scope, event_sink=lambda kind, event: events.append((kind, event)))
    started = [event for kind, event in events if kind == "stage_started"]
    validated = [event for kind, event in events if kind == "stage_validated"]
    intents = [event for kind, event in events if kind == "invocation_intent"]
    returned = [event for kind, event in events if kind == "provider_returned"]
    assert len(started) == len(validated) == 7
    assert len(intents) == len(returned) == len(transport.calls) == 11
    assert {event["stage_attempt_id"] for event in started} == {
        event["stage_attempt_id"] for event in validated}
    assert {event["invocation_id"] for event in intents} == {event["invocation_id"] for event in returned}
    for event in started:
        assert set(event) == {"stage_attempt_id", "agent", "agent_version", "contract_sha256",
                              "input_sha256", "output_contract_version"}
        assert len(event["input_sha256"]) == len(event["contract_sha256"]) == 64
    for event in validated:
        assert event["output"] == result["stage_results"][event["agent"]]["output"]
        assert event["receipt"]["agent"]["version"] == event["agent_version"]
    assert not any(kind == "stage_failed" for kind, _ in events)


def test_late_coordinator_failure_retains_validated_stage_events(tmp_path):
    runtime, _, reference, scope, _ = setup(tmp_path, coordinator_stages=3)
    events = []
    with pytest.raises(AgentFailure, match="before all specialist"):
        analyze(runtime, reference, scope, event_sink=lambda kind, event: events.append((kind, event)))
    assert [event["agent"] for kind, event in events if kind == "stage_validated"] == [
        "industry-signal-pack", "triage-dedup", "runbook-memory", "rca-investigator", "remediation-planner"]
    failed = [event for kind, event in events if kind == "stage_failed"]
    assert len(failed) == 1
    assert failed[0]["agent"] == "ops-orchestrator"
    assert isinstance(failed[0]["error"], AgentFailure)


@pytest.mark.parametrize("boundary,calls,expected_rows", [
    ("stage_started", 0, []), ("invocation_intent", 0, [("reserved", 1)]),
    ("provider_returned", 1, [("settled", 1)]), ("stage_validated", 1, [("settled", 1)]),
])
def test_journal_write_failure_stops_without_paid_retry(tmp_path, boundary, calls, expected_rows):
    runtime, transport, reference, scope, _ = setup(tmp_path)

    def failing_sink(kind, event):
        if kind == boundary:
            raise OSError("journal write failed")

    with pytest.raises(OSError, match="journal write failed"):
        analyze(runtime, reference, scope, event_sink=failing_sink)
    assert len(transport.calls) == calls
    with runtime.ledger.factory() as connection:
        rows = connection.execute("SELECT state, COUNT(*) FROM itops_runtime_call GROUP BY state").fetchall()
        assert rows == expected_rows
