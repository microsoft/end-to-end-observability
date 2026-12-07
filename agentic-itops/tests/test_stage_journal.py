"""Offline journal contract tests; SQLite is not live SQL Server deployment proof."""
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentic_itops.application_results import ApplicationResults
from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json
from agentic_itops.consumer.evidence import LocalEvidenceStore
from agentic_itops.consumer.responses import AgentFailure
from agentic_itops.consumer.storage import LocalSQLiteWorkflowStore
from agentic_itops.consumer.storage_contract import EvidenceRef, IntegrityConflict, LostLease, WorkRequest
from agentic_itops.portfolio_schemas import CONTRACT_VERSION, LEGACY_CONTRACT_VERSION
from agentic_itops.review.contracts import OVERLAY
from agentic_itops.review.stage_diagnostics import StageDiagnostics
from agentic_itops.stage_journal import MAX_EVENTS, MAX_STAGES, StageJournal
from deployment.migrate import MIGRATIONS, split_batches


def fixture(path, *, candidate=None, evidence=None, portfolio_hash="a" * 64):
    now = [datetime.now(timezone.utc)]
    store = LocalSQLiteWorkflowStore(lambda: sqlite3.connect(path / "journal.db"), clock=lambda: now[0])
    store.bootstrap_schema()
    evidence = evidence or LocalEvidenceStore(path / "artifacts")
    candidate = candidate or {
        "incident_id": "incident-journal", "incident_fingerprint": "fingerprint-journal", "source": {
            "producer_key": "b" * 64, "run_id": "run-test", "domain": "energy", "surfaces": ["upstream"]},
        **OVERLAY,
    }
    reference = evidence.put(canonical(candidate))
    source = candidate["source"]
    job_id = store.enqueue(WorkRequest("reasoning", reference.sha256, {
        "candidate_evidence": asdict(reference), "incident_id": candidate["incident_id"],
        "producer_key": source["producer_key"], "run_id": source["run_id"], **OVERLAY,
    }))
    lease = store.claim("reasoning", "journal-worker", lease_seconds=600)
    results = ApplicationResults(store)
    results.migrate()
    results.begin(lease, candidate, reference, base_revision=0, portfolio_hash=portfolio_hash)
    journal = StageJournal(store, evidence)
    journal.migrate()
    sink = journal.bind(lease, candidate)
    return SimpleNamespace(**locals())


def identity(**changes):
    return {
        "stage_attempt_id": uuid4().hex, "agent": "industry-signal-pack", "agent_version": "1",
        "contract_sha256": "c" * 64, "input_sha256": "d" * 64,
        "output_contract_version": CONTRACT_VERSION, **changes,
    }


def start(f):
    event = identity()
    f.sink("stage_started", event)
    return event


def provider(f, event):
    invocation = uuid4().hex
    f.sink("invocation_intent", {
        **event, "invocation_id": invocation, "request_sha256": "e" * 64,
        "citation_validation_schema_sha256": "f" * 64})
    f.sink("provider_returned", {
        **event, "invocation_id": invocation, "provider_status": "completed",
        "provider_response_id": "NEVER-REFLECT-THIS", "usage": {"input_tokens": 12, "output_tokens": 24}})
    return invocation


def validated_event(event, invocation):
    output = {"status": "completed", "summary": "VALIDATED-OUTPUT-ONLY", "citations": []}
    return {**event, "invocation_id": invocation, "output": output, "receipt": {
        "invocation_id": invocation, "output_sha256": digest(output),
        "contract_sha256": event["contract_sha256"], "citation_validation_schema_sha256": "f" * 64,
        "agent": {"type": "agent_reference", "name": event["agent"], "version": event["agent_version"]},
    }}


def events(f):
    with f.store._transaction() as cursor:
        return f.journal._events(cursor, f.job_id)


