"""Fenced model-free projections; immutable material revisions and unsendable previews."""
from contextlib import closing
from datetime import timedelta
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from ..consumer.contracts import ContractError, canonical, digest, strict_json, utc
from ..consumer.storage_contract import IntegrityConflict, LostLease
from ..watch.store import _WatchStore, WatchLease, encoded, stamp
from ..watch_analysis.store import _AnalysisStore, recent_run_keys, remember_recent_run
from ..watch_agent.store import _AgentStore
from .contracts import SAFETY, case_identity, verify_seal
from .projection import validate_projection
from .reducer import validate_case_revision, notification_preview, reduce_case


ERRORS = frozenset(("watch_outputs_source_changed", "watch_outputs_source_incomplete",
                    "watch_outputs_invalid_artifact", "watch_outputs_deadline", "watch_outputs_internal_failure"))


class OutputIntegrityError(IntegrityConflict):
    pass


class _OutputStore(_WatchStore):
    def table(self, name):
        return ("dbo." if self.sql_server else "") + "WatchOutput" + name

    def source_table(self, family, name):
        return ("dbo." if self.sql_server else "") + "Watch" + family + name

    def _limit(self, limit):
        return (f"TOP ({int(limit)}) ", "") if self.sql_server else ("", f" LIMIT {int(limit)}")

    def _source_scope(self, cursor, config):
        cursor.execute(f"SELECT identity_hash FROM {self.source_table('', 'Policies')} WHERE watch_id=?",
                       (config.analysis_config.source_watch_id,))
        raw = cursor.fetchone()
        if raw and raw[0] != config.analysis_config.watch_config.identity:
            raise ContractError("watch_outputs_collector_scope_differs")
        cursor.execute(f"SELECT identity_hash FROM {self.source_table('Analysis', 'Policies')} WHERE watch_id=?",
                       (config.watch_id,))
        row = cursor.fetchone()
        if row and row[0] != config.analysis_config.identity:
            raise ContractError("watch_outputs_analysis_scope_differs")
        if config.agent_config is not None:
            cursor.execute(f"SELECT identity_hash FROM {self.source_table('Agent', 'Policies')} WHERE watch_id=?",
                           (config.watch_id,))
            agent = cursor.fetchone()
            if agent and agent[0] != config.agent_config.identity:
                raise ContractError("watch_outputs_agent_scope_differs")
        return raw is not None and row is not None

    def policy(self, cursor, config, *, lock=True):
        hint = " WITH (UPDLOCK,HOLDLOCK)" if self.sql_server and lock else ""
        cursor.execute(f"SELECT identity_hash,body FROM {self.table('Policies')}{hint} WHERE watch_id=?",
                       (config.watch_id,))
        row = cursor.fetchone()
        if row is None:
            return None
        if row[0] != config.identity:
            raise ContractError("watch_outputs_policy_scope_differs")
        return strict_json(row[1])

    def fenced(self, cursor, config, lease, supplied=None):
        state, at = self.policy(cursor, config), self.now(cursor, supplied)
        if (state is None or state["owner"] != lease.owner or state["fence"] != lease.fence
                or not state["lease_until"] or utc(state["lease_until"]) <= at):
            raise LostLease("watch_outputs_lease_lost")
        self._source_scope(cursor, config)
        return state, at

    def acquire(self, config, now=None):
        if not config.enabled:
            return None
        with self.transaction() as cursor:
            self._source_scope(cursor, config)
            state, at = self.policy(cursor, config), self.now(cursor, now)
            if state is None:
                state = {"owner": None, "fence": 0, "lease_until": None, "retry_at": None,
                         "cursor": "", "target": None, "sweeps": 0, "last_check": None, "last_success": None,
                         "last_error": None, "failures": 0, "total_failures": 0, "revision_count": 0}
                cursor.execute(f"INSERT INTO {self.table('Policies')} (watch_id,identity_hash,body) VALUES (?,?,?)",
                               (config.watch_id, config.identity, encoded(state)))
            if ((state["lease_until"] and utc(state["lease_until"]) > at)
                    or (state["retry_at"] and utc(state["retry_at"]) > at)):
                return None
            lease = WatchLease(uuid4().hex, state["fence"] + 1)
            state.update(owner=lease.owner, fence=lease.fence, last_check=stamp(at),
                         lease_until=stamp(at + timedelta(seconds=config.lease_seconds)))
            self.save(cursor, config, state)
            return lease

    def source_page(self, config, lease, now=None):
        with self.transaction() as cursor:
            state, _ = self.fenced(cursor, config, lease, now)
            priority = self._priority_runs(cursor, config)[:config.max_runs_per_tick - 1]
            top, tail = self._limit(config.max_runs_per_tick - len(priority))
            if state.get("target") is None:
                cursor.execute(f"SELECT MAX(run_key) FROM {self.source_table('Analysis', 'Runs')} WHERE watch_id=?",
                               (config.watch_id,))
                state["target"] = cursor.fetchone()[0] or ""
                self.save(cursor, config, state)
            cursor.execute(f"SELECT {top}run_key FROM {self.source_table('Analysis', 'Runs')} "
                           f"WHERE watch_id=? AND run_key>? AND run_key<=? ORDER BY run_key{tail}",
                           (config.watch_id, state["cursor"], state["target"]))
            rows = [row[0] for row in cursor.fetchall()]
            if not rows:
                cursor.execute(f"SELECT MAX(run_key) FROM {self.source_table('Analysis', 'Runs')} WHERE watch_id=?",
                               (config.watch_id,))
                state.update(cursor="", target=cursor.fetchone()[0] or "", sweeps=state["sweeps"] + 1)
                self.save(cursor, config, state)
                cursor.execute(f"SELECT {top}run_key FROM {self.source_table('Analysis', 'Runs')} "
                               f"WHERE watch_id=? AND run_key<=? ORDER BY run_key{tail}",
                               (config.watch_id, state["target"]))
                rows = [row[0] for row in cursor.fetchall()]
            priority = [key for key in priority if key not in rows]
            state["priority_run_keys"] = priority
            self.save(cursor, config, state)
            return rows + priority

    def _priority_runs(self, cursor, config):
        if config.max_runs_per_tick == 1:
            return []
        cursor.execute(f"SELECT body FROM {self.source_table('Analysis', 'Policies')} WHERE watch_id=?",
                       (config.watch_id,))
        row = cursor.fetchone()
        keys = recent_run_keys(strict_json(row[0]), "recent_revision_runs") if row else []
        if not keys:
            return []
        parameters = ",".join("?" for _ in keys)
        cursor.execute(
            f"SELECT a.run_key,a.body,o.body FROM {self.source_table('Analysis', 'Runs')} a "
            f"LEFT JOIN {self.table('Runs')} o ON o.watch_id=a.watch_id AND o.run_key=a.run_key "
            f"WHERE a.watch_id=? AND a.run_key IN ({parameters})", (config.watch_id, *keys))
        changed = []
        for key, analysis_body, output_body in cursor.fetchall():
            analysis = strict_json(analysis_body)
            output = strict_json(output_body) if output_body is not None else None
            if (analysis["latest_revision_id"] is not None and
                    (output is None or output["source"]["revision_id"] != analysis["latest_revision_id"])):
                changed.append((utc(analysis["reference_time"]), key))
        return [key for _, key in sorted(changed, reverse=True)]

    @staticmethod
    def _advance_cursor(state, run_key):
        if run_key not in state.get("priority_run_keys", []):
            state["cursor"] = run_key

    def _row(self, cursor, table, config, run_key, *, watch_id=None, lock=False):
        hint = " WITH (HOLDLOCK)" if self.sql_server and lock else ""
        cursor.execute(f"SELECT body FROM {table}{hint} WHERE watch_id=? AND run_key=?",
                       (watch_id or config.watch_id, run_key))
        row = cursor.fetchone()
        return strict_json(row[0]) if row else None

    def _source(self, cursor, config, run_key, *, lock=False):
        self._source_scope(cursor, config)
        numerical = self._row(cursor, self.source_table("Analysis", "Runs"), config, run_key, lock=lock)
        collector = self._row(cursor, self.source_table("", "Runs"), config, run_key,
                              watch_id=config.analysis_config.source_watch_id, lock=lock)
        agent = self._row(cursor, self.source_table("Agent", "Runs"), config, run_key, lock=lock)
        latest, artifact, context = None, None, None
        agent_store = _AgentStore(self.connection_factory)
        agent_store.sql_server = self.sql_server
        if agent and agent.get("latest_review_id"):
            latest = agent_store._review(cursor, config, agent["latest_review_id"])
        available = agent.get("available_review_id") if agent else None
        if available:
            artifact = agent_store._assessment(cursor, available)
            context = agent_store._context(cursor, available)
            review = agent_store._review(cursor, config, available)
            if (artifact is None or context is None or review is None
                    or review["state"] != "available" or review["run_key"] != run_key
                    or artifact["review_id"] != available
                    or artifact["profile_identity"] != review["profile_identity"]
                    or artifact["pins"] != review["pins"]
                    or artifact["profile_identity"] != digest(artifact["pins"])
                    or digest(context) != review["context_sha256"]
                    or any(artifact[key] != context[key] for key in (
                        "review_id", "watch_id", "run_id", "snapshot_id", "revision_id", "pack_sha256"))
                    or artifact["revision_id"] != review["revision_id"]):
                raise OutputIntegrityError("watch_outputs_invalid_artifact")
        source = {
            "agent_enabled": config.agent_config.enabled if config.agent_config else False,
            "numerical": numerical,
            "collector_evidence": _AnalysisStore._source_evidence_identity(collector) if collector else None,
            "collector_evidence_sha256": collector.get("event_set_sha256") if collector else None,
            "agent": agent,
            "latest_review": ({key: latest.get(key) for key in (
                "review_id", "state", "error", "revision_id", "snapshot_id", "profile_identity")} if latest else None),
            "assessment_sha256": digest(artifact) if artifact else None,
            "context_sha256": digest(context) if context else None,
        }
        return source, artifact, context

    @staticmethod
    def _checked(row):
        if row is None:
            return None
        value = strict_json(row[0])
        if digest(value) != row[1]:
            raise OutputIntegrityError("watch_outputs_invalid_artifact")
        return value

    def _case(self, cursor, config, case_id):
        cursor.execute(f"SELECT body,body_sha256 FROM {self.table('Cases')} WHERE watch_id=? AND case_id=?",
                       (config.watch_id, case_id))
        value = self._checked(cursor.fetchone())
        if value:
            self._validate_head(config, value, case_id)
        return value

    @staticmethod
    def _validate_head(config, value, case_id=None):
        validate_projection(value["projection"])
        validate_case_revision(value["latest_revision"])
        if (value["watch_id"] != config.watch_id
                or (case_id is not None and value["case_id"] != case_id)
                or value["case_id"] != value["projection"]["case_id"]
                or value["case_id"] != value["latest_revision"]["case_id"]
                or value["run_id"] != value["projection"]["source"]["run_id"]
                or value["projection"]["scope"] != config.scope.document()
                or value["latest_revision"]["projection"]["scope"] != config.scope.document()
                or ("human_state" in value and value["human_state"] != {"state": "open"})):
            raise OutputIntegrityError("watch_outputs_invalid_artifact")

    def prepare(self, config, lease, run_key, now=None):
        with self.transaction() as cursor:
            self.fenced(cursor, config, lease, now)
            source, artifact, context = self._source(cursor, config, run_key)
            run = source["numerical"]
            if run is None:
                raise OutputIntegrityError("watch_outputs_source_changed")
            if not run.get("latest_revision_id"):
                return {"run_key": run_key, "source": source, "pending": True}
            case_id = case_identity(config.scope, run["run_id"])
            head = self._case(cursor, config, case_id)
            cursor.execute(f"SELECT body FROM {self.source_table('Analysis', 'Revisions')} "
                           "WHERE watch_id=? AND run_key=? AND revision_id=?",
                           (config.watch_id, run_key, run["latest_revision_id"]))
            raw = cursor.fetchone()
            if raw is None:
                raise OutputIntegrityError("watch_outputs_invalid_artifact")
            revision = _AnalysisStore(self.connection_factory)._revision(raw[0])
            ai_state = "not_available" if config.agent_config and config.agent_config.enabled else "paused"
            latest = source["latest_review"]
            if latest:
                ai_state = (latest["state"] if latest["profile_identity"] == config.agent_config.profile_identity
                            else "profile_mismatch")
            assessment = None
            if artifact:
                if artifact.get("watch_id") != config.watch_id or artifact.get("run_id") != run["run_id"]:
                    raise OutputIntegrityError("watch_outputs_invalid_artifact")
                if artifact["profile_identity"] != config.agent_config.profile_identity:
                    if not latest or latest["profile_identity"] != config.agent_config.profile_identity:
                        ai_state = "profile_mismatch"
                elif artifact["revision_id"] == revision["revision_id"] and artifact["snapshot_id"] == revision["snapshot_id"]:
                    assessment = artifact["assessment"]
                    if latest and latest["review_id"] == artifact["review_id"]:
                        ai_state = "validated"
                elif ai_state == "available":
                    ai_state = "stale"
            healthy = (not run.get("last_error") and
                       source["collector_evidence_sha256"] == revision["result"]["evidence_sha256"])
            checkpoint = self._row(cursor, self.table("Runs"), config, run_key)
            return {"run_key": run_key, "source": source, "case": head, "checkpoint": checkpoint,
                    "analysis_revision": revision,
                    "assessment": assessment, "expected_context": context if assessment else None,
                    "ai_state": ai_state, "source_ready": healthy, "pending": False}

    def commit(self, config, lease, prepared, projection, revision, now=None):
        validate_projection(projection)
        if projection["scope"] != config.scope.document():
            raise OutputIntegrityError("watch_outputs_invalid_artifact")
        expected, binding = prepared["analysis_revision"], projection["source"]
        if (any(binding[key] != expected[key] for key in ("snapshot_id", "revision_id", "run_id", "watch_id", "sequence"))
                or binding["replayed_result_sha256"] != expected["result_sha256"]
                or binding["evidence_sha256"] != expected["result"]["evidence_sha256"]
                or any(utc(binding[key]) != utc(expected[key]) for key in ("baseline_start", "reference_time"))):
            raise OutputIntegrityError("watch_outputs_source_changed")
        old = prepared["case"]
        prior = old["projection"]["source"] if old else (prepared["checkpoint"] or {}).get("source")
        if prior:
            if (binding["sequence"] < prior["sequence"]
                    or utc(binding["reference_time"]) < utc(prior["reference_time"])
                    or utc(binding["baseline_start"]) != utc(prior["baseline_start"])):
                raise OutputIntegrityError("watch_outputs_source_changed")
        if reduce_case(old["latest_revision"] if old else None, projection) != revision:
            raise OutputIntegrityError("watch_outputs_invalid_artifact")
        if revision is not None:
            validate_case_revision(revision)
            if revision["case_id"] != projection["case_id"]:
                raise OutputIntegrityError("watch_outputs_invalid_artifact")
        if len(canonical(projection)) > config.max_revision_bytes or (
                revision is not None and len(canonical(revision)) > config.max_revision_bytes):
            raise ContractError("watch_outputs_artifact_too_large")
        preview = notification_preview(revision) if revision else None
        with self.transaction() as cursor:
            state, at = self.fenced(cursor, config, lease, now)
            source, _, _ = self._source(cursor, config, prepared["run_key"], lock=True)
            if source != prepared["source"]:
                raise OutputIntegrityError("watch_outputs_source_changed")
            case_id = projection["case_id"]
            previous = self._case(cursor, config, case_id)
            if previous != prepared["case"]:
                raise LostLease("watch_outputs_case_compare_failed")
            if revision and revision["supersedes_revision_id"] != (
                    previous["latest_revision"]["revision_id"] if previous else None):
                raise OutputIntegrityError("watch_outputs_revision_chain_differs")
            latest = revision or (previous["latest_revision"] if previous else None)
            run = {"run_id": projection["source"]["run_id"], "case_id": case_id if latest else None,
                   "source": projection["source"],
                   "source_fingerprint": digest(source), "last_projected_at": stamp(at)}
            stored = self._row(cursor, self.table("Runs"), config, prepared["run_key"])
            if stored != prepared["checkpoint"]:
                raise LostLease("watch_outputs_run_compare_failed")
            if stored is None:
                cursor.execute(f"INSERT INTO {self.table('Runs')} (watch_id,run_key,run_id,body) VALUES (?,?,?,?)",
                               (config.watch_id, prepared["run_key"], run["run_id"], encoded(run)))
            else:
                cursor.execute(f"UPDATE {self.table('Runs')} SET body=? WHERE watch_id=? AND run_key=?",
                               (encoded(run), config.watch_id, prepared["run_key"]))
            if latest is None:
                state.update(cursor=prepared["run_key"], last_success=stamp(at), last_error=None,
                             failures=0, retry_at=None)
                self.save(cursor, config, state)
                return None
            head = {"case_id": case_id, "watch_id": config.watch_id, "run_id": run["run_id"],
                    "run_key": prepared["run_key"], "projection": projection, "latest_revision": latest,
                    "human_state": (previous["human_state"] if previous and "human_state" in previous
                                    else {"state": "open"}),
                    "source_fingerprint": digest(source),
                    "ai_state": prepared["ai_state"], "source_ready": prepared["source_ready"],
                    "projected_at": stamp(at)}
            if previous is None:
                cursor.execute(f"INSERT INTO {self.table('Cases')} "
                               "(watch_id,case_id,run_key,run_id,body,body_sha256) VALUES (?,?,?,?,?,?)",
                               (config.watch_id, case_id, prepared["run_key"], run["run_id"], encoded(head), digest(head)))
            else:
                cursor.execute(f"UPDATE {self.table('Cases')} SET body=?,body_sha256=? WHERE watch_id=? AND case_id=?",
                               (encoded(head), digest(head), config.watch_id, case_id))
            if revision:
                cursor.execute(f"INSERT INTO {self.table('Revisions')} "
                               "(watch_id,case_id,revision_id,sequence,body,body_sha256) VALUES (?,?,?,?,?,?)",
                               (config.watch_id, case_id, revision["revision_id"], revision["sequence"], encoded(revision), digest(revision)))
                cursor.execute(f"INSERT INTO {self.table('Previews')} "
                               "(watch_id,preview_id,case_id,revision_id,body,body_sha256) VALUES (?,?,?,?,?,?)",
                               (config.watch_id, preview["preview_id"], case_id, revision["revision_id"], encoded(preview), digest(preview)))
            self._advance_cursor(state, prepared["run_key"])
            remember_recent_run(state, "recent_case_ids", case_id)
            state.update(last_success=stamp(at), last_error=None, failures=0, retry_at=None,
                         revision_count=state["revision_count"] + int(revision is not None))
            self.save(cursor, config, state)
        return latest["revision_id"]

    def advance_unchanged(self, config, lease, prepared, now=None):
        with self.transaction() as cursor:
            state, at = self.fenced(cursor, config, lease, now)
            source, _, _ = self._source(cursor, config, prepared["run_key"], lock=True)
            if source != prepared["source"]:
                raise OutputIntegrityError("watch_outputs_source_changed")
            self._advance_cursor(state, prepared["run_key"])
            state.update(last_success=stamp(at), last_error=None,
                         failures=0, retry_at=None)
            self.save(cursor, config, state)

    def advance_pending(self, config, lease, run_key, now=None):
        with self.transaction() as cursor:
            state, _ = self.fenced(cursor, config, lease, now)
            self._advance_cursor(state, run_key)
            state.update(last_error="watch_outputs_source_incomplete")
            self.save(cursor, config, state)

    def finish(self, config, lease, error=None, now=None):
        with self.transaction() as cursor:
            state, at = self.fenced(cursor, config, lease, now)
            if error:
                state["failures"] += 1
                state["total_failures"] += 1
                state.update(last_error=error if error in ERRORS else "watch_outputs_internal_failure",
                             retry_at=stamp(at + timedelta(seconds=min(
                                 config.max_retry_seconds, config.retry_seconds * 2 ** min(state["failures"] - 1, 10)))))
            state.update(owner=None, lease_until=None)
            self.save(cursor, config, state)

    def _bounded(self, config, value):
        if len(canonical(value)) > config.max_response_bytes:
            raise ContractError("watch_outputs_response_too_large_narrow_request")
        return value

    def _bounded_page(self, config, base, key, values, limit, *, identifier=None, has_more=False,
                      cursor_key="next", truncation_key=None):
        def markers(more, last=None):
            if identifier:
                return {cursor_key: last if more else None,
                        **({truncation_key: more} if truncation_key else {})}
            return {"truncated": more}

        result = {**base, key: [], **markers(bool(values) or has_more)}
        for value in values[:limit]:
            retained = [*result[key], value]
            more = has_more or len(values) > len(retained)
            candidate = {**base, key: retained, **markers(more, value[identifier] if identifier else None)}
            if len(canonical(candidate)) > config.max_response_bytes:
                if not result[key]:
                    return self._bounded(config, candidate)
                break
            result = candidate
        return self._bounded(config, result)

    def status(self, config, now=None):
        with self.transaction() as cursor:
            source = self._source_scope(cursor, config)
            state, at = self.policy(cursor, config, lock=False), self.now(cursor, now)
            return {"schema_version": "watch-output-status-v1", "watch_id": config.watch_id,
                    "status": "paused" if not config.enabled else "source_unavailable" if not source
                    else "error" if state and state["last_error"] else "projecting",
                    "enabled": config.enabled, "persisted_state_loaded": state is not None,
                    "state": state, "server_time": stamp(at), "delivery": "preview_only", **SAFETY}

    def _view(self, cursor, config, head, at, policy):
        self._validate_head(config, head)
        if "human_state" not in head:
            raise OutputIntegrityError("watch_outputs_human_state_not_initialized")
        source = head["projection"]["source"]
        live = self._row(cursor, self.source_table("Analysis", "Runs"), config, head["run_key"])
        collector = self._row(cursor, self.source_table("", "Runs"), config, head["run_key"],
                              watch_id=config.analysis_config.source_watch_id)
        ready = (not (policy and policy.get("last_error")) and head["source_ready"]
                 and live is not None and not live.get("last_error")
                 and live.get("latest_revision_id") == source["revision_id"] and collector is not None
                 and collector.get("event_set_sha256") == source["evidence_sha256"])
        age = (at - utc(source["reference_time"])).total_seconds()
        freshness = "fresh" if ready and 0 <= age <= config.freshness_seconds else "stale" if ready else "source_unavailable"
        return {**head, **head["projection"]["entity"],
                "revision_id": head["latest_revision"]["revision_id"],
                "sequence": head["latest_revision"]["sequence"],
                "observed_condition": head["projection"]["observed"]["condition"],
                "current_condition": head["projection"]["observed"]["condition"] if freshness == "fresh" else "unknown",
                "freshness": {"state": freshness, "reference_time": source["reference_time"], "viewed_at": stamp(at)},
                "ai": {"state": head["ai_state"], "assessment": head["projection"]["assessment"]},
                "delivery": {"state": "preview_only", "sent": False},
                "human": {**head["human_state"], "actions_enabled": False}, **SAFETY}

    def _request(self, config, limit, after=None):
        if type(limit) is not int or not 1 <= limit <= config.max_history:
            raise ContractError("watch_outputs_limit_invalid")
        if after is not None and (type(after) is not str or not re.fullmatch("[a-f0-9]{64}", after)):
            raise ContractError("watch_outputs_id_invalid")

    def list_cases(self, config, run_id=None, *, after=None, limit=10, now=None):
        self._request(config, limit, after)
        with self.transaction() as cursor:
            self._source_scope(cursor, config)
            policy = self.policy(cursor, config, lock=False)
            top, tail = self._limit(limit + 1)
            predicate, values = (" AND run_id=?", (run_id,)) if run_id is not None else ("", ())
            cursor.execute(f"SELECT {top}body,body_sha256 FROM {self.table('Cases')} WHERE watch_id=? "
                           f"AND case_id>?{predicate} ORDER BY case_id{tail}", (config.watch_id, after or "", *values))
            heads = [self._checked(row) for row in cursor.fetchall()]
            at = self.now(cursor, now)
            views = [self._view(cursor, config, head, at, policy) for head in heads]
            return self._bounded_page(config, {"watch_id": config.watch_id, **SAFETY},
                                      "cases", views, limit, identifier="case_id")

    def _assessment_sources(self, cursor, config, head, limit, after):
        agent = _AgentStore(self.connection_factory)
        agent.sql_server = self.sql_server
        predicate, arguments = "", ()
        if after is not None:
            cursor.execute(f"SELECT admitted_at FROM {self.source_table('Agent', 'Reviews')} "
                           "WHERE watch_id=? AND run_key=? AND profile_identity=? "
                           "AND state='available' AND review_id=?",
                           (config.watch_id, head["run_key"], config.agent_config.profile_identity, after))
            previous = cursor.fetchone()
            if previous is None:
                raise KeyError("unknown_watch_output_assessment_cursor")
            predicate = " AND (admitted_at<? OR (admitted_at=? AND review_id>?))"
            arguments = (previous[0], previous[0], after)
        top, tail = self._limit(limit + 1)
        cursor.execute(f"SELECT {top}review_id,admitted_at,body FROM {self.source_table('Agent', 'Reviews')} "
                       "WHERE watch_id=? AND run_key=? AND profile_identity=? AND state='available'"
                       f"{predicate} ORDER BY admitted_at DESC,review_id{tail}",
                       (config.watch_id, head["run_key"], config.agent_config.profile_identity, *arguments))
        reviews = cursor.fetchall()
        retained = []
        for review_id, admitted_at, body in reviews[:limit]:
            review = strict_json(body)
            if (review["review_id"] != review_id or review["admitted_at"] != admitted_at
                    or review["watch_id"] != config.watch_id or review["run_key"] != head["run_key"]
                    or review["state"] != "available"
                    or review["profile_identity"] != config.agent_config.profile_identity):
                raise OutputIntegrityError("watch_outputs_invalid_artifact")
            artifact = agent._assessment(cursor, review_id)
            context = agent._context(cursor, review_id)
            if (artifact is None or context is None
                    or artifact["profile_identity"] != config.agent_config.profile_identity
                    or artifact["watch_id"] != config.watch_id or artifact["run_id"] != head["run_id"]
                    or artifact["review_id"] != review["review_id"]
                    or any(artifact[key] != context[key] for key in (
                        "review_id", "watch_id", "run_id", "snapshot_id", "revision_id", "pack_sha256"))
                    or artifact["revision_id"] != review["revision_id"]):
                raise OutputIntegrityError("watch_outputs_invalid_artifact")
            cursor.execute(f"SELECT body FROM {self.source_table('Analysis', 'Revisions')} "
                           "WHERE watch_id=? AND run_key=? AND revision_id=?",
                           (config.watch_id, head["run_key"], artifact["revision_id"]))
            raw = cursor.fetchone()
            if raw is None:
                raise OutputIntegrityError("watch_outputs_invalid_artifact")
            revision = _AnalysisStore(self.connection_factory)._revision(raw[0])
            if (any(revision[key] != artifact[key] for key in (
                    "watch_id", "run_id", "revision_id", "snapshot_id"))
                    or revision["pack_identity"] != artifact["pack_sha256"]
                    or revision["pack_identity"] != config.analysis_config.pack_identity):
                raise OutputIntegrityError("watch_outputs_invalid_artifact")
            retained.append({"artifact": artifact, "context": context, "revision": revision})
        return retained, len(reviews) > limit

    def read_case(self, config, case_id, *, limit=20, assessment_after=None, now=None):
        self._request(config, limit, case_id)
        self._request(config, limit, assessment_after)
        history_limit = min(limit, config.max_assessment_history)
        with self.transaction() as cursor:
            self._source_scope(cursor, config)
            policy = self.policy(cursor, config, lock=False)
            head = self._case(cursor, config, case_id)
            if head is None:
                raise KeyError("unknown_watch_output_case")
            top, tail = self._limit(limit + 1)
            cursor.execute(f"SELECT {top}body,body_sha256 FROM {self.table('Revisions')} "
                           f"WHERE watch_id=? AND case_id=? ORDER BY sequence DESC{tail}", (config.watch_id, case_id))
            revisions = [self._checked(row) for row in cursor.fetchall()]
            for revision in revisions:
                validate_case_revision(revision)
                if revision["case_id"] != case_id or revision["projection"]["scope"] != config.scope.document():
                    raise OutputIntegrityError("watch_outputs_invalid_artifact")
            retained, more = self._assessment_sources(cursor, config, head, history_limit, assessment_after)
            base = {"watch_id": config.watch_id,
                    "case": self._view(cursor, config, head, self.now(cursor, now), policy), **SAFETY}
        from ..watch_analysis.runtime import WatchAnalysisBackend
        from .history import assessment_contribution
        analytical = _AnalysisStore(self.connection_factory, clock=self.clock)
        analytical.sql_server = self.sql_server
        backend = WatchAnalysisBackend(config.analysis_config, analytical, None)
        contributions = [assessment_contribution(config, item, backend) for item in retained]
        if any(item["case_id"] != case_id for item in contributions):
            raise OutputIntegrityError("watch_outputs_invalid_artifact")
        history = self._bounded_page(
            config, {**base, "revisions": revisions[:1], "truncated": len(revisions) > 1},
            "assessment_history", contributions, history_limit, identifier="review_id", has_more=more,
            cursor_key="assessment_next", truncation_key="assessments_truncated")
        history_base = {key: value for key, value in history.items() if key not in ("revisions", "truncated")}
        return self._bounded_page(config, history_base, "revisions", revisions, limit)

    def list_previews(self, config, case_id=None, *, after=None, limit=10):
        self._request(config, limit, after)
        if case_id is not None:
            self._request(config, limit, case_id)
        with self.transaction() as cursor:
            self._source_scope(cursor, config)
            self.policy(cursor, config, lock=False)
            top, tail = self._limit(limit + 1)
            predicate, values = (" AND case_id=?", (case_id,)) if case_id else ("", ())
            cursor.execute(f"SELECT {top}body,body_sha256 FROM {self.table('Previews')} WHERE watch_id=? "
                           f"AND preview_id>?{predicate} ORDER BY preview_id{tail}", (config.watch_id, after or "", *values))
            previews = [self._checked(row) for row in cursor.fetchall()]
            for preview in previews:
                verify_seal(preview, "preview_id")
                if preview["source"]["watch_id"] != config.watch_id or preview["delivery"] != {"state": "preview_only", "sent": False}:
                    raise OutputIntegrityError("watch_outputs_invalid_artifact")
            return self._bounded_page(config, {"watch_id": config.watch_id, **SAFETY},
                                      "previews", previews, limit, identifier="preview_id")


class SqlServerWatchOutputsStore(_OutputStore):
    sql_server = True


class SQLiteWatchOutputsStore(_OutputStore):
    def __init__(self, path, *, clock=None):
        self.path = str(path)
        if self.path == ":memory:":
            raise ContractError("watch_outputs_requires_persistent_sqlite")
        super().__init__(lambda: sqlite3.connect(self.path, timeout=10), clock=clock)

    def bootstrap_schema(self):
        with closing(self.connection_factory()) as connection:
            if connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                                  "('WatchOutputPolicies','WatchOutputRuns','WatchOutputCases',"
                                  "'WatchOutputRevisions','WatchOutputPreviews')").fetchall():
                raise ContractError("untracked_watch_outputs_schema")
            script = (Path(__file__).parent / "migrations" / "001_outputs.sqlite.sql").read_text("utf-8")
            try:
                connection.executescript("BEGIN IMMEDIATE;\n" + script + "\nCOMMIT;")
            except BaseException:
                connection.rollback()
                raise
