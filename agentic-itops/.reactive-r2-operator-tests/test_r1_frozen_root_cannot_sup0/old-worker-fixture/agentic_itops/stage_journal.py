"""Append-only, lease-fenced evidence of stage attempts, never a replay cache.

The bound callable is an internal AgentEngine event sink. ``stage_validated`` is
emitted only AFTER schema, citation and semantic validation by that engine.
Rejected values and exception messages are never journaled. Blob writes and
read-after-write checks finish before opening the short SQL append transaction.
"""
from dataclasses import asdict
from pathlib import Path
import re

from .consumer.contracts import ContractError, canonical, digest, strict_json
from .consumer.evidence import validate_reference
from .consumer.storage_contract import EvidenceRef, IntegrityConflict, WorkLease


MAX_EVENTS = 512
MAX_STAGES = 32
MAX_OUTPUT_BYTES = 500_000
EVENTS = frozenset({
    "stage_started", "invocation_intent", "provider_returned", "stage_validated",
    "stage_failed", "workflow_failed",
})
ERROR_CLASSES = frozenset({
    "AgentFailure", "ValidationError", "PortfolioError", "ContractError", "BudgetExceeded",
    "IntegrityConflict", "LostLease", "TimeoutError", "ConnectionError", "RateLimitError",
})
BOUNDARIES = frozenset({
    "workflow", "agent_execution", "agent_output", "trusted_citations",
    "function_arguments", "function_output", "semantic_output", "persistence", "provider",
})
ACCOUNTING_STATUSES = frozenset({"not_observed", "not_reserved", "settled", "unknown_retained"})
IDENTITY_KEYS = (
    "stage_attempt_id", "agent", "agent_version", "contract_sha256",
    "input_sha256", "output_contract_version",
)
BINDING_KEYS = (
    "contract_version", "trusted_identity", "identity_sha256", "candidate_sha256", "portfolio_sha256",
)


def _hex(value, length=64):
    if type(value) is not str or re.fullmatch(r"[a-f0-9]{" + str(length) + "}", value) is None:
        raise ContractError("journal identity requires an exact digest")
    return value


def _failure(error, boundary):
    if not isinstance(error, Exception) or boundary not in BOUNDARIES:
        raise ContractError("journal failure requires an exception and known boundary")
    name = type(error).__name__
    return {"exception_class": name if name in ERROR_CLASSES else "unclassified",
            "boundary": boundary}


class StageJournal:
    def __init__(self, workflow_store, evidence_store):
        self.store, self.evidence = workflow_store, evidence_store
        self.table = workflow_store._table("stage_events")

    def migrate(self):
        """Local fixture bootstrap only; production uses deployment.migrate."""
        if self.store.sql_server:
            raise ContractError("production stage schema requires deployment.migrate")
        script = Path(__file__).with_name("consumer").joinpath(
            "runtime_sql", "stage-journal.local-test.sql").read_text(encoding="utf-8")
        with self.store._transaction() as cursor:
            for statement in script.split("-- batch"):
                if statement.strip():
                    cursor.execute(statement)

    def bind(self, lease, candidate, *, guard=None):
        return BoundStageJournal(self, lease, candidate, guard)

    def check_schema(self):
        """Read-only startup preflight; missing schema/immutability blocks inference."""
        with self.store._transaction() as cursor:
            cursor.execute(
                f"SELECT workflow_id,sequence,stage_attempt_id,event_kind,invocation_id,"
                f"fencing_token,metadata_json,created_at FROM {self.table} WHERE 1=0")
            if self.store.sql_server:
                row = self.store._one(cursor,
                    "SELECT COUNT(*) AS total FROM sys.triggers WHERE is_disabled=0 "
                    "AND is_instead_of_trigger=0 AND parent_id=OBJECT_ID(N'dbo.consumer_stage_events') "
                    "AND name='consumer_stage_events_immutable'")
                expected = 1
            else:
                row = self.store._one(cursor,
                    "SELECT COUNT(*) AS total FROM sqlite_master WHERE type='trigger' "
                    "AND tbl_name='consumer_stage_events' AND name IN "
                    "('consumer_stage_events_no_update','consumer_stage_events_no_delete')")
                expected = 2
            if row["total"] != expected:
                raise IntegrityConflict("stage journal append-only schema is absent or disabled")

    def _events(self, cursor, workflow_id):
        top = f"TOP ({MAX_EVENTS + 1}) " if self.store.sql_server else ""
        tail = "" if self.store.sql_server else f" LIMIT {MAX_EVENTS + 1}"
        cursor.execute(
            f"SELECT {top}sequence,event_kind,stage_attempt_id,invocation_id,metadata_json,created_at "
            f"FROM {self.table} WHERE workflow_id=? ORDER BY sequence{tail}", (workflow_id,))
        rows = [dict(zip((column[0] for column in cursor.description), row)) for row in cursor.fetchall()]
        if len(rows) > MAX_EVENTS:
            raise IntegrityConflict("stage journal exceeds its explicit bound")
        for row in rows:
            row["metadata"] = strict_json(row.pop("metadata_json"))
        return rows


