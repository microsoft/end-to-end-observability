"""Fresh-only proactive/reactive eligibility and crash-safe paid-work boundaries."""
from dataclasses import replace
from datetime import timedelta
from contextlib import closing
import sqlite3

import pytest

from agentic_itops.consumer.contracts import ContractError, digest
from agentic_itops.consumer.storage_contract import LostLease
from agentic_itops.consumer.budget import BudgetLedger
from agentic_itops.watch_agent.engine import WatchAgentEngine
from agentic_itops.watch_agent.runner import WatchAgentExecutionError, WatchAgentRunner, semantic_fingerprint
from agentic_itops.watch_agent.store import WatchAgentIntegrityError
from tests.test_watch_agent_store import (
    agent_setup, seed, append_observation, table_count, artifact,
)
from tests.test_watch_analysis_store import analysis_setup
from tests.test_watch_core import setup as collector_setup
from tests.test_watch_analysis_math import START, RUN, series


def test_periodic_proactive_review_without_detector_findings(agent_setup):
    config, store, runner, execute, _, _ = agent_setup
    seed(agent_setup)
    assert runner.tick()["completed"] == 1
    assert execute.calls[0]["findings"] == [] and execute.calls[0]["trigger"] == "periodic"
    for _ in range(4):
        append_observation(agent_setup)
        assert runner.tick()["status"] == "waiting"
    append_observation(agent_setup)
    assert runner.tick()["completed"] == 1
    assert len(execute.calls) == 2 and execute.calls[-1]["trigger"] == "periodic"
    assert execute.calls[-1]["previous_assessment"] is not None
    assert store.read_assessment(config, RUN)["review"]["outdated"] is False


def test_meaningful_change_coalesces_accumulating_counts(agent_setup):
    _, _, runner, execute, _, _ = agent_setup
    seed(agent_setup)
    runner.tick()
    append_observation(agent_setup, bad=True)
    assert runner.tick()["completed"] == 1
    assert execute.calls[-1]["trigger"] == "change"
    append_observation(agent_setup, bad=True)
    assert runner.tick()["status"] == "waiting"
    assert len(execute.calls) == 2


def test_same_evidence_or_old_observations_never_create_activation_spend(agent_setup):
    config, store, runner, execute, setup, _ = agent_setup
    seed(agent_setup)
    inactive_history = replace(config, activated_at=START + timedelta(minutes=15))
    assert WatchAgentRunner(inactive_history, store, setup[1], execute).tick()["status"] == "waiting"
    assert not execute.calls
    runner.tick()
    setup[-1][-1][0] += timedelta(minutes=6)
    setup[2].tick(now=setup[-1][-1][0])
    for _ in range(3):
        runner.tick()
    assert len(execute.calls) == 1
    setup[-1][-1][0] += timedelta(hours=2)
    assert runner.tick()["status"] == "waiting"
    assert len(execute.calls) == 1


@pytest.mark.parametrize("field", ["pack_identity", "revision_id", "snapshot_id"])
def test_pinned_source_mismatch_never_calls_model(agent_setup, field):
    config, store, _, execute, setup, _ = agent_setup
    seed(agent_setup)
    original = setup[1]

    class Corrupt:
        def read_result(self, *args):
            value = original.read_result(*args)
            return {**value, field: "f" * 64}

    with pytest.raises(WatchAgentIntegrityError):
        WatchAgentRunner(config, store, Corrupt(), execute).tick()
    assert not execute.calls and table_count(store, "Reviews") == 0


def test_paid_intent_expiry_surfaces_uncertain_without_retry(agent_setup):
    config, store, runner, execute, setup, _ = agent_setup
    seed(agent_setup)

    def expire(_):
        setup[-1][-1][0] += timedelta(seconds=config.lease_seconds + 1)
        raise LostLease("synthetic host replacement")

    execute.after_intent = expire
    assert runner.tick()["status"] == "superseded"
    restarted = WatchAgentRunner(config, store, setup[1], execute)
    assert restarted.tick()["status"] == "uncertain"
    for _ in range(3):
        restarted.tick()
    assert len(execute.calls) == 1 and table_count(store, "Assessments") == 0
    latest = store.list_assessments(config)["assessments"][0]["latest"]
    assert latest["state"] == "uncertain"


