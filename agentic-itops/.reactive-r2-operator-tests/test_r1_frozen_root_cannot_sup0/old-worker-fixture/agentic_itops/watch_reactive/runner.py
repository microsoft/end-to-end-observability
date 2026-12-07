from ..consumer.contracts import ContractError
from ..consumer.budget import BudgetExceeded
from ..consumer.responses import AgentFailure
from ..portfolio_schemas import PortfolioError
from ..consumer.storage_contract import IntegrityConflict, LostLease
from ..watch_outputs.contracts import SAFETY


class WatchReactiveRunner:
    def __init__(self, config, store=None, executor=None, *, configuration=None, build_guard=None):
        self.config, self.store, self.executor = config, store, executor
        self.configuration = configuration or (lambda: config)
        self.build_guard = build_guard

    def tick(self):
        active = self.configuration()
        if not active.enabled:
            return {"status": "disabled", "admitted": 0, "completed": 0, **SAFETY}
        if self.build_guard is None:
            raise ContractError("watch_reactive_build_guard_required")
        self.build_guard(active)
        claim = self.store.claim(active)
        if claim is None:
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
from jsonschema import ValidationError
