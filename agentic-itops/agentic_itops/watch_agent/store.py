"""Separate, fenced review admission and immutable assessment/journal artifacts."""
from contextlib import closing
from datetime import timedelta
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from jsonschema import ValidationError

from ..consumer.contracts import ContractError, canonical, digest, strict_json, utc
from ..consumer.responses import PROVIDER_STATUSES
from ..consumer.storage_contract import IntegrityConflict, LostLease
from ..watch.store import _WatchStore, WatchLease, encoded, stamp
from ..watch_analysis.store import OVERLAY
from .diagnostics import validate_failure_diagnostic


EVENT_KINDS = frozenset(("stage_started", "invocation_intent", "provider_returned",
                         "proposal_observed", "stage_validated", "stage_failed", "workflow_failed"))
SELECTION_FIELDS = (
    "selection_schema_version", "profile_version", "model_selection", "model_selection_sha256",
    "catalogue_sha256", "catalogue", "diagnostic_only", "execution_allowed",
)
TERMINAL = frozenset(("available", "failed", "uncertain"))
ERRORS = frozenset(("watch_agent_execution_failed", "watch_agent_invalid_output",
                    "watch_agent_uncertain_invocation", "watch_agent_source_changed",
                    "watch_agent_deadline_exceeded", "watch_agent_profile_changed"))