class BoundStageJournal:
    def __init__(self, journal, lease, candidate, guard):
        if not isinstance(lease, WorkLease) or lease.kind not in {"reasoning", "postmortem", "hygiene"}:
            raise ContractError("stage journal requires a model workflow lease")
        self.journal, self.lease, self.guard = journal, lease, guard
        self.candidate = strict_json(canonical(candidate))
        self.candidate_sha256 = digest(self.candidate)
        if (self.candidate.get("IsSynthetic") is not True
                or self.candidate.get("OperationalUse") != "prohibited"
                or self.candidate.get("execution_allowed") is not False):
            raise ContractError("stage journal requires the non-operational candidate")

    def _authority(self, cursor):
        store = self.journal.store
        job = store._verify_lease(cursor, self.lease)
        row = store._one(cursor, f"SELECT * FROM {store._table('application_runs')}{store._locked()} "
                         "WHERE workflow_id=?", (self.lease.job_id,))
        source = self.candidate["source"]
        if (row is None or row["fencing_token"] != self.lease.fencing_token
                or row["job_kind"] != self.lease.kind or row["result_json"] is not None
                or row["incident_id"] != self.candidate["incident_id"]
                or row["producer_key"] != source["producer_key"] or row["run_id"] != source["run_id"]
                or strict_json(row["candidate_json"])["sha256"] != self.candidate_sha256):
            raise IntegrityConflict("stage journal differs from authoritative application attempt")
        payload = strict_json(job["payload_json"])
        pair = store._payload_scope(payload)
        if pair is not None and pair != (source["producer_key"], source["run_id"]):
            raise IntegrityConflict("stage journal differs from authoritative job source")
        reference = payload.get("candidate_evidence")
        if reference is not None and reference != strict_json(row["candidate_json"]):
            raise IntegrityConflict("stage journal differs from authoritative job candidate")
        return row

    def _binding(self, row, contract_version):
        from .result_identity import candidate_identity
        reference = EvidenceRef(**strict_json(row["candidate_json"]))
        validate_reference(reference)
        identity = candidate_identity(self.lease.job_id, self.candidate, reference)
        # Legacy model contracts remain unchanged; this is journal-owned provenance.
        identity["contract_version"] = contract_version
        return {
            "contract_version": contract_version, "trusted_identity": identity,
            "identity_sha256": digest(identity), "candidate_sha256": self.candidate_sha256,
            "portfolio_sha256": _hex(row["portfolio_hash"]),
        }

    @staticmethod
    def _identity(event):
        from .runtime import AGENTS
        from .portfolio_schemas import CONTRACT_VERSIONS
        identity = {key: event.get(key) for key in IDENTITY_KEYS}
        _hex(identity["stage_attempt_id"], 32)
        for key in ("contract_sha256", "input_sha256"):
            _hex(identity[key])
        if (identity["agent"] not in AGENTS
                or type(identity["agent_version"]) is not str
                or re.fullmatch(r"[1-9][0-9]{0,127}", identity["agent_version"]) is None
                or identity["output_contract_version"] not in CONTRACT_VERSIONS):
            raise ContractError("stage journal requires a known version-bound agent")
        return identity

    def __call__(self, kind, event):
        if kind not in EVENTS - {"workflow_failed"} or type(event) is not dict:
            raise ContractError("unknown stage journal event")
        identity = self._identity(event)
        invocation = event.get("invocation_id")
        if kind in {"invocation_intent", "provider_returned", "stage_validated"}:
            _hex(invocation, 32)
        elif kind == "stage_failed" and invocation is not None:
            _hex(invocation, 32)
        else:
            invocation = None
        metadata = dict(identity)
        output_bytes = None
        if kind == "invocation_intent":
            metadata.update(accounting_status="not_observed", unknown_usage_policy="retain_full_reservation")
            for key in ("request_sha256", "citation_validation_schema_sha256"):
                metadata[key] = _hex(event.get(key))
        elif kind == "provider_returned":
            from .consumer.responses import PROVIDER_STATUSES
            status = event.get("provider_status")
            metadata["provider_status"] = status if status in PROVIDER_STATUSES else "unclassified"
            usage = event.get("usage")
            if (type(usage) is not dict or set(usage) != {"input_tokens", "output_tokens"}
                    or any(type(n) is not int or not 0 <= n <= 10**9 for n in usage.values())):
                raise ContractError("stage journal requires bounded provider accounting")
            metadata["usage"] = dict(usage)
            metadata["accounting_status"] = "settled"
        elif kind == "stage_failed":
            metadata["failure"] = _failure(event.get("error"), event.get("boundary", "agent_execution"))
            accounting = event.get("accounting_status")
            if accounting is not None and accounting not in ACCOUNTING_STATUSES:
                raise ContractError("stage failure requires known accounting metadata")
            if accounting is not None:
                metadata["accounting_status"] = accounting
            metadata["unknown_usage_policy"] = "retain_full_reservation"
        elif kind == "stage_validated":
            output = event.get("output")
            if type(output) is not dict:
                raise ContractError("validated stage output must be an object")
            output_bytes = canonical(output)
            if len(output_bytes) > MAX_OUTPUT_BYTES:
                raise ContractError("validated stage output exceeds journal bound")
            receipt = event.get("receipt")
            if (type(receipt) is not dict or receipt.get("output_sha256") != digest(output)
                    or receipt.get("invocation_id") != invocation
                    or receipt.get("contract_sha256") != identity["contract_sha256"]
                    or receipt.get("agent") != {"type": "agent_reference", "name": identity["agent"],
                                                "version": identity["agent_version"]}):
                raise IntegrityConflict("validated stage receipt differs from output or invocation")
            metadata["output_sha256"] = digest(output)
            metadata["validation_boundaries"] = ["agent_output", "trusted_citations", "semantic_output"]
            metadata["accounting_status"] = "settled"
            metadata["citation_validation_schema_sha256"] = _hex(
                receipt.get("citation_validation_schema_sha256"))
            metadata["analytical_status"] = (
                output.get("status") if output.get("status") in {"completed", "insufficient_evidence"}
                else "incomplete")
        self._append(kind, identity["stage_attempt_id"], invocation, metadata, output_bytes)

    def workflow_failed(self, error, *, boundary="workflow"):
        self._append("workflow_failed", "0" * 32, None, {"failure": _failure(error, boundary)})

    def _check_progress(self, rows, kind, attempt, invocation, metadata):
        if any(row["event_kind"] == "workflow_failed" for row in rows):
            raise IntegrityConflict("terminal workflow failure cannot be rewritten or resumed")
        limit = MAX_EVENTS if kind == "workflow_failed" else MAX_EVENTS - 1
        if len(rows) >= limit:
            raise ContractError("stage journal event bound exhausted")
        if kind == "workflow_failed":
            return
        stages = [row for row in rows if row["stage_attempt_id"] == attempt]
        if kind == "stage_started":
            if stages:
                raise IntegrityConflict("stage attempt cannot be restarted")
            if any(row["metadata"]["contract_version"] != metadata["contract_version"]
                   for row in rows if row["event_kind"] == "stage_started"):
                raise IntegrityConflict("workflow stage output contract cannot change")
            if sum(row["event_kind"] == "stage_started" for row in rows) >= MAX_STAGES:
                raise ContractError("stage journal attempt bound exhausted")
            return
        if not stages or stages[0]["event_kind"] != "stage_started":
            raise IntegrityConflict("stage event requires durable start")
        if any(stages[0]["metadata"][key] != metadata[key] for key in IDENTITY_KEYS + BINDING_KEYS):
            raise IntegrityConflict("stage identity is immutable")
        if any(row["event_kind"] in {"stage_validated", "stage_failed"} for row in stages):
            raise IntegrityConflict("completed stage attempt is immutable")
        invocations = [row for row in stages if row["invocation_id"] == invocation]
        if kind == "invocation_intent":
            if any(row["invocation_id"] == invocation for row in rows):
                raise IntegrityConflict("invocation identity cannot be replayed")
        elif kind in {"provider_returned", "stage_validated"}:
            expected = ["invocation_intent"] if kind == "provider_returned" else [
                "invocation_intent", "provider_returned"]
            if [row["event_kind"] for row in invocations] != expected:
                raise IntegrityConflict("stage event requires its ordered invocation receipts")
            if (kind == "stage_validated"
                    and (invocations[-1]["metadata"]["provider_status"] != "completed"
                         or invocations[0]["metadata"]["citation_validation_schema_sha256"]
                         != metadata["citation_validation_schema_sha256"])):
                raise IntegrityConflict("validated output differs from completed invocation")
        elif kind == "stage_failed" and invocation is not None:
            if not any(row["event_kind"] == "invocation_intent" for row in invocations):
                raise IntegrityConflict("stage failure invocation differs from durable intent")

    def _append(self, kind, attempt, invocation, metadata, output_bytes=None):
        store = self.journal.store
        if self.guard is not None:
            self.guard()
        # Preflight authority/state before creating an otherwise orphaned Blob.
        with store._transaction() as cursor:
            row = self._authority(cursor)
            rows = self.journal._events(cursor, self.lease.job_id)
            if kind == "stage_failed":
                if invocation is None:
                    invocation = next((event["invocation_id"] for event in reversed(rows)
                                       if event["stage_attempt_id"] == attempt
                                       and event["event_kind"] == "invocation_intent"), None)
                if "accounting_status" not in metadata:
                    returned = any(event["stage_attempt_id"] == attempt
                                   and event["invocation_id"] == invocation
                                   and event["event_kind"] == "provider_returned" for event in rows)
                    metadata["accounting_status"] = (
                        "settled" if returned else "not_reserved" if invocation is None else "not_observed")
            contract_version = metadata.get("output_contract_version")
            if kind == "workflow_failed":
                contract_version = next((row["metadata"]["contract_version"]
                                         for row in rows if row["event_kind"] == "stage_started"), None)
            metadata.update(self._binding(row, contract_version))
            self._check_progress(rows, kind, attempt, invocation, metadata)
        if output_bytes is not None:
            reference = self.journal.evidence.put(output_bytes)
            validate_reference(reference)
            if (reference.sha256 != metadata["output_sha256"] or reference.byte_length != len(output_bytes)
                    or self.journal.evidence.read(reference) != output_bytes):
                raise IntegrityConflict("validated stage output durability verification failed")
            metadata["output_reference"] = asdict(reference)
        encoded = canonical(metadata).decode("utf-8")
        if len(encoded.encode("utf-16-le")) > 16000:
            raise ContractError("stage journal metadata exceeds bound")
        if self.guard is not None:
            self.guard()
        with store._transaction() as cursor:
            store._insert_lock(cursor)
            row = self._authority(cursor)
            binding = self._binding(row, contract_version)
            if any(metadata[key] != binding[key] for key in BINDING_KEYS):
                raise IntegrityConflict("stage journal authoritative identity changed")
            rows = self.journal._events(cursor, self.lease.job_id)
            self._check_progress(rows, kind, attempt, invocation, metadata)
            cursor.execute(
                f"INSERT INTO {self.journal.table} (workflow_id,sequence,stage_attempt_id,event_kind,"
                "invocation_id,fencing_token,metadata_json,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (self.lease.job_id, len(rows) + 1, attempt, kind, invocation, row["fencing_token"],
                 encoded, store._time(store._now(cursor))))
            self._authority(cursor)