def test_journaled_validation_finalizes_after_expiry_without_model_replay(agent_setup):
    config, store, runner, execute, setup, _ = agent_setup
    seed(agent_setup)

    def expire(_):
        setup[-1][-1][0] += timedelta(seconds=config.lease_seconds + 1)

    execute.after_validated = expire
    assert runner.tick()["status"] == "superseded"
    assert table_count(store, "Assessments") == 0
    restarted = WatchAgentRunner(config, store, setup[1], execute)
    result = restarted.tick()
    assert result["recovered"] == result["completed"] == 1 and result["status"] == "available"
    assert len(execute.calls) == table_count(store, "Assessments") == 1
    assert store.read_assessment(config, RUN)["assessment"]["assessment"]["category"] == "insufficient_evidence"


def test_crash_after_provider_return_is_failed_not_automatically_resubmitted(agent_setup):
    config, store, runner, execute, setup, _ = agent_setup
    seed(agent_setup)

    def expire(_):
        setup[-1][-1][0] += timedelta(seconds=config.lease_seconds + 1)
        raise LostLease("synthetic host replacement")

    execute.after_return = expire
    runner.tick()
    assert runner.tick()["status"] == "failed"
    runner.tick()
    assert len(execute.calls) == 1


def test_return_without_validated_event_is_not_an_assessment(agent_setup):
    _, store, runner, execute, _, _ = agent_setup
    seed(agent_setup)
    execute.no_validation = True
    assert runner.tick()["status"] == "failed"
    assert table_count(store, "Assessments") == 0
    assert len(execute.calls) == 1


def test_unexpected_exception_is_durable_and_not_silently_swallowed(agent_setup):
    config, store, runner, execute, _, _ = agent_setup
    seed(agent_setup)

    def fail(_):
        raise RuntimeError("private provider detail must not escape")

    execute.after_intent = fail
    with pytest.raises(WatchAgentExecutionError, match="^watch_agent_execution_failed$"):
        runner.tick()
    assert store.list_assessments(config)["assessments"][0]["latest"]["state"] == "uncertain"
    assert "private provider" not in str(store.read_history(config, RUN))
    runner.tick()
    assert len(execute.calls) == 1


def test_new_revision_during_review_is_available_but_outdated(agent_setup):
    config, store, runner, execute, _, _ = agent_setup
    seed(agent_setup)
    execute.after_return = lambda _: append_observation(agent_setup)
    assert runner.tick()["completed"] == 1
    saved = store.read_assessment(config, RUN)
    assert saved["review"]["outdated"]
    assert saved["revision_id"] == execute.calls[0]["revision_id"]
    assert saved["review"]["latest_revision_id"] != saved["revision_id"]


def test_latest_failure_keeps_earlier_validated_assessment(agent_setup):
    config, store, runner, execute, _, _ = agent_setup
    seed(agent_setup)
    runner.tick()
    first = store.read_assessment(config, RUN)
    append_observation(agent_setup, bad=True)
    execute.no_validation = True
    assert runner.tick()["status"] == "failed"
    saved = store.read_assessment(config, RUN)
    assert saved["review_id"] == first["review_id"] and saved["review"]["outdated"]
    assert saved["latest_review_id"] != saved["review_id"]
    listing = store.list_assessments(config, RUN)["assessments"][0]
    assert listing["latest"]["state"] == "failed" and listing["available"]["state"] == "available"


def test_semantic_fingerprint_recovery_and_changed_signals_not_numeric_counts():
    base = {"profiles": [{"series_key": "s", "baseline_ready": True, "sample_count": 15}],
            "findings": [{"finding_id": "f", "observed_state": "active", "signals": [
                {"series_key": "s", "deviation_condition": "candidate_anomaly",
                 "episodes": [{"episode_id": "e", "method": "deviation",
                               "observed_state": "active", "evidence_event_ids": ["one"]}]}]}]}
    import copy
    changed = copy.deepcopy(base)
    changed["profiles"][0]["sample_count"] = 90
    changed["findings"][0]["signals"][0]["episodes"][0]["evidence_event_ids"].append("two")
    assert semantic_fingerprint(base) == semantic_fingerprint(changed)
    changed["findings"][0]["observed_state"] = "recovery_observed"
    assert semantic_fingerprint(base) != semantic_fingerprint(changed)


def test_bounded_cursor_visits_runs_without_repeated_paid_review(agent_setup):
    config, store, _, execute, setup, _ = agent_setup
    rows = []
    for number in range(6):
        run_id = f"new-run-{number}"
        rows.extend(dict(value, RunId=run_id, EventId=digest([run_id, value["EventId"]]))
                    for value in series(count=15))
    seed(agent_setup, rows)
    config = replace(config, max_runs_per_tick=2, min_review_spacing_seconds=1)
    reviewed = set()
    for _ in range(9):
        output = WatchAgentRunner(config, store, setup[1], execute).tick()
        assert output["admitted"] <= 1 and output["examined"] <= 2
        if output["completed"]:
            reviewed.add(execute.calls[-1]["run_id"])
        setup[-1][-1][0] += timedelta(seconds=30)
    assert reviewed == {f"new-run-{number}" for number in range(6)}
    assert len(execute.calls) == 6