def test_validated_output_survives_later_failure_and_new_reader(tmp_path):
    f = fixture(tmp_path)
    event = start(f)
    invocation = provider(f, event)
    validated = validated_event(event, invocation)
    f.sink("stage_validated", validated)
    failed = identity(agent="triage-dedup")
    f.sink("stage_started", failed)
    f.sink("stage_failed", {**failed, "error": AgentFailure("SECRET rejected value")})
    f.sink.workflow_failed(AgentFailure("SECRET prompt"))
    f.store.fail(f.lease, "AgentFailure", "SECRET exception")
    retained = events(f)
    output_ref = EvidenceRef(**retained[3]["metadata"]["output_reference"])
    assert strict_json(f.evidence.read(output_ref)) == validated["output"]
    assert f.results.get(f.job_id)["result"] is None
    report = StageDiagnostics(StageJournal(f.store, f.evidence)).read(f.job_id, f.candidate["source"])
    assert report["workflow_status"] == "failed"
    assert [row["status"] for row in report["stages"]] == ["validated", "failed"]
    assert report["acceptance_allowed"] is report["automatic_retry_allowed"] is False
    assert report["stages"][0]["output_sha256"] == digest(validated["output"])
    for text in ("SECRET", "NEVER-REFLECT-THIS", "VALIDATED-OUTPUT-ONLY", "output_reference"):
        assert text not in json.dumps(report)
    assert "SECRET" not in json.dumps(retained, default=str)


@pytest.mark.parametrize("statement", [
    "UPDATE consumer_stage_events SET event_kind='stage_failed'",
    "DELETE FROM consumer_stage_events",
    "UPDATE consumer_stage_events SET metadata_json='{}'",
])
def test_direct_sql_cannot_rewrite_or_delete_events(tmp_path, statement):
    f = fixture(tmp_path)
    start(f)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with f.store._transaction() as cursor:
            cursor.execute(statement)
    assert len(events(f)) == 1


@pytest.mark.parametrize("change", ["fence", "owner", "expired", "candidate", "source", "job-source"])
def test_stale_lease_and_candidate_source_substitution_are_fenced(tmp_path, change):
    f = fixture(tmp_path)
    if change in {"fence", "owner"}:
        f.sink.lease = replace(f.lease, **({"fencing_token": 2} if change == "fence" else {"owner": "other"}))
    elif change == "expired":
        f.now[0] += timedelta(hours=1)
    elif change in {"candidate", "source"}:
        candidate = deepcopy(f.candidate)
        if change == "candidate":
            candidate["incident_id"] = "forged"
        else:
            candidate["source"]["run_id"] = "forged"
        f.sink = f.journal.bind(f.lease, candidate)
    else:
        with f.store._transaction() as cursor:
            payload = {**f.lease.payload, "run_id": "foreign"}
            cursor.execute("UPDATE consumer_jobs SET payload_json=? WHERE job_id=?",
                           (canonical(payload).decode(), f.job_id))
    with pytest.raises((LostLease, IntegrityConflict)):
        start(f)
    assert events(f) == []


def test_expiry_during_append_rolls_back(tmp_path, monkeypatch):
    f = fixture(tmp_path)
    original = f.sink._authority
    count = [0]

    def expire(cursor):
        count[0] += 1
        if count[0] == 3:
            f.now[0] += timedelta(hours=1)
        return original(cursor)

    monkeypatch.setattr(f.sink, "_authority", expire)
    with pytest.raises(LostLease):
        start(f)
    assert events(f) == []


@pytest.mark.parametrize("mutation", ["no-start", "duplicate-start", "changed-version", "duplicate-intent",
                                    "no-provider", "wrong-output-hash", "wrong-agent"])
def test_attempt_and_receipt_lineage_fail_closed(tmp_path, mutation):
    f = fixture(tmp_path)
    event = identity()
    if mutation != "no-start":
        f.sink("stage_started", event)
    with pytest.raises((ContractError, IntegrityConflict)):
        if mutation == "no-start":
            provider(f, event)
        elif mutation == "duplicate-start":
            f.sink("stage_started", event)
        elif mutation == "changed-version":
            provider(f, {**event, "agent_version": "2"})
        elif mutation == "duplicate-intent":
            inv = provider(f, event)
            f.sink("invocation_intent", {**event, "invocation_id": inv,
                "request_sha256": "e" * 64, "citation_validation_schema_sha256": "f" * 64})
        elif mutation == "no-provider":
            f.sink("stage_validated", validated_event(event, uuid4().hex))
        else:
            inv = provider(f, event)
            value = validated_event(event, inv)
            if mutation == "wrong-output-hash":
                value["output"]["summary"] = "tampered"
            else:
                value["receipt"]["agent"]["version"] = "999"
            f.sink("stage_validated", value)
    assert not any(row["event_kind"] == "stage_validated" for row in events(f))


