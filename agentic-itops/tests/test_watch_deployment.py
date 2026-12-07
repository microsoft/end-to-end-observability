"""Offline watch rollout contracts; deployment requires a separate live SQL proof."""
from hashlib import sha256
import json
import subprocess
import sys
from unittest.mock import Mock
from uuid import uuid4
from zipfile import ZipFile

import pytest

from deployment.bootstrap import load_manifest
from deployment.bundle import bundle
from deployment.control_plane import approval_plan
from deployment.migrate import MIGRATIONS, MigrationError, apply_grants, apply_migrations, split_batches
from deployment.package import ROOT, sources, stage, validate_function_zip, write_zip
from tests.test_service_deployment import Cursor, environment, manifest, workspace


HISTORICAL_SQL = {
    "consumer/001": "2726b2bea75b30bda13af5bfc44e005ae4a3e6b1321e862a495ca85deb43fa57",
    "consumer/002": "6955cecc4e26d25688e06426a3e8180bd5fab650b31463a887c6b93b83645ef1",
    "review/001": "98865cf2910b37af53c8e120f8dc04209c6090f866d48df87c1a67eccea17301",
    "review/002": "2cbe813aec4e4da2d472dc7a94198cd5e427914c151dae1e299524c33c0effa2",
    "review/003": "388816bdbc80732608097326400032e242bc1771e48521182535a33da6292679",
    "runtime/001": "ce158d1dbad1da4b1cfbdbe10b8235cda5c0c2fd6bd22ef5635e582766bf9cca",
    "application/001": "ea3f6180d6d023b631695c6d8da896281e8fdc391ef502fd2e3197e217ff74c8",
    "authority/001": "54f6dbbcc8effe1c6f0a38ade44dbd76a87d9787ca3f7746c010723494a1cd7f",
    "application-stage/001": "a1566ed6aab5c0afdecd69842c1519a27ff15ca66c84b3dc8379c4f12722be42",
}
WATCH_ASSETS = {
    "agentic_itops/review/templates/watch.html",
    "agentic_itops/review/static/watch.css",
    "agentic_itops/review/static/watch.js",
}
WATCH_GRANTS = {
    "dbo.WatchPolicies": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchIntervals": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchReceipts": ["SELECT", "INSERT"],
    "dbo.WatchEvents": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchRuns": ["SELECT", "INSERT", "UPDATE"],
}
ANALYSIS_GRANTS = {
    "dbo.WatchAnalysisPolicies": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchAnalysisEvidence": ["SELECT", "INSERT"],
    "dbo.WatchAnalysisRuns": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchAnalysisSnapshots": ["SELECT", "INSERT"],
    "dbo.WatchAnalysisRevisions": ["SELECT", "INSERT"],
}
AGENT_GRANTS = {
    "dbo.WatchAgentPolicies": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchAgentRuns": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchAgentReviews": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchAgentContexts": ["SELECT", "INSERT"],
    "dbo.WatchAgentEvents": ["SELECT", "INSERT"],
    "dbo.WatchAgentAssessments": ["SELECT", "INSERT"],
}
RECIPE_GRANTS = {
    "dbo.WatchRecipePlans": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchRecipeJobs": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchRecipeEvents": ["SELECT", "INSERT"],
    "dbo.WatchRecipeApprovals": ["SELECT", "INSERT"],
}
OUTPUT_GRANTS = {
    "dbo.WatchOutputPolicies": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchOutputRuns": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchOutputCases": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchOutputRevisions": ["SELECT", "INSERT"],
    "dbo.WatchOutputPreviews": ["SELECT", "INSERT"],
}
NOTIFICATION_GRANTS = {
    "dbo.WatchNotificationPolicies": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchNotificationEnrollment": ["SELECT", "INSERT"],
    "dbo.WatchNotificationDecisions": ["SELECT", "INSERT"],
    "dbo.WatchNotificationOutbox": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchNotificationAttempts": ["SELECT", "INSERT"],
    "dbo.WatchNotificationReceipts": ["SELECT", "INSERT"],
}
REACTIVE_GRANTS = {
    "dbo.WatchReactivePolicies": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchReactiveDecisions": ["SELECT", "INSERT"],
    "dbo.WatchReactiveInvestigations": ["SELECT", "INSERT", "UPDATE"],
    "dbo.WatchReactiveStages": ["SELECT", "INSERT"],
    "dbo.WatchReactiveCalls": ["SELECT", "INSERT", "UPDATE"],
}


