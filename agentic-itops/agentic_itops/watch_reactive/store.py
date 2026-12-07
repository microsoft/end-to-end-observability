"""SQL server-time claims, immutable intents, and bounded model-free history."""
from datetime import timedelta
from dataclasses import asdict
import json
import logging
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from ..consumer.contracts import ContractError, canonical, digest, strict_json, utc
from ..consumer.storage_contract import IntegrityConflict, LostLease
from ..watch.store import _WatchStore, encoded, stamp
from ..watch_analysis.store import _AnalysisStore, recent_run_keys
from ..watch_outputs.store import _OutputStore
from ..watch_outputs.contracts import SAFETY, is_hash
from .candidate import build_candidate, eligibility
from .config import require

LOGGER = logging.getLogger(__name__)


def _retry_transient(method):
    # A deadlock/lock-timeout victim is rolled back completely and these bodies are
    # pure SQL, so re-running them is safe; observe/analyze timers contend on source tables.
    def wrapper(self, *args, **kwargs):
        for attempt in range(3):
            try:
                return method(self, *args, **kwargs)
            except Exception as error:
                if type(error).__name__ != "OperationalError" or attempt == 2:
                    raise
                time.sleep(0.5 * (attempt + 1))
    wrapper.__name__, wrapper.__doc__ = method.__name__, method.__doc__
    return wrapper


class _GuardAnalysis(_AnalysisStore):
    # Guard re-checks are read-only; without HOLDLOCK, Azure SQL read-committed snapshot
    # keeps them from blocking (and timing out) the collector's observe writes.
    SOURCE_READ_HINT = ""