def test_completed_stage_and_terminal_workflow_cannot_restart(tmp_path):
    f = fixture(tmp_path)
    event = start(f)
    f.sink("stage_validated", validated_event(event, provider(f, event)))
    with pytest.raises(IntegrityConflict):
        f.sink("stage_failed", {**event, "error": ValueError("private")})
    f.sink.workflow_failed(ValueError("private"))
    with pytest.raises(IntegrityConflict):
        start(f)
    with pytest.raises(IntegrityConflict):
        f.sink.workflow_failed(ValueError("private"))


def test_blob_failure_does_not_create_validated_reference(tmp_path, monkeypatch):
    f = fixture(tmp_path)
    event = start(f)
    inv = provider(f, event)
    monkeypatch.setattr(f.evidence, "read", lambda ref: b"not the durable bytes")
    with pytest.raises(IntegrityConflict):
        f.sink("stage_validated", validated_event(event, inv))
    assert [row["event_kind"] for row in events(f)] == [
        "stage_started", "invocation_intent", "provider_returned"]


def test_error_text_is_never_evaluated_and_unknown_exception_names_are_not_reflected(tmp_path):
    f = fixture(tmp_path)

    class UntrustedExceptionName(Exception):
        def __str__(self):
            raise AssertionError("error text must not be inspected")

    event = start(f)
    f.sink("stage_failed", {**event, "error": UntrustedExceptionName()})
    f.sink.workflow_failed(UntrustedExceptionName())
    rows = events(f)
    assert rows[-1]["metadata"]["failure"] == {
        "exception_class": "unclassified", "boundary": "workflow"}
    assert "UntrustedExceptionName" not in json.dumps(rows, default=str)


def test_failure_retains_exact_invocation_and_explicit_unknown_usage_policy(tmp_path):
    f = fixture(tmp_path)
    event = start(f)
    invocation = uuid4().hex
    f.sink("invocation_intent", {**event, "invocation_id": invocation,
        "request_sha256": "e" * 64, "citation_validation_schema_sha256": "f" * 64})
    f.sink("stage_failed", {**event, "error": TimeoutError("private"),
                           "boundary": "provider", "accounting_status": "unknown_retained"})
    recorded = events(f)[-1]
    assert recorded["invocation_id"] == invocation
    assert recorded["metadata"]["accounting_status"] == "unknown_retained"
    report = StageDiagnostics(f.journal).read(f.job_id, f.candidate["source"])
    assert report["stages"][0]["accounting_status"] == "unknown_retained"
    assert report["unknown_usage_policy"] == "retain_full_reservation"
    assert report["accounting_basis"] == "journal_receipts_not_budget_ledger"


def test_validation_receipt_records_strict_boundaries_after_settlement(tmp_path):
    f = fixture(tmp_path)
    event = start(f)
    f.sink("stage_validated", validated_event(event, provider(f, event)))
    metadata = events(f)[-1]["metadata"]
    assert metadata["validation_boundaries"] == ["agent_output", "trusted_citations", "semantic_output"]
    assert metadata["accounting_status"] == "settled"


def test_lease_expiry_after_blob_durability_cannot_commit_output_reference(tmp_path, monkeypatch):
    f = fixture(tmp_path)
    event = start(f)
    inv = provider(f, event)
    original = f.evidence.put

    def put(content):
        ref = original(content)
        f.now[0] += timedelta(hours=1)
        return ref

    monkeypatch.setattr(f.evidence, "put", put)
    with pytest.raises(LostLease):
        f.sink("stage_validated", validated_event(event, inv))
    assert not any(row["event_kind"] == "stage_validated" for row in events(f))