@pytest.mark.parametrize("feature,expected_grants", [
    ("notifications", NOTIFICATION_GRANTS), ("reactive", REACTIVE_GRANTS),
])
def test_notification_and_reactive_schema_and_exact_worker_only_grants_are_packaged(feature, expected_grants):
    migration = next(item for item in MIGRATIONS if item.name == f"watch-{feature}/001")
    assert {migration.sentinel, *migration.additional_sentinels} == expected_grants.keys()
    grants = json.loads((ROOT / "deployment" / "sql-grants.json").read_text())
    for table, verbs in expected_grants.items():
        assert grants["worker"][table] == verbs
        assert all(table not in grants[service] for service in ("review", "tools", "publisher"))
    for service in ("worker", "review", "bootstrap"):
        files = sources(ROOT, service)
        assert files[migration.path] == (ROOT / migration.path).read_bytes()
        if service != "bootstrap":
            assert f"agentic_itops/watch_{feature}/runtime.py" in files
            assert f"agentic_itops/review/static/watch-{feature}.js" in files
    cursor = Cursor()
    assert apply_migrations(Mock(cursor=Mock(return_value=cursor)), ROOT, [migration])[0]["status"] == "applied"


@pytest.mark.parametrize("feature,table", [
    *(("notifications", table) for table in NOTIFICATION_GRANTS),
    *(("reactive", table) for table in REACTIVE_GRANTS),
])
def test_notification_and_reactive_partial_untracked_schema_is_refused_before_any_ddl(feature, table):
    class Partial(Cursor):
        def execute(self, sql, *parameters):
            super().execute(sql, *parameters)
            if sql.startswith("SELECT OBJECT_ID"):
                self.result = (123 if parameters == (table,) else None,)
            return self
    migration = next(item for item in MIGRATIONS if item.name == f"watch-{feature}/001")
    cursor = Partial()
    with pytest.raises(MigrationError, match=f"untracked schema.*watch-{feature}/001"):
        apply_migrations(Mock(cursor=Mock(return_value=cursor)), ROOT, [migration])
    assert not any(sql == "BEGIN TRANSACTION" for sql, _ in cursor.commands)


def test_output_schema_and_preview_only_grants_are_in_runtime_and_bootstrap_packages():
    migration = next(item for item in MIGRATIONS if item.name == "watch-outputs/001")
    assert {migration.sentinel, *migration.additional_sentinels} == OUTPUT_GRANTS.keys()
    grants = json.loads((ROOT / "deployment" / "sql-grants.json").read_text())
    for table, verbs in OUTPUT_GRANTS.items():
        assert grants["worker"][table] == verbs
        assert "DELETE" not in verbs
        assert all(table not in grants[service] for service in ("review", "tools", "publisher"))
    for service in ("worker", "review", "bootstrap"):
        files = sources(ROOT, service)
        assert files[migration.path] == (ROOT / migration.path).read_bytes()
        if service != "bootstrap":
            assert "agentic_itops/watch_outputs/runtime.py" in files
            assert "agentic_itops/review/static/watch-outputs.js" in files
    cursor = Cursor()
    assert apply_migrations(Mock(cursor=Mock(return_value=cursor)), ROOT, [migration])[0]["status"] == "applied"


@pytest.mark.parametrize("table", OUTPUT_GRANTS)
def test_output_partial_untracked_schema_is_refused_before_any_ddl(table):
    class Partial(Cursor):
        def execute(self, sql, *parameters):
            super().execute(sql, *parameters)
            if sql.startswith("SELECT OBJECT_ID"):
                self.result = (123 if parameters == (table,) else None,)
            return self
    migration = next(item for item in MIGRATIONS if item.name == "watch-outputs/001")
    with pytest.raises(MigrationError, match="untracked schema.*watch-outputs/001"):
        apply_migrations(Mock(cursor=Mock(return_value=Partial())), ROOT, [migration])


