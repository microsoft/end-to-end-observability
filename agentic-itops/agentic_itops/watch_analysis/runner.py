"""Bounded analysis ticks; verified immutable input, pure compute, fenced commit."""
from datetime import datetime, timedelta, timezone
import time

from ..consumer.contracts import ContractError, Observation, digest, strict_json, utc
from ..consumer.evidence import verify
from ..consumer.storage_contract import EvidenceRef, IntegrityConflict, LostLease
from ..watch.diagnostics import log_sql_failure
from .analytics import analyze_snapshot
from .store import AnalysisIntegrityError, ERRORS, OVERLAY, stamp


class _BudgetExhausted(Exception):
    pass


class AcceptedEvidenceAdapter:
    """Read-only Blob adapter; injected reader must enforce a bounded I/O timeout.

    A receipt may accept a previously audit-only event. Its accepted_receipt_id,
    not the event's original receipt_id, is the authority for retained raw rows.
    TimeGenerated can legitimately differ on duplicate delivery; source hash is
    M1's documented duplicate identity, not the original observation hash.
    """

    def __init__(self, config, store, evidence):
        self.config, self.store, self.evidence = config, store, evidence

    def load(self, event, cache, budget, deadline):
        config = self.config
        retained = self.store.accepted_reference(config, event)
        cached = self.store.cached_event(config, event)
        if cached is not None:
            if (cached["event"] != event or cached["retained"] != retained
                    or digest(cached["row"]) != cached["row_sha256"]):
                raise AnalysisIntegrityError("analysis_evidence_invalid")
            self._validate_row(event, cached["row"])
            return cached
        reference = EvidenceRef(**retained["reference"])
        if reference.key not in cache:
            if reference.byte_length > config.max_evidence_bytes_per_tick:
                raise AnalysisIntegrityError("analysis_bounds_exceeded")
            if (budget["reads"] >= config.max_blob_reads_per_tick
                    or budget["bytes"] + reference.byte_length > config.max_evidence_bytes_per_tick
                    or time.monotonic() >= deadline):
                raise _BudgetExhausted()
            budget["reads"] += 1
            budget["bytes"] += reference.byte_length
            try:
                content = verify(self.evidence.read(reference), reference)
            except (IntegrityConflict, ContractError):
                raise AnalysisIntegrityError("analysis_evidence_invalid") from None
            except Exception:
                raise AnalysisIntegrityError("analysis_evidence_unavailable") from None
            packet = strict_json(content)
            receipt = retained["receipt"]
            if (packet.get("schema_version") != "watch-evidence-v1"
                    or packet.get("policy_identity") != config.watch_config.identity
                    or packet.get("watch_id") != config.source_watch_id
                    or packet.get("policy_version") != config.watch_config.version
                    or packet.get("producer_key") != config.producer.key
                    or packet.get("workspace_id") != config.watch_config.workspace_id
                    or packet.get("interval_id") != retained["interval"]["id"]
                    or packet.get("query_complete") is not True
                    or packet.get("coverage") != "complete_as_queried"
                    or packet.get("IsSynthetic") is not True
                    or packet.get("OperationalUse") != "prohibited"
                    or packet.get("execution_allowed") is not False
                    or packet.get("source_start") != receipt["source_start"]
                    or packet.get("source_end") != receipt["source_end"]
                    or packet.get("captured_at") != receipt["captured_at"]
                    or packet.get("received_rows") != receipt["received_rows"]
                    or type(packet.get("records")) is not list
                    or len(packet["records"]) != receipt["received_rows"]
                    or len(packet["records"]) > config.watch_config.max_rows):
                raise AnalysisIntegrityError("analysis_evidence_invalid")
            cache[reference.key] = packet
        packet = cache[reference.key]
        matches = []
        for record in packet["records"]:
            if time.monotonic() >= deadline:
                raise _BudgetExhausted()
            if (record.get("source_hash") != event["source_hash"]
                    or record.get("observation", {}).get("EventId") != event["metadata"].get("event_id")):
                continue
            observation = self._validate_row(event, record["observation"])
            if not utc(packet["source_start"]) <= utc(record["ingested_at"]) < utc(packet["source_end"]):
                raise AnalysisIntegrityError("analysis_evidence_invalid")
            matches.append((utc(record["ingested_at"]), observation.sha256, observation.row))
        if not matches:
            raise AnalysisIntegrityError("analysis_evidence_invalid")
        matches.sort(key=lambda item: (item[0], item[1]))
        row = matches[0][2]
        return {"event": event, "retained": retained, "row": row, "row_sha256": digest(row),
                "accepted_ingested_at": stamp(matches[0][0]),
                "duplicate_deliveries_in_receipt": len(matches) - 1,
                "original_observation_hash_matches": digest(row) == event["metadata"]["observation_hash"]}

    def _validate_row(self, event, row):
        config = self.config
        try:
            observation = Observation.parse(config.producer, row)
            if (row["Surface"] != "midstream" or row["Domain"] != "midstream"
                    or observation.event_key != event["event_key"]
                    or observation.source_sha256 != event["source_hash"]
                    or row["EventId"] != event["metadata"]["event_id"]
                    or digest([config.producer.key, row["RunId"], row["Surface"]])
                    != event["metadata"]["run_key"]):
                raise ValueError()
            return observation
        except (ContractError, ValueError, TypeError, KeyError):
            raise AnalysisIntegrityError("analysis_evidence_invalid") from None


