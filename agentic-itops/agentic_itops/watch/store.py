"""Observation ledger. No workflow queue, detectors, models or startup DDL."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from ..consumer.contracts import ContractError, canonical, digest, strict_json, utc
from ..consumer.evidence import validate_reference
from ..consumer.storage_contract import IntegrityConflict, LostLease
from .diagnostics import log_sql_failure


def stamp(value):
    return utc(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def encoded(value):
    return canonical(value).decode("utf-8")


@dataclass(frozen=True)
class WatchLease:
    owner: str
    fence: int


class WatchIntegrityError(IntegrityConflict):
    pass


class _WatchStore:
    sql_server = False

    def __init__(self, connection_factory, *, clock=None):
        if not callable(connection_factory):
            raise TypeError("watch connection factory required")
        self.connection_factory = connection_factory
        self.clock = clock

    def table(self, name):
        return ("dbo." if self.sql_server else "") + "Watch" + name

    @contextmanager
    def transaction(self):
        try:
            connection = self.connection_factory()
        except Exception as error:
            log_sql_failure(error, "connect")
            raise
        try:
            cursor = connection.cursor()
            if self.sql_server:
                if getattr(connection, "autocommit", False):
                    raise ContractError("watch_sql_requires_transaction")
                cursor.execute("SET NOCOUNT ON; SET XACT_ABORT ON; "
                               "SET TRANSACTION ISOLATION LEVEL READ COMMITTED; "
                               "IF @@TRANCOUNT=0 BEGIN TRANSACTION;")
            else:
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("BEGIN IMMEDIATE")
            yield cursor
            connection.commit()
        except BaseException as error:
            if isinstance(error, Exception) and not isinstance(error, (ContractError, IntegrityConflict, LostLease)):
                log_sql_failure(error, "transaction")
            try:
                connection.rollback()
            except Exception as rollback_error:
                log_sql_failure(rollback_error, "rollback")
            raise
        finally:
            already_failing = sys.exc_info()[0] is not None
            try:
                connection.close()
            except Exception as close_error:
                log_sql_failure(close_error, "close")
                if not already_failing:
                    raise

    def now(self, cursor, supplied=None):
        if self.sql_server:
            cursor.execute("SELECT SYSUTCDATETIME()")
            value = cursor.fetchone()[0]
            return utc(value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value)
        return utc(self.clock() if self.clock else supplied or datetime.now(timezone.utc))

    def policy(self, cursor, config):
        hint = " WITH (UPDLOCK,HOLDLOCK)" if self.sql_server else ""
        cursor.execute(f"SELECT identity_hash,body FROM {self.table('Policies')}{hint} WHERE watch_id=?",
                       (config.watch_id,))
        row = cursor.fetchone()
        if row is None:
            return None
        if row[0] != config.identity:
            raise ContractError("watch_policy_version_or_identity_mismatch")
        return strict_json(row[1])

    def save(self, cursor, config, state):
        cursor.execute(f"UPDATE {self.table('Policies')} SET body=? WHERE watch_id=?",
                       (encoded(state), config.watch_id))

    def fenced(self, cursor, config, lease, supplied=None):
        state = self.policy(cursor, config)
        now = self.now(cursor, supplied)
        if (state is None or state["owner"] != lease.owner or state["fence"] != lease.fence
                or not state["lease_until"] or utc(state["lease_until"]) <= now):
            raise LostLease("watch_lease_lost")
        return state, now

    def acquire(self, config, now=None):
        if not config.enabled:
            return None
        with self.transaction() as cursor:
            state = self.policy(cursor, config)
            at = self.now(cursor, now)
            if state is None:
                state = {
                    "config": config.document(), "discovery_checkpoint": stamp(config.activated_at),
                    "capture_checkpoint": stamp(config.activated_at), "last_check": None,
                    "last_success": None, "last_capture": None, "last_error": None,
                    "error_at": None, "retry_at": None, "failures": 0, "total_failures": 0,
                    "owner": None, "fence": 0, "lease_until": None, "next_lane": "forward",
                    "reconcile_checkpoint": stamp(config.activated_at), "reconcile_target": None,
                    "reconcile_due": stamp(at), "reconcile_completed": None,
                    "event_count": 0, "run_count": 0, "receipt_count": 0,
                    "latest_receipt": None,
                }
                cursor.execute(f"INSERT INTO {self.table('Policies')} (watch_id,identity_hash,body) "
                               "VALUES (?,?,?)", (config.watch_id, config.identity, encoded(state)))
            if (state["lease_until"] and utc(state["lease_until"]) > at
                    or state["retry_at"] and utc(state["retry_at"]) > at):
                return None
            lease = WatchLease(uuid4().hex, state["fence"] + 1)
            state.update(owner=lease.owner, fence=lease.fence,
                         lease_until=stamp(at + timedelta(seconds=config.lease_seconds)),
                         last_check=stamp(at))
            self.save(cursor, config, state)
            return lease

    def _pending(self, cursor, config, lane):
        top = "TOP (1) " if self.sql_server else ""
        tail = "" if self.sql_server else " LIMIT 1"
        cursor.execute(f"SELECT {top}body FROM {self.table('Intervals')} "
                       f"WHERE watch_id=? AND lane=? AND state='pending' ORDER BY start_at,interval_id{tail}",
                       (config.watch_id, lane))
        row = cursor.fetchone()
        return strict_json(row[0]) if row else None

    def _insert_interval(self, cursor, config, lane, start, end, *, generation, depth=0):
        item = {"lane": lane, "start": stamp(start), "end": stamp(end), "depth": depth,
                "generation": generation}
        item["id"] = digest([config.identity, item])
        cursor.execute(f"SELECT interval_id FROM {self.table('Intervals')} WHERE interval_id=?", (item["id"],))
        if cursor.fetchone() is None:
            cursor.execute(f"INSERT INTO {self.table('Intervals')} "
                           "(interval_id,watch_id,lane,start_at,end_at,state,body) VALUES (?,?,?,?,?,'pending',?)",
                           (item["id"], config.watch_id, lane, item["start"], item["end"], encoded(item)))
        return item

    def next_interval(self, config, lease, now=None):
        with self.transaction() as cursor:
            state, at = self.fenced(cursor, config, lease, now)
            target = at - timedelta(seconds=config.visibility_delay_seconds)
            for lane in (state["next_lane"], "reconcile" if state["next_lane"] == "forward" else "forward"):
                item = self._pending(cursor, config, lane)
                if item is None:
                    if lane == "forward":
                        start = utc(state["capture_checkpoint"])
                        end = min(target, start + timedelta(seconds=config.max_slice_seconds))
                        generation = "forward"
                    else:
                        if state["reconcile_target"] is None:
                            if utc(state["reconcile_due"]) > at or target <= config.activated_at:
                                continue
                            state["reconcile_target"] = stamp(target)
                            state["reconcile_checkpoint"] = stamp(config.activated_at)
                        start = utc(state["reconcile_checkpoint"])
                        end = min(utc(state["reconcile_target"]),
                                  start + timedelta(seconds=config.max_slice_seconds))
                        generation = state["reconcile_target"]
                    if start >= end:
                        continue
                    item = self._insert_interval(cursor, config, lane, start, end, generation=generation)
                state["next_lane"] = "reconcile" if lane == "forward" else "forward"
                self.save(cursor, config, state)
                return item
            self.save(cursor, config, state)
            return None

    def split(self, config, lease, interval, now=None):
        with self.transaction() as cursor:
            self.fenced(cursor, config, lease, now)
            start, end = utc(interval["start"]), utc(interval["end"])
            if interval["depth"] == 0:
                start = max(config.activated_at, start - timedelta(seconds=config.overlap_seconds))
            if (end - start).total_seconds() <= 1 or interval["depth"] >= 16:
                raise WatchIntegrityError("watch_interval_unsplittable")
            self._require_interval(cursor, config, interval)
            midpoint = start + (end - start) / 2
            cursor.execute(f"UPDATE {self.table('Intervals')} SET state='split' WHERE interval_id=?",
                           (interval["id"],))
            for left, right in ((start, midpoint), (midpoint, end)):
                self._insert_interval(cursor, config, interval["lane"], left, right,
                                      generation=interval["generation"], depth=interval["depth"] + 1)

    def _require_interval(self, cursor, config, interval):
        cursor.execute(f"SELECT body,state FROM {self.table('Intervals')} WHERE interval_id=? AND watch_id=?",
                       (interval["id"], config.watch_id))
        row = cursor.fetchone()
        if row is None or strict_json(row[0]) != interval or row[1] != "pending":
            raise IntegrityConflict("watch_interval_not_pending")

    def _event_set(self, cursor, config, run_key, *, identities=None):
        """SHA-256(canonical(sorted([[event_key, source_hash], ...]))).

        Both keys are lowercase hexadecimal, so database ascending order agrees
        with Python lexicographic list ordering. Stream the canonical array to
        bound memory independently of run size; audit-only rows are excluded.
        """
        extract = "JSON_VALUE" if self.sql_server else "json_extract"
        cursor.execute(
            f"SELECT event_key,source_hash FROM {self.table('Events')} WHERE watch_id=? "
            f"AND {extract}(body,'$.run_key')=? AND {extract}(body,'$.accepted')=? "
            "ORDER BY event_key,source_hash",
            (config.watch_id, run_key, "true" if self.sql_server else 1))
        checksum, count = hashlib.sha256(b"["), 0
        while True:
            rows = cursor.fetchmany(1000)
            if not rows:
                break
            for event_key, source_hash in rows:
                if identities is not None and len(identities) < 2000:
                    identities.append([event_key, source_hash])
                if count:
                    checksum.update(b",")
                checksum.update(canonical([event_key, source_hash]))
                count += 1
        checksum.update(b"]")
        return checksum.hexdigest(), count

    def commit(self, config, lease, interval, batch, reference, captured_at, now=None):
        validate_reference(reference)
        failure = None
        receipt_id = digest([config.identity, interval["id"], reference.sha256])
        with self.transaction() as cursor:
            state, at = self.fenced(cursor, config, lease, now)
            cursor.execute(f"SELECT body FROM {self.table('Receipts')} WHERE receipt_id=?", (receipt_id,))
            existing = cursor.fetchone()
            if existing:
                receipt = strict_json(existing[0])
                if receipt["error"]:
                    raise WatchIntegrityError(receipt["error"])
                return receipt
            self._require_interval(cursor, config, interval)
            expected_start = max(config.activated_at, utc(interval["start"]) -
                                 timedelta(seconds=config.overlap_seconds if interval["depth"] == 0 else 0))
            if batch.start != expected_start or batch.end != utc(interval["end"]):
                raise IntegrityConflict("watch_batch_interval_mismatch")
            runs, events, pending_acceptance, inserted, over_span = {}, {}, set(), 0, 0
            for record in batch.records:
                observation = record.observation
                if observation.producer != config.producer or not batch.start <= record.ingested_at < batch.end:
                    raise IntegrityConflict("watch_batch_scope_mismatch")
                row = observation.row
                run_key = digest([config.producer.key, row["RunId"], row["Surface"]])
                if row["Surface"] not in config.surfaces:
                    raise IntegrityConflict("watch_batch_scope_mismatch")
                if run_key not in runs:
                    cursor.execute(f"SELECT body FROM {self.table('Runs')} WHERE watch_id=? AND run_key=?",
                                   (config.watch_id, run_key))
                    old = cursor.fetchone()
                    runs[run_key] = strict_json(old[0]) if old else {
                        "run_id": row["RunId"], "surface": row["Surface"], "event_count": 0,
                        "observed_start": row["ObservedAt"], "observed_end": row["ObservedAt"],
                        "ingestion_start": stamp(record.ingested_at), "ingestion_end": stamp(record.ingested_at),
                        "coverage": "complete_as_queried", "first_capture": stamp(captured_at),
                    }
                run = runs[run_key]
                observed = utc(row["ObservedAt"])
                start, end = min(utc(run["observed_start"]), observed), max(utc(run["observed_end"]), observed)
                if (end - start).total_seconds() > config.max_run_span_seconds:
                    # A run longer than the bounded span keeps its first window; later rows are
                    # skipped instead of poisoning every subsequent interval.
                    over_span += 1
                    continue
                run["observed_start"], run["observed_end"] = stamp(start), stamp(end)
                run["ingestion_start"] = stamp(min(utc(run["ingestion_start"]), record.ingested_at))
                run["ingestion_end"] = stamp(max(utc(run["ingestion_end"]), record.ingested_at))
                key = observation.event_key
                if key not in events:
                    cursor.execute(f"SELECT source_hash,body FROM {self.table('Events')} "
                                   "WHERE watch_id=? AND event_key=?",
                                   (config.watch_id, key))
                    events[key] = {value[0]: strict_json(value[1]) for value in cursor.fetchall()}
                hashes = events[key]
                if hashes and observation.source_sha256 not in hashes:
                    failure = "watch_event_conflict"
                if observation.source_sha256 not in hashes:
                    event = {"event_id": row["EventId"], "run_key": run_key,
                             "observation_hash": observation.sha256, "receipt_id": receipt_id,
                             "ingested_at": stamp(record.ingested_at), "captured_at": stamp(captured_at),
                             "accepted": False}
                    cursor.execute(f"INSERT INTO {self.table('Events')} "
                                   "(watch_id,event_key,source_hash,body) VALUES (?,?,?,?)",
                                   (config.watch_id, key, observation.source_sha256, encoded(event)))
                    hashes[observation.source_sha256] = event
                event = hashes[observation.source_sha256]
                pair = (key, observation.source_sha256)
                if not event.get("accepted", False) and pair not in pending_acceptance:
                    inserted += 1
                    run["event_count"] += 1
                    pending_acceptance.add(pair)
                if len(hashes) > 1:
                    failure = "watch_event_conflict"
            receipt = {
                "receipt_id": receipt_id, "schema_version": "watch-receipt-v1",
                "evidence": vars(reference), "captured_at": stamp(captured_at),
                "source_start": stamp(batch.start), "source_end": stamp(batch.end),
                "received_rows": batch.received_rows, "inserted_events": 0 if failure else inserted,
                "error": failure, "coverage": "incomplete" if failure else "complete_as_queried",
            }
            cursor.execute(f"INSERT INTO {self.table('Receipts')} (receipt_id,watch_id,interval_id,body) "
                           "VALUES (?,?,?,?)", (receipt_id, config.watch_id, interval["id"], encoded(receipt)))
            state["receipt_count"] += 1
            state["latest_receipt"] = receipt
            if failure:
                self._failure_state(state, config, at, failure)
            else:
                for event_key, source_hash in pending_acceptance:
                    event = events[event_key][source_hash]
                    event.update(accepted=True, accepted_receipt_id=receipt_id)
                    cursor.execute(f"UPDATE {self.table('Events')} SET body=? "
                                   "WHERE watch_id=? AND event_key=? AND source_hash=?",
                                   (encoded(event), config.watch_id, event_key, source_hash))
                for run_key, run in runs.items():
                    identities = []
                    event_set_sha256, unique_count = self._event_set(cursor, config, run_key,
                                                                   identities=identities)
                    if unique_count != run["event_count"]:
                        raise IntegrityConflict("watch_run_event_accounting_mismatch")
                    run.update(last_capture=stamp(captured_at), last_receipt_id=receipt_id,
                               last_evidence=vars(reference), unique_count=unique_count,
                               event_set_sha256=event_set_sha256,
                               event_set_hash_contract="sha256-canonical-json-sorted-event-key-source-hash-v1")
                    run["_accepted_event_index"] = identities if unique_count <= 2000 else None
                    cursor.execute(f"SELECT run_key FROM {self.table('Runs')} WHERE watch_id=? AND run_key=?",
                                   (config.watch_id, run_key))
                    if cursor.fetchone():
                        cursor.execute(f"UPDATE {self.table('Runs')} SET last_capture=?,body=? "
                                       "WHERE watch_id=? AND run_key=?",
                                       (stamp(captured_at), encoded(run), config.watch_id, run_key))
                    else:
                        cursor.execute(f"INSERT INTO {self.table('Runs')} (watch_id,run_key,last_capture,body) "
                                       "VALUES (?,?,?,?)", (config.watch_id, run_key, stamp(captured_at), encoded(run)))
                        state["run_count"] += 1
                state["event_count"] += inserted
                cursor.execute(f"UPDATE {self.table('Intervals')} SET state='complete' WHERE interval_id=?",
                               (interval["id"],))
                end = utc(interval["end"])
                if interval["lane"] == "forward":
                    state["discovery_checkpoint"] = state["capture_checkpoint"] = stamp(
                        max(utc(state["capture_checkpoint"]), end))
                else:
                    state["reconcile_checkpoint"] = stamp(max(utc(state["reconcile_checkpoint"]), end))
                    if end >= utc(state["reconcile_target"]):
                        state.update(reconcile_target=None, reconcile_completed=stamp(at),
                                     reconcile_due=stamp(at + timedelta(seconds=config.reconciliation_seconds)))
                state.update(last_success=stamp(at), failures=0, last_error=None, retry_at=None)
                if batch.records:
                    state["last_capture"] = stamp(captured_at)
            self.save(cursor, config, state)
        if failure:
            raise WatchIntegrityError(failure)
        return receipt

    @staticmethod
    def _failure_state(state, config, at, code):
        state["failures"] += 1
        state["total_failures"] += 1
        delay = min(config.max_retry_seconds, config.retry_seconds * 2 ** min(state["failures"] - 1, 10))
        state.update(last_error=code, error_at=stamp(at),
                     retry_at=stamp(at + timedelta(seconds=delay)))

    def fail(self, config, lease, code, now=None):
        allowed = {"watch_source_unavailable", "watch_source_incomplete", "watch_source_invalid",
                   "watch_source_oversized", "watch_evidence_failed", "watch_internal_failure",
                   "watch_interval_unsplittable"}
        code = code if code in allowed else "watch_source_invalid"
        with self.transaction() as cursor:
            state, at = self.fenced(cursor, config, lease, now)
            self._failure_state(state, config, at, code)
            self.save(cursor, config, state)

    def release(self, config, lease, now=None):
        with self.transaction() as cursor:
            state, at = self.fenced(cursor, config, lease, now)
            state.update(owner=None, lease_until=None, last_check=stamp(at))
            self.save(cursor, config, state)

    def renew(self, config, lease, now=None):
        with self.transaction() as cursor:
            state, at = self.fenced(cursor, config, lease, now)
            state.update(lease_until=stamp(at + timedelta(seconds=config.lease_seconds)),
                         last_check=stamp(at))
            self.save(cursor, config, state)

    @staticmethod
    def _empty_status(config, at):
        return {
                "schema_version": "watch-status-v1", "watch_id": config.watch_id,
                "policy_version": config.version, "enabled": config.enabled,
                "server_time": stamp(at), "activated_at": stamp(config.activated_at),
                "status": "paused" if not config.enabled else "waiting",
                "coverage": "no_observations", "runs": [], "run_count": 0, "event_count": 0,
                "committed_evidence_coverage": "not_loaded",
                "collection_coverage": "paused" if not config.enabled else "not_started",
                "pending_intervals": 0, "backlog_seconds": 0, "runs_truncated": False,
                "reconciliation_backlog_seconds": 0,
                "discovery_checkpoint": None, "capture_checkpoint": None,
                "last_check": None, "last_success": None, "last_capture": None,
                "last_error": None, "error_at": None, "retry_at": None,
                "failures": 0, "total_failures": 0, "lease_until": None,
                "reconcile_checkpoint": None, "reconcile_target": None,
                "reconcile_completed": None, "receipt_count": 0, "latest_receipt": None,
                "persisted_state_loaded": False,
                "IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False,
                "full_expected_asset_coverage": False,
                "caveat": "Complete as queried only. Empty reads do not prove health. "
                          "Periodic reconciliation is bounded per tick and subject to source retention.",
            }

    def status(self, config, now=None):
        with self.transaction() as cursor:
            at = self.now(cursor, now)
            state = self.policy(cursor, config)
            result = self._empty_status(config, at)
            if state is None:
                return result
            result["persisted_state_loaded"] = True
            for name in ("discovery_checkpoint", "capture_checkpoint", "last_check", "last_success",
                         "last_capture", "last_error", "error_at", "retry_at", "failures", "total_failures",
                         "lease_until", "reconcile_checkpoint", "reconcile_target", "reconcile_completed",
                         "run_count", "event_count", "receipt_count", "latest_receipt"):
                result[name] = state[name]
            cursor.execute(f"SELECT COUNT(*) FROM {self.table('Intervals')} WHERE watch_id=? AND state='pending'",
                           (config.watch_id,))
            result["pending_intervals"] = cursor.fetchone()[0]
            result["backlog_seconds"] = max(0, int((at - timedelta(seconds=config.visibility_delay_seconds)
                                                   - utc(state["capture_checkpoint"])).total_seconds()))
            if state["reconcile_target"]:
                result["reconciliation_backlog_seconds"] = max(0, int(
                    (utc(state["reconcile_target"]) - utc(state["reconcile_checkpoint"])).total_seconds()))
            top = "TOP (101) " if self.sql_server else ""
            tail = "" if self.sql_server else " LIMIT 101"
            cursor.execute(f"SELECT {top}body FROM {self.table('Runs')} WHERE watch_id=? "
                           f"ORDER BY last_capture DESC,run_key{tail}", (config.watch_id,))
            runs = [{key: value for key, value in strict_json(row[0]).items()
                     if key != "_accepted_event_index"} for row in cursor.fetchall()]
            result["runs_truncated"] = len(runs) > 100
            result["runs"] = runs[:100]
            if state["event_count"]:
                result["coverage"] = "complete_as_queried"
            result["committed_evidence_coverage"] = result["coverage"]
            if (state["last_error"] or result["pending_intervals"] or result["backlog_seconds"]
                    or result["reconciliation_backlog_seconds"]):
                result["coverage"] = "incomplete"
            result["collection_coverage"] = result["coverage"] if state["last_success"] else "not_started"
            if result["coverage"] == "incomplete":
                result["collection_coverage"] = "incomplete"
            if config.enabled:
                stale = not state["last_check"] or (at - utc(state["last_check"])).total_seconds() > config.stale_seconds
                if state["last_error"]:
                    result["status"] = "error"
                elif stale:
                    result["status"] = "delayed"
                elif state["lease_until"] and utc(state["lease_until"]) > at:
                    result["status"] = "running"
                elif (result["backlog_seconds"] > config.max_slice_seconds or result["pending_intervals"]
                      or result["reconciliation_backlog_seconds"]):
                    result["status"] = "catching_up"
                else:
                    result["status"] = "observing" if state["event_count"] else "waiting"
            return result


class SqlServerWatchStore(_WatchStore):
    """Native qmark DBAPI factory; explicit deployment migration is required."""
    sql_server = True


class SQLiteWatchStore(_WatchStore):
    """Local test helper only; never selected as a production fallback."""

    def __init__(self, path, *, clock=None):
        self.path = str(path)
        if self.path == ":memory:":
            raise ContractError("watch_tests_require_persistent_sqlite_path")
        super().__init__(lambda: sqlite3.connect(self.path, timeout=10), clock=clock)

    def bootstrap_schema(self):
        with closing(self.connection_factory()) as connection:
            connection.executescript(
                (Path(__file__).parent / "migrations" / "001_watch.sqlite.sql").read_text(encoding="utf-8"))