def test_watch_is_additive_and_historical_sql_sources_are_unchanged():
    assert [item.name for item in MIGRATIONS] == [
        *HISTORICAL_SQL, "watch/001", "watch-analysis/001", "watch-agent/001", "watch-recipes/001",
        "watch-outputs/001", "watch-notifications/001", "watch-reactive/001"]
    for migration in MIGRATIONS[:len(HISTORICAL_SQL)]:
        # Check source content across LF/CRLF checkouts; the actual ledger hashes raw bytes.
        payload = (ROOT / migration.path).read_bytes().replace(b"\r\n", b"\n")
        assert sha256(payload).hexdigest() == HISTORICAL_SQL[migration.name]
    watch = next(item for item in MIGRATIONS if item.name == "watch/001")
    assert sha256((ROOT / watch.path).read_bytes().replace(b"\r\n", b"\n")).hexdigest() == (
        "25c44f7a63e3b5d49fa913a7a25c232545fdb578ccd84af82b121e6e5fc18039")


def test_analysis_migration_and_immutable_tables_have_exact_worker_grants():
    migration = next(item for item in MIGRATIONS if item.name == "watch-analysis/001")
    assert {migration.sentinel, *migration.additional_sentinels} == ANALYSIS_GRANTS.keys()
    cursor = Cursor()
    receipt = apply_migrations(Mock(cursor=Mock(return_value=cursor)), ROOT, [migration])
    assert receipt[0]["status"] == "applied"
    for service in ("worker", "review"):
        package_files = sources(ROOT, service)
        assert migration.path in package_files
        assert "agentic_itops/watch_analysis/runtime.py" in package_files
        assert "agentic_itops/review/static/watch-analysis.js" in package_files


def test_agent_migration_has_exact_sentinels_and_is_in_all_release_packages():
    migration = next(item for item in MIGRATIONS if item.name == "watch-agent/001")
    assert {migration.sentinel, *migration.additional_sentinels} == AGENT_GRANTS.keys()
    cursor = Cursor()
    assert apply_migrations(Mock(cursor=Mock(return_value=cursor)), ROOT, [migration])[0]["status"] == "applied"
    for service in ("worker", "review", "bootstrap"):
        files = sources(ROOT, service)
        assert files[migration.path] == (ROOT / migration.path).read_bytes()
        if service != "bootstrap":
            assert "agentic_itops/watch_agent/runtime.py" in files
            assert "agentic_itops/review/static/watch-agent.js" in files


@pytest.mark.parametrize("service", ["worker", "review"])
def test_watch_python_schema_and_ui_are_in_deterministic_runtime_packages(workspace, service):
    files = sources(ROOT, service)
    watch = next(item for item in MIGRATIONS if item.name == "watch/001")
    python_paths = {
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "agentic_itops" / "watch").rglob("*.py")
    }
    assert "agentic_itops/watch/__init__.py" in python_paths
    assert python_paths | WATCH_ASSETS | {watch.path, "agentic_itops/service_watch.py"} <= files.keys()
    assert not any(name.startswith(".runtime/") for name in files)
    first, second = workspace / "first.zip", workspace / "second.zip"
    assert write_zip(first, files)["sha256"] == write_zip(second, files)["sha256"]
    with ZipFile(first) as archive:
        for name in python_paths | WATCH_ASSETS | {watch.path}:
            assert archive.read(name) == (ROOT / name).read_bytes()


def test_recipe_schema_is_additive_worker_only_and_packaged_with_ui():
    migration = next(item for item in MIGRATIONS if item.name == "watch-recipes/001")
    assert {migration.sentinel, *migration.additional_sentinels} == RECIPE_GRANTS.keys()
    grants = json.loads((ROOT / "deployment" / "sql-grants.json").read_text())
    for table, permissions in RECIPE_GRANTS.items():
        assert grants["worker"][table] == permissions
        assert all(table not in grants[service] for service in ("review", "tools", "publisher"))
    cursor = Cursor()
    assert apply_migrations(Mock(cursor=Mock(return_value=cursor)), ROOT, [migration])[0]["status"] == "applied"
    for service in ("worker", "review", "bootstrap"):
        files = sources(ROOT, service)
        assert files[migration.path] == (ROOT / migration.path).read_bytes()
        if service != "bootstrap":
            assert "agentic_itops/watch_recipes/runtime.py" in files
            assert "agentic_itops/review/static/watch-recipes.js" in files


