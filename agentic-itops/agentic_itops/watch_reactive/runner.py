import logging
import time
from datetime import datetime, timezone

from ..consumer.contracts import ContractError, canonical
from ..consumer.budget import BudgetExceeded
from ..consumer.responses import AgentFailure
from ..portfolio_schemas import PortfolioError
from ..consumer.storage_contract import IntegrityConflict, LostLease
from ..watch_outputs.contracts import SAFETY

LOGGER = logging.getLogger(__name__)


class WatchReactiveRunner:
    def __init__(self, config, store=None, executor=None, *, configuration=None, build_guard=None,
                 projector=None, postmortems=None, monotonic=time.monotonic,
                 clock=lambda: datetime.now(timezone.utc)):
        self.config, self.store, self.executor = config, store, executor
        self.configuration = configuration or (lambda: config)
        self.build_guard = build_guard
        self.projector = projector
        self.postmortems = postmortems
        self.monotonic, self.clock = monotonic, clock

    def coordinated_tick(self, stages=(), model_free=None, *, monotonic=time.monotonic):
        active = self.configuration()
        idle = {"status": "idle", "admitted": 0, "completed": 0, **SAFETY}
        if not active.enabled:
            return model_free() if model_free is not None else self.tick()
        if self.build_guard is None:
            raise ContractError("watch_reactive_build_guard_required")
        self.build_guard(active)
        lease = self.store.acquire_pipeline(active, model_free=model_free is not None)
        if lease is None:
            return {**idle, "pipeline": "busy_or_unauthorized"}
        started = monotonic()
        try:
            if model_free is not None:
                self.store.pipeline_guard(active, lease)
                return model_free()
            for name, stage in stages:
                self.store.pipeline_guard(active, lease)
                result = stage()
                elapsed = monotonic() - started
                LOGGER.info("watch_reactive_pipeline %s", canonical({
                    "watch_id": active.watch_id, "stage": name,
                    "elapsed_seconds": elapsed, "result": result}).decode())
                self.store.pipeline_guard(active, lease)
                healthy = (result.get("status") == ("completed" if name == "analysis" else "projected")
                           and not result.get("error") and not result.get("budget_exhausted")
                           and not result.get("rejected"))
                if elapsed >= 40 or not healthy:
                    return {**idle, "pipeline": "preparation_incomplete", "stage": name}
            return self.tick(pipeline=lease)
        finally:
            try:
                self.store.pipeline_guard(active, lease, release=True)
            except LostLease:
                LOGGER.warning("watch_reactive_pipeline_release_superseded watch_id=%s", active.watch_id)

    def tick(self, *, pipeline=None):
        active = self.configuration()
        if not active.enabled:
            return {"status": "disabled", "admitted": 0, "completed": 0, **SAFETY}
        if self.build_guard is None:
            raise ContractError("watch_reactive_build_guard_required")
        self.build_guard(active)
        claim = self.store.claim(active)
        if claim is None:
            if self.postmortems is not None and active.execution_enabled:
                drafted = self._postmortem(active, pipeline)
                if drafted is not None:
                    return {"status": "idle", "admitted": 0, "completed": 0, "postmortem": drafted, **SAFETY}
            return {"status": "idle", "admitted": 0, "completed": 0, **SAFETY}
        if not active.execution_enabled:
            result = self.store.finish(active, claim, "blocked", "execution_disabled_no_retry")
            return {"status": "blocked", "admitted": 1, "completed": 0,
                    "investigation": result, **SAFETY}

        def guard():
            current = self.configuration()
            if current.identity != active.identity:
                raise ContractError("watch_reactive_configuration_changed")
            self.build_guard(current)
            if pipeline is not None:
                self.store.pipeline_guard(current, pipeline)
            return self.store.guard(current, claim)

        guard.remaining_seconds = guard
        try:
            guard()
            candidate = self.store.candidate(active, claim)
            # This durable marker precedes credential, SDK, retrieval and model work.
            self.store.intent(active, claim)
            result = self.executor(active, claim, candidate, guard)
            guard()
            self.store.event(active, claim, "investigation_result", result)
            status = "completed" if result["status"] == "completed" else "incomplete"
            retained = self.store.finish(active, claim, status)
            if status == "completed" and self.projector is not None:
                try:
                    self.projector(result, candidate)
                except Exception as exc:
                    # Review registration is retryable by operators and never changes the investigation.
                    LOGGER.warning("watch_reactive_review_projection_failed watch_id=%s error=%s",
                                   active.watch_id, type(exc).__name__)
        except (ContractError, IntegrityConflict, LostLease, AgentFailure,
                BudgetExceeded, ValidationError, PortfolioError) as exc:
            self.store.event(active, claim, "workflow_failed", {"error": exc})
            retained = self.store.finish(active, claim, "failed", type(exc).__name__)
        except Exception as exc:
            # Transport failures may have consumed money. Never automatically retry.
            self.store.event(active, claim, "workflow_failed", {"error": exc})
            retained = self.store.finish(active, claim, "uncertain", type(exc).__name__)
        return {"status": retained["state"], "admitted": 1,
                "completed": int(retained["state"] == "completed"),
                "investigation": retained, **SAFETY}

    POSTMORTEM_SECONDS = 900

    def _postmortem(self, active, pipeline):
        """Idle ticks draft postmortems for human-closed incidents (best effort)."""
        deadline = self.monotonic() + self.POSTMORTEM_SECONDS

        def guard():
            current = self.configuration()
            if current.identity != active.identity:
                raise ContractError("watch_reactive_configuration_changed")
            self.build_guard(current)
            if pipeline is not None:
                self.store.pipeline_guard(current, pipeline)
            if not current.authorized(self.clock(), paid=True):
                raise ContractError("watch_reactive_postmortem_unauthorized")
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                raise BudgetExceeded("watch_reactive_postmortem_deadline")
            return remaining

        guard.remaining_seconds = guard
        try:
            outcome = self.postmortems(active, guard)
        except Exception as exc:
            LOGGER.warning("watch_reactive_postmortem_failed watch_id=%s error=%s: %s",
                           active.watch_id, type(exc).__name__, str(exc)[:600])
            return {"status": "failed", "error": type(exc).__name__}
        if outcome is not None:
            LOGGER.info("watch_reactive_postmortem %s", canonical({"watch_id": active.watch_id, **outcome}).decode())
        return outcome
from jsonschema import ValidationError
