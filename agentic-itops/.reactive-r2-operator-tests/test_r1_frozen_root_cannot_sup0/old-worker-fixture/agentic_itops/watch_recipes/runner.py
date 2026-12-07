"""One isolated, operator-approved case per tick; no uncertain paid replay."""
from copy import deepcopy
import time

from jsonschema import ValidationError

from ..consumer.budget import BudgetExceeded
from ..consumer.contracts import ContractError, digest
from ..consumer.responses import AgentFailure
from ..consumer.storage_contract import IntegrityConflict, LostLease


class WatchRecipeRunner:
    def __init__(self, config, store, execute, *, prepare, validate_result, compare=None):
        self.config, self.store, self.execute = config, store, execute
        self.prepare, self.validate_result, self.compare = prepare, validate_result, compare

    def _guard(self, deadline, lease, job_id):
        def guard():
            if time.monotonic() >= deadline:
                raise TimeoutError("watch_recipe_deadline_exceeded")
            self.store.guard(self.config, lease, job_id)
        guard.remaining_seconds = lambda: max(0.0, deadline - time.monotonic())
        return guard

    def _input(self, events):
        pinned = [item for item in events if item["kind"] == "input_pinned"]
        if len(pinned) != 1:
            raise IntegrityConflict("watch_recipe_pinned_input_missing")
        reference = self.store.read_artifact(self.config, pinned[0]["artifact"])["context_reference"]
        return self.store.read_artifact(self.config, reference)

    def _finalize(self, lease, job, events, context, returned=None):
        validated = [item for item in events if item["kind"] == "stage_validated"]
        if len(validated) != 1:
            raise ContractError("watch_recipe_validated_event_missing")
        event = self.store.read_artifact(self.config, validated[0]["artifact"])
        result = event.get("validated_result")
        self.validate_result(job, context, result)
        if returned is not None and digest(returned) != digest(result):
            raise IntegrityConflict("watch_recipe_returned_result_differs")
        self.store.complete(self.config, lease, job["job_id"], result,
                            validated_event_id=validated[0]["event_id"])

    def _comparison(self, lease, deadline):
        config = self.config
        if config.mode != "evaluation" or self.compare is None:
            return False
        prior = self.store.read_comparison(config, config.plan_id)
        if prior["available"]:
            return False
        plan = self.store.read_plan(config, config.plan_id)
        outcomes = []
        for job in plan["jobs"]:
            if time.monotonic() >= deadline:
                raise TimeoutError("watch_recipe_deadline_exceeded")
            if job["state"] not in ("available", "failed", "uncertain"):
                return False
            outcomes.append(self.store.read_job(config, job["job_id"]))
        comparison = self.compare(config.plan, outcomes)
        self.store.record_comparison(config, lease, comparison)
        return True

    def tick(self):
        config = self.config
        if not config.enabled:
            return {"status": "paused", "processed": 0}
        deadline = time.monotonic() + config.deadline_seconds
        self.store.seed(config, config.plan, config.cases, config.approval)
        if time.monotonic() >= deadline:
            return {"status": "deadline_exceeded", "processed": 0}
        lease = self.store.acquire(config)
        if lease is None:
            return {"status": "leased", "processed": 0}
        job = None
        try:
            job = self.store.claim(config, lease)
            if job is None:
                compared = self._comparison(lease, deadline)
                return {"status": "complete", "processed": 0, "comparison_created": compared}
            job_id = job["job_id"]
            guard = self._guard(deadline, lease, job_id)
            guard()
            events = self.store.events(config, job_id)
            if job["recovering"]:
                if any(event["kind"] == "stage_validated" for event in events):
                    context = self._input(events)
                    self._finalize(lease, job, events, context)
                    return {"status": "available", "processed": 1, "recovered": True, "job_id": job_id}
                state = self.store.fail(config, lease, job_id, "interrupted")
                return {"status": state, "processed": 1, "job_id": job_id}
            case = self.store.read_artifact(config, job["input"])
            context = self.prepare(case, job_id, guard)
            guard()
            reference = self.store.put_artifact(config, context)
            self.store.append_event(config, lease, job_id, "input_pinned", {"context_reference": reference})

            def sink(kind, supplied):
                guard()
                event = deepcopy(supplied)
                if kind == "stage_validated":
                    self.validate_result(job, context, event.get("validated_result"))
                if kind in ("stage_failed", "workflow_failed"):
                    error = event.get("error")
                    event = {key: event[key] for key in (
                        "stage_attempt_id", "agent", "agent_version", "contract_sha256",
                        "profile_sha256", "invocation_id", "failure_diagnostic",
                    ) if key in event}
                    event["error"] = type(error).__name__ if isinstance(error, BaseException) else "execution_failed"
                self.store.append_event(config, lease, job_id, kind, event)

            result = self.execute(context, guard, sink)
            guard()
            self._finalize(lease, job, self.store.events(config, job_id), context, returned=result)
            return {"status": "available", "processed": 1, "recovered": False, "job_id": job_id}
        except LostLease:
            return {"status": "superseded", "processed": 0, "job_id": job["job_id"] if job else None}
        except Exception as error:
            state = "failed"
            if job:
                code = ("budget_exhausted" if isinstance(error, BudgetExceeded) else
                        "deadline_exceeded" if isinstance(error, TimeoutError) else "execution_failed")
                try:
                    state = self.store.fail(config, lease, job["job_id"], code)
                except LostLease:
                    state = "superseded"
            if not isinstance(error, (ContractError, IntegrityConflict, BudgetExceeded, AgentFailure,
                                      TimeoutError, ValidationError)):
                raise
            return {"status": state, "processed": 0, "job_id": job["job_id"] if job else None}
        finally:
            try:
                self.store.release(config, lease)
            except LostLease:
                pass