def test_packaged_worker_indexes_mixed_timer_and_http_without_constructing_runtime(workspace):
    files = sources(ROOT, "worker")
    # Synthetic artifact objects suffice for indexing, not runtime approval or execution.
    for name in ("runtime", "bindings", "registration-plan", "registration-receipt"):
        files[f".runtime/{name}.json"] = b"{}"
    package = workspace / "worker.zip"
    write_zip(package, files)
    validate_function_zip(package.read_bytes(), "worker")
    package_root = workspace / "worker"
    stage(package_root, files)
    command = """
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(root))
import agentic_itops.service_watch as watch
import agentic_itops.service_watch_analysis as analysis
import agentic_itops.service_watch_agent as agent
import agentic_itops.service_watch_recipes as recipes
import agentic_itops.service_watch_outputs as outputs
import agentic_itops.service_watch_notifications as notifications
import agentic_itops.service_watch_reactive as reactive
import agentic_itops.service_watch_reactive_audit as audit
import agentic_itops.service_runtime as runtime
def forbidden(*args, **kwargs):
    raise AssertionError("Function indexing must not construct a SQL/source/model runtime")
watch.create_worker_watch = forbidden
analysis.create_worker_analysis = forbidden
agent.create_worker_watch_agent = forbidden
recipes.create_worker_watch_recipes = forbidden
outputs.create_worker_watch_outputs = forbidden
notifications.create_worker_watch_notifications = forbidden
reactive.create_worker_watch_reactive = forbidden
audit.create_worker_reactive_audit = forbidden
runtime.create_worker_service = forbidden
runtime.create_worker_model_free_service = forbidden
import function_app
assert pathlib.Path(function_app.__file__).is_relative_to(root)
assert pathlib.Path(watch.__file__).is_relative_to(root)
functions = {item.get_function_name(): item for item in function_app.app.get_functions()}
assert set(functions) == {
    "work", "postmortem", "job", "advance", "budget", "readiness",
    "projection", "replacement", "source_access", "log_evidence",
    "watch_observe", "watch_status", "watch_analyze", "watch_analysis",
    "watch_assess", "watch_agent",
    "watch_recipe_evaluate", "watch_recipes",
    "watch_project_outputs", "watch_outputs",
    "watch_deliver_notifications", "watch_notifications",
    "watch_investigate_reactive", "watch_reactive", "watch_reactive_audit",
}
bindings = {name: json.loads(item.get_function_json())["bindings"]
            for name, item in functions.items()}
timers = [item for group in bindings.values() for item in group if item["type"] == "timerTrigger"]
http = [item for group in bindings.values() for item in group if item["type"] == "httpTrigger"]
assert len(timers) == 7 and len(http) == 18
for name, schedule in (("watch_observe", "0 * * * * *"), ("watch_analyze", "30 * * * * *"),
                       ("watch_assess", "45 * * * * *"), ("watch_recipe_evaluate", "15 * * * * *"),
                       ("watch_project_outputs", "45 * * * * *"),
                       ("watch_deliver_notifications", "25 * * * * *"),
                       ("watch_investigate_reactive", "20 * * * * *")):
    timer = next(item for item in bindings[name] if item["type"] == "timerTrigger")
    assert timer["schedule"] == schedule
    assert timer["runOnStartup"] is False and timer["useMonitor"] is True
status = next(item for item in bindings["watch_status"] if item["type"] == "httpTrigger")
assert status["route"] == "watch/status" and status["methods"] == ["GET"]
notification = next(item for item in bindings["watch_notifications"] if item["type"] == "httpTrigger")
assert notification["route"] == "watch/notifications/{operation}" and notification["methods"] == ["POST"]
function_app.os.environ.pop("ITOPS_WATCH_NOTIFICATIONS_ENABLED", None)
function_app.watch_deliver_notifications.build().get_user_function()(None)
reactive_route = next(item for item in bindings["watch_reactive"] if item["type"] == "httpTrigger")
assert reactive_route["route"] == "watch/reactive/{operation}" and reactive_route["methods"] == ["POST"]
function_app.os.environ.pop("ITOPS_WATCH_REACTIVE_ENABLED", None)
function_app.watch_investigate_reactive.build().get_user_function()(None)
assert "agentic_itops.watch_reactive.runtime" not in sys.modules
audit_route = next(item for item in bindings["watch_reactive_audit"] if item["type"] == "httpTrigger")
assert audit_route["route"] == "internal/watch/reactive/audit/{operation}" and audit_route["methods"] == ["POST"]
print("25 functions indexed: 18 HTTP + 7 isolated watch timers")
"""
    result = subprocess.run([sys.executable, "-I", "-c", command, str(package_root)],
                            cwd=package_root, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "25 functions indexed: 18 HTTP + 7 isolated watch timers"


def test_watch_schema_grant_bundle_is_separate_from_runtime_rollout(workspace):
    value = manifest()
    value["operations"] = ["migrate", "grants"]
    value["runtime_client_ids"] = {service: str(uuid4()) for service in value["runtime_object_ids"]}
    raw = json.dumps(value).encode()
    path, package = workspace / "manifest.json", workspace / "bootstrap.zip"
    path.write_bytes(raw)
    assert load_manifest(path, environment(value, raw))["packages"] == []
    receipt = bundle(ROOT, path, workspace, package)
    assert receipt["operations"] == ["migrate", "grants"]
    with ZipFile(package) as archive:
        watch = next(item for item in MIGRATIONS if item.name == "watch/001")
        assert archive.read(watch.path) == (ROOT / watch.path).read_bytes()
        assert archive.read("deployment/sql-grants.json") == (ROOT / "deployment/sql-grants.json").read_bytes()
        assert not any(name.startswith(("packages/", ".runtime/")) for name in archive.namelist())
    original_operator = str(uuid4())
    plan = approval_plan(path, package, str(uuid4()), "owned-rg",
                         value["bootstrap_object_id"], original_operator)
    assert "temporary-sql-admin" in plan["operations"]
    assert "restore-sql-admin" in plan["operations"]
    assert plan["restore_sql_admin_object_id"] == original_operator


def test_watch_ddl_and_raw_hash_receipt_commit_in_one_owned_transaction():
    watch = next(item for item in MIGRATIONS if item.name == "watch/001")
    assert {watch.sentinel, *watch.additional_sentinels} == WATCH_GRANTS.keys()
    payload = (ROOT / watch.path).read_bytes()
    batches = split_batches(payload.decode("utf-8-sig"))
    cursor = Cursor()
    connection = Mock(cursor=Mock(return_value=cursor))
    assert apply_migrations(connection, ROOT, [watch]) == [{
        "migration": "watch/001", "sha256": sha256(payload).hexdigest(), "status": "applied",
    }]
    commands = [sql for sql, _ in cursor.commands]
    ledger = next(index for index, sql in enumerate(commands)
                  if sql.startswith("INSERT INTO dbo.itops_deployment_migrations"))
    for batch in batches:
        assert (batch, ()) in cursor.commands
        assert commands.index("BEGIN TRANSACTION") < commands.index(batch) < ledger
    assert ledger < commands.index("COMMIT TRANSACTION")
    assert connection.autocommit is True


@pytest.mark.parametrize("table", WATCH_GRANTS)
def test_any_partial_untracked_watch_schema_is_refused_before_ddl(table):
    class PartialSchema(Cursor):
        def execute(self, sql, *parameters):
            super().execute(sql, *parameters)
            if sql.startswith("SELECT OBJECT_ID"):
                self.result = (123 if parameters == (table,) else None,)
            return self

    watch = next(item for item in MIGRATIONS if item.name == "watch/001")
    cursor = PartialSchema()
    with pytest.raises(MigrationError, match="untracked schema.*watch/001"):
        apply_migrations(Mock(cursor=Mock(return_value=cursor)), ROOT, [watch])
    commands = [sql for sql, _ in cursor.commands]
    assert "BEGIN TRANSACTION" not in commands
    assert not any(sql.startswith("INSERT INTO dbo.itops_deployment_migrations") for sql in commands)
    assert "sp_releaseapplock" in commands[-1]


def test_watch_ledger_replay_is_idempotent_and_changed_hash_is_refused():
    watch = next(item for item in MIGRATIONS if item.name == "watch/001")
    cursor = Cursor(applied=sha256((ROOT / watch.path).read_bytes()).hexdigest())
    connection = Mock(cursor=Mock(return_value=cursor))
    assert apply_migrations(connection, ROOT, [watch])[0]["status"] == "already-applied"
    cursor.applied = "0" * 64
    with pytest.raises(MigrationError, match="hash changed: watch/001"):
        apply_migrations(connection, ROOT, [watch])
    assert not any(sql == "BEGIN TRANSACTION" for sql, _ in cursor.commands)


def test_watch_failure_rolls_back_without_recording_success():
    watch = next(item for item in MIGRATIONS if item.name == "watch/001")
    batch = split_batches((ROOT / watch.path).read_bytes().decode("utf-8-sig"))[0]

    class FailedDDL(Cursor):
        def execute(self, sql, *parameters):
            super().execute(sql, *parameters)
            if sql == batch:
                raise RuntimeError("simulated watch schema failure")
            return self

    cursor = FailedDDL()
    with pytest.raises(MigrationError, match="apply:watch/001:1"):
        apply_migrations(Mock(cursor=Mock(return_value=cursor)), ROOT, [watch])
    commands = [sql for sql, _ in cursor.commands]
    assert "IF @@TRANCOUNT>0 ROLLBACK TRANSACTION" in commands
    assert "COMMIT TRANSACTION" not in commands
    assert not any(sql.startswith("INSERT INTO dbo.itops_deployment_migrations") for sql in commands)


def test_watch_grants_only_add_worker_data_access_not_review_or_deployment_authority():
    grants = json.loads((ROOT / "deployment" / "sql-grants.json").read_bytes())
    actual = {obj: verbs for obj, verbs in grants["worker"].items() if obj.startswith("dbo.Watch")}
    assert actual == {**WATCH_GRANTS, **ANALYSIS_GRANTS, **AGENT_GRANTS, **RECIPE_GRANTS, **OUTPUT_GRANTS, **NOTIFICATION_GRANTS, **REACTIVE_GRANTS}
    for service in ("review", "tools", "publisher"):
        assert not any(obj.startswith("dbo.Watch") for obj in grants[service])
    cursor = Cursor()
    apply_grants(Mock(cursor=Mock(return_value=cursor)),
                 {service: str(uuid4()) for service in grants}, grants)
    commands = [sql for sql, _ in cursor.commands]
    for obj, verbs in {**WATCH_GRANTS, **ANALYSIS_GRANTS, **AGENT_GRANTS, **RECIPE_GRANTS, **OUTPUT_GRANTS, **NOTIFICATION_GRANTS, **REACTIVE_GRANTS}.items():
        schema, table = obj.split(".")
        assert f"GRANT {','.join(verbs)} ON OBJECT::[{schema}].[{table}] TO [itops_worker];" in commands
    assert not any("SCHEMA::" in sql or "GRANT CONTROL" in sql or "GRANT ALTER" in sql
                   for sql in commands)


@pytest.mark.parametrize("extra", [
    ("itops_review", 1, "G", "SELECT", "dbo", "WatchPolicies", 0),
    ("itops_worker", 1, "G", "UPDATE", "dbo", "WatchReceipts", 0),
    ("itops_worker", 1, "G", "DELETE", "dbo", "WatchRuns", 0),
    ("itops_worker", 3, "G", "SELECT", "dbo", None, 0),
])
def test_existing_unapproved_watch_permissions_abort_grants(extra):
    grants = json.loads((ROOT / "deployment" / "sql-grants.json").read_bytes())
    cursor = Cursor()
    cursor.fetchall = lambda: [extra]
    with pytest.raises(MigrationError, match="unexpected explicit permissions"):
        apply_grants(Mock(cursor=Mock(return_value=cursor)),
                     {service: str(uuid4()) for service in grants}, grants)
    assert cursor.commands[-1][0] == "IF @@TRANCOUNT>0 ROLLBACK TRANSACTION"
