"""Durable isolated execution, recovery, no blind paid replay, and bounded work."""
from dataclasses import dataclass, replace
from datetime import timedelta

import pytest

from agentic_itops.consumer.contracts import ContractError, digest
from agentic_itops.consumer.responses import AgentFailure
from agentic_itops.watch_recipes.runner import WatchRecipeRunner
from tests.test_watch_recipes_store import StoreConfig, recipe_store


@dataclass(frozen=True)
class RunnerConfig(StoreConfig):
    plan: dict = None
    cases: list = None
    approval: dict = None


class Executor:
    def __init__(self):
        self.calls = []
        self.after_intent = self.after_validated = lambda: None

    def __call__(self, context, guard, sink):
        self.calls.append(context)
        invocation = digest([context["job_id"], "test-paid-call"])[:32]
        guard()
        sink("invocation_intent", {"invocation_id": invocation})
        self.after_intent()
        sink("provider_returned", {"invocation_id": invocation})
        output = {"job_id": context["job_id"], "input_sha256": digest(context), "checked": True}
        sink("stage_validated", {"invocation_id": invocation, "validated_result": output})
        self.after_validated()
        return output


@pytest.fixture
def recipe_runner(recipe_store):
    base, store, plan, cases, approval, clock, _ = recipe_store
    config = RunnerConfig(**vars(base), plan=plan, cases=cases, approval=approval)
    executor = Executor()
    prepared = []

    def prepare(case, job_id, guard):
        guard()
        prepared.append(case)
        return {"job_id": job_id, "case_id": case["case_id"], "source": "frozen-test-input"}

    def validate(job, context, output):
        if output != {"job_id": job["job_id"], "input_sha256": digest(context), "checked": True}:
            raise ContractError("test-invalid-output")

    runner = WatchRecipeRunner(config, store, executor, prepare=prepare, validate_result=validate)
    return config, store, runner, executor, prepared, clock


def test_recipe_disabled_runner_zero_io():
    config = RunnerConfig("f" * 64, enabled=False)
    runner = WatchRecipeRunner(config, object(), object(), prepare=object(), validate_result=object())
    assert runner.tick() == {"status": "paused", "processed": 0}


def test_recipe_tick_one_case_and_exact_duplicate_does_not_pay_again(recipe_runner):
    config, store, runner, executor, prepared, _ = recipe_runner
    first = runner.tick()
    assert first["status"] == "available" and first["processed"] == 1
    assert runner.tick()["processed"] == 0
    assert len(executor.calls) == len(prepared) == 1
    retained = store.read_job(config, first["job_id"])
    assert retained["state"] == "available" and retained["artifact"]["checked"] is True
    assert [item["kind"] for item in retained["events"]] == [
        "input_pinned", "invocation_intent", "provider_returned", "stage_validated"]


def test_recipe_continues_bounded_case_order_without_starvation(recipe_runner):
    base, store, old, executor, _, _ = recipe_runner
    cases = [{"case_id": f"case-{index}", "context_sha256": digest(index)} for index in range(6)]
    plan = {**base.plan, "test_cases": cases}
    config = replace(base, plan_id=digest(plan), plan=plan, cases=cases)
    runner = WatchRecipeRunner(config, store, executor, prepare=old.prepare, validate_result=old.validate_result)
    for index in range(6):
        assert runner.tick()["processed"] == 1
        assert len(executor.calls) == index + 1
    assert runner.tick()["processed"] == 0
    assert [context["case_id"] for context in executor.calls] == [case["case_id"] for case in cases]


def test_recipe_provider_intent_crash_retains_uncertainty_and_never_retries(recipe_runner):
    config, store, runner, executor, _, _ = recipe_runner

    def crash():
        raise TimeoutError("no trusted provider return")

    executor.after_intent = crash
    first = runner.tick()
    assert first["status"] == "uncertain"
    assert store.read_job(config, first["job_id"])["error"] == "provider_outcome_unknown"
    assert runner.tick()["processed"] == 0 and len(executor.calls) == 1


def test_recipe_lease_expiry_after_validation_recovers_without_paid_replay(recipe_runner):
    config, store, runner, executor, prepared, clock = recipe_runner
    executor.after_validated = lambda: clock.__setitem__(0, clock[0] + timedelta(seconds=config.lease_seconds + 1))
    first = runner.tick()
    assert first["status"] == "superseded"
    second = runner.tick()
    assert second["status"] == "available" and second["recovered"] is True
    assert len(executor.calls) == len(prepared) == 1
    assert store.read_job(config, first["job_id"])["state"] == "available"


