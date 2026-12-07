"""Server-time fenced outbox; no transaction spans external network submission."""
from contextlib import closing
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from ..consumer.contracts import ContractError, canonical, digest, strict_json, utc
from ..consumer.storage_contract import IntegrityConflict, LostLease
from ..watch.store import _WatchStore, encoded, stamp
from ..watch_analysis.store import _AnalysisStore
from ..watch_outputs.contracts import SAFETY, is_hash
from ..watch_outputs.reducer import validate_case_revision
from ..watch_outputs.store import _OutputStore
from .config import require
from .domain import actionable, content, delivery_identity, fresh


class NotificationIntegrityError(IntegrityConflict):
    pass


@dataclass(frozen=True)
class NotificationClaim:
    delivery_id: str
    attempt_id: str
    owner: str
    fence: int


class _NotificationStore(_WatchStore):
    def table(self, name):
        return ("dbo." if self.sql_server else "") + "WatchNotification" + name

    def _outputs(self):
        result = _OutputStore(self.connection_factory, clock=self.clock)
        result.sql_server = self.sql_server
        return result

    def _limit(self, limit):
        return (f"TOP ({int(limit)}) ", "") if self.sql_server else ("", f" LIMIT {int(limit)}")

    @staticmethod
    def _checked(row):
        if row is None:
            return None
        value = strict_json(row[0])
        if digest(value) != row[1]:
            raise NotificationIntegrityError("watch_notifications_document_corrupt")
        return value

    def _policy(self, cursor, config):
        hint = " WITH (UPDLOCK,HOLDLOCK)" if self.sql_server else ""
        cursor.execute(f"SELECT body,body_sha256 FROM {self.table('Policies')}{hint} WHERE watch_id=?",
                       (config.watch_id,))
        return self._checked(cursor.fetchone())

    def _save_policy(self, cursor, config, state):
        cursor.execute(f"UPDATE {self.table('Policies')} SET body=?,body_sha256=? WHERE watch_id=?",
                       (encoded(state), digest(state), config.watch_id))

    def enroll(self, config):
        """Explicit operator enrollment snapshots all existing revisions, never auto-enroll."""
        require(config.enabled, "admission_disabled")
        with self.transaction() as cursor:
            at = self.now(cursor)
            require(config.authorized(at), "authority_expired")
            outputs = self._outputs()
            require(outputs._source_scope(cursor, config.output_config), "source_unavailable")
            outputs.policy(cursor, config.output_config, lock=False)
            old = self._policy(cursor, config)
            if old and old["authority_id"] == config.authority.identity:
                require(old["config_identity"] == config.identity, "enrollment_configuration_differs")
                require(not old["revoked"], "authority_revoked")
                return old
            retired = old["retired_authorities"] + [old["authority_id"]] if old else []
            require(config.authority.identity not in retired, "authority_retired")
            require(len(retired) <= 64, "authority_history_limit")
            state = {"authority_id": config.authority.identity, "config_identity": config.identity,
                     "enrolled_at": stamp(at), "cursor": "", "revoked": False,
                     "retired_authorities": retired}
            if old is None:
                cursor.execute(f"INSERT INTO {self.table('Policies')} (watch_id,body,body_sha256) VALUES (?,?,?)",
                               (config.watch_id, encoded(state), digest(state)))
            else:
                self._save_policy(cursor, config, state)
            hint = " WITH (HOLDLOCK)" if self.sql_server else ""
            cursor.execute(f"SELECT case_id,MAX(sequence) FROM {outputs.table('Revisions')}{hint} "
                           "WHERE watch_id=? GROUP BY case_id", (config.watch_id,))
            for case_id, sequence in cursor.fetchall():
                cursor.execute(f"INSERT INTO {self.table('Enrollment')} "
                               "(watch_id,authority_id,case_id,sequence) VALUES (?,?,?,?)",
                               (config.watch_id, state["authority_id"], case_id, sequence))
            return state

    def revoke(self, config):
        """Gated operator library operation; no browser mutation surface."""
        with self.transaction() as cursor:
            state = self._policy(cursor, config)
            require(state is not None and config.authority is not None
                    and state["authority_id"] == config.authority.identity, "enrollment_required")
            state["revoked"] = True
            self._save_policy(cursor, config, state)

    @staticmethod
    def _active(config, policy, at):
        return bool(policy and not policy["revoked"] and config.authorized(at)
                    and policy["authority_id"] == config.authority.identity
                    and policy["config_identity"] == config.identity)

    def _original(self, cursor, config, case_id, revision_id=None):
        outputs = self._outputs()
        require(outputs._source_scope(cursor, config.output_config), "source_unavailable")
        require(outputs.policy(cursor, config.output_config, lock=False) is not None,
                "output_policy_missing")
        head = outputs._case(cursor, config.output_config, case_id)
        require(head is not None, "source_case_missing")
        revision_id = revision_id or head["latest_revision"]["revision_id"]
        cursor.execute(f"SELECT body,body_sha256 FROM {outputs.table('Revisions')} "
                       "WHERE watch_id=? AND case_id=? AND revision_id=?",
                       (config.watch_id, case_id, revision_id))
        revision = self._checked(cursor.fetchone())
        require(revision is not None, "source_revision_missing")
        validate_case_revision(revision)
        if (revision["case_id"] != case_id or revision["revision_id"] != revision_id
                or revision["projection"]["scope"] != config.output_config.scope.document()):
            raise NotificationIntegrityError("watch_notifications_source_binding_differs")
        # Preserve the original content and independently recheck live source health.
        source, _, _ = outputs._source(cursor, config.output_config, head["run_key"], lock=True)
        binding = revision["projection"]["source"]
        cursor.execute(f"SELECT body FROM {outputs.source_table('Analysis', 'Revisions')} "
                       "WHERE watch_id=? AND run_key=? AND revision_id=?",
                       (config.watch_id, head["run_key"], binding["revision_id"]))
        raw = cursor.fetchone()
        require(raw is not None, "numerical_revision_missing")
        numerical = _AnalysisStore(self.connection_factory)._revision(raw[0])
        if (any(binding[key] != numerical[key] for key in (
                "snapshot_id", "revision_id", "run_id", "watch_id", "sequence"))
                or binding["replayed_result_sha256"] != numerical["result_sha256"]
                or binding["evidence_sha256"] != numerical["result"]["evidence_sha256"]
                or any(utc(binding[key]) != utc(numerical[key])
                       for key in ("baseline_start", "reference_time"))):
            raise NotificationIntegrityError("watch_notifications_numerical_binding_differs")
        ready = (head["source_ready"] is True and source["numerical"] is not None
                 and not source["numerical"].get("last_error")
                 and source["numerical"]["latest_revision_id"] == binding["revision_id"]
                 and source["collector_evidence_sha256"] == revision["projection"]["source"]["evidence_sha256"]
                 and head["latest_revision"]["revision_id"] == revision_id
                 and head["source_fingerprint"] == digest(source))
        return head, revision, ready

    def _admit(self, cursor, config, policy, case_id, at):
        head, revision, ready = self._original(cursor, config, case_id)
        delivery_id = delivery_identity(config, revision)
        immutable = content(config, revision)
        cursor.execute(f"SELECT body,body_sha256 FROM {self.table('Decisions')} "
                       "WHERE watch_id=? AND delivery_id=?", (config.watch_id, delivery_id))
        previous = self._checked(cursor.fetchone())
        if previous:
            if previous["content_sha256"] != digest(immutable):
                raise NotificationIntegrityError("watch_notifications_idempotency_conflict")
            return {"decision": "duplicate", "delivery_id": delivery_id}
        cursor.execute(f"SELECT sequence FROM {self.table('Enrollment')} "
                       "WHERE watch_id=? AND authority_id=? AND case_id=?",
                       (config.watch_id, policy["authority_id"], case_id))
        row = cursor.fetchone()
        reason = None
        top, tail = self._limit(1)
        json_value = "JSON_VALUE" if self.sql_server else "json_extract"
        cursor.execute(f"SELECT {top}body,body_sha256 FROM {self.table('Decisions')} "
                       f"WHERE watch_id=? AND case_id=? AND {json_value}(body,'$.decision')='admitted' "
                       f"ORDER BY {json_value}(body,'$.at') DESC,delivery_id{tail}", (config.watch_id, case_id))
        latest = self._checked(cursor.fetchone())
        if row and revision["sequence"] <= row[0]:
            reason = "enrollment_history"
        elif not ready:
            reason = "source_not_ready"
        elif not fresh(config, policy, revision["projection"]["source"]["reference_time"],
                       head["projected_at"], at):
            reason = "not_fresh"
        elif not actionable(revision):
            reason = "not_actionable"
        elif latest and latest["meaning_sha256"] == revision["meaning_sha256"]:
            reason = "no_material_change"
        elif latest and (at - utc(latest["at"])).total_seconds() < config.cooldown_seconds:
            reason = "cooldown"
        decision = {
            "delivery_id": delivery_id, "case_id": case_id, "at": stamp(at),
            "decision": reason or "admitted", "content_sha256": digest(immutable),
            "meaning_sha256": revision["meaning_sha256"],
        }
        cursor.execute(f"INSERT INTO {self.table('Decisions')} "
                       "(watch_id,delivery_id,case_id,body,body_sha256) VALUES (?,?,?,?,?)",
                       (config.watch_id, delivery_id, case_id, encoded(decision), digest(decision)))
        if reason is None:
            document = {
                **immutable, "authority": config.authority.document(),
                "authority_id": config.authority.identity, "config_identity": config.identity,
                "enrolled_at": policy["enrolled_at"], "material_created_at": head["projected_at"],
                "admitted_at": stamp(at), "notification_admission": "fresh_material_only",
            }
            state = {"status": "queued", "attempts": 0, "fence": 0, "owner": None,
                     "lease_until": None, "attempt_id": None, "retry_at": stamp(at),
                     "http_accepted": False, "posted": False, "last_code": None}
            cursor.execute(f"INSERT INTO {self.table('Outbox')} "
                           "(watch_id,delivery_id,case_id,body,body_sha256,state,state_sha256) "
                           "VALUES (?,?,?,?,?,?,?)",
                           (config.watch_id, delivery_id, case_id, encoded(document), digest(document),
                            encoded(state), digest(state)))
        return {"decision": decision["decision"], "delivery_id": delivery_id}

    def admit(self, config, case_id):
        if not config.enabled:
            return {"decision": "disabled"}
        require(is_hash(case_id), "case_id_invalid")
        with self.transaction() as cursor:
            policy, at = self._policy(cursor, config), self.now(cursor)
            require(self._active(config, policy, at), "enrollment_or_authority_inactive")
            return self._admit(cursor, config, policy, case_id, at)

    def sweep(self, config):
        if not config.enabled:
            return []
        with self.transaction() as cursor:
            policy, at = self._policy(cursor, config), self.now(cursor)
            if not self._active(config, policy, at):
                return []
            top, tail = self._limit(config.max_per_tick)
            cursor.execute(f"SELECT {top}case_id FROM {self._outputs().table('Cases')} "
                           f"WHERE watch_id=? AND case_id>? ORDER BY case_id{tail}",
                           (config.watch_id, policy["cursor"]))
            rows = [row[0] for row in cursor.fetchall()]
            result = [self._admit(cursor, config, policy, case_id, at) for case_id in rows]
            policy["cursor"] = rows[-1] if rows else ""
            self._save_policy(cursor, config, policy)
            return result

    def _outbox(self, cursor, config, delivery_id):
        cursor.execute(f"SELECT body,body_sha256,state,state_sha256 FROM {self.table('Outbox')} "
                       "WHERE watch_id=? AND delivery_id=?", (config.watch_id, delivery_id))
        row = cursor.fetchone()
        if row is None:
            raise KeyError("unknown_watch_notification_delivery")
        document, state = self._checked(row[:2]), self._checked(row[2:])
        if (document["watch_id"] != config.watch_id or document["delivery_id"] != delivery_id
                or document["card_sha256"] != digest(document["card"])):
            raise NotificationIntegrityError("watch_notifications_outbox_binding_differs")
        return document, state

    def _save_state(self, cursor, config, delivery_id, state):
        cursor.execute(f"UPDATE {self.table('Outbox')} SET state=?,state_sha256=? "
                       "WHERE watch_id=? AND delivery_id=?",
                       (encoded(state), digest(state), config.watch_id, delivery_id))

    def _receipt(self, cursor, config, delivery_id, attempt_id, body):
        receipt_id = digest(body)
        cursor.execute(f"INSERT INTO {self.table('Receipts')} "
                       "(watch_id,delivery_id,receipt_id,attempt_id,body,body_sha256) VALUES (?,?,?,?,?,?)",
                       (config.watch_id, delivery_id, receipt_id, attempt_id, encoded(body), receipt_id))
        return receipt_id

    def _dispatch_allowed(self, cursor, config, policy, document, at):
        if (not config.sender_enabled or not self._active(config, policy, at)
                or document["authority_id"] != policy["authority_id"]
                or document["config_identity"] != config.identity
                or not fresh(config, policy, document["source"]["reference_time"],
                             document["material_created_at"], at)):
            return False
        _, revision, ready = self._original(cursor, config, document["case_id"],
                                            document["material_revision_id"])
        if digest(revision) != document["revision_sha256"] or content(config, revision)["card"] != document["card"]:
            raise NotificationIntegrityError("watch_notifications_original_content_changed")
        return ready

    def claim(self, config):
        if not config.enabled or not config.sender_enabled:
            return None
        with self.transaction() as cursor:
            policy, at = self._policy(cursor, config), self.now(cursor)
            if policy is None:
                return None
            # Serialized per watch by the policy row. Only bounded active work is read.
            top, tail = self._limit(config.max_per_tick)
            status = "JSON_VALUE(state,'$.status')" if self.sql_server else "json_extract(state,'$.status')"
            retry = "JSON_VALUE(state,'$.retry_at')" if self.sql_server else "json_extract(state,'$.retry_at')"
            lease = "JSON_VALUE(state,'$.lease_until')" if self.sql_server else "json_extract(state,'$.lease_until')"
            cursor.execute(f"SELECT {top}delivery_id FROM {self.table('Outbox')} WHERE watch_id=? "
                           f"AND (({status} IN ('queued','retry') AND ({retry}<=? OR {retry} IS NULL)) "
                           f"OR ({status} IN ('claimed','dispatching') AND ({lease}<=? OR {lease} IS NULL)) "
                           f"OR {status} IS NULL OR {status} NOT IN "
                           "('queued','retry','claimed','dispatching','accepted','posted',"
                           "'uncertain','cancelled','exhausted')) "
                           f"ORDER BY delivery_id{tail}", (config.watch_id, stamp(at), stamp(at)))
            for (delivery_id,) in cursor.fetchall():
                document, state = self._outbox(cursor, config, delivery_id)
                if state["status"] in ("claimed", "dispatching"):
                    if state["status"] == "dispatching":
                        state.update(status="uncertain", last_code="dispatch_lease_expired")
                    else:
                        state.update(status="retry" if state["attempts"] < config.max_attempts else "exhausted",
                                     retry_at=stamp(at), last_code="claim_lease_expired_before_dispatch")
                    self._receipt(cursor, config, delivery_id, state["attempt_id"],
                                  {"kind": "lease_expired", "at": stamp(at), "attempt_id": state["attempt_id"],
                                   "delivery_id": delivery_id, "status": state["status"]})
                    self._save_state(cursor, config, delivery_id, state)
                    if state["status"] != "retry":
                        continue
                if not self._dispatch_allowed(cursor, config, policy, document, at):
                    state.update(status="cancelled", last_code="authority_or_source_inactive")
                    self._save_state(cursor, config, delivery_id, state)
                    continue
                if state["attempts"] >= config.max_attempts:
                    state.update(status="exhausted", last_code="attempt_limit")
                    self._save_state(cursor, config, delivery_id, state)
                    continue
                owner, fence = uuid4().hex, state["fence"] + 1
                attempt_id = digest([delivery_id, state["attempts"] + 1])
                state.update(status="claimed", owner=owner, fence=fence, attempt_id=attempt_id,
                             attempts=state["attempts"] + 1,
                             lease_until=stamp(at + timedelta(seconds=config.lease_seconds)))
                attempt = {"attempt_id": attempt_id, "ordinal": state["attempts"], "delivery_id": delivery_id,
                           "at": stamp(at), "fence": fence, "owner": owner,
                           "destination_id": document["destination_id"], "card_sha256": document["card_sha256"],
                           "endpoint_sha256": document["endpoint_sha256"], "state": "prepared"}
                cursor.execute(f"INSERT INTO {self.table('Attempts')} "
                               "(watch_id,delivery_id,attempt_id,ordinal,body,body_sha256) VALUES (?,?,?,?,?,?)",
                               (config.watch_id, delivery_id, attempt_id, state["attempts"],
                                encoded(attempt), digest(attempt)))
                self._receipt(cursor, config, delivery_id, attempt_id,
                              {"kind": "attempt_prepared", **attempt})
                self._save_state(cursor, config, delivery_id, state)
                return NotificationClaim(delivery_id, attempt_id, owner, fence)
        return None

    def _fenced(self, cursor, config, claim, expected):
        document, state = self._outbox(cursor, config, claim.delivery_id)
        at = self.now(cursor)
        if (state["owner"] != claim.owner or state["fence"] != claim.fence
                or state["attempt_id"] != claim.attempt_id or state["status"] != expected
                or not state["lease_until"] or utc(state["lease_until"]) <= at):
            raise LostLease("watch_notifications_lease_lost")
        return document, state, at

    def start_submission(self, config, claim):
        with self.transaction() as cursor:
            policy = self._policy(cursor, config)
            document, state, at = self._fenced(cursor, config, claim, "claimed")
            if not self._dispatch_allowed(cursor, config, policy, document, at):
                state.update(status="cancelled", last_code="authority_or_source_inactive")
                self._save_state(cursor, config, claim.delivery_id, state)
                return None
            self._receipt(cursor, config, claim.delivery_id, claim.attempt_id,
                          {"kind": "dispatch_started", "at": stamp(at), "delivery_id": claim.delivery_id,
                           "attempt_id": claim.attempt_id, "card_sha256": document["card_sha256"],
                           "destination_id": document["destination_id"]})
            state["status"] = "dispatching"
            self._save_state(cursor, config, claim.delivery_id, state)
            return document

    def finish(self, config, claim, result):
        from .teams import DeliveryResult
        require(type(result) is DeliveryResult, "result_invalid")
        with self.transaction() as cursor:
            self._policy(cursor, config)
            _, state, at = self._fenced(cursor, config, claim, "dispatching")
            self._receipt(cursor, config, claim.delivery_id, claim.attempt_id,
                          {"kind": "transport_result", "at": stamp(at), "delivery_id": claim.delivery_id,
                           "attempt_id": claim.attempt_id, **result.document()})
            status = result.outcome
            if status == "not_delivered":
                status = "retry" if state["attempts"] < config.max_attempts else "exhausted"
            state.update(status=status, last_code=result.code, http_accepted=result.outcome == "accepted",
                         retry_at=stamp(at + timedelta(seconds=config.retry_seconds)))
            self._save_state(cursor, config, claim.delivery_id, state)
            return state

    def check_submission(self, config, claim):
        """Recheck server-time authority after token acquisition, immediately before HTTP."""
        with self.transaction() as cursor:
            policy = self._policy(cursor, config)
            document, _, at = self._fenced(cursor, config, claim, "dispatching")
            return self._dispatch_allowed(cursor, config, policy, document, at)

    def reconcile(self, config, delivery_id, evidence, *, operator_authority, verifier):
        """Offline/operator-only. Verifier must independently resolve exact workflow evidence."""
        require(is_hash(delivery_id) and is_hash(operator_authority) and callable(verifier),
                "operator_authority_required")
        require(config.reconciliation_authority_sha256 is not None
                and operator_authority == config.reconciliation_authority_sha256,
                "operator_not_authorized")
        require(type(evidence) is dict and set(evidence) == {
            "attempt_id", "delivery_id", "destination_id", "card_sha256", "outcome",
            "workflow_run_id", "message_id", "evidence_sha256",
        }, "reconciliation_invalid")
        require(all(is_hash(evidence[key]) for key in (
            "attempt_id", "delivery_id", "destination_id", "card_sha256", "evidence_sha256")),
            "reconciliation_invalid")
        require(evidence["outcome"] in ("accepted", "posted", "not_delivered")
                and type(evidence["workflow_run_id"]) is str
                and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", evidence["workflow_run_id"])
                and (type(evidence["message_id"]) is str
                     and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", evidence["message_id"])
                     if evidence["outcome"] == "posted" else evidence["message_id"] is None),
                "reconciliation_invalid")
        # No SQL transaction over the evidence provider; a closed receipt must be returned,
        # not an arbitrary boolean. Correlation and final fencing are rechecked below.
        verified = verifier(dict(evidence))
        require(type(verified) is dict and verified == evidence, "reconciliation_not_verified")
        with self.transaction() as cursor:
            self._policy(cursor, config)
            document, state = self._outbox(cursor, config, delivery_id)
            at = self.now(cursor)
            require(state["status"] in ("uncertain", "accepted")
                    and evidence["delivery_id"] == delivery_id
                    and evidence["attempt_id"] == state["attempt_id"]
                    and evidence["destination_id"] == document["destination_id"]
                    and evidence["card_sha256"] == document["card_sha256"],
                    "reconciliation_correlation_differs")
            require(not (state["status"] == "accepted" and evidence["outcome"] == "not_delivered"),
                    "accepted_cannot_be_retried")
            receipt = {"kind": "operator_reconciliation", "at": stamp(at),
                       "operator_authority": operator_authority, **evidence}
            receipt_id = self._receipt(cursor, config, delivery_id, state["attempt_id"], receipt)
            outcome = evidence["outcome"]
            status = ("retry" if state["attempts"] < config.max_attempts else "exhausted"
                      ) if outcome == "not_delivered" else outcome
            state.update(status=status, http_accepted=state["http_accepted"] or outcome == "accepted",
                         posted=outcome == "posted", retry_at=stamp(at), last_code="operator_reconciled")
            self._save_state(cursor, config, delivery_id, state)
            return {"receipt_id": receipt_id, "state": state}

    @staticmethod
    def unavailable(config):
        return {"watch_id": config.watch_id, "status": "disabled" if not config.enabled else "not_enrolled",
                "admission_enabled": config.enabled, "sender_enabled": config.sender_enabled,
                "destination_available": config.authority is not None and config.endpoint is not None,
                "external_delivery_accepted": False, "human_actions_enabled": False, **SAFETY}

    def status(self, config):
        result = self.unavailable(config)
        if not config.enabled:
            return result
        with self.transaction() as cursor:
            state, at = self._policy(cursor, config), self.now(cursor)
            result["status"] = "ready" if self._active(config, state, at) else "authority_inactive"
            result["enrolled_at"] = state["enrolled_at"] if state else None
            return result

    def _page(self, config, base, key, rows, limit, identifier):
        result = {**base, key: [], "next": None, "truncated": False, **SAFETY}
        for row in rows[:limit]:
            trial = {**result, key: result[key] + [row], "next": row[identifier], "truncated": True}
            if len(canonical(trial)) > config.max_response_bytes:
                break
            result[key].append(row)
        more = len(rows) > len(result[key])
        require(bool(result[key]) or not rows, "response_item_too_large")
        result.update(truncated=more, next=result[key][-1][identifier] if more else None)
        require(len(canonical(result)) <= config.max_response_bytes, "response_too_large")
        return result

    @staticmethod
    def _request(limit, *identifiers):
        require(type(limit) is int and 1 <= limit <= 20
                and all(value is None or is_hash(value) for value in identifiers), "request_invalid")

    @staticmethod
    def _view(document, state):
        return {key: document[key] for key in (
            "delivery_id", "case_id", "watch_id", "material_revision_id", "destination_id",
            "card_sha256", "admitted_at", "deep_link",
        )} | {"delivery": state, "human_state_managed_separately": True}

    def list_outbox(self, config, case_id=None, *, after=None, limit=10):
        self._request(limit, case_id, after)
        with self.transaction() as cursor:
            top, tail = self._limit(limit + 1)
            predicate, args = (" AND case_id=?", (case_id,)) if case_id else ("", ())
            cursor.execute(f"SELECT {top}delivery_id FROM {self.table('Outbox')} "
                           f"WHERE watch_id=? AND delivery_id>?{predicate} ORDER BY delivery_id{tail}",
                           (config.watch_id, after or "", *args))
            rows = [self._view(*self._outbox(cursor, config, row[0])) for row in cursor.fetchall()]
            return self._page(config, {"watch_id": config.watch_id}, "outbox", rows, limit, "delivery_id")

    def read_delivery(self, config, delivery_id, *, after=None, limit=10):
        self._request(limit, delivery_id, after)
        with self.transaction() as cursor:
            document, state = self._outbox(cursor, config, delivery_id)
            top, tail = self._limit(limit + 1)
            cursor.execute(f"SELECT {top}receipt_id,body,body_sha256 FROM {self.table('Receipts')} "
                           f"WHERE watch_id=? AND delivery_id=? AND receipt_id>? ORDER BY receipt_id{tail}",
                           (config.watch_id, delivery_id, after or ""))
            rows = [{"receipt_id": row[0], **self._checked(row[1:])} for row in cursor.fetchall()]
            return self._page(config, {"watch_id": config.watch_id,
                                      "delivery": self._view(document, state)},
                              "receipts", rows, limit, "receipt_id")


class SqlServerWatchNotificationsStore(_NotificationStore):
    sql_server = True


class SQLiteWatchNotificationsStore(_NotificationStore):
    def __init__(self, path, *, clock=None):
        self.path = str(path)
        require(self.path != ":memory:", "persistent_sqlite_required")
        super().__init__(lambda: sqlite3.connect(self.path, timeout=15), clock=clock)

    def bootstrap_schema(self):
        with closing(self.connection_factory()) as connection:
            if connection.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                  "AND name LIKE 'WatchNotification%'").fetchall():
                raise ContractError("watch_notifications_untracked_schema")
            script = (Path(__file__).parent / "migrations" / "001_notifications.sqlite.sql").read_text("utf-8")
            try:
                connection.executescript("BEGIN IMMEDIATE;\n" + script + "\nCOMMIT;")
            except BaseException:
                connection.rollback()
                raise
