from base64 import b64decode
from copy import deepcopy
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import azure.functions as func
import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json
from agentic_itops.consumer.storage_contract import IntegrityConflict
from agentic_itops.review.contracts import ReviewError
from agentic_itops.service_watch_reactive_audit import (
    AuditPolicy, VERSION, WorkerReactiveAudit, create_worker_reactive_audit, validate_request,
)
from agentic_itops.watch_reactive_audit import CHUNK_BYTES, SqlReactiveAudit
from agentic_itops.watch_scopes import PUMP, COMPRESSOR
from tests.test_watch_analysis_gateway import BUILD, OID, OTHER
from tests.test_watch_reactive_backend import reactive, case_pipeline, collector_setup
from tests.test_watch_reactive_gateway import worker_host
from tests.test_watch_reactive_gateway import portal

NOW = datetime(2026, 9, 22, 17, tzinfo=timezone.utc)
PROJECT = "https://example.services.ai.azure.com/api/projects/test"
ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def database(path):
    with closing(sqlite3.connect(path)) as db:
        with db:
            yield db


def environment():
    policy = {"schema_version": VERSION, "audit_id": digest("audit"), "caller_object_ids": [OID],
              "watch_ids": [PUMP], "not_before": (NOW - timedelta(minutes=1)).isoformat(),
              "expires_at": (NOW + timedelta(minutes=30)).isoformat(),
              "build_sha256": BUILD["content_sha256"], "project_scope": digest(PROJECT), "month": "2026-09"}
    return {"ITOPS_WATCH_REACTIVE_AUDIT_ENABLED": "true", "ITOPS_PROJECT_ENDPOINT": PROJECT,
            "ITOPS_WATCH_REACTIVE_AUDIT_CONFIG_JSON": canonical(policy).decode()}


class Cursor:
    def __init__(self, connection, statements):
        self.cursor, self.statements = connection.cursor(), statements

    def execute(self, sql, parameters=()):
        self.statements.append((sql, parameters))
        if sql.startswith("SET "):
            assert sql in ("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE", "SET LOCK_TIMEOUT 5000")
            return self
        assert sql.lstrip().startswith("SELECT")
        sql = re.sub(r"TOP \(10001\)", "", sql).replace("dbo.", "").replace("COUNT_BIG", "COUNT")
        self.cursor.execute(sql, parameters)
        return self

    @property
    def description(self):
        return self.cursor.description

    def fetchone(self):
        return self.cursor.fetchone()

    def close(self):
        self.cursor.close()


class Connection:
    def __init__(self, path, statements, *, sid=OID, clock=NOW):
        self.connection = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
        self.connection.execute("PRAGMA query_only=ON")
        self.connection.create_function("SYSUTCDATETIME", 0, lambda: clock.isoformat())
        self.connection.create_function("DB_NAME", 0, lambda: "itops")
        self.connection.create_function("SUSER_SID", 0, lambda: UUID(sid).bytes_le)
        self.connection.create_function("DATALENGTH", 1, lambda value: len(value.encode("utf-16-le")))
        self.statements = statements
        self.rolled_back = False

    def cursor(self):
        return Cursor(self.connection, self.statements)

    def rollback(self):
        self.rolled_back = True
        self.connection.rollback()

    def close(self):
        assert self.rolled_back
        self.connection.close()


@pytest.fixture
def native(reactive):
    claim = reactive.store.claim(reactive.config)
    path = reactive.store.path
    with database(path) as db:
        db.executescript((ROOT / "agentic_itops" / "consumer" / "runtime_sql" / "budget.local-test.sql").read_text())
        scope = digest(PROJECT)
        db.execute("INSERT INTO itops_runtime_month VALUES (?,?,?,?)", (scope, "2026-09", 9900000000, 470))
        for index, (state, reserved, charged) in enumerate(
                (("reserved", 100, 100), ("settled", 200, 120), ("unknown", 100, 100), ("overrun", 100, 150))):
            workflow = digest(["workflow", index])
            db.execute("INSERT INTO itops_runtime_workflow VALUES (?,?,?,?,?,?,?,?)",
                       (workflow, digest("policy"), scope, NOW.isoformat(), 1, 0, 100, None))
            db.execute("INSERT INTO itops_runtime_call VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (digest(["call", index]), workflow, scope, "2026-09", "agent", "5", digest("request"),
                        state, 100, reserved, 10 if state == "settled" else None,
                        20 if state == "settled" else None, charged))
        db.execute("INSERT INTO itops_runtime_workflow VALUES (?,?,?,?,?,?,?,?)",
                   (digest("zero-call-workflow"), digest("policy"), scope, NOW.isoformat(), 0, 0, 0, None))
        before = "\n".join(db.iterdump())
    statements = []
    backend = SqlReactiveAudit(lambda: Connection(path, statements), OID, "itops")
    env = environment()
    document = strict_json(env["ITOPS_WATCH_REACTIVE_AUDIT_CONFIG_JSON"])
    document["watch_ids"] = [PUMP, COMPRESSOR]
    policy = AuditPolicy.parse(canonical(document).decode(), env)
    return SimpleNamespace(path=path, claim=claim, backend=backend, statements=statements,
                           before=before, policy=policy)


