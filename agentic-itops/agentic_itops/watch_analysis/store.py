"""Independent fenced analysis state and a bounded, accepted-only M1 adapter.

M1 is read-only. Its primary keys supply cyclic keyset pagination; verified rows
are projected into our own run index, without computed columns on M1 tables.
No constructor performs I/O. Migrations belong to deployment, not startup.
"""
from contextlib import closing
from datetime import timedelta
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

from ..consumer.contracts import ContractError, Observation, canonical, digest, strict_json, utc
from ..consumer.evidence import validate_reference
from ..consumer.storage_contract import EvidenceRef, IntegrityConflict, LostLease
from ..watch.store import _WatchStore, WatchLease, encoded, stamp


OVERLAY = {"IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False,
           "full_expected_asset_coverage": False}
ERRORS = frozenset(("analysis_evidence_invalid", "analysis_evidence_unavailable",
                    "analysis_source_changed", "analysis_source_incomplete",
                    "analysis_bounds_exceeded", "analysis_internal_failure"))
SOURCE_EVIDENCE_FIELDS = (
    "run_id", "surface", "coverage", "event_count", "unique_count",
    "event_set_sha256", "event_set_hash_contract", "observed_start", "observed_end",
    "ingestion_start", "ingestion_end", "first_capture",
)


