"""Bounded ticks: read, immutable write+verify, then fenced SQL receipt."""
from datetime import datetime, timedelta, timezone
import time

from ..consumer.contracts import ContractError, canonical, utc
from ..consumer.evidence import evidence_ref, verify
from ..consumer.logs import IncompleteQuery, WindowTooLarge
from ..consumer.storage_contract import IntegrityConflict, LostLease
from .diagnostics import log_sql_failure
from .store import WatchIntegrityError, stamp


# AzureLogsTransport uses a 70-second request timeout. Do not start another
# query without its conservative allowance plus evidence/SQL finalization time.
SOURCE_CALL_ALLOWANCE_SECONDS = 75
FINALIZATION_RESERVE_SECONDS = 15
MAX_TICK_SECONDS = 240


class WatchRunner:
    def __init__(self, config, store, evidence, source):
        if source.producer != config.producer or source.workspace_id != config.workspace_id:
            raise ContractError("watch_source_policy_mismatch")
        self.config, self.store, self.evidence, self.source = config, store, evidence, source
        self._state_retry_until = 0.0

    def _state_unavailable(self, error):
        # SQL cannot record its own outage. Bound local retries as well; the
        # durable lease/checkpoint still governs recovery after process restart.
        self._state_retry_until = time.monotonic() + self.config.retry_seconds
        log_sql_failure(error, "runtime")
        return IncompleteQuery("watch_state_unavailable")

    def tick(self, now=None):
        config = self.config
        if not config.enabled:
            return {"schema_version": "watch-tick-v1", "status": "paused", "completed": 0,
                    "splits": 0, "execution_allowed": False}
        if time.monotonic() < self._state_retry_until:
            return {"schema_version": "watch-tick-v1", "status": "waiting", "completed": 0,
                    "splits": 0, "execution_allowed": False, "error": "watch_state_unavailable"}
        try:
            lease = self.store.acquire(config, now)
        except ContractError:
            raise
        except Exception as error:
            raise self._state_unavailable(error) from None
        if lease is None:
            return {"schema_version": "watch-tick-v1", "status": "waiting", "completed": 0,
                    "splits": 0, "execution_allowed": False}
        started = time.monotonic()
        deadline = started + min(MAX_TICK_SECONDS, config.lease_seconds - FINALIZATION_RESERVE_SECONDS)
        completed = splits = 0
        budget_exhausted = False
        stage = "source"
        try:
            for _ in range(config.max_batches_per_tick):
                if deadline - time.monotonic() < SOURCE_CALL_ALLOWANCE_SECONDS + FINALIZATION_RESERVE_SECONDS:
                    budget_exhausted = True
                    break
                interval = self.store.next_interval(config, lease, now)
                if interval is None:
                    break
                self.store.renew(config, lease, now)
                start = max(config.activated_at, utc(interval["start"]) -
                            timedelta(seconds=config.overlap_seconds if interval["depth"] == 0 else 0))
                stage = "source"
                try:
                    batch = self.source.read(start, utc(interval["end"]),
                                             max_rows=config.max_rows,
                                             max_response_bytes=config.max_response_bytes)
                except WindowTooLarge:
                    self.store.split(config, lease, interval, now)
                    splits += 1
                    continue
                captured = utc(now or datetime.now(timezone.utc))
                content = canonical({
                    "schema_version": "watch-evidence-v1", "policy_identity": config.identity,
                    "watch_id": config.watch_id, "policy_version": config.version,
                    "producer_key": config.producer.key, "workspace_id": config.workspace_id,
                    "interval_id": interval["id"], "source_start": stamp(batch.start),
                    "source_end": stamp(batch.end), "captured_at": stamp(captured),
                    "query_complete": True, "coverage": "complete_as_queried",
                    "received_rows": batch.received_rows,
                    "records": [{"observation": item.observation.row,
                                 "ingested_at": stamp(item.ingested_at),
                                 "source_hash": item.observation.source_sha256}
                                for item in batch.records],
                    "IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False,
                    "full_expected_asset_coverage": False,
                })
                stage = "evidence"
                expected = evidence_ref(content)
                reference = self.evidence.put(content)
                if reference != expected:
                    raise IntegrityConflict("watch_evidence_reference_mismatch")
                verify(self.evidence.read(reference), expected)
                stage = "commit"
                self.store.commit(config, lease, interval, batch, reference, captured, now)
                completed += 1
        except LostLease:
            raise LostLease("watch_lease_lost") from None
        except Exception as error:
            if isinstance(error, WatchIntegrityError) and str(error) in (
                    "watch_event_conflict", "watch_run_span_exceeded"):
                raise
            code = ("watch_evidence_failed" if stage == "evidence" else
                    str(error) if isinstance(error, (IncompleteQuery, WatchIntegrityError))
                    else "watch_internal_failure")
            try:
                self.store.fail(config, lease, code, now)
            except LostLease:
                raise LostLease("watch_lease_lost") from None
            except Exception as state_error:
                raise self._state_unavailable(state_error) from None
            raise IncompleteQuery(code if code in (
                "watch_evidence_failed", "watch_source_unavailable", "watch_source_incomplete",
                "watch_source_invalid", "watch_interval_unsplittable", "watch_internal_failure"
            ) else "watch_source_invalid") from None
        finally:
            try:
                self.store.release(config, lease, now)
            except LostLease:
                pass
            except Exception as state_error:
                raise self._state_unavailable(state_error) from None
        return {"schema_version": "watch-tick-v1", "status": "completed", "completed": completed,
                "splits": splits, "budget_exhausted": budget_exhausted,
                "elapsed_seconds": round(time.monotonic() - started, 3), "execution_allowed": False}