def test_actual_engine_events_persist_final_validated_envelope(agent_setup):
    from tests.test_watch_agent_engine import (
        LIMITS, NumericalBackend, ScriptedProvider, call, final, assessment, tool_entry,
    )
    config, store, _, _, setup, agent = agent_setup
    seed(agent_setup)
    ledger = BudgetLedger(lambda: sqlite3.connect(store.path, isolation_level=None), LIMITS,
                          "offline-watch-agent-integration", dialect="sqlite-local-test", clock=store.clock)
    ledger.migrate()
    providers = []

    def execute(context, guard, sink):
        revision = setup[1].read_result(config.analysis_config, context["run_id"], context["revision_id"])
        snapshot = setup[1].read_snapshot(config.analysis_config, context["snapshot_id"])
        backend = NumericalBackend(context, revision["result"], snapshot["rows"])

        def conclusion(history):
            entry = tool_entry(history, "profile_signals")
            index, profile = next((i, item) for i, item in enumerate(entry["document"]["profiles"])
                                  if not item.get("baseline_ready"))
            return final(assessment(history, "insufficient_evidence", [profile["series_key"]],
                                    [f"/profiles/{index}/baseline_ready"], entry=entry))

        provider = ScriptedProvider([call("profile_signals", {}), conclusion])
        providers.append(provider)
        return WatchAgentEngine(backend, agent, provider, ledger).execute(context, guard, sink)

    result = WatchAgentRunner(config, store, setup[1], execute).tick()
    assert result["status"] == "available"
    saved = store.read_assessment(config, RUN)
    assert saved["assessment"]["assessment"]["category"] == "insufficient_evidence"
    assert len(providers[0].calls) == 2
    journal = store.read_review(config, result["review_id"], include_events=True)["events"]
    assert [event["kind"] for event in journal].count("invocation_intent") == 2
    assert journal[-1]["kind"] == "stage_validated"
    assert journal[-1]["output"] == saved["assessment"]
    assert ledger.inspect_workflow(result["review_id"])["api_calls"] == 2


def test_partial_assessment_write_recovers_atomically_without_reinvoking(agent_setup):
    config, store, runner, execute, setup, _ = agent_setup
    seed(agent_setup)
    with closing(sqlite3.connect(store.path)) as connection:
        connection.execute("CREATE TRIGGER reject_available BEFORE UPDATE ON WatchAgentReviews "
                           "WHEN NEW.state='available' BEGIN SELECT RAISE(ABORT,'synthetic SQL outage'); END")
        connection.commit()
    with pytest.raises(WatchAgentExecutionError, match="watch_agent_state_unavailable"):
        runner.tick()
    assert table_count(store, "Assessments") == 0 and len(execute.calls) == 1
    with closing(sqlite3.connect(store.path)) as connection:
        connection.execute("DROP TRIGGER reject_available")
        connection.commit()
    assert WatchAgentRunner(config, store, setup[1], execute).tick()["completed"] == 1
    assert len(execute.calls) == table_count(store, "Assessments") == 1


def test_continuous_new_runs_both_sides_remain_fair_and_bounded(agent_setup):
    config, store, _, execute, setup, _ = agent_setup
    expected = {"original-a", "original-b"}

    def run_rows(name):
        return [dict(value, RunId=name, EventId=digest([name, value["EventId"]]))
                for value in series(count=15)]

    seed(agent_setup, run_rows("original-a") + run_rows("original-b"))
    config = replace(config, max_runs_per_tick=3, min_review_spacing_seconds=1)
    runner = WatchAgentRunner(config, store, setup[1], execute)
    runner.tick()
    for iteration in range(3):
        cursor = store.status(config)["cursor"]
        names = []
        for arm in ("lower", "upper"):
            for nonce in range(10000):
                name = f"arriving-{iteration}-{arm}-{nonce}"
                key = digest([config.producer.key, name, "midstream"])
                if (key < cursor if arm == "lower" else key > cursor):
                    names.append(name)
                    break
            else:
                pytest.fail("could not construct run on requested cursor side")
        expected.update(names)
        original = setup[-1]
        for name in names:
            for value in run_rows(name):
                original[3].add(value, original[-1][0])
        original[-1][0] += timedelta(minutes=1)
        original[4].tick(now=original[-1][0])
        for _ in range(3):
            setup[2].tick(now=original[-1][0])
        output = runner.tick()
        assert output["admitted"] <= 1 and output["examined"] <= 3
    for _ in range(12):
        setup[-1][-1][0] += timedelta(seconds=10)
        output = WatchAgentRunner(config, store, setup[1], execute).tick()
        assert output["admitted"] <= 1 and output["examined"] <= 3
    assert {context["run_id"] for context in execute.calls} == expected
    assert len(execute.calls) == len(expected)


