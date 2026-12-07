"""Independent model-free projection scheduling; never admits or retries paid work."""
import logging
import time

from ..consumer.contracts import ContractError, digest
from ..consumer.storage_contract import IntegrityConflict, LostLease
from ..watch.diagnostics import log_sql_failure
from . import project_case, reduce_case
from .store import OutputIntegrityError

LOGGER = logging.getLogger(__name__)


class WatchOutputsRunner:
    def __init__(self, config, store, analysis_backend, *, monotonic=time.monotonic):
        self.config, self.store, self.analysis_backend = config, store, analysis_backend
        self.monotonic = monotonic

    def tick(self, now=None):
        if not self.config.enabled:
            return {"status": "disabled", "completed": 0, "material_revisions": 0}
        deadline = self.monotonic() + self.config.deadline_seconds
        lease = self.store.acquire(self.config, now)
        if lease is None:
            return {"status": "waiting", "completed": 0, "material_revisions": 0}
        completed, material, error = 0, 0, None
        try:
            for run_key in self.store.source_page(self.config, lease, now):
                if self.monotonic() >= deadline:
                    raise TimeoutError("watch_outputs_deadline")
                prepared = self.store.prepare(self.config, lease, run_key, now)
                if prepared["pending"]:
                    self.store.advance_pending(self.config, lease, run_key, now)
                    continue
                previous = prepared["case"]
                checkpoint = prepared["checkpoint"]
                if (checkpoint and checkpoint.get("source_fingerprint") == digest(prepared["source"])
                        and (previous is None or "human_state" in previous)):
                    self.store.advance_unchanged(self.config, lease, prepared, now)
                    completed += 1
                    continue
                source = prepared["analysis_revision"]
                selectors = {"snapshot_id": source["snapshot_id"], "revision_id": source["revision_id"]}
                profiles = self.analysis_backend.invoke("profile_signals", selectors)
                recovery = self.analysis_backend.invoke("run_analytical_check", {**selectors, "method": "recovery"})
                projection = project_case(
                    self.config.scope, profiles, recovery, source_sequence=source["sequence"],
                    assessment=prepared["assessment"], expected_context=prepared["expected_context"])
                revision = reduce_case(previous["latest_revision"] if previous else None, projection)
                if self.monotonic() >= deadline:
                    raise TimeoutError("watch_outputs_deadline")
                self.store.commit(self.config, lease, prepared, projection, revision, now)
                completed += 1
                material += int(revision is not None)
        except LostLease:
            LOGGER.warning("watch_outputs_projection_lease_lost")
            return {"status": "lease_lost", "completed": completed, "material_revisions": material}
        except TimeoutError:
            error = "watch_outputs_deadline"
        except OutputIntegrityError as exc:
            error = str(exc)
            LOGGER.warning("watch_outputs_projection_invalid code=%s", error)
        except (ContractError, IntegrityConflict):
            error = "watch_outputs_invalid_artifact"
            LOGGER.warning("watch_outputs_projection_invalid code=%s", error)
        except Exception as exc:
            error = "watch_outputs_internal_failure"
            log_sql_failure(exc, "runtime")
            LOGGER.error("watch_outputs_projection_failed type=%s", type(exc).__name__)
        self.store.finish(self.config, lease, error, now)
        return {"status": "error" if error else "projected", "error": error,
                "completed": completed, "material_revisions": material}