def assemble(backend, policy, operation, selectors):
    body = dict(selectors)
    blocks, offsets = [], []
    while True:
        page = backend.read(operation, body, policy)
        assert len(canonical(page)) < 128 * 1024
        chunk = b64decode(page["chunk_base64"], validate=True)
        assert sha256(chunk).hexdigest() == page["chunk_sha256"] and len(chunk) == page["chunk_bytes"]
        assert page["offset"] == sum(map(len, blocks))
        blocks.append(chunk)
        offsets.append(page["offset"])
        if page["next_offset"] is None:
            break
        body.update(offset=page["next_offset"], content_sha256=page["content_sha256"])
    content = b"".join(blocks)
    assert len(content) == page["total_bytes"] and sha256(content).hexdigest() == page["content_sha256"]
    return strict_json(content), offsets


def test_actual_backend_original_lineage_is_exported_without_reinterpretation(native):
    document, _ = assemble(native.backend, native.policy, "lineage",
                           {"watch_id": COMPRESSOR, "investigation_id": native.claim["investigation_id"]})
    value = document["native"]
    assert digest(strict_json(value["investigation"]["candidate_body"])) == native.claim["candidate_sha256"]
    assert digest(strict_json(value["snapshot"]["body"])) == native.claim["snapshot_id"]
    assert strict_json(value["material_revision"]["body"])["revision_id"] == native.claim["case_revision_id"]
    with database(native.path) as db:
        assert "\n".join(db.iterdump()) == native.before
    assert all(sql.lstrip().startswith(("SELECT", "SET ")) for sql, _ in native.statements)


def test_complete_month_all_states_and_zero_call_workflows_without_ledger_mutation(native):
    document, _ = assemble(native.backend, native.policy, "ledger", {"watch_id": PUMP})
    data = document["native"]
    assert {row["state"] for row in data["runtime_calls"]} == {"reserved", "settled", "unknown", "overrun"}
    assert data["counts"] == {"call_count": 4, "charged_nanos": 470, "workflow_count": 5}
    assert data["month"]["accounted_nanos"] == 470 and "policy_hash" not in data["month"]
    assert digest(data["runtime_calls"]) == data["call_inventory_sha256"]
    with database(native.path) as db:
        assert "\n".join(db.iterdump()) == native.before


def test_full_scope_export_includes_earlier_month_and_original_tool_names(native):
    scope, workflow = digest(PROJECT), digest("earlier-workflow")
    with database(native.path) as db:
        db.execute("INSERT INTO itops_runtime_month VALUES (?,?,?,?)", (scope, "2026-08", 9900000000, 50))
        db.execute("INSERT INTO itops_runtime_workflow VALUES (?,?,?,?,?,?,?,?)",
                   (workflow, digest("old-policy"), scope, NOW.isoformat(), 1, 2, 100, None))
        db.execute("INSERT INTO itops_runtime_call VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (digest("earlier-call"), workflow, scope, "2026-08", "old-agent", "1",
                    digest("old-request"), "unknown", 100, 50, None, None, 50))
        for number in range(2):
            db.execute("INSERT INTO itops_runtime_tool VALUES (?,?,?)",
                       (workflow, f"old-tool-{number}", "runKqlQuery"))
        before = "\n".join(db.iterdump())
    document, _ = assemble(native.backend, native.policy, "ledger", {"watch_id": PUMP})
    data = document["native"]
    assert len(data["runtime_calls"]) == 4
    assert len(data["scope_runtime_calls"]) == 5
    assert data["runtime_tool_dispatches"] == [
        {"workflow_id": workflow, "tool_name": "runKqlQuery", "dispatch_count": 2}]
    assert data["scope_dispatch_inventory_sha256"] == digest(
        [data["scope_runtime_calls"], data["runtime_tool_dispatches"]])
    with database(native.path) as db:
        assert "\n".join(db.iterdump()) == before
        db.execute("UPDATE itops_runtime_workflow SET tool_calls=3 WHERE workflow_id=?", (workflow,))
    with pytest.raises(IntegrityConflict, match="incomplete_scope_dispatch_inventory"):
        assemble(native.backend, native.policy, "ledger", {"watch_id": PUMP})