def meaningful_reference(config, snapshot, now):
    """Freeze at semantic boundaries, not an endless wall-clock revision stream."""
    start = utc(snapshot["baseline_start"])
    latest = max(utc(row["ObservedAt"]) for row in snapshot["rows"])
    earliest = min(start, min(utc(row["ObservedAt"]) for row in snapshot["rows"]))
    upper = earliest + timedelta(seconds=config.max_run_span_seconds)
    if latest > upper or latest > now:
        raise AnalysisIntegrityError("analysis_bounds_exceeded")
    policies = [config.pack.policy(signal) for signal in config.pack.signals]
    gap = max(policy.maximum_gap_seconds for policy in policies)
    baseline = start + timedelta(seconds=max(policy.baseline_seconds for policy in policies))
    last_by_series = {}
    for row in snapshot["rows"]:
        payload = row["Payload"]
        key = (row["EntityId"], row["LocationId"], row["RecordType"],
               payload.get("measurement"), payload.get("unit"), payload.get("tag_id"), payload.get("phase"))
        last_by_series[key] = max(last_by_series.get(key, start), utc(row["ObservedAt"]))
    candidates = [max(latest, start + timedelta(microseconds=1)), baseline]
    candidates.extend(value + timedelta(seconds=gap + 1) for value in last_by_series.values())
    eligible = [min(value, upper) for value in candidates if latest <= min(value, upper) <= now]
    if not eligible:
        raise AnalysisIntegrityError("analysis_source_incomplete")
    return max(eligible)