def _hex(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def review_identity(config, run_id, revision_id):
    return digest([config.watch_id, config.producer.key, run_id, revision_id, config.profile_identity])


class WatchAgentIntegrityError(IntegrityConflict):
    pass


class _AgentStore(_WatchStore):
    def table(self, name):
        return ("dbo." if self.sql_server else "") + "WatchAgent" + name

    def source_table(self, name):
        return ("dbo." if self.sql_server else "") + "WatchAnalysis" + name

    def _limit(self, value):
        return (f"TOP ({int(value)}) ", "") if self.sql_server else ("", f" LIMIT {int(value)}")

    def _scope(self, cursor, config):
        cursor.execute(f"SELECT identity_hash FROM {self.source_table('Policies')} WHERE watch_id=?",
                       (config.watch_id,))
        source = cursor.fetchone()
        if source and source[0] != config.analysis_config.identity:
            raise ContractError("watch_agent_source_scope_mismatch")
        return source is not None

    def policy(self, cursor, config, *, lock=True):
        hint = " WITH (UPDLOCK,HOLDLOCK)" if self.sql_server and lock else ""
        cursor.execute(f"SELECT identity_hash,body FROM {self.table('Policies')}{hint} WHERE watch_id=?",
                       (config.watch_id,))
        row = cursor.fetchone()
        if row is None:
            return None
        if row[0] != config.identity:
            raise ContractError("watch_agent_source_scope_mismatch")
        return strict_json(row[1])

    def fenced(self, cursor, config, lease, supplied=None):
        state = self.policy(cursor, config)
        at = self.now(cursor, supplied)
        if (state is None or state["owner"] != lease.owner or state["fence"] != lease.fence
                or not state["lease_until"] or utc(state["lease_until"]) <= at):
            raise LostLease("watch_agent_lease_lost")
        if not self._scope(cursor, config):
            raise WatchAgentIntegrityError("watch_agent_source_changed")
        return state, at

    def acquire(self, config, now=None):
        if not config.enabled:
            return None
        with self.transaction() as cursor:
            if not self._scope(cursor, config):
                return None
            state, at = self.policy(cursor, config), self.now(cursor, now)
            if state is None:
                state = {"owner": None, "fence": 0, "lease_until": None, "last_check": None,
                         "last_success": None, "last_error": None, "error_at": None,
                         "cursor": "", "target": None, "sweeps": 0, "last_admission": None,
                         "admissions": 0, "available": 0, "failed": 0, "uncertain": 0}
                cursor.execute(f"INSERT INTO {self.table('Policies')} (watch_id,identity_hash,body) VALUES (?,?,?)",
                               (config.watch_id, config.identity, encoded(state)))
            if state["lease_until"] and utc(state["lease_until"]) > at:
                return None
            lease = WatchLease(uuid4().hex, state["fence"] + 1)
            state.update(owner=lease.owner, fence=lease.fence, last_check=stamp(at),
                         lease_until=stamp(at + timedelta(seconds=config.lease_seconds)),
                         configuration=config.document())
            self.save(cursor, config, state)
            return lease

    def server_time(self, config, lease, now=None):
        with self.transaction() as cursor:
            return self.fenced(cursor, config, lease, now)[1]

    def _highwater(self, cursor, config):
        top, tail = self._limit(1)
        cursor.execute(f"SELECT {top}run_key FROM {self.source_table('Runs')} "
                       f"WHERE watch_id=? ORDER BY run_key DESC{tail}", (config.watch_id,))
        row = cursor.fetchone()
        return row[0] if row else ""

    def _source_rows(self, cursor, config, limit, predicate, values, at):
        top, tail = self._limit(limit)
        extract = "JSON_VALUE" if self.sql_server else "json_extract"
        earliest = max(config.activated_at, at - timedelta(seconds=config.freshness_seconds))
        cursor.execute(f"SELECT {top}run_key,body FROM {self.source_table('Runs')} "
                       f"WHERE watch_id=? {predicate} AND {extract}(body,'$.reference_time')>=? "
                       f"AND {extract}(body,'$.reference_time')<=? ORDER BY run_key{tail}",
                       (config.watch_id, *values, stamp(earliest), stamp(at)))
        return [{"run_key": row[0], "source": strict_json(row[1])} for row in cursor.fetchall()]

    def source_page(self, config, lease, now=None):
        with self.transaction() as cursor:
            state, at = self.fenced(cursor, config, lease, now)
            if state["target"] is None:
                state["target"] = self._highwater(cursor, config)
            previous, target = state["cursor"], state["target"]
            rows = self._source_rows(cursor, config, config.max_runs_per_tick,
                                     "AND run_key>? AND run_key<=?", (previous, target), at)
            if len(rows) < config.max_runs_per_tick:
                fresh = self._highwater(cursor, config)
                rows.extend(self._source_rows(
                    cursor, config, config.max_runs_per_tick - len(rows),
                    "AND run_key<=? AND (run_key<=? OR run_key>?)", (fresh, previous, target), at))
                state["target"], state["sweeps"] = fresh, state["sweeps"] + 1
                if not rows:
                    state["cursor"] = ""
            self.save(cursor, config, state)
            return rows

    def advance(self, config, lease, run_key, now=None):
        with self.transaction() as cursor:
            state, _ = self.fenced(cursor, config, lease, now)
            state["cursor"] = run_key
            self.save(cursor, config, state)

    def _run_key(self, config, run_id):
        if type(run_id) is not str or not 0 < len(run_id) <= 256:
            raise ContractError("watch_agent_run_id_invalid")
        return digest([config.producer.key, run_id, "midstream"])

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

    def run_state(self, config, run_id):
        with self.transaction() as cursor:
            self._scope(cursor, config)
            self.policy(cursor, config, lock=False)
            return self._run(cursor, config, self._run_key(config, run_id))

    def _review(self, cursor, config, review_id):
        cursor.execute(f"SELECT body FROM {self.table('Reviews')} WHERE watch_id=? AND review_id=?",
                       (config.watch_id, review_id))
        row = cursor.fetchone()
        return strict_json(row[0]) if row else None

    def _save_review(self, cursor, config, review):
        cursor.execute(f"UPDATE {self.table('Reviews')} SET state=?,body=? WHERE watch_id=? AND review_id=?",
                       (review["state"], encoded(review), config.watch_id, review["review_id"]))

    @staticmethod
    def _immutable(row):
        if row is None:
            return None
        body = strict_json(row[0])
        if digest(body) != row[1]:
            raise WatchAgentIntegrityError("watch_agent_artifact_corrupt")
        return body

    def _context(self, cursor, review_id):
        cursor.execute(f"SELECT body,body_sha256 FROM {self.table('Contexts')} WHERE review_id=?", (review_id,))
        return self._immutable(cursor.fetchone())

    def _assessment(self, cursor, review_id):
        cursor.execute(f"SELECT body,body_sha256 FROM {self.table('Assessments')} WHERE review_id=?", (review_id,))
        return self._immutable(cursor.fetchone())

    def admit(self, config, lease, context, fingerprint, observed_at, now=None, *, expires_at=None):
        """Atomic uniqueness, per-run claim, latest-revision CAS, and hourly slot."""
        if len(canonical(context)) > config.max_context_bytes:
            raise ContractError("watch_agent_context_too_large")
        run_key = self._run_key(config, context["run_id"])
        expected_id = review_identity(config, context["run_id"], context["revision_id"])
        if (context["review_id"] != expected_id or context["watch_id"] != config.watch_id
                or context["pack_sha256"] != config.approved_pack_sha256
                or not _hex(context["snapshot_id"]) or not _hex(context["revision_id"])
                or not _hex(context["evidence_sha256"])):
            raise ContractError("watch_agent_context_scope_invalid")
        with self.transaction() as cursor:
            if len(config.admission_watch_ids) > 1 and self.sql_server:
                # Lock one shared admission key before logical leases; no M1 lock/lease.
                cursor.execute(f"SELECT watch_id FROM {self.table('Policies')} WITH (UPDLOCK,HOLDLOCK) "
                               "WHERE watch_id=?", (config.admission_watch_ids[0],))
                cursor.fetchone()
            state, at = self.fenced(cursor, config, lease, now)
            if expires_at is not None and at >= utc(expires_at):
                raise ContractError("watch_compressor_agent_activation_expired")
            observed_at, reference = utc(observed_at), utc(context["reference_time"])
            if (observed_at < config.activated_at or reference < config.activated_at
                    or not observed_at <= reference <= at
                    or at - observed_at > timedelta(seconds=config.freshness_seconds)):
                return None
            if self._review(cursor, config, expected_id):
                return None
            run = self._run(cursor, config, run_key) or {
                "run_id": context["run_id"], "active_review_id": None, "latest_review_id": None,
                "available_review_id": None, "last_admitted_at": None, "last_evidence_sha256": None,
                "fingerprint": None, "profile_identity": None}
            if (run["active_review_id"] or run["last_evidence_sha256"] == context["evidence_sha256"]):
                return None
            trigger = ("change" if run["last_admitted_at"] and (
                run["fingerprint"] != fingerprint or run["profile_identity"] != config.profile_identity)
                else "periodic")
            if (context["trigger"] != trigger or trigger == "periodic" and run["last_admitted_at"]
                    and at - utc(run["last_admitted_at"]) < timedelta(seconds=config.interval_seconds)):
                return None
            if (state["last_admission"]
                    and at - utc(state["last_admission"]) < timedelta(seconds=config.min_review_spacing_seconds)):
                return None
            placeholders = ",".join("?" for _ in config.admission_watch_ids)
            cursor.execute(f"SELECT COUNT(*) FROM {self.table('Reviews')} "
                           f"WHERE watch_id IN ({placeholders}) AND admitted_at>?",
                           (*config.admission_watch_ids, stamp(at - timedelta(hours=1))))
            if cursor.fetchone()[0] >= config.max_reviews_per_hour:
                return None
            hint = " WITH (HOLDLOCK)" if self.sql_server else ""
            cursor.execute(f"SELECT body FROM {self.source_table('Runs')}{hint} WHERE watch_id=? AND run_key=?",
                           (config.watch_id, run_key))
            source = cursor.fetchone()
            source = strict_json(source[0]) if source else {}
            if (source.get("latest_revision_id") != context["revision_id"]
                    or source.get("latest_snapshot_id") != context["snapshot_id"]
                    or source.get("pack_identity") != config.approved_pack_sha256
                    or source.get("evidence_sha256") != context["evidence_sha256"]):
                raise WatchAgentIntegrityError("watch_agent_source_changed")
            if expires_at is not None:
                _, at = self.fenced(cursor, config, lease, now)
                if at >= utc(expires_at):
                    raise ContractError("watch_compressor_agent_activation_expired")
            review = {"review_id": expected_id, "watch_id": config.watch_id, "run_key": run_key,
                      "run_id": context["run_id"], "snapshot_id": context["snapshot_id"],
                      "revision_id": context["revision_id"], "profile_identity": config.profile_identity,
                      "pins": config.pins(), "policy": config.document(), "state": "pending",
                      "admitted_at": stamp(at), "finished_at": None, "error": None,
                      "owner": lease.owner, "fence": lease.fence, "context_sha256": digest(context),
                      "journal_count": 0, "fingerprint": fingerprint, "observed_at": stamp(observed_at)}
            values = (expected_id, config.watch_id, run_key, context["revision_id"],
                      config.profile_identity, stamp(at), encoded(review))
            insert = (f"INSERT INTO {self.table('Reviews')} "
                      "(review_id,watch_id,run_key,revision_id,profile_identity,admitted_at,state,body) ")
            if expires_at is not None and self.sql_server:
                cursor.execute(insert + "SELECT ?,?,?,?,?,?,'pending',? "
                               "WHERE SYSUTCDATETIME()<CAST(? AS datetimeoffset)",
                               (*values, stamp(utc(expires_at))))
                if self._review(cursor, config, expected_id) is None:
                    raise ContractError("watch_compressor_agent_activation_expired")
            else:
                cursor.execute(insert + "VALUES (?,?,?,?,?,?,'pending',?)", values)
            cursor.execute(f"INSERT INTO {self.table('Contexts')} (review_id,body,body_sha256) VALUES (?,?,?)",
                           (expected_id, encoded(context), digest(context)))
            run.update(active_review_id=expected_id, latest_review_id=expected_id, last_admitted_at=stamp(at),
                       last_evidence_sha256=context["evidence_sha256"], fingerprint=fingerprint,
                       profile_identity=config.profile_identity)
            self._save_run(cursor, config, run_key, run)
            state.update(last_admission=stamp(at), admissions=state["admissions"] + 1)
            self.save(cursor, config, state)
            return review

    def _authority(self, cursor, config, lease, review_id, now=None):
        state, at = self.fenced(cursor, config, lease, now)
        review = self._review(cursor, config, review_id)
        if (review is None or review["owner"] != lease.owner or review["fence"] != lease.fence
                or review["state"] not in ("pending", "running")):
            raise LostLease("watch_agent_review_claim_lost")
        run = self._run(cursor, config, review["run_key"])
        if run is None or run["active_review_id"] != review_id:
            raise LostLease("watch_agent_review_claim_lost")
        return state, at, review, run

    def start(self, config, lease, review_id, now=None):
        with self.transaction() as cursor:
            _, _, review, _ = self._authority(cursor, config, lease, review_id, now)
            if review["profile_identity"] != config.profile_identity:
                raise ContractError("watch_agent_profile_changed")
            review["state"] = "running"
            self._save_review(cursor, config, review)
            context = self._context(cursor, review_id)
            if context is None or digest(context) != review["context_sha256"]:
                raise WatchAgentIntegrityError("watch_agent_artifact_corrupt")
            return context

    def guard(self, config, lease, review_id, now=None):
        if not config.enabled:
            raise LostLease("watch_agent_disabled")
        with self.transaction() as cursor:
            self._authority(cursor, config, lease, review_id, now)

    def _events(self, cursor, config, review_id):
        top, tail = self._limit(config.max_journal_events + 1)
        cursor.execute(f"SELECT {top}body,body_sha256 FROM {self.table('Events')} "
                       f"WHERE review_id=? ORDER BY sequence{tail}", (review_id,))
        rows = cursor.fetchall()
        if len(rows) > config.max_journal_events:
            raise WatchAgentIntegrityError("watch_agent_journal_bound")
        return [self._immutable(row) for row in rows]

    @staticmethod
    def _outstanding(events):
        intents = {item["invocation_id"] for item in events if item["kind"] == "invocation_intent"}
        returned = {item["invocation_id"] for item in events if item["kind"] == "provider_returned"}
        return intents - returned

    @staticmethod
    def _output_version(pins):
        from .contracts import profile_contract, profile_version_for_sha256
        name = pins["agent_name"]
        version = profile_version_for_sha256(pins["profile_sha256"], profile_name=name)
        return profile_contract(version, profile_name=name)["output_version"].removeprefix(
            "watch-agent-assessment-v")

    @staticmethod
    def _checked_output(config, context, output, pins):
        from .engine import model_output, validate_assessment_envelope
        version = _AgentStore._output_version(pins)
        if (type(output) is not dict or not output
                or output.get("schema_version") != f"watch-agent-assessment-v{version}"
                or output.get("IsSynthetic") is not True
                or output.get("OperationalUse") != "prohibited" or output.get("execution_allowed") is not False
                or len(canonical(output)) > config.max_assessment_bytes):
            raise ContractError("watch_agent_invalid_output")
        for field in ("review_id", "watch_id", "run_id", "snapshot_id", "revision_id", "pack_sha256"):
            if output.get(field) != context[field]:
                raise ContractError("watch_agent_output_identity_override")
        if (output.get("agent") != {"name": pins["agent_name"], "version": pins["agent_version"],
                                   "contract_sha256": pins["contract_sha256"],
                                   "profile_sha256": pins["profile_sha256"]}
                or output.get("trigger") != context["trigger"]
                or utc(output["baseline_start"]) != utc(context["baseline_start"])
                or utc(output["reference_time"]) != utc(context["reference_time"])):
            raise ContractError("watch_agent_output_pin_mismatch")
        try:
            validate_assessment_envelope(output, expected_context=context)
        except ValidationError:
            raise ContractError("watch_agent_invalid_output") from None
        raw = model_output(output)
        receipts, manifest = output.get("receipts"), output.get("evidence_manifest")
        if (type(receipts) is not list or len(receipts) != 1 or type(manifest) is not list
                or not 1 <= len(manifest) <= 7):
            raise ContractError("watch_agent_validation_receipt_invalid")
        receipt = receipts[0]
        if (type(receipt) is not dict or receipt.get("output_sha256") != digest(raw)
                or receipt.get("contract_sha256") != pins["contract_sha256"]
                or receipt.get("agent") != {"type": "agent_reference", "name": pins["agent_name"],
                                          "version": pins["agent_version"]}):
            raise ContractError("watch_agent_validation_receipt_invalid")
        seen = set()
        for item in manifest:
            if (type(item) is not dict or not _hex(item.get("evidence_id")) or item["evidence_id"] in seen
                    or digest(item.get("document")) != item.get("document_sha256")):
                raise ContractError("watch_agent_evidence_manifest_invalid")
            seen.add(item["evidence_id"])

    @staticmethod
    def _checked_selection_output(review, events, invocation, raw):
        selections = [item for item in events if item["kind"] == "proposal_observed"
                      and item["invocation_id"] == invocation]
        if _AgentStore._output_version(review["pins"]) == "3" and not selections:
            raise ContractError("watch_agent_selection_diagnostic_missing")
        if selections and (len(selections) != 1
                           or selections[0]["selection_diagnostic"]["model_selection_sha256"] != digest(raw)):
            raise ContractError("watch_agent_selection_diagnostic_mismatch")

    @staticmethod
    def _validated_artifact(context, review, event):
        version = _AgentStore._output_version(review["pins"])
        if "validated_assessment" in event:
            return event["validated_assessment"]
        if (type(event.get("output")) is dict
                and event["output"].get("schema_version") == f"watch-agent-assessment-v{version}"):
            return event["output"]
        if version != "1":
            raise ContractError("watch_agent_final_validation_missing")
        # AgentEngine validates the model-owned assessment before this callback.
        # Legacy v1 callbacks can retain their original envelope. Later versions provide
        # the complete validated raw/resolved pair; persistence never reconstructs it.
        pins = review["pins"]
        prior = context["previous_assessment"]
        previous = None if prior is None else {
            "category": prior.get("assessment", prior)["category"], "assessment_sha256": digest(prior),
            "untrusted_historical_assessment_not_current_evidence": True,
        }
        return {
            "schema_version": "watch-agent-assessment-v1",
            **{key: context[key] for key in ("review_id", "watch_id", "run_id", "snapshot_id",
                                            "revision_id", "pack_sha256", "baseline_start",
                                            "reference_time", "trigger")},
            **{key: context[key] for key in ("evidence_sha256", "source_policy_identity") if key in context},
            "agent": {"name": pins["agent_name"], "version": pins["agent_version"],
                      "profile_sha256": pins["profile_sha256"], "contract_sha256": pins["contract_sha256"]},
            "previous_assessment": previous, "assessment": event.get("output"), "receipts": [event.get("receipt")],
            "evidence_manifest": event.get("evidence_manifest"),
            "IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False,
        }

    def append_event(self, config, lease, review_id, kind, event, now=None):
        if kind not in EVENT_KINDS or type(event) is not dict:
            raise ContractError("watch_agent_event_invalid")
        with self.transaction() as cursor:
            _, at, review, _ = self._authority(cursor, config, lease, review_id, now)
            events = self._events(cursor, config, review_id)
            metadata = {key: event[key] for key in (
                "stage_attempt_id", "input_sha256", "request_sha256", "provider_status",
                "usage", "accounting_status", "output_contract_version", "citation_validation_schema_sha256",
                "failure_diagnostic",
            ) if key in event}
            if "failure_diagnostic" in metadata:
                if kind not in ("stage_failed", "workflow_failed"):
                    raise ContractError("watch_agent_failure_diagnostic_invalid")
                validate_failure_diagnostic(metadata["failure_diagnostic"])
            for field in ("agent_name", "agent_version", "contract_sha256", "profile_sha256"):
                if field in event and event[field] != review["pins"][field]:
                    raise ContractError("watch_agent_event_pin_mismatch")
            if event.get("agent", review["pins"]["agent_name"]) != review["pins"]["agent_name"]:
                raise ContractError("watch_agent_event_pin_mismatch")
            context = self._context(cursor, review_id)
            for field in ("review_id", "watch_id", "run_id", "snapshot_id", "revision_id", "pack_sha256"):
                if field in event and event[field] != context[field]:
                    raise ContractError("watch_agent_event_scope_mismatch")
            if len(canonical(metadata)) > 16384:
                raise ContractError("watch_agent_event_too_large")
            for field in ("input_sha256", "request_sha256", "citation_validation_schema_sha256"):
                if field in metadata and not _hex(metadata[field]):
                    raise ContractError("watch_agent_event_hash_invalid")
            if "stage_attempt_id" in metadata and (
                    type(metadata["stage_attempt_id"]) is not str
                    or re.fullmatch(r"[0-9a-f]{32}", metadata["stage_attempt_id"]) is None):
                raise ContractError("watch_agent_event_stage_invalid")
            if "provider_status" in metadata and metadata["provider_status"] not in PROVIDER_STATUSES | {"unclassified"}:
                raise ContractError("watch_agent_event_status_invalid")
            if "accounting_status" in metadata and metadata["accounting_status"] not in (
                    "not_observed", "not_reserved", "settled", "unknown_retained"):
                raise ContractError("watch_agent_event_accounting_invalid")
            if "output_contract_version" in metadata:
                version = self._output_version(review["pins"])
                if metadata["output_contract_version"] != f"watch-agent-assessment-v{version}":
                    raise ContractError("watch_agent_event_contract_invalid")
            if "usage" in metadata and (
                    type(metadata["usage"]) is not dict
                    or set(metadata["usage"]) != {"input_tokens", "output_tokens"}
                    or any(type(value) is not int or not 0 <= value <= 10**9
                           for value in metadata["usage"].values())):
                raise ContractError("watch_agent_event_usage_invalid")
            invocation = event.get("invocation_id")
            if kind in ("invocation_intent", "provider_returned", "proposal_observed", "stage_validated"):
                if type(invocation) is not str or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", invocation):
                    raise ContractError("watch_agent_invocation_id_invalid")
            else:
                invocation = None
            item = {"kind": kind, "invocation_id": invocation, "metadata": metadata, "pins": review["pins"]}
            if kind == "invocation_intent":
                item["unknown_usage_policy"] = "retain_existing_reservation"
            if kind == "proposal_observed":
                from .diagnostics import validate_selection_diagnostic
                version = self._output_version(review["pins"])
                if event.get("profile_version") != version or len(canonical(event)) > 65536:
                    raise ContractError("watch_agent_selection_diagnostic_invalid")
                validate_selection_diagnostic(event, expected_context=context, expected_pins=review["pins"])
                private = {key: event[key] for key in SELECTION_FIELDS}
                item.update(selection_diagnostic=private, selection_audit={
                    "schema_version": private["selection_schema_version"],
                    "profile_version": version,
                    "model_selection_sha256": private["model_selection_sha256"],
                    "catalogue_sha256": private["catalogue_sha256"],
                    "counts": {key: len(private["catalogue"][key])
                               for key in ("signals", "evidence", "selected_facts")},
                })
            if kind == "stage_validated":
                from .engine import model_output
                output = self._validated_artifact(context, review, event)
                self._checked_output(config, context, output, review["pins"])
                raw = model_output(output)
                self._checked_selection_output(review, events, invocation, raw)
                if output["receipts"][0].get("invocation_id") != invocation:
                    raise ContractError("watch_agent_validation_receipt_invalid")
                if ("output" in event and canonical(event["output"]) != canonical(output)
                        and canonical(event["output"]) != canonical(raw)):
                    raise ContractError("watch_agent_event_output_mismatch")
                if "receipt" in event and canonical(event["receipt"]) != canonical(output["receipts"][0]):
                    raise ContractError("watch_agent_validation_receipt_invalid")
                item.update(output=output, output_sha256=digest(output), model_output_sha256=digest(raw))
            if kind in ("stage_failed", "workflow_failed"):
                item["error"] = "watch_agent_execution_failed"
            # This derived audit field must not change existing journal identities.
            event_id = digest({key: value for key, value in item.items() if key != "model_output_sha256"})
            cursor.execute(f"SELECT event_id FROM {self.table('Events')} WHERE review_id=? AND event_id=?",
                           (review_id, event_id))
            if cursor.fetchone():
                return
            if any(old["kind"] == "stage_validated" for old in events):
                raise ContractError("watch_agent_already_validated")
            if len(events) >= config.max_journal_events:
                raise ContractError("watch_agent_journal_bound")
            matching = [old for old in events if old["invocation_id"] == invocation]
            if kind == "invocation_intent" and (matching or self._outstanding(events)):
                raise ContractError("watch_agent_duplicate_or_uncertain_invocation")
            if kind == "provider_returned" and (
                    not any(old["kind"] == "invocation_intent" for old in matching)
                    or any(old["kind"] == "provider_returned" for old in matching)):
                raise ContractError("watch_agent_provider_return_without_intent")
            if kind == "proposal_observed" and (
                    not any(old["kind"] == "provider_returned" for old in matching)
                    or any(old["kind"] == "proposal_observed" for old in matching)
                    or self._outstanding(events)):
                raise ContractError("watch_agent_selection_without_return_or_duplicate")
            if kind == "stage_validated" and (
                    not any(old["kind"] == "provider_returned" for old in matching) or self._outstanding(events)):
                raise ContractError("watch_agent_validation_without_return")
            item.update(sequence=len(events) + 1, event_id=event_id, recorded_at=stamp(at),
                        owner=lease.owner, fence=lease.fence)
            cursor.execute(f"INSERT INTO {self.table('Events')} "
                           "(review_id,sequence,event_id,kind,body,body_sha256) VALUES (?,?,?,?,?,?)",
                           (review_id, item["sequence"], event_id, kind, encoded(item), digest(item)))
            review["journal_count"] = item["sequence"]
            self._save_review(cursor, config, review)

    def finalize(self, config, lease, review_id, output=None, now=None):
        with self.transaction() as cursor:
            state, at, review, run = self._authority(cursor, config, lease, review_id, now)
            events = self._events(cursor, config, review_id)
            validated = [item for item in events if item["kind"] == "stage_validated"]
            if len(validated) != 1 or self._outstanding(events):
                raise ContractError("watch_agent_final_validation_missing")
            accepted = validated[0]["output"]
            if digest(accepted) != validated[0]["output_sha256"]:
                raise WatchAgentIntegrityError("watch_agent_artifact_corrupt")
            if output is not None and digest(output) != validated[0]["output_sha256"]:
                raise ContractError("watch_agent_final_output_mismatch")
            context = self._context(cursor, review_id)
            self._checked_output(config, context, accepted, review["pins"])
            from .engine import model_output
            self._checked_selection_output(review, events, validated[0]["invocation_id"], model_output(accepted))
            if ("model_output_sha256" in validated[0]
                    and digest(model_output(accepted)) != validated[0]["model_output_sha256"]):
                raise WatchAgentIntegrityError("watch_agent_artifact_corrupt")
            artifact = {"schema_version": "watch-agent-assessment-artifact-v1",
                        **{key: context[key] for key in ("review_id", "watch_id", "run_id", "snapshot_id",
                                                       "revision_id", "pack_sha256", "reference_time")},
                        "profile_identity": review["profile_identity"], "pins": review["pins"],
                        "assessment": accepted, "validated_event_id": validated[0]["event_id"],
                        "available_at": stamp(at), **OVERLAY}
            cursor.execute(f"INSERT INTO {self.table('Assessments')} (review_id,body,body_sha256) VALUES (?,?,?)",
                           (review_id, encoded(artifact), digest(artifact)))
            review.update(state="available", finished_at=stamp(at), error=None)
            self._save_review(cursor, config, review)
            run.update(active_review_id=None, available_review_id=review_id)
            self._save_run(cursor, config, review["run_key"], run)
            state.update(available=state["available"] + 1, last_success=stamp(at), last_error=None)
            self.save(cursor, config, state)
            return artifact

    def fail_review(self, config, lease, review_id, code, now=None):
        with self.transaction() as cursor:
            state, at, review, run = self._authority(cursor, config, lease, review_id, now)
            events = self._events(cursor, config, review_id)
            if any(item["kind"] == "stage_validated" for item in events):
                return "validated"
            outcome = "uncertain" if self._outstanding(events) else "failed"
            review.update(state=outcome, finished_at=stamp(at),
                          error="watch_agent_uncertain_invocation" if outcome == "uncertain"
                          else code if code in ERRORS else "watch_agent_execution_failed")
            if outcome == "uncertain":
                review["reservation_policy"] = "retain_existing_reservation"
            self._save_review(cursor, config, review)
            if outcome != "uncertain":
                run["active_review_id"] = None
                self._save_run(cursor, config, review["run_key"], run)
            state.update(last_error=review["error"], error_at=stamp(at))
            state[outcome] += 1
            self.save(cursor, config, state)
            return outcome

    def recover(self, config, lease, now=None):
        """One abandoned review; an intent is never replayed, even after expiry."""
        with self.transaction() as cursor:
            _, at = self.fenced(cursor, config, lease, now)
            top, tail = self._limit(1)
            cursor.execute(f"SELECT {top}body FROM {self.table('Reviews')} WHERE watch_id=? "
                           f"AND state IN ('pending','running') ORDER BY admitted_at,review_id{tail}",
                           (config.watch_id,))
            row = cursor.fetchone()
            if row is None:
                return None
            review = strict_json(row[0])
            review.update(owner=lease.owner, fence=lease.fence)
            self._save_review(cursor, config, review)
            events = self._events(cursor, config, review["review_id"])
            if any(item["kind"] == "stage_validated" for item in events):
                action = "finalize"
            elif any(item["kind"] == "invocation_intent" for item in events):
                action = "stop"
            elif (review["profile_identity"] != config.profile_identity
                  or utc(review["observed_at"]) < config.activated_at
                  or at - utc(review["observed_at"]) > timedelta(seconds=config.freshness_seconds)):
                action = "stop"
            else:
                cursor.execute(f"SELECT body FROM {self.source_table('Runs')} WHERE watch_id=? AND run_key=?",
                               (config.watch_id, review["run_key"]))
                source = cursor.fetchone()
                action = ("resume" if source and strict_json(source[0]).get("latest_revision_id")
                          == review["revision_id"] else "stop")
            return {"action": action, "review": review}

    def _read_scope(self, cursor, config):
        self._scope(cursor, config)
        return self.policy(cursor, config, lock=False)

    def _bounded(self, config, document):
        if len(canonical(document)) > config.max_response_bytes:
            raise ContractError("watch_agent_response_too_large")
        return document

    def _public_review(self, cursor, config, review):
        result = {key: value for key, value in review.items() if key not in ("owner", "fence")}
        cursor.execute(f"SELECT body FROM {self.source_table('Runs')} WHERE watch_id=? AND run_key=?",
                       (config.watch_id, review["run_key"]))
        source = cursor.fetchone()
        latest = strict_json(source[0]).get("latest_revision_id") if source else None
        revision_outdated = latest != review["revision_id"]
        profile_mismatch = review["profile_identity"] != config.profile_identity
        result.update(outdated=revision_outdated or profile_mismatch,
                      revision_outdated=revision_outdated, profile_mismatch=profile_mismatch,
                      latest_revision_id=latest, **OVERLAY)
        return result

    def status(self, config, now=None):
        with self.transaction() as cursor:
            state = self._read_scope(cursor, config)
            at = self.now(cursor, now)
            count = 0
            if state:
                cursor.execute(f"SELECT COUNT(*) FROM {self.table('Reviews')} WHERE watch_id=? AND admitted_at>?",
                               (config.watch_id, stamp(at - timedelta(hours=1))))
                count = cursor.fetchone()[0]
            shared_count = count
            if len(config.admission_watch_ids) > 1:
                placeholders = ",".join("?" for _ in config.admission_watch_ids)
                cursor.execute(f"SELECT COUNT(*) FROM {self.table('Reviews')} "
                               f"WHERE watch_id IN ({placeholders}) AND admitted_at>?",
                               (*config.admission_watch_ids, stamp(at - timedelta(hours=1))))
                shared_count = cursor.fetchone()[0]
            status = ("paused" if not config.enabled else "waiting" if state is None else
                      "running" if state["lease_until"] and utc(state["lease_until"]) > at else
                      "error" if state["last_error"] else "watching")
            return self._bounded(config, {
                **{key: value for key, value in (state or {}).items() if key != "owner"},
                "schema_version": "watch-agent-status-v1", "watch_id": config.watch_id,
                "enabled": config.enabled, "status": status, "server_time": stamp(at),
                "reviews_last_hour": count, "max_reviews_per_hour": config.max_reviews_per_hour,
                "admission_scope_watch_ids": list(config.admission_watch_ids),
                "shared_reviews_last_hour": shared_count,
                "persisted_state_loaded": state is not None, **OVERLAY})

    def read_review(self, config, review_id, *, include_events=False):
        """Return compact audit by default; full journal output is an explicit opt-in."""
        if not _hex(review_id):
            raise ContractError("watch_agent_review_id_invalid")
        if type(include_events) is not bool:
            raise ContractError("watch_agent_event_view_invalid")
        with self.transaction() as cursor:
            self._read_scope(cursor, config)
            review = self._review(cursor, config, review_id)
            if review is None:
                return None
            events = self._events(cursor, config, review_id)
            public = {
                "schema_version": "watch-agent-review-v1", **self._public_review(cursor, config, review),
                "artifact": self._assessment(cursor, review_id), "events": [],
                "event_count": len(events), "events_truncated": False,
                "event_view": "full" if include_events else "audit",
            }
            if include_events:
                public["events"] = events
            else:
                for event in events:
                    audit = {key: event[key] for key in (
                        "sequence", "event_id", "kind", "invocation_id", "recorded_at",
                        "metadata", "output_sha256", "model_output_sha256", "error", "unknown_usage_policy",
                        "selection_audit",
                    ) if key in event}
                    public["events"].append(audit)
                    if len(canonical(public)) > config.max_response_bytes:
                        public["events"].pop()
                        public["events_truncated"] = True
                        break
            return self._bounded(config, public)

    def read_assessment(self, config, run_id, review_id=None):
        key = self._run_key(config, run_id)
        with self.transaction() as cursor:
            self._read_scope(cursor, config)
            run = self._run(cursor, config, key)
            if review_id is None:
                review_id = run["available_review_id"] if run else None
            review = self._review(cursor, config, review_id)
            if review is None or review["run_key"] != key:
                return None
            artifact = self._assessment(cursor, review_id)
            if artifact is None:
                return None
            return self._bounded(config, {**artifact, "review": self._public_review(cursor, config, review),
                                          "latest_review_id": run["latest_review_id"] if run else None})

    def list_assessments(self, config, run_id=None, limit=20):
        if type(limit) is not int or not 1 <= limit <= config.max_history:
            raise ContractError("watch_agent_history_limit_invalid")
        with self.transaction() as cursor:
            self._read_scope(cursor, config)
            top, tail = self._limit(limit + 1)
            predicate = " AND run_key=?" if run_id is not None else ""
            values = (config.watch_id, self._run_key(config, run_id)) if run_id is not None else (config.watch_id,)
            cursor.execute(f"SELECT {top}body FROM {self.table('Runs')} WHERE watch_id=?{predicate} "
                           f"ORDER BY run_key{tail}", values)
            runs = [strict_json(row[0]) for row in cursor.fetchall()]
            items = []
            for run in runs[:limit]:
                latest = self._review(cursor, config, run["latest_review_id"])
                available = self._review(cursor, config, run["available_review_id"]) if run["available_review_id"] else None
                items.append({"run_id": run["run_id"], "latest": self._public_review(cursor, config, latest),
                              "available": self._public_review(cursor, config, available) if available else None})
            return self._bounded(config, {"schema_version": "watch-agent-assessments-v1",
                                          "assessments": items, "truncated": len(runs) > limit, **OVERLAY})

    def read_history(self, config, run_id, limit=20):
        if type(limit) is not int or not 1 <= limit <= config.max_history:
            raise ContractError("watch_agent_history_limit_invalid")
        with self.transaction() as cursor:
            self._read_scope(cursor, config)
            top, tail = self._limit(limit + 1)
            cursor.execute(f"SELECT {top}body FROM {self.table('Reviews')} WHERE watch_id=? AND run_key=? "
                           f"ORDER BY admitted_at DESC,review_id{tail}",
                           (config.watch_id, self._run_key(config, run_id)))
            rows = cursor.fetchall()
            items = [self._public_review(cursor, config, strict_json(row[0])) for row in rows[:limit]]
            return self._bounded(config, {"schema_version": "watch-agent-history-v1",
                                          "reviews": items, "truncated": len(rows) > limit, **OVERLAY})


class SqlServerWatchAgentStore(_AgentStore):
    sql_server = True


class SQLiteWatchAgentStore(_AgentStore):
    def __init__(self, path, *, clock=None):
        self.path = str(path)
        if self.path == ":memory:":
            raise ContractError("watch_agent_tests_require_persistent_sqlite_path")
        super().__init__(lambda: sqlite3.connect(self.path, timeout=10), clock=clock)

    def bootstrap_schema(self):
        with closing(self.connection_factory()) as connection:
            existing = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                "('WatchAgentPolicies','WatchAgentRuns','WatchAgentReviews',"
                "'WatchAgentContexts','WatchAgentEvents','WatchAgentAssessments')").fetchall()
            if existing:
                raise ContractError("untracked_watch_agent_schema")
            script = (Path(__file__).parent / "migrations" / "001_agent.sqlite.sql").read_text(encoding="utf-8")
            try:
                connection.executescript("BEGIN IMMEDIATE;\n" + script + "\nCOMMIT;")
            except BaseException:
                connection.rollback()
                raise