def test_native_decisions_enrollment_and_call_counts_are_not_timer_receipts(native):
    document, _ = assemble(native.backend, native.policy, "decisions", {"watch_id": COMPRESSOR})
    data = document["native"]
    assert data["counts"] == {"policies": 1, "decisions": 1, "investigations": 1, "reactive_calls": 0}
    assert strict_json(data["policies"][0]["body"])["enrollment_watermark"]
    assert "timer_invocations" not in data


def test_large_unicode_native_documents_cross_byte_boundaries_exactly(native):
    text = "測定😀\\\"\\n" * 14000
    with database(native.path) as db:
        row = db.execute("SELECT watch_id,body FROM WatchReactivePolicies WHERE watch_id=?", (COMPRESSOR,)).fetchone()
        body = strict_json(row[1])
        body["retained_test_unicode"] = text
        db.execute("UPDATE WatchReactivePolicies SET body=? WHERE watch_id=?", (canonical(body).decode(), COMPRESSOR))
    document, offsets = assemble(native.backend, native.policy, "decisions", {"watch_id": COMPRESSOR})
    assert len(offsets) > 3 and offsets == list(range(0, len(offsets) * CHUNK_BYTES, CHUNK_BYTES))
    assert strict_json(document["native"]["policies"][0]["body"])["retained_test_unicode"] == text


def test_changed_inventory_or_foreign_cursor_cannot_mix_pages(native):
    page = native.backend.read("ledger", {"watch_id": PUMP}, native.policy)
    with pytest.raises(IntegrityConflict, match="export_changed"):
        native.backend.read("ledger", {"watch_id": COMPRESSOR, "content_sha256": page["content_sha256"]}, native.policy)
    with database(native.path) as db:
        db.execute("UPDATE itops_runtime_workflow SET stop_reason='changed' WHERE api_calls=0")
    with pytest.raises(IntegrityConflict, match="export_changed"):
        native.backend.read("ledger", {"watch_id": PUMP, "content_sha256": page["content_sha256"]}, native.policy)


def test_incomplete_month_inventory_cannot_be_exported_as_success(native):
    with database(native.path) as db:
        db.execute("UPDATE itops_runtime_month SET accounted_nanos=471")
    with pytest.raises(IntegrityConflict, match="incomplete_ledger"):
        native.backend.read("ledger", {"watch_id": PUMP}, native.policy)


@pytest.mark.parametrize("sid,clock,reason", [
    (OTHER, NOW, "sql_identity"), (OID, NOW + timedelta(hours=1), "sql_authority_expired"),
])
def test_actual_sql_identity_and_server_time_gate_before_document_reads(native, sid, clock, reason):
    statements = []
    backend = SqlReactiveAudit(lambda: Connection(native.path, statements, sid=sid, clock=clock), OID, "itops")
    with pytest.raises(IntegrityConflict, match=reason):
        backend.read("ledger", {"watch_id": PUMP}, native.policy)
    assert len(statements) == 3


@pytest.mark.parametrize("operation,body", [
    ("execute", {"watch_id": PUMP}), ("ledger", {"watch_id": "' OR 1=1--"}),
    ("lineage", {"watch_id": PUMP, "investigation_id": "' OR 1=1--"}),
    ("ledger", {"watch_id": PUMP, "sql": "SELECT * FROM sys.tables"}),
    ("ledger", {"watch_id": PUMP, "offset": 1}),
    ("ledger", {"watch_id": PUMP, "offset": CHUNK_BYTES}),
    ("ledger", {"watch_id": PUMP, "offset": True}),
    ("ledger", {"watch_id": PUMP, "month": "2025-01"}),
])
def test_closed_selectors_and_bound_cursors(operation, body):
    with pytest.raises(ContractError):
        validate_request(operation, body)