def test_guard_runs_outside_transactions_and_stops_before_writes(tmp_path):
    f = fixture(tmp_path)

    def guard():
        with f.store._transaction() as cursor:
            cursor.execute("SELECT 1")
        raise LostLease("guard")

    f.sink.guard = guard
    with pytest.raises(LostLease):
        start(f)
    assert events(f) == []


def test_non_model_work_cannot_bind_a_stage_journal(tmp_path):
    f = fixture(tmp_path)
    with pytest.raises(ContractError, match="model workflow lease"):
        f.journal.bind(replace(f.lease, kind="projection"), f.candidate)


def test_journal_identity_is_application_owned_and_matches_v2_result_identity(tmp_path):
    from agentic_itops.result_identity import candidate_identity
    f = fixture(tmp_path)
    event = identity(trusted_identity={"workflow_id": "forged"}, identity_sha256="0" * 64)
    f.sink("stage_started", event)
    f.sink("stage_validated", validated_event(event, provider(f, event)))
    expected = candidate_identity(f.job_id, f.candidate, f.reference)
    for row in events(f):
        metadata = row["metadata"]
        assert metadata["trusted_identity"] == expected
        assert metadata["identity_sha256"] == digest(expected)
        assert metadata["candidate_sha256"] == f.reference.sha256
        assert metadata["contract_version"] == CONTRACT_VERSION
        assert metadata["portfolio_sha256"] == f.portfolio_hash


def test_journal_legacy_contract_is_explicit_and_cannot_change_mid_workflow(tmp_path):
    from agentic_itops.portfolio_schemas import LEGACY_CONTRACT_VERSION
    f = fixture(tmp_path)
    event = identity(output_contract_version=LEGACY_CONTRACT_VERSION)
    f.sink("stage_started", event)
    metadata = events(f)[0]["metadata"]
    assert metadata["contract_version"] == LEGACY_CONTRACT_VERSION
    assert metadata["trusted_identity"]["contract_version"] == LEGACY_CONTRACT_VERSION
    with pytest.raises(IntegrityConflict, match="contract cannot change"):
        start(f)


def test_readonly_schema_preflight_requires_table_and_append_only_triggers(tmp_path):
    f = fixture(tmp_path)
    f.journal.check_schema()
    assert events(f) == []
    with f.store._transaction() as cursor:
        cursor.execute("DROP TRIGGER consumer_stage_events_no_delete")
    with pytest.raises(IntegrityConflict, match="append-only schema"):
        f.journal.check_schema()
    with f.store._transaction() as cursor:
        cursor.execute("DROP TABLE consumer_stage_events")
    with pytest.raises(sqlite3.OperationalError):
        f.journal.check_schema()


def test_journal_bounds_reserve_terminal_failure_and_do_not_truncate(tmp_path, monkeypatch):
    f = fixture(tmp_path)
    import agentic_itops.stage_journal as module
    monkeypatch.setattr(module, "MAX_EVENTS", 5)
    event = start(f)
    inv = provider(f, event)
    f.sink("stage_validated", validated_event(event, inv))
    with pytest.raises(ContractError, match="bound"):
        start(f)
    f.sink.workflow_failed(AgentFailure("bounded"))
    assert len(events(f)) == 5


def test_stage_count_bound_does_not_allow_unbounded_attempts(tmp_path):
    f = fixture(tmp_path)
    for _ in range(MAX_STAGES):
        start(f)
    with pytest.raises(ContractError, match="attempt bound"):
        start(f)


def test_legacy_missing_journal_is_not_success_and_foreign_source_denied(tmp_path):
    f = fixture(tmp_path)
    diagnostics = StageDiagnostics(f.journal)
    value = diagnostics.read(f.job_id, f.candidate["source"])
    assert value["journal_status"] == "unavailable" and value["workflow_status"] == "incomplete"
    assert value["acceptance_allowed"] is False
    with pytest.raises(IntegrityConflict):
        diagnostics.read(f.job_id, {**f.candidate["source"], "domain": "foreign"})
    with pytest.raises(IntegrityConflict):
        diagnostics.read(f.job_id, {**f.candidate["source"], "run_id": "foreign"})
    unstarted = f.store.enqueue(WorkRequest("reasoning", "legacy-unstarted", f.lease.payload))
    assert diagnostics.read(unstarted, f.candidate["source"])["journal_status"] == "unavailable"