class WatchAnalysisRunner:
    def __init__(self, config, store, evidence, *, analyze=analyze_snapshot):
        self.config, self.store, self.evidence, self.analyze = config, store, evidence, analyze
        self.adapter = AcceptedEvidenceAdapter(config, store, evidence)
        self._state_retry_until = 0.0

    def tick(self, now=None):
        config = self.config
        base = {"schema_version": "watch-analysis-tick-v1", "completed": 0, "projected": 0,
                "skipped": 0, "rejected": 0, "budget_exhausted": False, **OVERLAY}
        if not config.enabled:
            return {**base, "status": "paused"}
        if time.monotonic() < self._state_retry_until:
            return {**base, "status": "waiting", "error": "analysis_state_unavailable"}
        try:
            lease = self.store.acquire(config, now)
        except ContractError:
            raise
        except Exception as error:
            return self._state_unavailable(base, error)
        if lease is None:
            return {**base, "status": "waiting"}
        at = utc(now or datetime.now(timezone.utc))
        deadline = time.monotonic() + config.tick_seconds
        cache, budget, errors = {}, {"reads": 0, "bytes": 0}, []
        successful_runs, pending = 0, False
        try:
            for event in self.store.event_page(config, lease, now):
                if time.monotonic() >= deadline:
                    base["budget_exhausted"] = True
                    break
                if event["metadata"].get("accepted") is not True:
                    self.store.advance_event(config, lease, event, now=now)
                    base["skipped"] += 1
                    continue
                try:
                    verified = self.adapter.load(event, cache, budget, deadline)
                    self.store.advance_event(config, lease, event, verified, now=now)
                    base["projected"] += 1
                except _BudgetExhausted:
                    base["budget_exhausted"] = True
                    break
                except (AnalysisIntegrityError, ContractError, KeyError, TypeError, ValueError) as error:
                    code = str(error) if str(error) in ERRORS else "analysis_evidence_invalid"
                    errors.append(code)
                    self.store.advance_event(config, lease, event, error=code, now=now)
                    base["rejected"] += 1
            for candidate in self.store.run_page(config, lease, now):
                if time.monotonic() >= deadline:
                    base["budget_exhausted"] = True
                    break
                try:
                    prepared = self.store.prepare(config, lease, candidate, now, deadline=deadline)
                    snapshot = prepared["snapshot"]
                    reference = meaningful_reference(config, snapshot, at)
                    run = prepared["run"]
                    if (run["latest_snapshot_id"] == prepared["snapshot_id"]
                            and run["pack_identity"] == config.pack_identity
                            and run["reference_time"] and utc(run["reference_time"]) == reference):
                        self.store.verify_latest(config, lease, prepared, now)
                        base["skipped"] += 1
                    else:
                        result = self.analyze(config.producer, snapshot["rows"], watch_id=config.watch_id,
                                              run_id=snapshot["run_id"],
                                              baseline_start=utc(snapshot["baseline_start"]),
                                              reference_time=reference, pack=config.pack)
                        if time.monotonic() >= deadline:
                            base["budget_exhausted"] = True
                            break
                        self.store.commit(config, lease, prepared, result, reference, now)
                        base["completed"] += 1
                    self.store.advance_run(config, lease, candidate, now=now)
                    successful_runs += 1
                except (AnalysisIntegrityError, ContractError, KeyError, TypeError, ValueError) as error:
                    if str(error) == "analysis_deadline_exceeded":
                        base["budget_exhausted"] = True
                        break
                    code = str(error) if str(error) in ERRORS else "analysis_evidence_invalid"
                    self.store.advance_run(config, lease, candidate, error=code, now=now)
                    # Missing projection is expected while a bounded sweep is in progress.
                    # An over-span run can never fit the bounds; keep the error on that
                    # run only so it does not block every other run on each sweep.
                    if code == "analysis_bounds_exceeded":
                        base["over_span"] = base.get("over_span", 0) + 1
                    elif code != "analysis_source_incomplete":
                        errors.append(code)
                        base["rejected"] += 1
                    else:
                        pending = True
            if errors:
                self.store.fail(config, lease, errors[0], now)
            elif successful_runs and not pending and not base["budget_exhausted"]:
                self.store.recovered(config, lease, now)
            base.update(status="error" if errors else "completed", blob_reads=budget["reads"],
                        evidence_bytes=budget["bytes"])
        except LostLease:
            base.update(status="superseded", error="analysis_lease_lost")
        except Exception as error:
            try:
                self.store.fail(config, lease, "analysis_internal_failure", now)
            except LostLease:
                base.update(status="superseded", error="analysis_lease_lost")
            except Exception as state_error:
                base = self._state_unavailable(base, state_error)
            else:
                base.update(status="error", error="analysis_internal_failure")
                log_sql_failure(error, "runtime")
        finally:
            try:
                self.store.release(config, lease, now)
            except LostLease:
                pass
            except Exception as error:
                base = self._state_unavailable(base, error)
        return base

    def _state_unavailable(self, base, error):
        self._state_retry_until = time.monotonic() + self.config.retry_seconds
        log_sql_failure(error, "runtime")
        return {**base, "status": "error", "error": "analysis_state_unavailable"}