@pytest.fixture
def service():
    auth, backend, probe = Mock(), Mock(), Mock(return_value=deepcopy(BUILD))
    auth.authenticate.return_value = OID
    env = environment()
    factory = Mock(return_value=backend)
    backend.read.return_value = {"test": "bounded"}
    instance = WorkerReactiveAudit(auth, env, backend_factory=factory, build_probe=probe, clock=lambda: NOW)
    return SimpleNamespace(value=instance, env=env, auth=auth, backend=backend, factory=factory, probe=probe)


@pytest.mark.parametrize("problem,code", [
    ("disabled", 404), ("role", 403), ("caller", 403), ("scope", 403), ("expired", 403), ("build", 403),
    ("build-service", 403), ("build-state", 403),
])
def test_all_authorization_gates_precede_sql_factory(service, problem, code):
    body = {"watch_id": PUMP}
    policy = strict_json(service.env["ITOPS_WATCH_REACTIVE_AUDIT_CONFIG_JSON"])
    if problem == "disabled":
        service.env.pop("ITOPS_WATCH_REACTIVE_AUDIT_ENABLED")
    elif problem == "role":
        service.auth.authenticate.side_effect = ReviewError("denied", 403)
    elif problem == "caller":
        service.auth.authenticate.return_value = OTHER
    elif problem == "scope":
        body["watch_id"] = COMPRESSOR
    elif problem == "expired":
        policy.update(not_before=(NOW - timedelta(hours=1)).isoformat(), expires_at=NOW.isoformat())
    elif problem == "build":
        service.probe.return_value["content_sha256"] = digest("wrong")
    elif problem == "build-service":
        service.probe.return_value["service"] = "review"
    elif problem == "build-state":
        service.probe.return_value["state"] = "unverified"
    service.env["ITOPS_WATCH_REACTIVE_AUDIT_CONFIG_JSON"] = canonical(policy).decode()
    with pytest.raises(ReviewError) as error:
        service.value.invoke({}, "ledger", body)
    assert error.value.status == code
    service.factory.assert_not_called()


def test_authenticated_envelope_binds_native_response_and_has_a_hard_ceiling(service):
    body = {"watch_id": PUMP}
    result = service.value.invoke({}, "ledger", body)
    service.auth.authenticate.assert_called_with({}, "Worker.Invoke")
    assert result["actor_object_id"] == OID and result["request_sha256"] == digest(body)
    assert result["audit_service_version"] == VERSION and result["execution_allowed"] is False
    service.backend.read.return_value = {"oversized": "x" * (128 * 1024)}
    with pytest.raises(ReviewError) as error:
        service.value.invoke({}, "ledger", body)
    assert error.value.status == 413


@pytest.mark.parametrize("change", ["disabled", "policy", "expired", "build"])
def test_mid_read_revocation_never_releases_the_document(service, change):
    def read(*args):
        if change == "disabled":
            service.env["ITOPS_WATCH_REACTIVE_AUDIT_ENABLED"] = "false"
        elif change == "policy":
            policy = strict_json(service.env["ITOPS_WATCH_REACTIVE_AUDIT_CONFIG_JSON"])
            policy["audit_id"] = digest("replacement")
            service.env["ITOPS_WATCH_REACTIVE_AUDIT_CONFIG_JSON"] = canonical(policy).decode()
        elif change == "expired":
            service.value.clock = lambda: NOW + timedelta(hours=1)
        else:
            service.probe.return_value["content_sha256"] = digest("replacement-build")
        return {"must_not_be_released": True}
    service.backend.read.side_effect = read
    with pytest.raises(ReviewError) as error:
        service.value.invoke({}, "ledger", {"watch_id": PUMP})
    assert error.value.status == 403


def test_review_has_no_audit_route_even_for_an_authorized_viewer(portal):
    client, _ = portal
    result = client.get("/api/internal/watch/reactive/audit/ledger", headers={"Test-Identity": OID})
    assert result.status_code == 404


@pytest.mark.parametrize("update", [
    {"watch_ids": [PUMP, PUMP]}, {"caller_object_ids": [OID, OID]},
    {"expires_at": (NOW + timedelta(days=1)).isoformat()}, {"project_scope": digest("foreign-project")},
    {"schema_version": "unknown"}, {"month": "2026-13"}, {"query": "SELECT secret"},
])
def test_audit_policy_is_closed_explicit_and_bounded(update):
    env = environment()
    policy = strict_json(env["ITOPS_WATCH_REACTIVE_AUDIT_CONFIG_JSON"])
    policy.update(update)
    with pytest.raises(ContractError):
        AuditPolicy.parse(canonical(policy).decode(), env)