class _ReactiveStore(_WatchStore):
    COLLECTOR_ANCHORS = ("run_id", "surface", "observed_start", "ingestion_start", "first_capture")
    SOURCE_RECHECK_SECONDS = 60

    def table(self, name):
        return ("dbo." if self.sql_server else "") + "WatchReactive" + name

    def _limit(self, limit):
        return (f"TOP ({int(limit)}) ", "") if self.sql_server else ("", f" LIMIT {int(limit)}")

    def _checked(self, row):
        if row is None:
            return None
        value = strict_json(row[0])
        if (type(value) is not dict or digest(value) != row[1]
                or any(value.get(key) != expected or type(value.get(key)) is not type(expected)
                       for key, expected in SAFETY.items())):
            raise IntegrityConflict("watch_reactive_artifact_changed")
        return value

    def _lock(self, cursor):
        # A single narrow admission mutex makes hourly/activation bounds global
        # across watches, without keeping a transaction during network work.
        hint = " WITH (UPDLOCK,HOLDLOCK)" if self.sql_server else ""
        cursor.execute(f"SELECT body FROM {self.table('Policies')}{hint} WHERE watch_id=?", ("global",))
        row = cursor.fetchone()
        if row is None:
            cursor.execute(f"INSERT INTO {self.table('Policies')} (watch_id,body) VALUES (?,?)",
                           ("global", "{}"))

    def _source(self, cursor, config, case_id, *, allow_growth=False):
        output = _OutputStore(self.connection_factory)
        output.sql_server = self.sql_server
        cfg = config.output_config
        require(output._source_scope(cursor, cfg), "source_policy_missing")
        head = output._case(cursor, cfg, case_id)
        if head is None:
            raise KeyError("unknown_watch_reactive_case")
        source, _, _ = output._source(cursor, cfg, head["run_key"], lock=False)
        require(type(source["numerical"]) is dict, "analysis_missing")
        if not allow_growth and digest(source) != head["source_fingerprint"]:
            raise IntegrityConflict("watch_reactive_source_changed")
        projection = head["projection"]["source"]
        analysis = _GuardAnalysis(self.connection_factory)
        analysis.sql_server = self.sql_server
        cursor.execute(f"SELECT body FROM {analysis.table('Snapshots')} WHERE watch_id=? AND snapshot_id=?",
                       (config.watch_id, projection["snapshot_id"]))
        raw = cursor.fetchone()
        if raw is None:
            raise IntegrityConflict("watch_reactive_snapshot_missing")
        snapshot = strict_json(raw[0])
        if digest(snapshot) != projection["snapshot_id"]:
            raise IntegrityConflict("watch_reactive_snapshot_changed")
        cursor.execute(f"SELECT body FROM {analysis.table('Revisions')} WHERE watch_id=? AND revision_id=?",
                       (config.watch_id, projection["revision_id"]))
        raw = cursor.fetchone()
        if raw is None:
            raise IntegrityConflict("watch_reactive_revision_missing")
        revision = analysis._revision(raw[0])
        analysis._validate_snapshot_source(cursor, cfg.analysis_config, snapshot, allow_growth=allow_growth)
        if (source["numerical"]["latest_revision_id"] != revision["revision_id"]
                or source["numerical"].get("last_error")):
            raise IntegrityConflict("watch_reactive_analysis_not_current")
        if allow_growth:
            numerical = source["numerical"]
            require(all(numerical.get(key) == expected for key, expected in (
                ("latest_snapshot_id", revision["snapshot_id"]),
                ("sequence", revision["sequence"]), ("reference_time", revision["reference_time"]),
                ("pack_identity", revision["pack_identity"]),
                ("evidence_sha256", snapshot["evidence_sha256"]),
            )), "numerical_binding_changed")
        else:
            collector = self._collector(cursor, config, snapshot["run_key"])
            self._collector_continuity(cursor, config, {
                "collector_anchor": {key: collector[key] for key in self.COLLECTOR_ANCHORS}}, snapshot)
        return head, snapshot, revision

    def _collector(self, cursor, config, run_key):
        prefix = ("dbo." if self.sql_server else "") + "Watch"
        table = prefix + "Runs"
        source_config = config.output_config.analysis_config
        cursor.execute(f"SELECT identity_hash,body FROM {prefix}Policies WHERE watch_id=?",
                       (source_config.source_watch_id,))
        policy = cursor.fetchone()
        if (policy is None or policy[0] != source_config.watch_config.identity
                or strict_json(policy[1]).get("last_error")):
            raise IntegrityConflict("watch_reactive_collector_unhealthy")
        cursor.execute(f"SELECT body FROM {table} WHERE watch_id=? AND run_key=?",
                       (source_config.source_watch_id, run_key))
        raw = cursor.fetchone()
        if raw is None:
            raise IntegrityConflict("watch_reactive_collector_missing")
        value = strict_json(raw[0])
        _AnalysisStore._source_evidence_identity(value)
        return value

    def _collector_continuity(self, cursor, config, value, snapshot):
        analysis_config = config.output_config.analysis_config
        run = self._collector(cursor, config, snapshot["run_key"])
        pairs = run.get("_accepted_event_index")
        if (type(pairs) is not list or not 0 < len(pairs) <= min(2000, analysis_config.max_rows)
                or any(type(pair) is not list or len(pair) != 2 or not all(is_hash(key) for key in pair)
                       for pair in pairs)):
            raise IntegrityConflict("watch_reactive_collector_index_missing_or_invalid")
        keys = {tuple(pair) for pair in pairs}
        original = {tuple(pair) for pair in snapshot["event_identities"]}
        if (len(keys) != len(pairs) or pairs != sorted(pairs) or not original <= keys
                or type(run["event_count"]) is not int or type(run["unique_count"]) is not int
                or run["event_count"] != len(pairs) or run["unique_count"] != len(pairs)
                or digest(pairs) != run["event_set_sha256"]
                or run["coverage"] != "complete_as_queried"
                or run["event_set_hash_contract"] != snapshot["event_set_hash_contract"]
                or run["run_id"] != snapshot["run_id"] or run["surface"] != "midstream"
                or any(run[key] != value["collector_anchor"][key] for key in self.COLLECTOR_ANCHORS)
                or utc(run["observed_end"]) < max(utc(row["ObservedAt"]) for row in snapshot["rows"])
                or utc(run["ingestion_end"]) < utc(run["ingestion_start"])):
            raise IntegrityConflict("watch_reactive_collector_continuity_changed")
        new = sorted(keys - original)
        analysis = _GuardAnalysis(self.connection_factory)
        analysis.sql_server = self.sql_server
        # SQL Server: JSON_VALUE is nvarchar(4000); compared as is, it converts the char(64) key column and
        # scans WatchReceipts, so it is cast to char(64). The IN list gives point seeks on the primary key
        # (watch_id,event_key) in front of the exact pairs, and loop joins keep every batch to seeks.
        # 100 pairs make 1 + 3 * 100 parameters (SQL Server allows 2,100).
        receipt_key = ("CAST(JSON_VALUE(m.body,'$.accepted_receipt_id') AS char(64))" if self.sql_server
                       else "json_extract(m.body,'$.accepted_receipt_id')")
        option = " OPTION (LOOP JOIN)" if self.sql_server else ""
        for start in range(0, len(new), 100):
            batch = new[start:start + 100]
            marks = ",".join("?" for _ in batch)
            selectors = " OR ".join("(m.event_key=? AND m.source_hash=?)" for _ in batch)
            cursor.execute(
                f"SELECT m.event_key,m.source_hash,m.body,r.body,r.interval_id,i.state,i.body "
                f"FROM {analysis.source_table('Events')} m "
                f"LEFT JOIN {analysis.source_table('Receipts')} r ON r.watch_id=m.watch_id "
                f"AND r.receipt_id={receipt_key} "
                f"LEFT JOIN {analysis.source_table('Intervals')} i ON i.watch_id=r.watch_id "
                f"AND i.interval_id=r.interval_id WHERE m.watch_id=? AND m.event_key IN ({marks}) "
                f"AND ({selectors}){option}",
                (analysis_config.source_watch_id, *(pair[0] for pair in batch),
                 *(key for pair in batch for key in pair)))
            found = set()
            for event_key, source_hash, body, *receipt in cursor.fetchall():
                event = {"event_key": event_key, "source_hash": source_hash, "metadata": strict_json(body)}
                if event["metadata"]["run_key"] != snapshot["run_key"]:
                    raise IntegrityConflict("watch_reactive_collector_event_scope_changed")
                analysis._retained(analysis_config, event, receipt)
                found.add((event_key, source_hash))
            if found != set(batch):
                raise IntegrityConflict("watch_reactive_collector_event_missing")

    def _pinned_source(self, cursor, config, value, now):
        head, _, current = self._source(cursor, config, value["case_id"], allow_growth=True)
        if (head["latest_revision"]["meaning_sha256"] != value["meaning_sha256"]
                or not head["source_ready"] or head["projection"]["observed"]["condition"] != "active"):
            raise IntegrityConflict("watch_reactive_source_authority_changed")
        output = _OutputStore(self.connection_factory)
        analysis = _GuardAnalysis(self.connection_factory)
        output.sql_server = analysis.sql_server = self.sql_server
        cursor.execute(f"SELECT body,body_sha256 FROM {output.table('Revisions')} "
                       "WHERE watch_id=? AND case_id=? AND revision_id=?",
                       (config.watch_id, value["case_id"], value["case_revision_id"]))
        material = output._checked(cursor.fetchone())
        require(material is not None, "material_revision_missing")
        cursor.execute(f"SELECT body FROM {analysis.table('Snapshots')} WHERE watch_id=? AND snapshot_id=?",
                       (config.watch_id, value["snapshot_id"]))
        raw = cursor.fetchone()
        require(raw is not None, "snapshot_missing")
        snapshot = strict_json(raw[0])
        require(digest(snapshot) == value["snapshot_id"], "snapshot_changed")
        cursor.execute(f"SELECT body FROM {analysis.table('Revisions')} WHERE watch_id=? AND revision_id=?",
                       (config.watch_id, value["revision_id"]))
        raw = cursor.fetchone()
        require(raw is not None, "revision_missing")
        revision = analysis._revision(raw[0])
        require(current["sequence"] >= revision["sequence"], "revision_regressed")
        analysis._validate_snapshot_source(cursor, config.output_config.analysis_config,
                                           snapshot, allow_growth=True)
        self._collector_continuity(cursor, config, value, snapshot)
        pinned = {**head, "projection": value["admission_projection"], "latest_revision": material}
        if (eligibility(config, pinned, snapshot, revision, now,
                        watermark=value["enrollment_watermark"]) != "eligible"
                or digest(build_candidate(config, pinned, snapshot, revision)) != value["candidate_sha256"]):
            raise IntegrityConflict("watch_reactive_source_authority_changed")

    def _investigation(self, cursor, config, investigation_id):
        hint = " WITH (UPDLOCK,HOLDLOCK)" if self.sql_server else ""
        cursor.execute(f"SELECT body,body_sha256 FROM {self.table('Investigations')}{hint} "
                       "WHERE watch_id=? AND investigation_id=?", (config.watch_id, investigation_id))
        value = self._checked(cursor.fetchone())
        if value is not None:
            require(value["investigation_id"] == investigation_id and value["watch_id"] == config.watch_id,
                    "investigation_scope_differs")
        return value

    def _save(self, cursor, value):
        cursor.execute(f"UPDATE {self.table('Investigations')} SET state=?,body=?,body_sha256=? "
                       "WHERE investigation_id=?",
                       (value["state"], encoded(value), digest(value), value["investigation_id"]))

    def acquire_pipeline(self, config, *, model_free=False):
        with self.transaction() as cursor:
            self._lock(cursor)
            now = self.now(cursor)
            if not model_free and not config.authorized(now):
                return None
            cursor.execute(f"SELECT body FROM {self.table('Policies')} WHERE watch_id=?", ("global",))
            state = strict_json(cursor.fetchone()[0])
            pipelines = state.setdefault("pipelines", {})
            previous = pipelines.get(config.watch_id)
            if previous and utc(previous["until"]) > now:
                return None
            lease = {"owner": uuid4().hex, "fence": previous["fence"] + 1 if previous else 1,
                     "identity": config.identity, "model_free": model_free,
                     "until": stamp(now + timedelta(seconds=40) if model_free else min(
                         utc(config.authority.expires_at), now + timedelta(seconds=config.lease_seconds + 40)))}
            pipelines[config.watch_id] = lease
            cursor.execute(f"UPDATE {self.table('Policies')} SET body=? WHERE watch_id=?",
                           (encoded(state), "global"))
            return lease

    @_retry_transient
    def pipeline_guard(self, config, lease, *, release=False):
        with self.transaction() as cursor:
            self._lock(cursor)
            cursor.execute(f"SELECT body FROM {self.table('Policies')} WHERE watch_id=?", ("global",))
            state = strict_json(cursor.fetchone()[0])
            held = state.get("pipelines", {}).get(config.watch_id)
            now = self.now(cursor)
            if held != lease:
                raise LostLease("watch_reactive_pipeline_lost")
            if release:
                state["pipelines"][config.watch_id] = {**lease, "until": stamp(now)}
                cursor.execute(f"UPDATE {self.table('Policies')} SET body=? WHERE watch_id=?",
                               (encoded(state), "global"))
                return
            if (utc(held["until"]) <= now or held["identity"] != config.identity
                    or (not held["model_free"] and not config.authorized(now))):
                raise LostLease("watch_reactive_pipeline_expired")

    def _case_page(self, cursor, config, state, output):
        priority = []
        if config.max_per_tick > 1:
            policy = output.policy(cursor, config.output_config, lock=False)
            keys = recent_run_keys(policy, "recent_case_ids") if policy else []
            if keys:
                placeholders = ",".join("?" for _ in keys)
                cursor.execute(f"SELECT case_id,body,body_sha256 FROM {output.table('Cases')} "
                               f"WHERE watch_id=? AND case_id IN ({placeholders})", (config.watch_id, *keys))
                recent = []
                for key, body, sha in cursor.fetchall():
                    head = output._checked((body, sha))
                    recent.append((utc(head["projection"]["source"]["reference_time"]), key))
                priority = [key for _, key in sorted(recent, reverse=True)][:config.max_per_tick - 1]
        top, tail = self._limit(config.max_per_tick - len(priority))
        cursor.execute(f"SELECT {top}case_id FROM {output.table('Cases')} "
                       f"WHERE watch_id=? AND case_id>? ORDER BY case_id{tail}",
                       (config.watch_id, state["cursor"]))
        historical = [item[0] for item in cursor.fetchall()]
        if not historical:
            state["cursor"] = ""
        priority = [(key, False) for key in priority if key not in historical]
        ordinary = [(key, True) for key in historical]
        return ordinary + priority if state.get("historical_scan_due") else priority + ordinary

    def claim(self, config):
        if not config.enabled:
            return None
        with self.transaction() as cursor:
            self._lock(cursor)
            now = self.now(cursor)
            if not config.authorized(now):
                return None
            cursor.execute(f"SELECT body,body_sha256 FROM {self.table('Investigations')} "
                           "WHERE state IN ('claimed','running') AND lease_until<=?", (stamp(now),))
            for raw in cursor.fetchall():
                abandoned = self._checked(raw)
                abandoned.update(state="uncertain", error="lease_expired_no_automatic_retry",
                                 finished_at=stamp(now))
                self._save(cursor, abandoned)
            cursor.execute(f"SELECT body FROM {self.table('Policies')} WHERE watch_id=?", (config.watch_id,))
            row = cursor.fetchone()
            state = strict_json(row[0]) if row else None
            if state is None or state["activation_id"] != config.authority.activation_id:
                state = {"cursor": "", "activation_id": config.authority.activation_id,
                         "policy_identity": config.identity, "enrolled_at": stamp(now),
                         "enrollment_watermark": stamp(max(now, utc(config.authority.enrollment_watermark)))}
                if row:
                    cursor.execute(f"UPDATE {self.table('Policies')} SET body=? WHERE watch_id=?",
                                   (encoded(state), config.watch_id))
                else:
                    cursor.execute(f"INSERT INTO {self.table('Policies')} (watch_id,body) VALUES (?,?)",
                                   (config.watch_id, encoded(state)))
                # Enrollment itself cannot launch a previously accepted case.
                return None
            require(state["policy_identity"] == config.identity, "activation_policy_changed")
            output = _OutputStore(self.connection_factory)
            output.sql_server = self.sql_server
            cases = self._case_page(cursor, config, state, output)
            claimed = None
            for case_id, historical in cases:
                if historical:
                    state["cursor"] = case_id
                    state["historical_scan_due"] = False
                try:
                    # A 24/7 stream grows the run between analysis ticks; the accepted
                    # snapshot/revision stay bound, like the post-claim pinned guard.
                    head, snapshot, revision = self._source(cursor, config, case_id, allow_growth=True)
                except (ContractError, IntegrityConflict) as exc:
                    # An old unprojected source is not healthy or eligible; keep
                    # scanning so it cannot starve other independently fresh cases.
                    LOGGER.info("watch_reactive_claim_scan watch_id=%s case=%s historical=%s reason=skip:%s",
                                config.watch_id, case_id[:12], historical, str(exc)[:120])
                    continue
                material = head["latest_revision"]
                decision_id = digest(["watch-reactive-decision-v1", config.watch_id,
                                      case_id, material["revision_id"]])
                cursor.execute(f"SELECT decision_id FROM {self.table('Decisions')} WHERE decision_id=?",
                               (decision_id,))
                if cursor.fetchone():
                    LOGGER.info("watch_reactive_claim_scan watch_id=%s case=%s historical=%s reason=already_decided",
                                config.watch_id, case_id[:12], historical)
                    continue
                reason = eligibility(config, head, snapshot, revision, now,
                                     watermark=state["enrollment_watermark"])
                authority = config.authority
                if reason == "eligible":
                    cursor.execute(f"SELECT COUNT(*) FROM {self.table('Investigations')} "
                                   "WHERE activation_id=?", (authority.activation_id,))
                    activation_count = cursor.fetchone()[0]
                    cursor.execute(f"SELECT COUNT(*) FROM {self.table('Investigations')} "
                                   "WHERE created_at>=?", (stamp(now - timedelta(hours=1)),))
                    hourly_count = cursor.fetchone()[0]
                    cursor.execute(f"SELECT COUNT(*) FROM {self.table('Investigations')} "
                                   "WHERE watch_id=? AND case_id=? AND created_at>=?",
                                   (config.watch_id, case_id,
                                    stamp(now - timedelta(seconds=config.cooldown_seconds))))
                    cooldown_count = cursor.fetchone()[0]
                    reason = ("activation_limit" if activation_count >= config.max_per_activation else
                              "hourly_limit" if hourly_count >= config.max_per_hour else
                              "cooldown" if cooldown_count else "eligible")
                decision = {"decision_id": decision_id, "watch_id": config.watch_id,
                            "case_id": case_id, "case_revision_id": material["revision_id"],
                            "reason": reason, "decided_at": stamp(now),
                            "authority_sha256": authority.identity, **SAFETY}
                LOGGER.info("watch_reactive_claim_scan watch_id=%s case=%s historical=%s reason=%s",
                            config.watch_id, case_id[:12], historical, reason)
                if reason in ("source_not_ready", "condition_not_active", "no_active_episode",
                              "reference_stale_or_future", "observations_stale_or_future"):
                    decision_id = digest(["watch-reactive-observation-v1", decision_id,
                                          revision["revision_id"], reason])
                    decision.update(decision_id=decision_id, decision_kind="eligibility_observation")
                    cursor.execute(f"SELECT decision_id FROM {self.table('Decisions')} WHERE decision_id=?",
                                   (decision_id,))
                    if cursor.fetchone():
                        continue
                cursor.execute(f"INSERT INTO {self.table('Decisions')} "
                               "(decision_id,watch_id,case_id,body,body_sha256) VALUES (?,?,?,?,?)",
                               (decision_id, config.watch_id, case_id, encoded(decision), digest(decision)))
                if reason != "eligible":
                    continue
                candidate = build_candidate(config, head, snapshot, revision)
                collector = self._collector(cursor, config, snapshot["run_key"])
                investigation_id = digest(["watch-reactive-investigation-v1", decision_id])
                until = min(utc(authority.expires_at), now + timedelta(seconds=config.lease_seconds))
                claimed = {
                    "investigation_id": investigation_id, "watch_id": config.watch_id,
                    "case_id": case_id, "case_revision_id": material["revision_id"],
                    "meaning_sha256": material["meaning_sha256"], "run_id": head["run_id"],
                    "snapshot_id": head["projection"]["source"]["snapshot_id"],
                    "revision_id": revision["revision_id"],
                    "evidence_sha256": snapshot["evidence_sha256"],
                    "candidate_sha256": digest(candidate), "authority_sha256": authority.identity,
                    "reference_time": candidate["watch_numerical_context"]["reference_time"],
                    "latest_observed_at": candidate["watch_provenance"]["latest_observed_at"],
                    "freshness_seconds": config.freshness_seconds,
                    "policy_identity": config.identity, "activation_id": authority.activation_id,
                    "enrollment_watermark": state["enrollment_watermark"],
                    "build_sha256": authority.build_sha256,
                    "admission_projection": head["projection"],
                    "collector_anchor": {key: collector[key] for key in self.COLLECTOR_ANCHORS},
                    "state": "claimed", "owner": uuid4().hex, "fence": 1,
                    "created_at": stamp(now), "lease_until": stamp(until),
                    "finished_at": None, "error": None, "invocation_intent": False,
                    "stage_count": 0, "call_count": 0, **SAFETY,
                }
                cursor.execute(f"INSERT INTO {self.table('Investigations')} "
                               "(investigation_id,watch_id,case_id,activation_id,created_at,lease_until,state,"
                               "body,body_sha256,candidate_body) VALUES (?,?,?,?,?,?,?,?,?,?)",
                               (investigation_id, config.watch_id, case_id, authority.activation_id,
                                stamp(now), stamp(until), "claimed", encoded(claimed), digest(claimed),
                                encoded(candidate)))
                if not historical:
                    state["historical_scan_due"] = True
                break
            if row:
                cursor.execute(f"UPDATE {self.table('Policies')} SET body=? WHERE watch_id=?",
                               (encoded(state), config.watch_id))
            else:
                cursor.execute(f"INSERT INTO {self.table('Policies')} (watch_id,body) VALUES (?,?)",
                               (config.watch_id, encoded(state)))
            return claimed

    def _fenced(self, cursor, config, claim, *, source=True, paid=True):
        value = self._investigation(cursor, config, claim["investigation_id"])
        now = self.now(cursor)
        if (value is None or value["owner"] != claim["owner"] or value["fence"] != claim["fence"]
                or value["state"] not in ("claimed", "running") or utc(value["lease_until"]) <= now):
            raise LostLease("watch_reactive_claim_lost")
        require(config.identity == value["policy_identity"]
                and config.authorized(now, paid=paid), "authority_expired_or_changed")
        cursor.execute(f"SELECT body FROM {self.table('Policies')} WHERE watch_id=?", (config.watch_id,))
        enrollment = cursor.fetchone()
        require(enrollment is not None and strict_json(enrollment[0]).get("policy_identity")
                == value["policy_identity"], "enrollment_superseded")
        if source:
            if "admission_projection" in value:
                # The full pinned-source re-verification is expensive (whole snapshot and
                # collector event set); cheap lease/authority checks above still run every call.
                checks = self.__dict__.setdefault("_source_checked", {})
                key = (value["investigation_id"], value["fence"])
                if key not in checks or (now - checks[key]).total_seconds() >= self.SOURCE_RECHECK_SECONDS:
                    self._pinned_source(cursor, config, value, now)
                    checks[key] = now
                return value, now
            head, snapshot, revision = self._source(cursor, config, value["case_id"])
            if (head["latest_revision"]["revision_id"] != value["case_revision_id"]
                    or head["projection"]["source"]["snapshot_id"] != value["snapshot_id"]
                    or revision["revision_id"] != value["revision_id"]
                    or eligibility(config, head, snapshot, revision, now,
                                   watermark=value["enrollment_watermark"]) != "eligible"
                    or digest(build_candidate(config, head, snapshot, revision)) != value["candidate_sha256"]):
                raise IntegrityConflict("watch_reactive_source_authority_changed")
        return value, now

    @_retry_transient
    def guard(self, config, claim):
        with self.transaction() as cursor:
            value, now = self._fenced(cursor, config, claim)
            return min(
                (utc(value["lease_until"]) - now).total_seconds(),
                config.freshness_seconds - (now - utc(value["reference_time"])).total_seconds(),
                config.freshness_seconds - (now - utc(value["latest_observed_at"])).total_seconds())

    def candidate(self, config, claim):
        with self.transaction() as cursor:
            self._fenced(cursor, config, claim)
            cursor.execute(f"SELECT candidate_body FROM {self.table('Investigations')} WHERE investigation_id=?",
                           (claim["investigation_id"],))
            value = strict_json(cursor.fetchone()[0])
            require(digest(value) == claim["candidate_sha256"], "candidate_changed")
            return value

    def investigation_candidate(self, config, investigation_id):
        """Immutable candidate of this watch's investigation, or None (model-free read)."""
        with self.transaction() as cursor:
            cursor.execute(f"SELECT candidate_body FROM {self.table('Investigations')} "
                           "WHERE watch_id=? AND investigation_id=?", (config.watch_id, investigation_id))
            row = cursor.fetchone()
            return None if row is None else strict_json(row[0])

    def workflow_opened(self, workflow_id):
        with self.transaction() as cursor:
            cursor.execute("SELECT COUNT(*) FROM itops_runtime_workflow WHERE workflow_id=?", (workflow_id,))
            return cursor.fetchone()[0] > 0

    def intent(self, config, claim):
        with self.transaction() as cursor:
            value, now = self._fenced(cursor, config, claim)
            require(not value["invocation_intent"], "invocation_already_intended")
            value.update(state="running", invocation_intent=True, invocation_intended_at=stamp(now))
            self._save(cursor, value)

    @_retry_transient
    def call_intent(self, config, claim, kind, fingerprint):
        with self.transaction() as cursor:
            value, now = self._fenced(cursor, config, claim)
            require(value["invocation_intent"], "invocation_intent_required")
            require(value["call_count"] < 64, "call_journal_limit")
            call_id = digest([claim["investigation_id"], value["call_count"], kind, fingerprint])
            record = {"call_id": call_id, "kind": kind, "request_sha256": fingerprint,
                      "state": "intended", "created_at": stamp(now), **SAFETY}
            cursor.execute(f"INSERT INTO {self.table('Calls')} "
                           "(call_id,investigation_id,body,body_sha256) VALUES (?,?,?,?)",
                           (call_id, claim["investigation_id"], encoded(record), digest(record)))
            value["call_count"] += 1
            self._save(cursor, value)
            return call_id

    @_retry_transient
    def call_finished(self, config, claim, call_id):
        with self.transaction() as cursor:
            # Completion is evidence, not admission: persist after expiry.
            cursor.execute(f"SELECT body,body_sha256 FROM {self.table('Calls')} "
                           "WHERE investigation_id=? AND call_id=?", (claim["investigation_id"], call_id))
            record = self._checked(cursor.fetchone())
            require(record is not None, "call_intent_missing")
            record.update(state="returned", finished_at=stamp(self.now(cursor)))
            cursor.execute(f"UPDATE {self.table('Calls')} SET body=?,body_sha256=? WHERE call_id=?",
                           (encoded(record), digest(record), call_id))

    @_retry_transient
    def event(self, config, claim, kind, event):
        clean = dict(event)
        error = clean.pop("error", None)
        if error is not None:
            from ..consumer.responses import ProviderFailureDetails
            from ..consumer.schema_diagnostics import from_stored_message
            from ..stage_journal import _failure
            clean["diagnostic"] = _failure(error, "agent_execution")
            LOGGER.warning("watch_reactive_stage_error watch_id=%s agent=%s error=%s: %s",
                           config.watch_id, clean.get("agent"), type(error).__name__, str(error)[:600])
            schema = from_stored_message(json.dumps(
                type(error).__name__ + ": " + str(error), ensure_ascii=True)[1:-1])
            if schema is not None:
                clean["schema_diagnostic"] = schema
            provider = ProviderFailureDetails.from_stored_message(
                type(error).__name__ + ": " + str(error))
            if provider is not None:
                clean["provider_diagnostic"] = asdict(provider)
        payload = canonical(clean).decode("utf-8")
        # Character chunks bound JSON escaping even for non-ASCII model output.
        chunks = [payload[pos:pos + 12000] for pos in range(0, len(payload), 12000)] or [""]
        require(len(chunks) <= 96, "stage_event_too_large")
        with self.transaction() as cursor:
            value = self._investigation(cursor, config, claim["investigation_id"])
            require(value is not None and value["owner"] == claim["owner"], "event_owner_differs")
            require(value["stage_count"] + len(chunks) <= 512, "stage_journal_limit")
            now = self.now(cursor)
            for index, chunk in enumerate(chunks):
                sequence = value["stage_count"] + 1
                stage_id = digest([claim["investigation_id"], sequence, kind, digest(clean)])
                record = {"stage_id": stage_id, "sequence": sequence, "kind": kind,
                          "agent": clean.get("agent"), "event_sha256": digest(clean),
                          "part": index + 1, "parts": len(chunks), "content_json_chunk": chunk,
                          "created_at": stamp(now), **SAFETY}
                cursor.execute(f"INSERT INTO {self.table('Stages')} "
                               "(stage_id,investigation_id,sequence,body,body_sha256) VALUES (?,?,?,?,?)",
                               (stage_id, claim["investigation_id"], sequence, encoded(record), digest(record)))
                value["stage_count"] = sequence
            self._save(cursor, value)

    def finish(self, config, claim, state, error=None):
        require(state in ("completed", "incomplete", "failed", "uncertain", "blocked"), "state_invalid")
        with self.transaction() as cursor:
            value = self._investigation(cursor, config, claim["investigation_id"])
            require(value is not None and value["owner"] == claim["owner"], "completion_owner_differs")
            now = self.now(cursor)
            cursor.execute(f"SELECT body,body_sha256 FROM {self.table('Calls')} WHERE investigation_id=?",
                           (claim["investigation_id"],))
            unknown = any(self._checked(row)["state"] != "returned" for row in cursor.fetchall())
            cursor.execute("SELECT COUNT(*) FROM itops_runtime_call WHERE workflow_id=? "
                           "AND state IN ('reserved','unknown','overrun')", (claim["investigation_id"],))
            unknown = unknown or cursor.fetchone()[0] > 0
            if unknown or utc(value["lease_until"]) <= now or value["state"] == "uncertain":
                state = "uncertain"
            value.update(state=state, error=error, finished_at=stamp(now))
            self._save(cursor, value)
            return self.public(value, at=now)

    @staticmethod
    def public(value, *, at):
        reference = value.get("reference_time")
        observed = value.get("latest_observed_at")
        seconds = value.get("freshness_seconds")
        state = "unknown"
        if type(seconds) is int and 1 <= seconds <= 600:
            try:
                ages = [(utc(at) - utc(instant)).total_seconds() for instant in (reference, observed)]
                if all(age >= 0 for age in ages):
                    state = "stale" if any(age > seconds for age in ages) else "fresh"
            except ContractError:
                pass
        return {
            **{key: val for key, val in value.items()
               if key not in ("owner", "admission_projection", "collector_anchor")},
            "freshness": {"state": state, "viewed_at": stamp(at),
                          "reference_time": reference, "latest_observed_at": observed,
                          "freshness_seconds": seconds},
        }

    def status(self, config):
        with self.transaction() as cursor:
            now = self.now(cursor)
            cursor.execute(f"SELECT state,COUNT(*) FROM {self.table('Investigations')} "
                           "WHERE watch_id=? GROUP BY state", (config.watch_id,))
            counts = dict(cursor.fetchall())
            cursor.execute(f"SELECT body FROM {self.table('Policies')} WHERE watch_id=?", (config.watch_id,))
            row = cursor.fetchone()
            enrollment = strict_json(row[0]) if row else {}
            return {"watch_id": config.watch_id, "status": "enabled" if config.authorized(now) else "disabled",
                    "enabled": config.enabled, "execution_enabled": config.execution_enabled,
                    "current_admission_authorized": config.authorized(now),
                    "current_execution_authorized": config.authorized(now, paid=True),
                    "server_time": stamp(now), "counts": counts, "persisted_state_loaded": True,
                    "enrolled_at": enrollment.get("enrolled_at"),
                    "enrollment_watermark": enrollment.get("enrollment_watermark"),
                    "budget_scope": "existing_project_monthly_ledger_not_a_separate_allowance", **SAFETY}

    def _page(self, config, values, base, collection, cursor_key):
        result = {**base, collection: [], "next": None, "truncated": False, **SAFETY}
        for value in values:
            proposed = {**result, collection: result[collection] + [value]}
            if len(canonical(proposed)) + 256 > config.max_response_bytes:
                break
            result[collection].append(value)
        if len(result[collection]) < len(values):
            require(bool(result[collection]), "page_item_too_large")
            result["next"] = result[collection][-1][cursor_key]
            result["truncated"] = True
        return result

    def investigations(self, config, case_id=None, after=None, limit=10):
        with self.transaction() as cursor:
            at = self.now(cursor)
            top, tail = self._limit(limit + 1)
            predicate, args = (" AND case_id=?", [case_id]) if case_id else ("", [])
            cursor.execute(f"SELECT {top}body,body_sha256 FROM {self.table('Investigations')} "
                           f"WHERE watch_id=? AND investigation_id>?{predicate} ORDER BY investigation_id{tail}",
                           (config.watch_id, after or "", *args))
            rows = [self.public(self._checked(row), at=at) for row in cursor.fetchall()]
        result = self._page(config, rows[:limit], {"watch_id": config.watch_id}, "investigations",
                            "investigation_id")
        if len(rows) > limit and result["next"] is None:
            result.update(next=result["investigations"][-1]["investigation_id"], truncated=True)
        return result

    def read_investigation(self, config, investigation_id, after=None, limit=10):
        with self.transaction() as cursor:
            at = self.now(cursor)
            value = self._investigation(cursor, config, investigation_id)
            if value is None:
                raise KeyError("unknown_watch_reactive_investigation")
            sequence = 0
            if after:
                cursor.execute(f"SELECT sequence FROM {self.table('Stages')} "
                               "WHERE investigation_id=? AND stage_id=?", (investigation_id, after))
                row = cursor.fetchone()
                require(row is not None, "stage_cursor_invalid")
                sequence = row[0]
            top, tail = self._limit(limit + 1)
            cursor.execute(f"SELECT {top}body,body_sha256 FROM {self.table('Stages')} "
                           f"WHERE investigation_id=? AND sequence>? ORDER BY sequence{tail}",
                           (investigation_id, sequence))
            rows = [self._checked(row) for row in cursor.fetchall()]
        result = self._page(config, rows[:limit], {"watch_id": config.watch_id,
                           "investigation": self.public(value, at=at)}, "stages", "stage_id")
        if len(rows) > limit and result["next"] is None:
            result.update(next=result["stages"][-1]["stage_id"], truncated=True)
        return result


class SqlServerWatchReactiveStore(_ReactiveStore):
    sql_server = True


class SQLiteWatchReactiveStore(_ReactiveStore):
    def __init__(self, path, *, clock=None):
        self.path = Path(path)
        super().__init__(lambda: sqlite3.connect(self.path, timeout=30), clock=clock)

    def migrate(self):
        with sqlite3.connect(self.path) as connection:
            connection.executescript(Path(__file__).with_name("migrations").joinpath(
                "001_watch_reactive.sqlite.sql").read_text(encoding="utf-8"))

    bootstrap_schema = migrate


SqliteWatchReactiveStore = SQLiteWatchReactiveStore
