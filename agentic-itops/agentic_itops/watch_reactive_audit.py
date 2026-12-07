"""Bounded native SQL evidence export. No admission, repair, or budget writes."""
from base64 import b64encode
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from uuid import UUID

from .consumer.contracts import ContractError, canonical, digest, strict_json
from .consumer.storage_contract import IntegrityConflict

CHUNK_BYTES = 32768
MAX_EXPORT_BYTES = 16 * 1024 * 1024
MAX_ROWS = 10000


def require(condition, message):
    if not condition:
        raise IntegrityConflict("watch_reactive_audit_" + message)


def checked_document(row, field="body", expected=None):
    text = row[field]
    require(type(text) is str and len(text.encode("utf-8")) <= 4_000_000, "document_bound")
    value = strict_json(text)
    require(type(value) is dict, "document_shape")
    if expected is not None:
        require(digest(value) == expected, "document_hash")
    return value


def sql_time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class SqlReactiveAudit:
    def __init__(self, connections, client_id, database):
        self.connections, self.client_id, self.database = connections, client_id, database

    def _rows(self, cursor, sql, parameters=(), *, maximum=MAX_ROWS):
        cursor.execute(sql, parameters)
        names = [column[0] for column in cursor.description]
        rows, size = [], 0
        while (values := cursor.fetchone()) is not None:
            require(len(rows) < maximum, "row_bound_exceeded")
            row = dict(zip(names, values))
            size += len(canonical(row))
            require(size <= MAX_EXPORT_BYTES, "export_bound_exceeded")
            rows.append(row)
        return rows

    def _one(self, cursor, sql, parameters):
        rows = self._rows(cursor, sql, parameters, maximum=1)
        require(len(rows) == 1, "missing_original")
        return rows[0]

    def _lineage(self, cursor, watch, investigation):
        claim = self._one(cursor, """
SELECT investigation_id,watch_id,case_id,activation_id,created_at,lease_until,state,
 CASE WHEN DATALENGTH(body)<=8000000 THEN body END AS body,body_sha256,
 CASE WHEN DATALENGTH(candidate_body)<=1800000 THEN candidate_body END AS candidate_body
FROM dbo.WatchReactiveInvestigations WHERE watch_id=? AND investigation_id=?""", (watch, investigation))
        pins = checked_document(claim, expected=claim["body_sha256"])
        require(all(pins[key] == claim[key] for key in
                    ("investigation_id", "watch_id", "case_id", "activation_id", "created_at", "lease_until", "state")),
                "claim_columns_differ")
        candidate = checked_document(claim, "candidate_body", pins["candidate_sha256"])
        require(len(claim["candidate_body"].encode("utf-8")) <= 900000, "candidate_bound")
        snapshot = self._one(cursor, """
SELECT snapshot_id,watch_id,run_key,CASE WHEN DATALENGTH(body)<=8000000 THEN body END AS body
FROM dbo.WatchAnalysisSnapshots WHERE watch_id=? AND snapshot_id=?""", (watch, pins["snapshot_id"]))
        numerical = self._one(cursor, """
SELECT revision_id,watch_id,run_key,sequence,snapshot_id,
 CASE WHEN DATALENGTH(body)<=8000000 THEN body END AS body
FROM dbo.WatchAnalysisRevisions WHERE watch_id=? AND revision_id=? AND snapshot_id=?""",
                              (watch, pins["revision_id"], pins["snapshot_id"]))
        material = self._one(cursor, """
SELECT revision_id,watch_id,case_id,CASE WHEN DATALENGTH(body)<=8000000 THEN body END AS body,body_sha256
FROM dbo.WatchOutputRevisions WHERE watch_id=? AND case_id=? AND revision_id=?""",
                             (watch, pins["case_id"], pins["case_revision_id"]))
        source = checked_document(snapshot, expected=pins["snapshot_id"])
        revision = checked_document(numerical)
        revision_hash = revision["artifact_sha256"]
        require(digest({key: value for key, value in revision.items() if key != "artifact_sha256"}) == revision_hash,
                "revision_hash")
        case = checked_document(material, expected=material["body_sha256"])
        require(source["watch_id"] == watch and source["run_id"] == pins["run_id"]
                and source["evidence_sha256"] == pins["evidence_sha256"]
                and revision["watch_id"] == watch and revision["revision_id"] == pins["revision_id"]
                and revision["snapshot_id"] == pins["snapshot_id"]
                and case["case_id"] == pins["case_id"] and case["revision_id"] == pins["case_revision_id"]
                and case["meaning_sha256"] == pins["meaning_sha256"], "original_lineage")
        require(all(candidate["watch_provenance"][key] == pins[key] for key in
                    ("watch_id", "case_id", "case_revision_id", "snapshot_id", "revision_id", "meaning_sha256"))
                and candidate["source"]["run_id"] == pins["run_id"], "candidate_lineage")
        return {"investigation": claim, "snapshot": snapshot, "analysis_revision": numerical,
                "material_revision": material}

    def _ledger(self, cursor, scope, month):
        period = self._one(cursor, """
SELECT scope_key,month_key,limit_nanos,accounted_nanos FROM dbo.itops_runtime_month
WHERE scope_key=? AND month_key=?""", (scope, month))
        calls = self._rows(cursor, """
SELECT TOP (10001) invocation_id,workflow_id,scope_key,month_key,agent_name,agent_version,
 request_hash,state,reserved_tokens,reserved_nanos,input_tokens,output_tokens,charged_nanos
FROM dbo.itops_runtime_call WHERE scope_key=? AND month_key=? ORDER BY invocation_id""", (scope, month))
        totals = self._one(cursor, """
SELECT COUNT_BIG(*) AS call_count,COALESCE(SUM(charged_nanos),0) AS charged_nanos
FROM dbo.itops_runtime_call WHERE scope_key=? AND month_key=?""", (scope, month))
        require(len(calls) == totals["call_count"]
                and sum(row["charged_nanos"] for row in calls) == totals["charged_nanos"] == period["accounted_nanos"],
                "incomplete_ledger")
        require(all(row["state"] in ("reserved", "settled", "unknown", "overrun")
                    and type(row["charged_nanos"]) is int and row["charged_nanos"] >= 0
                    and type(row["reserved_nanos"]) is int and row["reserved_nanos"] >= 0
                    and (row["state"] not in ("reserved", "unknown")
                         or row["charged_nanos"] == row["reserved_nanos"]) for row in calls),
                "invalid_reservation")
        workflows = self._rows(cursor, """
SELECT TOP (10001) w.workflow_id,w.policy_hash,w.scope_key,w.deadline_at,w.api_calls,
 w.tool_calls,w.tokens_accounted,w.stop_reason
FROM dbo.itops_runtime_workflow w WHERE w.scope_key=?
ORDER BY w.workflow_id""", (scope,))
        require({row["workflow_id"] for row in calls} <= {row["workflow_id"] for row in workflows},
                "missing_workflow")
        scope_calls = self._rows(cursor, """
SELECT TOP (10001) invocation_id,workflow_id,scope_key,month_key,agent_name,agent_version,
 request_hash,state,reserved_tokens,reserved_nanos,input_tokens,output_tokens,charged_nanos
FROM dbo.itops_runtime_call WHERE scope_key=? ORDER BY invocation_id""", (scope,))
        dispatches = self._rows(cursor, """
SELECT TOP (10001) t.workflow_id,t.tool_name,COUNT_BIG(*) AS dispatch_count
FROM dbo.itops_runtime_tool t JOIN dbo.itops_runtime_workflow w ON w.workflow_id=t.workflow_id
WHERE w.scope_key=? GROUP BY t.workflow_id,t.tool_name ORDER BY t.workflow_id,t.tool_name""", (scope,))
        by_workflow = Counter(row["workflow_id"] for row in scope_calls)
        tools_by_workflow = Counter()
        for row in dispatches:
            require(type(row["dispatch_count"]) is int and row["dispatch_count"] > 0,
                    "invalid_tool_inventory")
            tools_by_workflow[row["workflow_id"]] += row["dispatch_count"]
        require(all(by_workflow[row["workflow_id"]] == row["api_calls"]
                    and tools_by_workflow[row["workflow_id"]] == row["tool_calls"] for row in workflows)
                and set(by_workflow) <= {row["workflow_id"] for row in workflows},
                "incomplete_scope_dispatch_inventory")
        return {"month": period, "runtime_calls": calls, "runtime_workflows": workflows,
                "scope_runtime_calls": scope_calls, "runtime_tool_dispatches": dispatches,
                "scope_dispatch_inventory_sha256": digest([scope_calls, dispatches]),
                "workflow_inventory_scope": "all_project_history_including_zero_call_workflows;no_month_column",
                "counts": {**totals, "workflow_count": len(workflows)},
                "call_inventory_sha256": digest(calls), "workflow_inventory_sha256": digest(workflows)}

    def _decisions(self, cursor, watch):
        policies = self._rows(cursor, """SELECT watch_id,
 CASE WHEN DATALENGTH(body)<=8000000 THEN body END AS body FROM dbo.WatchReactivePolicies WHERE watch_id=?""",
                              (watch,), maximum=1)
        decisions = self._rows(cursor, """
SELECT TOP (10001) decision_id,watch_id,case_id,
 CASE WHEN DATALENGTH(body)<=8000000 THEN body END AS body,body_sha256
FROM dbo.WatchReactiveDecisions WHERE watch_id=? ORDER BY decision_id""", (watch,))
        investigations = self._rows(cursor, """
SELECT TOP (10001) investigation_id,watch_id,case_id,activation_id,state,
 CASE WHEN DATALENGTH(body)<=8000000 THEN body END AS body,body_sha256
FROM dbo.WatchReactiveInvestigations WHERE watch_id=? ORDER BY investigation_id""", (watch,))
        calls = self._rows(cursor, """
SELECT TOP (10001) c.call_id,c.investigation_id,
 CASE WHEN DATALENGTH(c.body)<=8000000 THEN c.body END AS body,c.body_sha256
FROM dbo.WatchReactiveCalls c JOIN dbo.WatchReactiveInvestigations i ON i.investigation_id=c.investigation_id
WHERE i.watch_id=? ORDER BY c.call_id""", (watch,))
        for row in policies:
            checked_document(row)
        for row in decisions + investigations + calls:
            value = checked_document(row, expected=row["body_sha256"])
            keys = ("call_id",) if "call_id" in row else (
                ("decision_id", "watch_id", "case_id") if "decision_id" in row
                else ("investigation_id", "watch_id", "case_id", "activation_id", "state"))
            require(all(value[key] == row[key] for key in keys), "inventory_columns_differ")
        counts = Counter(call["investigation_id"] for call in calls)
        for row in investigations:
            claim = checked_document(row)
            require(counts[row["investigation_id"]] == claim["call_count"],
                    "incomplete_reactive_calls")
        return {"policies": policies, "decisions": decisions, "investigations": investigations,
                "reactive_calls": calls,
                "counts": {"policies": len(policies), "decisions": len(decisions),
                           "investigations": len(investigations), "reactive_calls": len(calls)}}

    def read(self, operation, body, policy):
        require(body["watch_id"] in policy.document["watch_ids"], "scope_not_authorized")
        with closing(self.connections()) as connection:
            try:
                with closing(connection.cursor()) as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                    cursor.execute("SET LOCK_TIMEOUT 5000")
                    cursor.execute("SELECT SYSUTCDATETIME(),DB_NAME(),SUSER_SID()")
                    now, database, sid = cursor.fetchone()
                    require(database == self.database and bytes(sid) == UUID(self.client_id).bytes_le, "sql_identity")
                    now = sql_time(now)
                    require(policy.not_before <= now < policy.expires_at, "sql_authority_expired")
                    watch = body["watch_id"]
                    if operation == "lineage":
                        data = self._lineage(cursor, watch, body["investigation_id"])
                    elif operation == "ledger":
                        data = self._ledger(cursor, policy.project_scope, policy.month)
                    elif operation == "decisions":
                        data = self._decisions(cursor, watch)
                    else:
                        raise ContractError("invalid_watch_reactive_audit_operation")
                    cursor.execute("SELECT SYSUTCDATETIME()")
                    now = sql_time(cursor.fetchone()[0])
                    require(policy.not_before <= now < policy.expires_at, "sql_authority_expired")
                    result = {"kind": operation, "watch_id": watch, "audit_policy_sha256": policy.sha256,
                              "sql_identity": {"database": database, "client_id": self.client_id},
                              "native": data}
            finally:
                connection.rollback()
        encoded = canonical(result)
        require(len(encoded) <= MAX_EXPORT_BYTES, "export_bound_exceeded")
        fingerprint = sha256(encoded).hexdigest()
        expected = body.get("content_sha256")
        require(expected is None or expected == fingerprint, "export_changed_restart_capture")
        offset = body.get("offset", 0)
        require(offset < len(encoded), "offset_outside_export")
        chunk = encoded[offset:offset + CHUNK_BYTES]
        end = offset + len(chunk)
        return {"content_sha256": fingerprint, "total_bytes": len(encoded), "offset": offset,
                "next_offset": end if end < len(encoded) else None,
                "chunk_base64": b64encode(chunk).decode("ascii"),
                "chunk_sha256": sha256(chunk).hexdigest(), "chunk_bytes": len(chunk),
                "sql_server_time": now.isoformat(), "encoding": "canonical-json-utf8-base64"}