def test_factory_disabled_is_lazy_even_without_sql_environment(monkeypatch):
    auth = Mock()
    auth.authenticate.return_value = OID
    monkeypatch.setattr("agentic_itops.service_watch_reactive_audit.ServiceAuthenticator", lambda *args: auth)
    value = create_worker_reactive_audit({"ENTRA_TENANT_ID": OID, "ENTRA_AUDIENCE": OTHER,
                                          "ITOPS_SERVICE_CALLERS_JSON": "[]"})
    with pytest.raises(ReviewError) as error:
        value.invoke({}, "ledger", {"watch_id": PUMP})
    assert error.value.status == 404


def test_response_errors_do_not_log_native_sql_or_credentials(service, caplog):
    service.backend.read.side_effect = RuntimeError("credential-content-must-not-appear")
    with pytest.raises(ReviewError) as error:
        service.value.invoke({}, "ledger", {"watch_id": PUMP})
    assert error.value.status == 503
    assert "RuntimeError" in caplog.text and "credential-content-must-not-appear" not in caplog.text


@pytest.mark.parametrize("service", ["worker", "worker-preflight"])
def test_packaged_host_retains_reactive_information_evidence_without_sampling(service):
    from deployment.package import sources

    packaged = json.loads(sources(ROOT, service)["host.json"])
    assert packaged == json.loads((ROOT / "services" / "worker" / "host.json").read_text())
    logging = packaged["logging"]
    assert logging["logLevel"] == {
        "default": "Warning",
        "Host.Results": "Information",
        "Function.watch_investigate_reactive.User": "Information",
        "Function.watch_reactive_audit.User": "Information",
    }
    assert logging["applicationInsights"]["samplingSettings"] == {
        "isEnabled": True, "excludedTypes": "Trace",
    }


@pytest.mark.parametrize("suffix,body", [
    ("?watch_id=x&watch_id=y", b"{}"), ("", b'{"watch_id":"x","watch_id":"y"}'), ("", b"x" * 4097),
])
def test_private_route_rejects_query_and_duplicate_body_before_service(monkeypatch, suffix, body):
    host = worker_host()
    factory = Mock()
    monkeypatch.setattr(host, "reactive_audit_service", factory)
    request = func.HttpRequest("POST", "https://worker.example/api/internal/watch/reactive/audit/ledger" + suffix,
                               body=body, route_params={"operation": "ledger"})
    result = host.watch_reactive_audit.build().get_user_function()(request)
    assert result.status_code == 422
    factory.return_value.invoke.assert_not_called()


@pytest.mark.parametrize("error", [False, True])
def test_host_context_correlates_scoped_dedup_noop_and_error_without_secrets(monkeypatch, caplog, error):
    host = worker_host()
    monkeypatch.setattr(host.os, "environ", {
        "ITOPS_WATCH_REACTIVE_ENABLED": "true",
        "ITOPS_WATCH_REACTIVE_CONFIG_JSON": canonical({"authority": {"activation_id": digest("activation")}}).decode(),
    })
    service = Mock()
    service.build_probe.return_value = BUILD
    service.tick.return_value = {"status": "idle", "admitted": 0, "completed": 0}
    if error:
        service.tick.side_effect = RuntimeError("secret-must-not-appear")
    monkeypatch.setattr(host, "watch_reactive_service", lambda scope: service)
    caplog.set_level("INFO")
    function = host.watch_investigate_reactive.build().get_user_function()
    if error:
        with pytest.raises(RuntimeError):
            function(None, SimpleNamespace(invocation_id=OID))
    else:
        function(None, SimpleNamespace(invocation_id=OID))
    events = [json.loads(record.message.removeprefix("watch_reactive_timer "))
              for record in caplog.records if record.message.startswith("watch_reactive_timer ")]
    assert [event["phase"] for event in events] == ["start", "error" if error else "end"]
    assert all(event["invocation_id"] == OID and event["watch_id"] == PUMP
               and event["activation_id"] == digest("activation")
               and event["build_sha256"] == BUILD["content_sha256"] for event in events)
    assert "secret-must-not-appear" not in caplog.text
    if not error:
        assert events[-1]["outcome"] == "idle" and events[-1]["admitted"] == 0