@pytest.mark.parametrize("contract_version", [CONTRACT_VERSION, LEGACY_CONTRACT_VERSION])
def test_real_offline_runtime_retains_only_semantically_validated_stages(tmp_path, contract_version):
    from tests.test_portfolio_runtime import setup
    runtime, transport, reference, scope, _ = setup(
        tmp_path, coordinator_stages=3, contract_version=contract_version)
    candidate = strict_json(runtime.evidence.read(reference))
    f = fixture(tmp_path, candidate=candidate, evidence=runtime.evidence, portfolio_hash=runtime.portfolio_hash)
    with pytest.raises(AgentFailure) as error:
        runtime.analyze(f.job_id, reference, producer_key=scope.producer.key, run_id=scope.run_id,
                        analysis_revision=1, evidence_retained_until=datetime.now(timezone.utc) + timedelta(days=1),
                        guard=lambda: None, event_sink=f.sink)
    f.sink.workflow_failed(error.value)
    report = StageDiagnostics(f.journal).read(f.job_id, candidate["source"])
    assert len([row for row in report["stages"] if row["status"] == "validated"]) == 5
    assert report["workflow_status"] == "failed"
    assert next(row for row in report["stages"] if row["agent"] == "ops-orchestrator")["status"] == "failed"
    assert len(transport.calls) == 9
    assert f.results.get(f.job_id)["result"] is None
    assert all(stage["contract_version"] == contract_version for stage in report["stages"])


def test_missing_journal_table_stops_before_provider_reservation_or_request(tmp_path):
    from tests.test_portfolio_runtime import setup
    runtime, transport, reference, scope, _ = setup(tmp_path)
    candidate = strict_json(runtime.evidence.read(reference))
    f = fixture(tmp_path, candidate=candidate, evidence=runtime.evidence, portfolio_hash=runtime.portfolio_hash)
    with f.store._transaction() as cursor:
        cursor.execute("DROP TABLE consumer_stage_events")
    with pytest.raises(sqlite3.OperationalError):
        runtime.analyze(f.job_id, reference, producer_key=scope.producer.key, run_id=scope.run_id,
                        analysis_revision=1, evidence_retained_until=datetime.now(timezone.utc) + timedelta(days=1),
                        guard=lambda: None, event_sink=f.sink)
    assert transport.calls == []
    with runtime.ledger.factory() as connection:
        assert connection.execute("SELECT COUNT(*) FROM itops_runtime_call").fetchone()[0] == 0


def test_sql_migration_and_local_schema_events_limits_and_grants_are_consistent(tmp_path):
    root = Path(__file__).resolve().parents[1]
    migration = next(item for item in MIGRATIONS if item.name == "application-stage/001")
    sql = (root / migration.path).read_text()
    assert len(split_batches(sql)) == 2
    assert migration.sentinel == "dbo.consumer_stage_events"
    assert f"BETWEEN 1 AND {MAX_EVENTS}" in sql
    assert "AFTER UPDATE, DELETE" in sql and "THROW" in sql
    grants = json.loads((root / "deployment" / "sql-grants.json").read_text())
    assert grants["worker"][migration.sentinel] == ["SELECT", "INSERT"]
    assert grants["review"][migration.sentinel] == ["SELECT"]
    assert all(migration.sentinel not in grants[role] for role in ("tools", "publisher"))
    f = fixture(tmp_path)
    with f.store._transaction() as cursor:
        columns = {row[1] for row in cursor.execute("PRAGMA table_info(consumer_stage_events)").fetchall()}
    for column in columns:
        assert column in sql
    f.journal.migrate()
    f.store.sql_server = True
    with pytest.raises(ContractError, match="deployment.migrate"):
        f.journal.migrate()