def test_expired_worker_cannot_append_or_commit_after_replacement(agent_setup):
    config, store, runner, _, setup, _ = agent_setup
    seed(agent_setup)
    old = store.acquire(config)
    candidate = store.source_page(config, old)[0]
    review = store.admit(config, old, *runner._candidate_context(candidate, store.server_time(config, old)))
    store.start(config, old, review["review_id"])
    setup[-1][-1][0] += timedelta(seconds=config.lease_seconds + 1)
    replacement = store.acquire(config)
    assert replacement.fence > old.fence
    store.recover(config, replacement)
    with pytest.raises(LostLease):
        store.append_event(config, old, review["review_id"], "invocation_intent", {"invocation_id": "old"})
    with pytest.raises(LostLease):
        store.finalize(config, old, review["review_id"])
    assert table_count(store, "Events") == table_count(store, "Assessments") == 0
    store.release(config, replacement)


def test_invalid_provider_assessment_is_not_committed_or_retried(agent_setup):
    config, store, _, _, setup, _ = agent_setup
    seed(agent_setup)
    calls = []

    def invalid(context, guard, sink):
        calls.append(context)
        invocation = "invalid-provider-output"
        sink("invocation_intent", {"invocation_id": invocation})
        sink("provider_returned", {"invocation_id": invocation, "provider_status": "completed"})
        value = artifact(config, context, invocation)
        value["assessment"]["category"] = "private model value must not be retained"
        value["receipts"][0]["output_sha256"] = digest(value["assessment"])
        sink("stage_validated", {"invocation_id": invocation, "validated_assessment": value})
        return value

    runner = WatchAgentRunner(config, store, setup[1], invalid)
    assert runner.tick()["status"] == "failed"
    runner.tick()
    assert len(calls) == 1 and table_count(store, "Assessments") == 0
    latest = store.list_assessments(config)["assessments"][0]["latest"]
    assert latest["error"] == "watch_agent_invalid_output"
    assert "private model value" not in str(store.read_review(config, latest["review_id"]))


def test_unexpected_post_validation_failure_is_visible_but_valid_artifact_retained(agent_setup):
    config, store, runner, execute, _, _ = agent_setup
    seed(agent_setup)

    def fail(_):
        raise RuntimeError("private implementation detail")

    execute.after_validated = fail
    with pytest.raises(WatchAgentExecutionError, match="watch_agent_post_validation_failure"):
        runner.tick()
    assert store.read_assessment(config, RUN) is not None
    assert runner.tick()["status"] == "waiting"
    assert len(execute.calls) == 1


def test_historical_runs_are_filtered_before_loading_immutable_documents(agent_setup):
    config, store, _, execute, _, _ = agent_setup
    seed(agent_setup)

    class Forbidden:
        def read_result(self, *_):
            pytest.fail("historical document should not be materialized for activation")

    future = replace(config, activated_at=START + timedelta(minutes=15))
    assert WatchAgentRunner(future, store, Forbidden(), execute).tick()["status"] == "waiting"
    assert not execute.calls


def test_execute_guard_remaining_seconds_includes_source_scan_time(agent_setup, monkeypatch):
    from types import SimpleNamespace
    from agentic_itops.watch_agent import runner as runner_module

    _, _, runner, executor, _, _ = agent_setup
    seed(agent_setup)
    monotonic = [1000.0]
    monkeypatch.setattr(runner_module, "time", SimpleNamespace(monotonic=lambda: monotonic[0]))
    prepare = runner._candidate_context

    def expensive_scan(*args):
        monotonic[0] += 35
        return prepare(*args)

    def bounded_execute(context, guard, sink):
        assert guard.remaining_seconds() == 55
        monotonic[0] += 10
        assert guard.remaining_seconds() == 45
        result = executor(context, guard, sink)
        monotonic[0] += 46
        assert guard.remaining_seconds() == 0
        with pytest.raises(TimeoutError, match="watch_agent_deadline_exceeded"):
            guard()
        return result

    runner._candidate_context = expensive_scan
    runner.execute = bounded_execute
    assert runner.tick()["completed"] == 1