def _hex(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


class AnalysisIntegrityError(IntegrityConflict):
    pass


RECENT_RUN_LIMIT = 32


def recent_run_keys(state, field):
    keys = state.get(field, [])
    if (type(keys) is not list or len(keys) > RECENT_RUN_LIMIT
            or not all(_hex(key) for key in keys) or len(set(keys)) != len(keys)):
        raise AnalysisIntegrityError("analysis_evidence_invalid")
    return keys


def remember_recent_run(state, field, key):
    if not _hex(key):
        raise AnalysisIntegrityError("analysis_evidence_invalid")
    # Advisory fast path only: the independent sweep still visits every retained run.
    keys = recent_run_keys(state, field)
    state[field] = [key, *(value for value in keys if value != key)][:RECENT_RUN_LIMIT]


class _AnalysisStore(_WatchStore):
    SOURCE_READ_HINT = " WITH (HOLDLOCK)"

    def table(self, name):
        return ("dbo." if self.sql_server else "") + "WatchAnalysis" + name

    def source_table(self, name):
        return ("dbo." if self.sql_server else "") + "Watch" + name

    def _limit(self, size):
        return (f"TOP ({int(size)}) ", "") if self.sql_server else ("", f" LIMIT {int(size)}")

    def _source_policy(self, cursor, config):
        cursor.execute(f"SELECT identity_hash FROM {self.source_table('Policies')} WHERE watch_id=?",
                       (config.source_watch_id,))
        row = cursor.fetchone()
        if row is None:
            return False
        if row[0] != config.watch_config.identity:
            raise ContractError("watch_analysis_source_scope_mismatch")
        return True

    def policy(self, cursor, config, *, lock=True):
        hint = " WITH (UPDLOCK,HOLDLOCK)" if self.sql_server and lock else ""
        cursor.execute(f"SELECT identity_hash,body FROM {self.table('Policies')}{hint} WHERE watch_id=?",
                       (config.watch_id,))
        row = cursor.fetchone()
        if row is None:
            return None
        if row[0] != config.identity:
            raise ContractError("watch_analysis_policy_identity_mismatch")
        return strict_json(row[1])

    def fenced(self, cursor, config, lease, supplied=None):
        state = self.policy(cursor, config)
        at = self.now(cursor, supplied)
        if (state is None or state["owner"] != lease.owner or state["fence"] != lease.fence
                or not state["lease_until"] or utc(state["lease_until"]) <= at):
            raise LostLease("watch_analysis_lease_lost")
        self._source_policy(cursor, config)
        return state, at

    def acquire(self, config, now=None):
        if not config.enabled:
            return None
        with self.transaction() as cursor:
            if not self._source_policy(cursor, config):
                return None
            state = self.policy(cursor, config)
            at = self.now(cursor, now)
            if state is None:
                state = {
                    "owner": None, "fence": 0, "lease_until": None, "retry_at": None,
                    "last_check": None, "last_success": None, "last_error": None,
                    "error_at": None, "failures": 0, "total_failures": 0,
                    "event_cursor": ["", ""], "run_cursor": "", "event_sweeps": 0,
                    "event_target": None, "run_target": None,
                    "run_sweeps": 0, "accepted_events": 0, "rejected_events": 0,
                    "revision_count": 0, "source_policy_identity": config.watch_config.identity,
                }
                cursor.execute(f"INSERT INTO {self.table('Policies')} (watch_id,identity_hash,body) "
                               "VALUES (?,?,?)", (config.watch_id, config.identity, encoded(state)))
            if ((state["lease_until"] and utc(state["lease_until"]) > at)
                    or (state["retry_at"] and utc(state["retry_at"]) > at)):
                return None
            lease = WatchLease(uuid4().hex, state["fence"] + 1)
            state.update(owner=lease.owner, fence=lease.fence, last_check=stamp(at),
                         lease_until=stamp(at + timedelta(seconds=config.lease_seconds)))
            self.save(cursor, config, state)
            return lease

    def _event_highwater(self, cursor, config):
        top, tail = self._limit(1)
        cursor.execute(f"SELECT {top}event_key,source_hash FROM {self.source_table('Events')} "
                       f"WHERE watch_id=? ORDER BY event_key DESC,source_hash DESC{tail}",
                       (config.source_watch_id,))
        row = cursor.fetchone()
        return list(row) if row else ["", ""]

    def _event_rows(self, cursor, config, limit, predicate, parameters):
        top, tail = self._limit(limit)
        # Both sides use PK(watch_id,event_key,source_hash). Immutable verified
        # projections need no repeat Blob work; prepare still checks M1 metadata.
        cursor.execute(f"SELECT {top}e.event_key,e.source_hash,e.body FROM {self.source_table('Events')} e "
                       f"WHERE e.watch_id=? {predicate} "
                       f"AND NOT EXISTS (SELECT 1 FROM {self.table('Evidence')} p "
                       "WHERE p.watch_id=? AND p.event_key=e.event_key "
                       "AND p.source_hash=e.source_hash) "
                       f"ORDER BY e.event_key,e.source_hash{tail}",
                       (config.source_watch_id, *parameters, config.watch_id))
        return [{"event_key": row[0], "source_hash": row[1], "metadata": strict_json(row[2])}
                for row in cursor.fetchall()]

    def event_page(self, config, lease, now=None):
        with self.transaction() as cursor:
            state, _ = self.fenced(cursor, config, lease, now)
            if state["event_target"] is None:
                state["event_target"] = self._event_highwater(cursor, config)
                self.save(cursor, config, state)
            event_key, source_hash = state["event_cursor"]
            target_key, target_hash = state["event_target"]
            values = self._event_rows(
                cursor, config, config.max_events_per_tick,
                "AND (e.event_key>? OR (e.event_key=? AND e.source_hash>?)) "
                "AND (e.event_key<? OR (e.event_key=? AND e.source_hash<=?))",
                (event_key, event_key, source_hash, target_key, target_key, target_hash))
            if len(values) == config.max_events_per_tick:
                return values

            # One wrap fills unused capacity, excluding the entire exhausted tail
            # range so no selected row can occur twice. Include arrivals above the
            # previous high-water too. Only advance_event acknowledges a returned
            # row, so a lease/budget interruption can safely resume either portion.
            fresh_key, fresh_hash = self._event_highwater(cursor, config)
            values.extend(self._event_rows(
                cursor, config, config.max_events_per_tick - len(values),
                "AND (e.event_key<? OR (e.event_key=? AND e.source_hash<=?)) "
                "AND ((e.event_key<? OR (e.event_key=? AND e.source_hash<=?)) "
                "OR (e.event_key>? OR (e.event_key=? AND e.source_hash>?)))",
                (fresh_key, fresh_key, fresh_hash, event_key, event_key, source_hash,
                 target_key, target_key, target_hash)))
            state["event_target"] = [fresh_key, fresh_hash]
            state["event_sweeps"] += 1
            if not values:
                state["event_cursor"] = ["", ""]
            self.save(cursor, config, state)
            return values

    def _receipt(self, cursor, config, event):
        receipt_id = event["metadata"].get("accepted_receipt_id")
        cursor.execute(f"SELECT r.body,r.interval_id,i.state,i.body FROM {self.source_table('Receipts')} r "
                       f"JOIN {self.source_table('Intervals')} i ON r.interval_id=i.interval_id "
                       "AND r.watch_id=i.watch_id WHERE r.watch_id=? AND r.receipt_id=?",
                       (config.source_watch_id, receipt_id))
        return self._retained(config, event, cursor.fetchone())

    @staticmethod
    def _retained(config, event, value):
        metadata = event["metadata"]
        if (metadata.get("accepted") is not True
                or not all(_hex(metadata.get(key)) for key in
                           ("accepted_receipt_id", "run_key", "observation_hash"))
                or not _hex(event["event_key"]) or not _hex(event["source_hash"])):
            raise AnalysisIntegrityError("analysis_evidence_invalid")
        receipt_id = metadata["accepted_receipt_id"]
        if value is None or any(item is None for item in value):
            raise AnalysisIntegrityError("analysis_source_incomplete")
        receipt, interval_id, interval_state, interval = strict_json(value[0]), value[1], value[2], strict_json(value[3])
        if (receipt.get("receipt_id") != receipt_id or receipt.get("schema_version") != "watch-receipt-v1"
                or receipt.get("error") is not None or receipt.get("coverage") != "complete_as_queried"
                or interval_state != "complete" or interval.get("id") != interval_id
                or type(receipt.get("received_rows")) is not int or receipt["received_rows"] < 1):
            raise AnalysisIntegrityError("analysis_source_incomplete")
        try:
            reference = EvidenceRef(**receipt["evidence"])
            validate_reference(reference)
            if receipt_id != digest([config.watch_config.identity, interval_id, reference.sha256]):
                raise ValueError()
            if interval_id != digest([config.watch_config.identity,
                                      {key: item for key, item in interval.items() if key != "id"}]):
                raise ValueError()
            if (type(interval["depth"]) is not int or not 0 <= interval["depth"] <= 16
                    or interval["lane"] not in ("forward", "reconcile")):
                raise ValueError()
            expected_start = max(config.watch_config.activated_at, utc(interval["start"]) -
                                 timedelta(seconds=config.watch_config.overlap_seconds
                                           if interval["depth"] == 0 else 0))
            if (utc(receipt["source_start"]) != expected_start
                    or utc(receipt["source_end"]) != utc(interval["end"])
                    or utc(receipt["source_start"]) >= utc(receipt["source_end"])
                    or receipt["received_rows"] > config.watch_config.max_rows):
                raise ValueError()
            utc(receipt["captured_at"])
            utc(metadata["ingested_at"])
            utc(metadata["captured_at"])
        except (KeyError, TypeError, ValueError, IntegrityConflict):
            raise AnalysisIntegrityError("analysis_evidence_invalid") from None
        return {"receipt": receipt, "interval": interval, "receipt_id": receipt_id,
                "reference": vars(reference)}

    def accepted_reference(self, config, event):
        with self.transaction() as cursor:
            self._source_policy(cursor, config)
            return self._receipt(cursor, config, event)

    def cached_event(self, config, event):
        with self.transaction() as cursor:
            self._source_policy(cursor, config)
            cursor.execute(f"SELECT body FROM {self.table('Evidence')} WHERE watch_id=? AND event_key=? "
                           "AND source_hash=?", (config.watch_id, event["event_key"], event["source_hash"]))
            row = cursor.fetchone()
            return strict_json(row[0]) if row else None

    def advance_event(self, config, lease, event, verified=None, *, error=None, now=None):
        with self.transaction() as cursor:
            state, at = self.fenced(cursor, config, lease, now)
            if verified is not None:
                observation = Observation.parse(config.producer, verified["row"])
                row = observation.row
                if (observation.event_key != event["event_key"]
                        or observation.source_sha256 != event["source_hash"]
                        or observation.sha256 != verified["row_sha256"]
                        or row["Surface"] != "midstream" or row["Domain"] != "midstream"
                        or event["metadata"]["run_key"]
                        != digest([config.producer.key, row["RunId"], "midstream"])):
                    raise AnalysisIntegrityError("analysis_evidence_invalid")
                cursor.execute(f"SELECT body FROM {self.source_table('Events')} "
                               "WHERE watch_id=? AND event_key=? AND source_hash=?",
                               (config.source_watch_id, event["event_key"], event["source_hash"]))
                source = cursor.fetchone()
                if source is None or strict_json(source[0]) != event["metadata"]:
                    raise AnalysisIntegrityError("analysis_source_changed")
                retained = self._receipt(cursor, config, event)
                if retained != verified["retained"] or verified["event"] != event:
                    raise AnalysisIntegrityError("analysis_source_changed")
                cursor.execute(f"SELECT body FROM {self.table('Evidence')} WHERE watch_id=? "
                               "AND event_key=? AND source_hash=?",
                               (config.watch_id, event["event_key"], event["source_hash"]))
                old = cursor.fetchone()
                if old and strict_json(old[0]) != verified:
                    raise AnalysisIntegrityError("analysis_evidence_invalid")
                if not old:
                    cursor.execute(f"INSERT INTO {self.table('Evidence')} "
                                   "(watch_id,event_key,source_hash,run_key,receipt_id,body) VALUES (?,?,?,?,?,?)",
                                   (config.watch_id, event["event_key"], event["source_hash"],
                                    event["metadata"]["run_key"], retained["receipt_id"], encoded(verified)))
                    state["accepted_events"] += 1
                    remember_recent_run(state, "recent_evidence_runs", event["metadata"]["run_key"])
            if error:
                state.update(last_error=error if error in ERRORS else "analysis_evidence_invalid",
                             error_at=stamp(at), rejected_events=state["rejected_events"] + 1)
            state["event_cursor"] = [event["event_key"], event["source_hash"]]
            self.save(cursor, config, state)

    def _run_highwater(self, cursor, config):
        top, tail = self._limit(1)
        cursor.execute(f"SELECT {top}run_key FROM {self.source_table('Runs')} WHERE watch_id=? "
                       f"ORDER BY run_key DESC{tail}", (config.source_watch_id,))
        row = cursor.fetchone()
        return row[0] if row else ""

    def _run_rows(self, cursor, config, limit, predicate, parameters):
        top, tail = self._limit(limit)
        cursor.execute(f"SELECT {top}run_key,body FROM {self.source_table('Runs')} "
                       f"WHERE watch_id=? {predicate} ORDER BY run_key{tail}", (config.source_watch_id, *parameters))
        return [{"run_key": row[0], "source": strict_json(row[1])} for row in cursor.fetchall()]

    def run_page(self, config, lease, now=None):
        with self.transaction() as cursor:
            state, _ = self.fenced(cursor, config, lease, now)
            priority = self._priority_runs(cursor, config, state)[:config.max_runs_per_tick - 1]
            limit = config.max_runs_per_tick - len(priority)
            if state["run_target"] is None:
                state["run_target"] = self._run_highwater(cursor, config)
                self.save(cursor, config, state)
            previous, target = state["run_cursor"], state["run_target"]
            values = self._run_rows(cursor, config, limit,
                                    "AND run_key>? AND run_key<=?", (previous, target))
            if len(values) < limit:
                fresh = self._run_highwater(cursor, config)
                values.extend(self._run_rows(
                    cursor, config, limit - len(values),
                    "AND run_key<=? AND (run_key<=? OR run_key>?)", (fresh, previous, target)))
                state["run_target"] = fresh
                state["run_sweeps"] += 1
                if not values:
                    state["run_cursor"] = ""
            selected = {item["run_key"] for item in values}
            priority = [item for item in priority if item["run_key"] not in selected]
            state["priority_run_keys"] = [item["run_key"] for item in priority]
            self.save(cursor, config, state)
            return values + priority

    def _priority_runs(self, cursor, config, state):
        keys = recent_run_keys(state, "recent_evidence_runs")
        if not keys or config.max_runs_per_tick == 1:
            return []
        parameters = ",".join("?" for _ in keys)
        cursor.execute(
            f"SELECT s.run_key,s.body,a.body FROM {self.source_table('Runs')} s "
            f"LEFT JOIN {self.table('Runs')} a ON a.watch_id=? AND a.run_key=s.run_key "
            f"WHERE s.watch_id=? AND s.run_key IN ({parameters})",
            (config.watch_id, config.source_watch_id, *keys))
        values = []
        for key, source_body, analysis_body in cursor.fetchall():
            source = strict_json(source_body)
            analysis = strict_json(analysis_body) if analysis_body is not None else None
            if (analysis is None or analysis["evidence_sha256"] != source["event_set_sha256"]
                    or analysis["pack_identity"] != config.pack_identity):
                values.append({"run_key": key, "source": source})
        return sorted(values, key=lambda item: (utc(item["source"]["observed_end"]), item["run_key"]),
                      reverse=True)

    def _run(self, cursor, config, run_key):
        cursor.execute(f"SELECT body FROM {self.table('Runs')} WHERE watch_id=? AND run_key=?",
                       (config.watch_id, run_key))
        row = cursor.fetchone()
        return strict_json(row[0]) if row else None

    def _save_run(self, cursor, config, run_key, run):
        if self._run(cursor, config, run_key) is None:
            cursor.execute(f"INSERT INTO {self.table('Runs')} (watch_id,run_key,run_id,body) VALUES (?,?,?,?)",
                           (config.watch_id, run_key, run["run_id"], encoded(run)))
        else:
            cursor.execute(f"UPDATE {self.table('Runs')} SET body=? WHERE watch_id=? AND run_key=?",
                           (encoded(run), config.watch_id, run_key))

    def prepare(self, config, lease, candidate, now=None, *, deadline=None):
        """Return frozen source rows; core computation happens after this transaction."""
        with self.transaction() as cursor:
            self.fenced(cursor, config, lease, now)
            source, key = candidate["source"], candidate["run_key"]
            if (source.get("surface") != "midstream"
                    or key != digest([config.producer.key, source.get("run_id"), "midstream"])
                    or not isinstance(source.get("run_id"), str) or len(source["run_id"]) > 256):
                raise AnalysisIntegrityError("analysis_evidence_invalid")
            count = source.get("unique_count")
            if (type(count) is not int or not 0 < count <= config.max_rows
                    or count != source.get("event_count")
                    or (utc(source["observed_end"]) - utc(source["observed_start"])).total_seconds()
                    > config.max_run_span_seconds):
                raise AnalysisIntegrityError("analysis_bounds_exceeded")
            if (source.get("event_set_hash_contract")
                    != "sha256-canonical-json-sorted-event-key-source-hash-v1"
                    or utc(source["observed_end"]) < utc(source["observed_start"])):
                raise AnalysisIntegrityError("analysis_evidence_invalid")
            top, tail = self._limit(config.max_rows + 1)
            cursor.execute(
                f"SELECT {top}e.event_key,e.source_hash,e.body,m.body,r.body,r.interval_id,i.state,i.body "
                f"FROM {self.table('Evidence')} e "
                f"LEFT JOIN {self.source_table('Events')} m ON m.watch_id=? "
                "AND m.event_key=e.event_key AND m.source_hash=e.source_hash "
                f"LEFT JOIN {self.source_table('Receipts')} r ON r.receipt_id=e.receipt_id "
                "AND r.watch_id=m.watch_id "
                f"LEFT JOIN {self.source_table('Intervals')} i ON i.interval_id=r.interval_id "
                "AND i.watch_id=m.watch_id "
                f"WHERE e.watch_id=? AND e.run_key=? ORDER BY e.event_key,e.source_hash{tail}",
                           (config.source_watch_id, config.watch_id, key))
            rows, references, byte_count, pairs, provenance, source_metadata = [], {}, 0, [], [], []
            while True:
                records = cursor.fetchmany(32)
                if not records:
                    break
                for event_key, source_hash, body, metadata, *receipt in records:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise AnalysisIntegrityError("analysis_deadline_exceeded")
                    byte_count += len(body.encode("utf-8"))
                    if byte_count > config.max_snapshot_bytes:
                        raise AnalysisIntegrityError("analysis_bounds_exceeded")
                    verified = strict_json(body)
                    event = verified["event"]
                    if metadata is None or strict_json(metadata) != event["metadata"]:
                        raise AnalysisIntegrityError("analysis_source_changed")
                    retained = self._retained(config, event, receipt)
                    if retained != verified["retained"]:
                        raise AnalysisIntegrityError("analysis_source_changed")
                    row = verified["row"]
                    if digest(row) != verified["row_sha256"]:
                        raise AnalysisIntegrityError("analysis_evidence_invalid")
                    rows.append(row)
                    pairs.append([event_key, source_hash])
                    references[retained["receipt_id"]] = retained["reference"]
                    provenance.append({
                        "event_key": event_key, "source_hash": source_hash,
                        "accepted_receipt_id": retained["receipt_id"],
                        "accepted_ingested_at": verified["accepted_ingested_at"],
                        "original_ingested_at": event["metadata"]["ingested_at"],
                        "duplicate_deliveries_in_receipt": verified["duplicate_deliveries_in_receipt"],
                        "original_observation_hash_matches": verified["original_observation_hash_matches"],
                    })
                    source_metadata.append([event_key, source_hash, event["metadata"], retained])
            if len(rows) != count or digest(pairs) != source.get("event_set_sha256"):
                raise AnalysisIntegrityError("analysis_source_incomplete")
            if (min(utc(row["ObservedAt"]) for row in rows) != utc(source["observed_start"])
                    or max(utc(row["ObservedAt"]) for row in rows) != utc(source["observed_end"])):
                raise AnalysisIntegrityError("analysis_evidence_invalid")
            run = self._run(cursor, config, key)
            if run is None:
                run = {"run_id": source["run_id"], "baseline_start": stamp(utc(source["observed_start"])),
                       "baseline_origin": "first_complete_accepted_snapshot_observed_start",
                       "latest_revision_id": None, "latest_snapshot_id": None, "sequence": 0,
                       "last_error": None, "reference_time": None, "pack_identity": None,
                       "evidence_sha256": None}
                self._save_run(cursor, config, key, run)
            snapshot = {
                "schema_version": "watch-analysis-snapshot-v1", "watch_id": config.watch_id,
                "source_policy_identity": config.watch_config.identity, "producer_key": config.producer.key,
                "run_id": source["run_id"], "run_key": key, "baseline_start": run["baseline_start"],
                "baseline_origin": run["baseline_origin"], "evidence_sha256": source["event_set_sha256"],
                "event_set_hash_contract": source["event_set_hash_contract"],
                "accepted_metadata_sha256": digest(source_metadata),
                "event_identities": pairs, "event_provenance": provenance, "rows": rows, "receipts": references,
                "late_before_baseline_count": sum(utc(row["ObservedAt"]) < utc(run["baseline_start"]) for row in rows),
                **OVERLAY,
            }
            if len(canonical(snapshot)) > config.max_snapshot_bytes:
                raise AnalysisIntegrityError("analysis_bounds_exceeded")
            return {"snapshot_id": digest(snapshot), "snapshot": snapshot, "run": run, "source": source}

    def _validate_snapshot_source(self, cursor, config, snapshot, *, allow_growth=False):
        expected = {tuple(pair) for pair in snapshot["event_identities"]} if allow_growth else None
        top, tail = self._limit(config.max_rows + 1)
        hint = self.SOURCE_READ_HINT if self.sql_server else ""
        cursor.execute(
            f"SELECT {top}e.event_key,e.source_hash,m.body,r.body,r.interval_id,i.state,i.body "
            f"FROM {self.table('Evidence')} e "
            f"LEFT JOIN {self.source_table('Events')} m{hint} ON m.watch_id=? "
            "AND m.event_key=e.event_key AND m.source_hash=e.source_hash "
            f"LEFT JOIN {self.source_table('Receipts')} r{hint} ON r.receipt_id=e.receipt_id "
            "AND r.watch_id=m.watch_id "
            f"LEFT JOIN {self.source_table('Intervals')} i{hint} ON i.interval_id=r.interval_id "
            "AND i.watch_id=m.watch_id "
            f"WHERE e.watch_id=? AND e.run_key=? ORDER BY e.event_key,e.source_hash{tail}",
            (config.source_watch_id, config.watch_id, snapshot["run_key"]))
        current, byte_count = [], 0
        while True:
            records = cursor.fetchmany(32)
            if not records:
                break
            for event_key, source_hash, metadata, *receipt in records:
                if expected is not None and (event_key, source_hash) not in expected:
                    continue
                if metadata is None:
                    raise AnalysisIntegrityError("analysis_source_changed")
                event = {"event_key": event_key, "source_hash": source_hash, "metadata": strict_json(metadata)}
                item = [event_key, source_hash, event["metadata"], self._retained(config, event, receipt)]
                byte_count += len(canonical(item))
                if byte_count > config.max_snapshot_bytes * 4:
                    raise AnalysisIntegrityError("analysis_bounds_exceeded")
                current.append(item)
        if digest(current) != snapshot["accepted_metadata_sha256"]:
            raise AnalysisIntegrityError("analysis_source_changed")

    @staticmethod
    def _source_evidence_identity(source):
        if type(source) is not dict or any(field not in source for field in SOURCE_EVIDENCE_FIELDS):
            raise AnalysisIntegrityError("analysis_source_changed")
        # last_capture/last_receipt_id/last_evidence describe repeat collection,
        # not the accepted set. Its original receipts are independently revalidated.
        return digest({field: source[field] for field in SOURCE_EVIDENCE_FIELDS})

    def advance_run(self, config, lease, candidate, *, error=None, now=None):
        with self.transaction() as cursor:
            state, at = self.fenced(cursor, config, lease, now)
            if candidate["run_key"] not in state.get("priority_run_keys", []):
                state["run_cursor"] = candidate["run_key"]
            if error:
                state.update(last_error=error if error in ERRORS else "analysis_internal_failure",
                             error_at=stamp(at))
                run = self._run(cursor, config, candidate["run_key"])
                if run:
                    run["last_error"] = state["last_error"]
                    self._save_run(cursor, config, candidate["run_key"], run)
            else:
                run = self._run(cursor, config, candidate["run_key"])
                if run and run["last_error"]:
                    run["last_error"] = None
                    self._save_run(cursor, config, candidate["run_key"], run)
            self.save(cursor, config, state)

    def commit(self, config, lease, prepared, result, reference_time, now=None):
        snapshot, snapshot_id = prepared["snapshot"], prepared["snapshot_id"]
        if (digest(snapshot) != snapshot_id or len(canonical(snapshot)) > config.max_snapshot_bytes
                or snapshot["watch_id"] != config.watch_id
                or snapshot["producer_key"] != config.producer.key
                or snapshot["source_policy_identity"] != config.watch_config.identity
                or snapshot["run_key"] != self._run_key(config, snapshot["run_id"])
                or digest(snapshot["event_identities"]) != snapshot["evidence_sha256"]):
            raise AnalysisIntegrityError("analysis_evidence_invalid")
        if (result.get("schema_version") != "watch-analysis-v1"
                or result.get("evidence_sha256") != snapshot["evidence_sha256"]
                or result.get("watch_id") != config.watch_id or result.get("run_id") != snapshot["run_id"]
                or result.get("producer_key") != config.producer.key
                or result.get("pack", {}).get("sha256") != config.pack_identity
                or utc(result["baseline_start"]) != utc(snapshot["baseline_start"])
                or utc(result["reference_time"]) != utc(reference_time)
                or result.get("IsSynthetic") is not True
                or result.get("OperationalUse") != "prohibited" or result.get("execution_allowed") is not False
                or len(canonical(result)) > config.max_result_bytes):
            raise AnalysisIntegrityError("analysis_evidence_invalid")
        reference_time = stamp(utc(reference_time))
        revision_id = digest([snapshot_id, config.pack_identity, reference_time])
        with self.transaction() as cursor:
            state, at = self.fenced(cursor, config, lease, now)
            # Shared source-row lock only for final compare+commit, never a collector lease.
            hint = " WITH (HOLDLOCK)" if self.sql_server else ""
            cursor.execute(f"SELECT body FROM {self.source_table('Runs')}{hint} WHERE watch_id=? AND run_key=?",
                           (config.source_watch_id, snapshot["run_key"]))
            live = cursor.fetchone()
            if (live is None or self._source_evidence_identity(strict_json(live[0]))
                    != self._source_evidence_identity(prepared["source"])):
                raise AnalysisIntegrityError("analysis_source_changed")
            self._validate_snapshot_source(cursor, config, snapshot)
            state, at = self.fenced(cursor, config, lease, now)
            cursor.execute(f"SELECT body FROM {self.table('Revisions')} WHERE revision_id=? AND watch_id=?",
                           (revision_id, config.watch_id))
            old = cursor.fetchone()
            if old:
                if self._revision(old[0])["result"] != result:
                    raise AnalysisIntegrityError("analysis_nondeterministic_replay")
                return revision_id
            run = self._run(cursor, config, snapshot["run_key"])
            if run is None or run != prepared["run"]:
                raise AnalysisIntegrityError("analysis_source_changed")
            cursor.execute(f"SELECT body FROM {self.table('Snapshots')} WHERE snapshot_id=?", (snapshot_id,))
            stored = cursor.fetchone()
            if stored and strict_json(stored[0]) != snapshot:
                raise AnalysisIntegrityError("analysis_evidence_invalid")
            if not stored:
                cursor.execute(f"INSERT INTO {self.table('Snapshots')} "
                               "(snapshot_id,watch_id,run_key,body) VALUES (?,?,?,?)",
                               (snapshot_id, config.watch_id, snapshot["run_key"], encoded(snapshot)))
            revision = {
                "schema_version": "watch-analysis-revision-v1", "revision_id": revision_id,
                "snapshot_id": snapshot_id, "watch_id": config.watch_id, "run_id": snapshot["run_id"],
                "sequence": run["sequence"] + 1, "supersedes_revision_id": run["latest_revision_id"],
                "pack_identity": config.pack_identity, "reference_time": reference_time,
                "reference_policy": "meaningful_boundaries_within_fixed_two_hour_run_not_live_health",
                "baseline_start": run["baseline_start"], "committed_at": stamp(at),
                "interpretation": "accepted_evidence_reinterpretation" if (
                    run["evidence_sha256"] and run["evidence_sha256"] != snapshot["evidence_sha256"])
                    else "initial" if not run["latest_revision_id"] else "reference_or_pack_revision",
                "result_sha256": digest(result), "result": result, **OVERLAY,
            }
            revision["artifact_sha256"] = digest(revision)
            cursor.execute(f"INSERT INTO {self.table('Revisions')} "
                           "(revision_id,watch_id,run_key,sequence,snapshot_id,body) VALUES (?,?,?,?,?,?)",
                           (revision_id, config.watch_id, snapshot["run_key"], revision["sequence"],
                            snapshot_id, encoded(revision)))
            run.update(latest_revision_id=revision_id, latest_snapshot_id=snapshot_id,
                       sequence=revision["sequence"], reference_time=reference_time,
                       evidence_sha256=snapshot["evidence_sha256"], pack_identity=config.pack_identity,
                       last_error=None)
            self._save_run(cursor, config, snapshot["run_key"], run)
            remember_recent_run(state, "recent_revision_runs", snapshot["run_key"])
            state.update(last_success=stamp(at), last_error=None, failures=0, retry_at=None,
                         revision_count=state["revision_count"] + 1)
            self.save(cursor, config, state)
            return revision_id

    def fail(self, config, lease, code, now=None):
        with self.transaction() as cursor:
            state, at = self.fenced(cursor, config, lease, now)
            state["failures"] += 1
            state["total_failures"] += 1
            delay = min(config.max_retry_seconds, config.retry_seconds * 2 ** min(state["failures"] - 1, 10))
            state.update(last_error=code if code in ERRORS else "analysis_internal_failure",
                         error_at=stamp(at), retry_at=stamp(at + timedelta(seconds=delay)))
            self.save(cursor, config, state)

    def recovered(self, config, lease, now=None):
        """A verified unchanged snapshot is also a successful retry."""
        with self.transaction() as cursor:
            state, at = self.fenced(cursor, config, lease, now)
            state.update(last_success=stamp(at), last_error=None, failures=0, retry_at=None)
            self.save(cursor, config, state)

    def _read_scope(self, cursor, config):
        self._source_policy(cursor, config)
        return self.policy(cursor, config, lock=False)

    def status(self, config, now=None):
        with self.transaction() as cursor:
            state = self._read_scope(cursor, config)
            at = self.now(cursor, now)
            public = {key: value for key, value in (state or {}).items() if key != "owner"}
            status = ("paused" if not config.enabled else "waiting" if not state
                      else "error" if state["last_error"] else "running"
                      if state["lease_until"] and utc(state["lease_until"]) > at
                      else "observing" if state["revision_count"] else "waiting")
            top, tail = self._limit(config.max_history + 1)
            cursor.execute(f"SELECT {top}body FROM {self.table('Runs')} "
                           f"WHERE watch_id=? ORDER BY run_key{tail}", (config.watch_id,))
            runs = cursor.fetchall()
            return self._bounded({
                **public, "schema_version": "watch-analysis-status-v1", "watch_id": config.watch_id,
                "source_watch_id": config.source_watch_id,
                "enabled": config.enabled, "status": status, "server_time": stamp(at),
                "persisted_state_loaded": state is not None,
                "runs": [strict_json(row[0]) for row in runs[:config.max_history]],
                "runs_truncated": len(runs) > config.max_history, **OVERLAY,
            }, config)

    def _run_key(self, config, run_id):
        if not isinstance(run_id, str) or not 1 <= len(run_id) <= 256:
            raise ContractError("watch_analysis_run_id_invalid")
        return digest([config.producer.key, run_id, "midstream"])

    def _bounded(self, value, config):
        if len(canonical(value)) > config.max_response_bytes:
            raise ContractError("watch_analysis_response_too_large")
        return value

    def read_snapshot(self, config, snapshot_id):
        if not _hex(snapshot_id):
            raise ContractError("watch_analysis_snapshot_id_invalid")
        with self.transaction() as cursor:
            self._read_scope(cursor, config)
            cursor.execute(f"SELECT body FROM {self.table('Snapshots')} WHERE watch_id=? AND snapshot_id=?",
                           (config.watch_id, snapshot_id))
            row = cursor.fetchone()
            if row is None:
                return None
            value = strict_json(row[0])
            if (digest(value) != snapshot_id or value.get("watch_id") != config.watch_id
                    or value.get("producer_key") != config.producer.key
                    or value.get("source_policy_identity") != config.watch_config.identity
                    or value.get("run_key") != self._run_key(config, value.get("run_id"))):
                raise AnalysisIntegrityError("analysis_evidence_invalid")
            if len(canonical(value)) > config.max_snapshot_bytes:
                raise ContractError("watch_analysis_snapshot_too_large")
            return {"snapshot_id": snapshot_id, **value}

    def _revision(self, body):
        revision = strict_json(body)
        if (digest({key: value for key, value in revision.items() if key != "artifact_sha256"})
                != revision.get("artifact_sha256")
                or digest(revision["result"]) != revision["result_sha256"]
                or digest([revision["snapshot_id"], revision["pack_identity"], revision["reference_time"]])
                != revision["revision_id"]):
            raise AnalysisIntegrityError("analysis_evidence_invalid")
        return revision

    def verify_latest(self, config, lease, prepared, now=None):
        with self.transaction() as cursor:
            self.fenced(cursor, config, lease, now)
            cursor.execute(f"SELECT s.body,r.body FROM {self.table('Snapshots')} s "
                           f"JOIN {self.table('Revisions')} r ON r.snapshot_id=s.snapshot_id "
                           "AND r.watch_id=s.watch_id AND r.run_key=s.run_key "
                           "WHERE s.watch_id=? AND s.snapshot_id=? AND r.revision_id=?",
                           (config.watch_id, prepared["snapshot_id"], prepared["run"]["latest_revision_id"]))
            row = cursor.fetchone()
            if row is None or strict_json(row[0]) != prepared["snapshot"]:
                raise AnalysisIntegrityError("analysis_evidence_invalid")
            revision = self._revision(row[1])
            if revision["snapshot_id"] != prepared["snapshot_id"]:
                raise AnalysisIntegrityError("analysis_evidence_invalid")

    def read_result(self, config, run_id, revision_id=None):
        key = self._run_key(config, run_id)
        if revision_id is not None and not _hex(revision_id):
            raise ContractError("watch_analysis_revision_id_invalid")
        with self.transaction() as cursor:
            self._read_scope(cursor, config)
            if revision_id is None:
                run = self._run(cursor, config, key)
                revision_id = run["latest_revision_id"] if run else None
            cursor.execute(f"SELECT body FROM {self.table('Revisions')} "
                           "WHERE watch_id=? AND run_key=? AND revision_id=?",
                           (config.watch_id, key, revision_id))
            row = cursor.fetchone()
            return self._bounded(self._revision(row[0]), config) if row else None

    def read_history(self, config, run_id, limit=20):
        if type(limit) is not int or not 1 <= limit <= config.max_history:
            raise ContractError("watch_analysis_history_limit_invalid")
        key = self._run_key(config, run_id)
        with self.transaction() as cursor:
            self._read_scope(cursor, config)
            top, tail = self._limit(limit + 1)
            cursor.execute(f"SELECT {top}body FROM {self.table('Revisions')} "
                           f"WHERE watch_id=? AND run_key=? ORDER BY sequence DESC{tail}",
                           (config.watch_id, key))
            rows = cursor.fetchall()
            items = [{name: value for name, value in self._revision(row[0]).items() if name != "result"}
                     for row in rows[:limit]]
            return self._bounded({"schema_version": "watch-analysis-history-v1", "run_id": run_id,
                                  "revisions": items, "truncated": len(rows) > limit, **OVERLAY}, config)

    def list_findings(self, config, run_id=None):
        with self.transaction() as cursor:
            self._read_scope(cursor, config)
            top, tail = self._limit(config.max_history + 1)
            if run_id is None:
                cursor.execute(f"SELECT {top}body FROM {self.table('Runs')} "
                               f"WHERE watch_id=? ORDER BY run_key{tail}", (config.watch_id,))
            else:
                cursor.execute(f"SELECT body FROM {self.table('Runs')} WHERE watch_id=? AND run_key=?",
                               (config.watch_id, self._run_key(config, run_id)))
            runs = cursor.fetchall()
            findings, size, truncated = [], 0, len(runs) > config.max_history
            for row in runs[:config.max_history]:
                run = strict_json(row[0])
                if not run["latest_revision_id"]:
                    continue
                cursor.execute(f"SELECT body FROM {self.table('Revisions')} WHERE revision_id=? AND watch_id=?",
                               (run["latest_revision_id"], config.watch_id))
                revision = self._revision(cursor.fetchone()[0])
                for finding in revision["result"].get("findings", []):
                    item = {**finding, "revision_id": revision["revision_id"],
                            "snapshot_id": revision["snapshot_id"], "run_id": run["run_id"],
                            "analysis_error": run["last_error"], **OVERLAY}
                    size += len(canonical(item))
                    if size > config.max_response_bytes - 1024:
                        truncated = True
                        break
                    findings.append(item)
                if size > config.max_response_bytes - 1024:
                    break
            return self._bounded({"schema_version": "watch-analysis-findings-v1", "watch_id": config.watch_id,
                                  "findings": findings, "truncated": truncated, **OVERLAY}, config)


class SqlServerWatchAnalysisStore(_AnalysisStore):
    sql_server = True


class SQLiteWatchAnalysisStore(_AnalysisStore):
    def __init__(self, path, *, clock=None):
        self.path = str(path)
        if self.path == ":memory:":
            raise ContractError("watch_analysis_tests_require_persistent_sqlite_path")
        super().__init__(lambda: sqlite3.connect(self.path, timeout=10), clock=clock)

    def bootstrap_schema(self):
        with closing(self.connection_factory()) as connection:
            existing = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                "('WatchAnalysisPolicies','WatchAnalysisEvidence','WatchAnalysisRuns',"
                "'WatchAnalysisSnapshots','WatchAnalysisRevisions')").fetchall()
            if existing:
                raise ContractError("untracked_watch_analysis_schema")
            script = (Path(__file__).parent / "migrations" / "001_analysis.sqlite.sql").read_text(encoding="utf-8")
            try:
                connection.executescript("BEGIN IMMEDIATE;\n" + script + "\nCOMMIT;")
            except BaseException:
                connection.rollback()
                raise