def test_recipe_interrupted_return_without_validation_is_failed_not_replayed(recipe_runner):
    config, store, runner, executor, _, clock = recipe_runner
    store.seed(config, config.plan, config.cases, config.approval)
    lease = store.acquire(config)
    job = store.claim(config, lease)
    store.append_event(config, lease, job["job_id"], "invocation_intent", {"invocation_id": "paid"})
    store.append_event(config, lease, job["job_id"], "provider_returned", {"invocation_id": "paid"})
    clock[0] += timedelta(seconds=config.lease_seconds + 1)
    recovered = runner.tick()
    assert recovered["status"] == "failed"
    assert executor.calls == []
    assert store.read_job(config, job["job_id"])["artifact"] is None


def test_recipe_invalid_output_never_gets_validated_event_or_available_state(recipe_runner):
    config, store, original, _, _, _ = recipe_runner

    def execute(context, guard, sink):
        sink("invocation_intent", {"invocation_id": "paid"})
        sink("provider_returned", {"invocation_id": "paid"})
        sink("stage_validated", {"invocation_id": "paid", "validated_result": {"wrong": True}})

    runner = WatchRecipeRunner(config, store, execute, prepare=original.prepare,
                               validate_result=original.validate_result)
    result = runner.tick()
    assert result["status"] == "failed"
    retained = store.read_job(config, result["job_id"])
    assert retained["artifact"] is None
    assert not any(event["kind"] == "stage_validated" for event in retained["events"])


def test_recipe_partial_validated_write_rolls_back_without_paid_replay(recipe_runner, monkeypatch):
    config, store, runner, executor, _, _ = recipe_runner
    original = store._save_job
    failed = []

    def fail_once(cursor, job):
        if job["journal_count"] == 4 and not failed:
            failed.append(True)
            raise OSError("synthetic SQL write interruption")
        return original(cursor, job)

    monkeypatch.setattr(store, "_save_job", fail_once)
    with pytest.raises(OSError):
        runner.tick()
    job = store.read_plan(config, config.plan_id)["jobs"][0]
    assert job["state"] == "failed" and job["result"] is None
    assert [event["kind"] for event in store.events(config, job["job_id"])] == [
        "input_pinned", "invocation_intent", "provider_returned"]
    assert runner.tick()["processed"] == 0 and len(executor.calls) == 1


def test_recipe_unexpected_errors_are_recorded_and_propagated_not_swallowed(recipe_runner):
    config, store, original, _, _, _ = recipe_runner

    def unexpected(context, guard, sink):
        raise RuntimeError("test programmer bug")

    runner = WatchRecipeRunner(config, store, unexpected, prepare=original.prepare,
                               validate_result=original.validate_result)
    with pytest.raises(RuntimeError, match="programmer"):
        runner.tick()
    job = store.read_plan(config, config.plan_id)["jobs"][0]
    assert job["state"] == "failed" and job["error"] == "execution_failed"


def test_recipe_deadline_includes_prepare_and_exposes_remaining(recipe_runner, monkeypatch):
    config, store, old, executor, _, _ = recipe_runner
    now = [10.0]
    monkeypatch.setattr("agentic_itops.watch_recipes.runner.time.monotonic", lambda: now[0])

    def prepare(case, job_id, guard):
        assert guard.remaining_seconds() == 90
        now[0] += 91
        return {"job_id": job_id}

    runner = WatchRecipeRunner(config, store, executor, prepare=prepare, validate_result=old.validate_result)
    result = runner.tick()
    assert result["status"] == "failed" and not executor.calls
    assert store.read_job(config, result["job_id"])["error"] == "deadline_exceeded"


def test_recipe_comparison_is_separate_terminal_tick_with_all_failures_explicit(recipe_runner):
    base, store, old, executor, _, _ = recipe_runner
    plan = {**base.plan, "kind": "evaluation"}
    config = replace(base, mode="evaluation", plan=plan, plan_id=digest(plan))
    comparisons = []

    def compare(manifest, outcomes):
        comparisons.append(outcomes)
        return {"plan_id": digest(manifest), "outcomes": [{"state": item["state"]} for item in outcomes],
                "promotion_authorized": False}

    runner = WatchRecipeRunner(config, store, executor, prepare=old.prepare,
                               validate_result=old.validate_result, compare=compare)
    assert runner.tick()["processed"] == 1
    assert comparisons == []
    assert runner.tick()["comparison_created"]
    assert not runner.tick()["comparison_created"] and len(comparisons) == 1
    assert len(executor.calls) == 1
    assert store.read_comparison(config, config.plan_id)["comparison"]["promotion_authorized"] is False
