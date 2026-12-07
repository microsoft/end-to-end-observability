"""Isolated recipe job metadata; all sizeable immutable artifacts use evidence storage."""
from contextlib import closing
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from ..consumer.contracts import ContractError, canonical, digest, strict_json, utc
from ..consumer.evidence import evidence_ref, verify
from ..consumer.storage_contract import EvidenceRef, IntegrityConflict, LostLease
from ..watch.store import _WatchStore, WatchLease, encoded, stamp
from ..watch_agent.diagnostics import validate_failure_diagnostic


SAFETY = {"IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False}
TERMINAL = frozenset(("available", "failed", "uncertain"))
KINDS = frozenset(("input_pinned", "stage_started", "invocation_intent", "provider_returned",
                   "recipe_tool_returned", "proposal_observed", "stage_validated", "stage_failed", "workflow_failed"))


def _hash(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def job_identity(plan_id, ordinal, case):
    return digest(["watch-recipe-job-v1", plan_id, ordinal, case])


class _RecipeStore(_WatchStore):
    def __init__(self, connection_factory, evidence, *, clock=None):
        super().__init__(connection_factory, clock=clock)
        self.evidence = evidence

    def table(self, name):
        return ("dbo." if self.sql_server else "") + "WatchRecipe" + name

    def _limit(self, count):
        return (f"TOP ({int(count)}) ", "") if self.sql_server else ("", f" LIMIT {int(count)}")

    def put_artifact(self, config, document):
        content = canonical(document)
        if len(content) > config.max_artifact_bytes:
            raise ContractError("watch_recipe_artifact_too_large")
        expected = evidence_ref(content)
        reference = self.evidence.put(content)
        if reference != expected:
            raise IntegrityConflict("watch_recipe_artifact_reference_differs")
        verify(self.evidence.read(reference), expected)
        return asdict(reference)

    def read_artifact(self, config, reference):
        if type(reference) is not dict or set(reference) != {"key", "sha256", "byte_length"}:
            raise IntegrityConflict("watch_recipe_artifact_reference_invalid")
        ref = EvidenceRef(**reference)
        if type(ref.byte_length) is not int or not 0 < ref.byte_length <= config.max_artifact_bytes:
            raise IntegrityConflict("watch_recipe_artifact_too_large")
        return strict_json(verify(self.evidence.read(ref), ref))

    def _plan(self, cursor, config, plan_id, *, lock=False):
        if not _hash(plan_id):
            raise ContractError("watch_recipe_plan_id_invalid")
        hint = " WITH (UPDLOCK,HOLDLOCK)" if self.sql_server and lock else ""
        cursor.execute(f"SELECT scope_sha256,body FROM {self.table('Plans')}{hint} WHERE plan_id=?", (plan_id,))
        row = cursor.fetchone()
        if not row:
            return None
        if row[0] != config.scope_sha256:
            raise ContractError("watch_recipe_source_scope_differs")
        value = strict_json(row[1])
        if value.get("plan_id") != plan_id:
            raise IntegrityConflict("watch_recipe_plan_corrupt")
        return value

    def _save_plan(self, cursor, value):
        cursor.execute(f"UPDATE {self.table('Plans')} SET body=? WHERE plan_id=?",
                       (encoded(value), value["plan_id"]))

    def seed(self, config, manifest, cases, approval):
        """Only the enabled runner calls this; retries preserve the original approval."""
        if not config.enabled:
            return False
        if (digest(manifest) != config.plan_id or type(cases) is not list
                or not 1 <= len(cases) <= config.max_cases):
            raise ContractError("watch_recipe_manifest_differs")
        with self.transaction() as cursor:
            old = self._plan(cursor, config, config.plan_id, lock=True)
            if old:
                if old["case_set_sha256"] != digest(cases) or old["approval_sha256"] != digest(approval):
                    raise IntegrityConflict("watch_recipe_plan_seed_differs")
                return False
        manifest_ref = self.put_artifact(config, manifest)
        approval_ref = self.put_artifact(config, approval)
        refs = [self.put_artifact(config, case) for case in cases]
        with self.transaction() as cursor:
            if self._plan(cursor, config, config.plan_id, lock=True):
                return False
            at = stamp(self.now(cursor))
            plan = {
                "plan_id": config.plan_id, "scope_sha256": config.scope_sha256,
                "kind": config.mode, "created_at": at, "manifest": manifest_ref,
                "case_count": len(cases), "case_set_sha256": digest(cases),
                "approval_sha256": digest(approval), "owner": None, "fence": 0,
                "lease_until": None, "comparison": None, **SAFETY,
                "authority": {
                    **{key: manifest[key] for key in (
                        "mode", "baseline_profile_sha256", "approved_model", "pack_sha256",
                        "project_scope_sha256",
                    ) if key in manifest},
                    "plan_label": manifest.get("plan_id"),
                    "candidate_profile_sha256s": sorted({
                        job["candidate_profile_sha256"] for job in manifest.get("jobs", [])
                        if "candidate_profile_sha256" in job}),
                },
            }
            cursor.execute(f"INSERT INTO {self.table('Plans')} "
                           "(plan_id,scope_sha256,created_at,body) VALUES (?,?,?,?)",
                           (config.plan_id, config.scope_sha256, at, encoded(plan)))
            approval_id = digest([config.plan_id, approval_ref])
            record = {"approval_id": approval_id, "plan_id": config.plan_id,
                      "approval": approval_ref, "authority": "operator_manifest_only",
                      "mode": config.mode,
                      "candidate_approval_sha256s": approval.get("candidate_approval_sha256s", []),
                      "production_activation": False, "recorded_at": at}
            cursor.execute(f"INSERT INTO {self.table('Approvals')} "
                           "(approval_id,plan_id,body,body_sha256) VALUES (?,?,?,?)",
                           (approval_id, config.plan_id, encoded(record), digest(record)))
            for ordinal, (case, reference) in enumerate(zip(cases, refs, strict=True)):
                job_id = job_identity(config.plan_id, ordinal, case)
                job = {
                    "job_id": job_id, "plan_id": config.plan_id, "ordinal": ordinal,
                    "case_id": case["case_id"], "state": "pending", "input": reference,
                    "owner": None, "fence": 0, "created_at": at, "started_at": None,
                    "finished_at": None, "result": None, "error": None, "journal_count": 0,
                    **SAFETY,
                }
                cursor.execute(f"INSERT INTO {self.table('Jobs')} (job_id,plan_id,ordinal,state,body) "
                               "VALUES (?,?,?,?,?)", (job_id, config.plan_id, ordinal, "pending", encoded(job)))
            return True

    def acquire(self, config):
        if not config.enabled:
            return None
        with self.transaction() as cursor:
            plan = self._plan(cursor, config, config.plan_id, lock=True)
            at = self.now(cursor)
            if plan is None or plan["lease_until"] and utc(plan["lease_until"]) > at:
                return None
            lease = WatchLease(uuid4().hex, plan["fence"] + 1)
            plan.update(owner=lease.owner, fence=lease.fence,
                        lease_until=stamp(at + timedelta(seconds=config.lease_seconds)))
            self._save_plan(cursor, plan)
            return lease

    def _fenced(self, cursor, config, lease):
        plan = self._plan(cursor, config, config.plan_id, lock=True)
        at = self.now(cursor)
        if (plan is None or plan["owner"] != lease.owner or plan["fence"] != lease.fence
                or not plan["lease_until"] or utc(plan["lease_until"]) <= at):
            raise LostLease("watch_recipe_lease_lost")
        return plan, at

    def release(self, config, lease):
        with self.transaction() as cursor:
            plan, _ = self._fenced(cursor, config, lease)
            plan.update(owner=None, lease_until=None)
            self._save_plan(cursor, plan)

    def _job(self, cursor, config, job_id):
        if not _hash(job_id):
            raise ContractError("watch_recipe_job_id_invalid")
        cursor.execute(f"SELECT plan_id,body FROM {self.table('Jobs')} WHERE job_id=?", (job_id,))
        row = cursor.fetchone()
        if row is None:
            return None
        self._plan(cursor, config, row[0])
        job = strict_json(row[1])
        if job.get("job_id") != job_id or job.get("plan_id") != row[0]:
            raise IntegrityConflict("watch_recipe_job_corrupt")
        return job

    def _save_job(self, cursor, job):
        cursor.execute(f"UPDATE {self.table('Jobs')} SET state=?,body=? WHERE job_id=?",
                       (job["state"], encoded(job), job["job_id"]))

    def claim(self, config, lease):
        with self.transaction() as cursor:
            _, at = self._fenced(cursor, config, lease)
            top, tail = self._limit(1)
            cursor.execute(f"SELECT {top}body FROM {self.table('Jobs')} "
                           "WHERE plan_id=? AND state IN ('running','pending') "
                           f"ORDER BY CASE WHEN state='running' THEN 0 ELSE 1 END,ordinal{tail}", (config.plan_id,))
            row = cursor.fetchone()
            if not row:
                return None
            job = strict_json(row[0])
            recovering = job["state"] == "running"
            job.update(state="running", owner=lease.owner, fence=lease.fence,
                       started_at=job["started_at"] or stamp(at))
            self._save_job(cursor, job)
            return {**job, "recovering": recovering}

    def _authority(self, cursor, config, lease, job_id):
        _, at = self._fenced(cursor, config, lease)
        job = self._job(cursor, config, job_id)
        if (job is None or job["plan_id"] != config.plan_id or job["state"] != "running"
                or job["owner"] != lease.owner or job["fence"] != lease.fence):
            raise LostLease("watch_recipe_job_claim_lost")
        return job, at

    def guard(self, config, lease, job_id):
        if not config.enabled:
            raise LostLease("watch_recipe_disabled")
        with self.transaction() as cursor:
            self._authority(cursor, config, lease, job_id)

    def _events(self, cursor, config, job_id):
        top, tail = self._limit(config.max_events + 1)
        cursor.execute(f"SELECT {top}body,body_sha256 FROM {self.table('Events')} "
                       f"WHERE job_id=? ORDER BY sequence{tail}", (job_id,))
        rows = cursor.fetchall()
        if len(rows) > config.max_events:
            raise IntegrityConflict("watch_recipe_journal_bound")
        result = []
        for body, sha in rows:
            value = strict_json(body)
            if digest(value) != sha:
                raise IntegrityConflict("watch_recipe_journal_corrupt")
            result.append(value)
        return result

    def events(self, config, job_id):
        with self.transaction() as cursor:
            if self._job(cursor, config, job_id) is None:
                raise KeyError("unknown_recipe_job")
            return self._events(cursor, config, job_id)

    @staticmethod
    def outstanding(events):
        intents = {item["invocation_id"] for item in events if item["kind"] == "invocation_intent"}
        returned = {item["invocation_id"] for item in events if item["kind"] == "provider_returned"}
        return intents - returned

    def append_event(self, config, lease, job_id, kind, event):
        if kind not in KINDS or type(event) is not dict or len(canonical(event)) > config.max_event_bytes:
            raise ContractError("watch_recipe_event_invalid")
        if kind in ("recipe_tool_returned", "proposal_observed") and config.mode != "evaluation":
            raise ContractError("watch_recipe_candidate_event_requires_evaluation")
        if kind == "stage_validated" and (
                type(event.get("validated_result")) is not dict or not event["validated_result"]):
            raise ContractError("watch_recipe_validated_envelope_required")
        diagnostic = event.get("failure_diagnostic")
        if diagnostic is not None:
            if kind not in ("stage_failed", "workflow_failed"):
                raise ContractError("watch_recipe_diagnostic_kind_invalid")
            validate_failure_diagnostic(diagnostic)
        invocation = event.get("invocation_id")
        if kind in ("invocation_intent", "provider_returned", "recipe_tool_returned", "proposal_observed", "stage_validated"):
            if type(invocation) is not str or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", invocation):
                raise ContractError("watch_recipe_invocation_invalid")
        else:
            invocation = None
        tool_audit = None
        if kind == "recipe_tool_returned":
            from ..service_watch_analysis import TOOL_OPERATIONS
            from ..watch_agent.contracts import METHODS
            if (event.get("operation") not in TOOL_OPERATIONS
                    or (event.get("method") not in METHODS if event["operation"] == "run_analytical_check"
                        else event.get("method") is not None)
                    or not _hash(event.get("request_sha256"))
                    or event.get("status") not in ("complete", "unavailable")
                    or type(event.get("projection_bytes")) is not int
                    or not 0 <= event["projection_bytes"] <= 16000000
                    or (not _hash(event.get("evidence_id")) if event["status"] == "complete"
                        else event.get("evidence_id") is not None)
                    or event.get("reason") != ("numerical_evidence_returned" if event["status"] == "complete"
                                               else "narrow_selection_required_no_evidence_returned")):
                raise ContractError("watch_recipe_tool_audit_invalid")
            tool_audit = {key: event[key] for key in (
                "operation", "method", "request_sha256", "status", "evidence_id", "projection_bytes", "reason")}
        self.guard(config, lease, job_id)
        reference = self.put_artifact(config, event)
        event_id = digest([job_id, kind, invocation, reference["sha256"]])
        with self.transaction() as cursor:
            job, at = self._authority(cursor, config, lease, job_id)
            events = self._events(cursor, config, job_id)
            if any(item["event_id"] == event_id for item in events):
                return
            if len(events) >= config.max_events or any(item["kind"] == "stage_validated" for item in events):
                raise ContractError("watch_recipe_journal_terminal_or_full")
            matching = [item for item in events if item["invocation_id"] == invocation]
            if kind == "invocation_intent" and (matching or self.outstanding(events)):
                raise ContractError("watch_recipe_paid_replay_forbidden")
            if kind == "provider_returned" and (
                    not any(item["kind"] == "invocation_intent" for item in matching)
                    or any(item["kind"] == "provider_returned" for item in matching)):
                raise ContractError("watch_recipe_return_without_intent")
            if kind in ("recipe_tool_returned", "proposal_observed", "stage_validated") and (
                    not any(item["kind"] == "provider_returned" for item in matching)
                    or self.outstanding(events)):
                raise ContractError("watch_recipe_validation_without_return")
            record = {
                "event_id": event_id, "job_id": job_id, "sequence": len(events) + 1,
                "kind": kind, "invocation_id": invocation, "artifact": reference,
                "recorded_at": stamp(at), "owner": lease.owner, "fence": lease.fence,
            }
            if diagnostic is not None:
                record["failure_diagnostic"] = diagnostic
            if tool_audit is not None:
                record["tool_audit"] = tool_audit
            cursor.execute(f"INSERT INTO {self.table('Events')} "
                           "(job_id,sequence,event_id,kind,body,body_sha256) VALUES (?,?,?,?,?,?)",
                           (job_id, record["sequence"], event_id, kind, encoded(record), digest(record)))
            job["journal_count"] = record["sequence"]
            self._save_job(cursor, job)

    def complete(self, config, lease, job_id, result, *, validated_event_id):
        events = self.events(config, job_id)
        validated = [item for item in events if item["kind"] == "stage_validated"]
        if len(validated) != 1 or validated[0]["event_id"] != validated_event_id:
            raise ContractError("watch_recipe_validated_event_required")
        accepted = self.read_artifact(config, validated[0]["artifact"])
        if (type(result) is not dict or not result
                or digest(accepted.get("validated_result")) != digest(result)):
            raise IntegrityConflict("watch_recipe_terminal_result_differs")
        reference = self.put_artifact(config, result)
        with self.transaction() as cursor:
            job, at = self._authority(cursor, config, lease, job_id)
            events = self._events(cursor, config, job_id)
            validated = [item for item in events if item["kind"] == "stage_validated"]
            if (len(validated) != 1 or validated[0]["event_id"] != validated_event_id
                    or self.outstanding(events)):
                raise ContractError("watch_recipe_validated_event_required")
            job.update(state="available", result=reference, validated_event_id=validated_event_id,
                       finished_at=stamp(at), error=None)
            self._save_job(cursor, job)
            return self._public_job(job)

    def fail(self, config, lease, job_id, code="execution_failed"):
        with self.transaction() as cursor:
            job, at = self._authority(cursor, config, lease, job_id)
            events = self._events(cursor, config, job_id)
            if any(item["kind"] == "stage_validated" for item in events):
                return "validated"
            state = "uncertain" if self.outstanding(events) else "failed"
            safe = code if code in ("execution_failed", "interrupted", "deadline_exceeded",
                                    "input_invalid", "budget_exhausted") else "execution_failed"
            job.update(state=state, error="provider_outcome_unknown" if state == "uncertain" else safe,
                       finished_at=stamp(at))
            self._save_job(cursor, job)
            return state

    def record_comparison(self, config, lease, document):
        reference = self.put_artifact(config, document)
        with self.transaction() as cursor:
            plan, _ = self._fenced(cursor, config, lease)
            cursor.execute(f"SELECT COUNT(*) FROM {self.table('Jobs')} "
                           "WHERE plan_id=? AND state NOT IN ('available','failed','uncertain')", (config.plan_id,))
            if cursor.fetchone()[0]:
                raise ContractError("watch_recipe_comparison_incomplete")
            if plan["comparison"] and plan["comparison"] != reference:
                raise IntegrityConflict("watch_recipe_comparison_immutable")
            plan["comparison"] = reference
            self._save_plan(cursor, plan)
        return reference

    @staticmethod
    def _public_job(job):
        return {key: value for key, value in job.items() if key not in ("owner", "fence", "input")}

    @staticmethod
    def _public_plan(plan):
        return {key: value for key, value in plan.items() if key not in ("owner", "fence", "lease_until")}

    @staticmethod
    def _bounded(config, document):
        if len(canonical(document)) > config.max_response_bytes:
            raise ContractError("watch_recipe_response_too_large")
        return document

    def status(self, config):
        with self.transaction() as cursor:
            plan = self._plan(cursor, config, config.plan_id)
            counts = {}
            if plan:
                cursor.execute(f"SELECT state,COUNT(*) FROM {self.table('Jobs')} WHERE plan_id=? GROUP BY state",
                               (config.plan_id,))
                counts = dict(cursor.fetchall())
            return {"schema_version": "watch-recipe-status-v1", "plan_id": config.plan_id,
                    "enabled": config.enabled, "status": "paused" if not config.enabled else "ready",
                    "seeded": plan is not None, "kind": config.mode, "counts": counts,
                    "production_activation": False, **SAFETY}

    def list_plans(self, config, limit=10):
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ContractError("watch_recipe_list_limit_invalid")
        with self.transaction() as cursor:
            top, tail = self._limit(limit + 1)
            cursor.execute(f"SELECT {top}body FROM {self.table('Plans')} WHERE scope_sha256=? "
                           f"ORDER BY created_at DESC,plan_id{tail}", (config.scope_sha256,))
            rows = [strict_json(row[0]) for row in cursor.fetchall()]
            items = []
            for plan in rows[:limit]:
                top_jobs, tail_jobs = self._limit(config.max_cases + 1)
                cursor.execute(f"SELECT {top_jobs}body FROM {self.table('Jobs')} "
                               f"WHERE plan_id=? ORDER BY ordinal{tail_jobs}", (plan["plan_id"],))
                jobs = [strict_json(row[0]) for row in cursor.fetchall()]
                if len(jobs) > config.max_cases:
                    raise IntegrityConflict("watch_recipe_plan_cases_exceed_bound")
                items.append({**self._public_plan(plan), "jobs": [
                    {key: job[key] for key in ("job_id", "case_id", "ordinal", "state", "error")}
                    for job in jobs]})
        return self._bounded(config, {"schema_version": "watch-recipe-plans-v1",
                                     "plans": items,
                                     "truncated": len(rows) > limit, **SAFETY})

    def read_plan(self, config, plan_id):
        with self.transaction() as cursor:
            plan = self._plan(cursor, config, plan_id)
            if plan is None:
                raise KeyError("unknown_recipe_plan")
            top, tail = self._limit(config.max_cases + 1)
            cursor.execute(f"SELECT {top}body FROM {self.table('Jobs')} WHERE plan_id=? ORDER BY ordinal{tail}",
                           (plan_id,))
            rows = [strict_json(row[0]) for row in cursor.fetchall()]
            if len(rows) > config.max_cases:
                raise IntegrityConflict("watch_recipe_plan_cases_exceed_bound")
            cursor.execute(f"SELECT body,body_sha256 FROM {self.table('Approvals')} WHERE plan_id=?", (plan_id,))
            approvals = []
            for body, sha in cursor.fetchall():
                value = strict_json(body)
                if digest(value) != sha:
                    raise IntegrityConflict("watch_recipe_approval_corrupt")
                approvals.append(value)
        return self._bounded(config, {"schema_version": "watch-recipe-plan-v1", **self._public_plan(plan),
                                     "jobs": [self._public_job(row) for row in rows], "approvals": approvals})

    def read_job(self, config, job_id, *, include_artifact=True):
        with self.transaction() as cursor:
            job = self._job(cursor, config, job_id)
            if job is None:
                raise KeyError("unknown_recipe_job")
            events = self._events(cursor, config, job_id)
        artifact = self.read_artifact(config, job["result"]) if include_artifact and job["result"] else None
        return self._bounded(config, {
            "schema_version": "watch-recipe-job-v1", **self._public_job(job), "artifact": artifact,
            "events": [{key: value for key, value in item.items() if key not in ("owner", "fence")}
                       for item in events],
        })

    def read_comparison(self, config, plan_id):
        with self.transaction() as cursor:
            plan = self._plan(cursor, config, plan_id)
            if plan is None:
                raise KeyError("unknown_recipe_plan")
        value = self.read_artifact(config, plan["comparison"]) if plan["comparison"] else None
        return self._bounded(config, {"schema_version": "watch-recipe-comparison-view-v1",
                                     "plan_id": plan_id, "available": value is not None,
                                     "comparison": value, **SAFETY})


class SqlServerWatchRecipeStore(_RecipeStore):
    sql_server = True


class SQLiteWatchRecipeStore(_RecipeStore):
    def __init__(self, path, evidence, *, clock=None):
        self.path = str(path)
        if self.path == ":memory:":
            raise ContractError("watch_recipe_persistent_sqlite_required")
        super().__init__(lambda: sqlite3.connect(self.path, timeout=10), evidence, clock=clock)

    def bootstrap_schema(self):
        with closing(self.connection_factory()) as connection:
            rows = connection.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                      "AND name LIKE 'WatchRecipe%'").fetchall()
            if rows:
                raise ContractError("untracked_watch_recipe_schema")
            connection.executescript((Path(__file__).parent / "migrations" / "001_recipes.sqlite.sql").read_text())
            connection.commit()
