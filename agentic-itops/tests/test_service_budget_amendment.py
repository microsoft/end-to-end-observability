from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import sqlite3
import subprocess
import sys

import pytest

from agentic_itops import service_budget_amendment as action
from agentic_itops.consumer.budget import BudgetLedger, BudgetLimits
from agentic_itops.consumer.contracts import ContractError, canonical, digest
from agentic_itops.consumer.storage_contract import IntegrityConflict
from agentic_itops.foundry_contracts import AgentVersionReference
from agentic_itops.watch_agent.budget import watch_budget

NOW = datetime(2026, 9, 22, 23, 45, tzinfo=timezone.utc)
ENDPOINT = "https://fixture.services.ai.azure.com/api/projects/fixture"
CLIENT = "45751466-2ede-48f7-b000-5c2beacf0ab8"


def _dump(factory):
    with factory() as connection:
        return list(connection.iterdump())


@pytest.fixture
def configured(tmp_path, monkeypatch):
    clock = [NOW]
    factory = lambda: sqlite3.connect(tmp_path / "ledger.db", isolation_level=None)
    old_limits = BudgetLimits("historic", "offline prices", 65_176_140, 8210, 100, 1,
                              action.OLD_CAP, 2_000_000_000, deadline_seconds=180)
    scope = digest(ENDPOINT)
    old = BudgetLedger(factory, old_limits, scope, dialect="sqlite-local-test", clock=lambda: clock[0])
    old.migrate()
    old.open_workflow("historic")
    old.reserve("historic", "unknown", AgentVersionReference("fixture", "1"), "a" * 64)
    old.settle("unknown")
    limits = replace(old_limits, policy_version="approved-r5", monthly_nanodollars=action.NEW_CAP)
    runtime = {"budget": asdict(limits)}
    watch = asdict(watch_budget(limits))
    (tmp_path / ".runtime").mkdir()
    (tmp_path / ".runtime" / "runtime.json").write_bytes(canonical(runtime))
    (tmp_path / ".runtime" / "watch-agent-budget.json").write_bytes(canonical(watch))
    document = {
        "schema_version": 1, "issued_at_utc": NOW.isoformat(),
        "worker_client_id": CLIENT, "worker_site_name": "func-worker-abcdefghijklm",
        "sql_server": "fixture.database.windows.net", "sql_database": "itops",
        "running_build_sha256": "b" * 64, "runtime_config_sha256": digest(runtime),
        "watch_budget_sha256": digest(watch),
        "amendment": {
            "approval_id": limits.policy_version, "workflow_id": "budget-r5",
            "scope_key": scope, "month_key": "2026-09", "policy_hash": limits.sha256,
            "expected_limit_nanodollars": action.OLD_CAP,
            "new_limit_nanodollars": action.NEW_CAP,
            "expected_accounted_nanodollars": action.ORIGINAL_ACCOUNTED,
            "expires_at_utc": (NOW + timedelta(minutes=10)).isoformat(),
        },
        "baseline": {
            "scope": old.inspect_scope(),
            "workflows": {"historic": old.inspect_workflow("historic", include_dispatches=True)},
        },
    }
    environment = {
        "ITOPS_BUDGET_AMENDMENT_ENABLED": "true",
        **{name: "false" for name in action.DISABLED_GATES},
        "AZURE_CLIENT_ID": CLIENT, "WEBSITE_SITE_NAME": document["worker_site_name"],
        "ITOPS_SQL_SERVER": document["sql_server"], "ITOPS_SQL_DATABASE": "itops",
        "ITOPS_PROJECT_ENDPOINT": ENDPOINT, "ITOPS_RUNTIME_CONFIG_PATH": ".runtime/runtime.json",
    }
    monkeypatch.setattr(action, "_now", lambda: clock[0])
    def build(expected, *, service, root):
        if expected != "b" * 64 or service != "worker" or root != tmp_path:
            raise ContractError("build_mismatch")
        return {"state": "verified", "content_sha256": expected}
    monkeypatch.setattr(action, "require_running_build", build)
    monkeypatch.setattr(action, "managed_identity_sql_factory", lambda *args: factory)
    def ledger(factory, limits, scope, **kwargs):
        return BudgetLedger(factory, limits, scope, dialect="sqlite-local-test",
                            clock=lambda: clock[0], **kwargs)
    monkeypatch.setattr(action, "BudgetLedger", ledger)
    def invoke():
        environment[action.APPROVAL_SETTING] = canonical(document).decode()
        return action.apply_pending_budget_amendment(environment, root=tmp_path)
    return environment, document, old, factory, clock, invoke, tmp_path


def test_disabled_does_no_io_or_configuration_work(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("disabled action performed work")
    monkeypatch.setattr(action, "_apply", forbidden)
    assert action.apply_pending_budget_amendment({}) is None
    assert action.apply_pending_budget_amendment({"ITOPS_BUDGET_AMENDMENT_ENABLED": "false"},
                                                root=object()) is None


def test_module_import_does_not_import_provider_sdks():
    code = """
import importlib.abc, sys
class NoProvider(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in ('azure', 'openai', 'mssql_python'):
            raise AssertionError('provider/native SQL import: ' + fullname)
sys.meta_path.insert(0, NoProvider())
from agentic_itops.service_budget_amendment import apply_pending_budget_amendment
assert apply_pending_budget_amendment({}) is None
"""
    subprocess.run([sys.executable, "-B", "-c", code], check=True, capture_output=True, text=True)


def test_model_free_amendment_and_read_only_idempotency(configured, monkeypatch):
    _, document, old, factory, clock, invoke, _ = configured
    historic = old.inspect_workflow("historic", include_dispatches=True)
    def forbidden(*args, **kwargs):
        pytest.fail("maintenance tried paid work")
    monkeypatch.setattr(BudgetLedger, "reserve", forbidden)
    monkeypatch.setattr(BudgetLedger, "record_tool", forbidden)
    first = invoke()
    assert first["status"] == "verified" and first["already_applied"] is False
    assert first["model_calls_issued"] == 0
    assert first["original_accounted_nanodollars"] == action.ORIGINAL_ACCOUNTED
    for key in ("chat_month", "watch_month"):
        assert first[key]["stored_limit_nanodollars"] == action.NEW_CAP
        assert first[key]["configured_limit_nanodollars"] == action.NEW_CAP
        assert first[key]["effective_limit_nanodollars"] == action.NEW_CAP
    assert first["scope"]["call_states"] == {"unknown": 1}
    assert old.inspect_workflow("historic", include_dispatches=True) == historic
    assert old.inspect_month()["effective_limit_nanodollars"] == action.OLD_CAP
    before = _dump(factory)
    clock[0] += timedelta(minutes=4)  # The empty workflow's deadline may expire, not renew.
    second = invoke()
    assert second["already_applied"] is True
    assert second["amendment_workflow"] == first["amendment_workflow"]
    assert _dump(factory) == before
    clock[0] = NOW + timedelta(minutes=10)
    with pytest.raises(ContractError, match="approval_expired"):
        invoke()
    assert _dump(factory) == before


@pytest.mark.parametrize("flag", action.DISABLED_GATES)
@pytest.mark.parametrize("value", ["true", True, None, "False"])
def test_paid_flags_require_explicit_false(configured, flag, value):
    env, _, _, factory, _, invoke, _ = configured
    env[flag] = value
    before = _dump(factory)
    with pytest.raises(ContractError, match="paid_gate_enabled"):
        invoke()
    assert _dump(factory) == before


@pytest.mark.parametrize("value", [True, False, "TRUE", "0", 0, None])
def test_enable_flag_is_not_truthy(configured, value):
    env, _, _, factory, _, invoke, _ = configured
    env["ITOPS_BUDGET_AMENDMENT_ENABLED"] = value
    before = _dump(factory)
    with pytest.raises(ContractError, match="invalid_enable"):
        invoke()
    assert _dump(factory) == before


@pytest.mark.parametrize("field,value", [
    ("schema_version", True), ("schema_version", 1.0), ("unexpected", 1),
    ("worker_client_id", True), ("worker_client_id", "00000000-0000-0000-0000-000000000000"),
    ("worker_site_name", "app-review-abcdefghijklm"), ("sql_database", "other"),
    ("running_build_sha256", True), ("running_build_sha256", "c" * 64),
    ("runtime_config_sha256", "c" * 64), ("watch_budget_sha256", "c" * 64),
    ("issued_at_utc", "2026-09-22T23:44:59Z"),  # More than ten minutes to expiry.
    ("issued_at_utc", "2026-09-22T23:45:01Z"), ("issued_at_utc", "2026-09-22T23:45:00"),
])
def test_metadata_rejected_before_sql(configured, monkeypatch, field, value):
    _, document, _, _, _, invoke, _ = configured
    document[field] = value
    def forbidden(*args):
        pytest.fail("invalid metadata opened SQL")
    monkeypatch.setattr(action, "managed_identity_sql_factory", forbidden)
    with pytest.raises(ContractError):
        invoke()


@pytest.mark.parametrize("field,value", [
    ("expected_limit_nanodollars", True), ("new_limit_nanodollars", 20_000_000_000.0),
    ("expected_accounted_nanodollars", False), ("expected_accounted_nanodollars", 1),
    ("expected_limit_nanodollars", 4_900_000_000), ("new_limit_nanodollars", 21_000_000_000),
    ("policy_hash", "c" * 64), ("approval_id", "other"), ("month_key", "2026-08"),
    ("scope_key", "other"), ("expires_at_utc", NOW.isoformat()),
])
def test_amendment_metadata_rejected_without_writes(configured, field, value):
    _, document, _, factory, _, invoke, _ = configured
    document["amendment"][field] = value
    before = _dump(factory)
    with pytest.raises(ContractError):
        invoke()
    assert _dump(factory) == before


@pytest.mark.parametrize("mutation", ["missing", "bool", "policy", "reserved", "overrun", "month", "workflow"])
def test_complete_baseline_drift_rejects_without_amendment(configured, mutation):
    _, document, _, factory, _, invoke, _ = configured
    if mutation == "missing":
        document["baseline"]["workflows"] = {}
    elif mutation == "bool":
        document["baseline"]["scope"]["api_calls"] = True
    elif mutation == "policy":
        document["baseline"]["workflows"]["historic"]["policy_hash"] = "c" * 64
    else:
        with factory() as connection:
            if mutation in ("reserved", "overrun"):
                connection.execute("UPDATE itops_runtime_call SET state=?", (mutation,))
            elif mutation == "month":
                connection.execute("UPDATE itops_runtime_month SET accounted_nanos=accounted_nanos+1")
            else:
                connection.execute("UPDATE itops_runtime_workflow SET stop_reason='drift'")
    before = _dump(factory)
    with pytest.raises(ContractError):
        invoke()
    assert _dump(factory) == before


def test_existing_workflow_cannot_fake_completed_amendment(configured):
    _, document, old, factory, _, invoke, _ = configured
    document["amendment"]["workflow_id"] = "historic"
    before = _dump(factory)
    with pytest.raises(ContractError):
        invoke()
    assert _dump(factory) == before


def test_expiry_uses_sql_clock_even_if_host_clock_is_stale(configured, monkeypatch):
    _, _, _, factory, clock, invoke, _ = configured
    clock[0] = NOW + timedelta(minutes=10)
    monkeypatch.setattr(action, "_now", lambda: NOW)
    before = _dump(factory)
    with pytest.raises(ContractError, match="approval_expired"):
        invoke()
    assert _dump(factory) == before


def test_failure_after_commit_reconciles_without_duplicate_mutation(configured, monkeypatch):
    _, _, _, factory, _, invoke, _ = configured
    original = BudgetLedger.open_workflow
    calls = []
    def lose_response(self, key):
        original(self, key)
        calls.append(key)
        raise RuntimeError("simulated lost acknowledgement")
    monkeypatch.setattr(BudgetLedger, "open_workflow", lose_response)
    with pytest.raises(RuntimeError, match="lost acknowledgement"):
        invoke()
    before = _dump(factory)
    assert invoke()["already_applied"] is True
    assert calls == ["budget-r5"]
    assert _dump(factory) == before


def test_exact_baseline_is_rechecked_inside_ledger_transaction(configured, monkeypatch):
    _, _, _, factory, _, invoke, _ = configured
    original = BudgetLedger.open_workflow
    def drift(self, key):
        with factory() as connection:
            connection.execute("UPDATE itops_runtime_month SET accounted_nanos=accounted_nanos+1")
        original(self, key)
    monkeypatch.setattr(BudgetLedger, "open_workflow", drift)
    with pytest.raises(IntegrityConflict, match="baseline differs"):
        invoke()
    with factory() as connection:
        assert connection.execute("SELECT limit_nanos FROM itops_runtime_month").fetchone()[0] == action.OLD_CAP
        assert connection.execute("SELECT COUNT(*) FROM itops_runtime_workflow").fetchone()[0] == 1


def test_legacy_amendment_and_oversized_or_duplicate_json_rejected(configured):
    env, _, _, _, _, invoke, root = configured
    env["ITOPS_CHAT_LIMIT_AMENDMENT_JSON"] = "{}"
    with pytest.raises(ContractError, match="legacy_amendment"):
        invoke()
    del env["ITOPS_CHAT_LIMIT_AMENDMENT_JSON"]
    for raw in (" " * (action.MAX_APPROVAL_BYTES + 1), '{"schema_version":1,"schema_version":1}'):
        env[action.APPROVAL_SETTING] = raw
        with pytest.raises(ContractError):
            action.apply_pending_budget_amendment(env, root=root)


@pytest.mark.parametrize("mutation", ["build", "approval", "gate"])
def test_precommit_authority_changes_rejected(configured, monkeypatch, mutation):
    env, document, _, factory, _, invoke, _ = configured
    original = action._snapshot
    def change(*args, **kwargs):
        result = original(*args, **kwargs)
        if mutation == "build":
            def reject(*args, **kwargs):
                raise ContractError("build_changed")
            monkeypatch.setattr(action, "require_running_build", reject)
        elif mutation == "approval":
            env[action.APPROVAL_SETTING] = "{}"
        else:
            env["ITOPS_WATCH_REACTIVE_EXECUTION_ENABLED"] = "true"
        return result
    monkeypatch.setattr(action, "_snapshot", change)
    before = _dump(factory)
    with pytest.raises(ContractError):
        invoke()
    assert _dump(factory) == before


@pytest.mark.parametrize("mutation", ["watch", "runtime", "observe_only"])
def test_packaged_policy_drift_rejected_before_sql(configured, monkeypatch, mutation):
    _, document, _, _, _, invoke, root = configured
    if mutation == "watch":
        path = root / ".runtime" / "watch-agent-budget.json"
        value = action.strict_json(path.read_bytes())
        value["monthly_nanodollars"] = action.OLD_CAP
        document["watch_budget_sha256"] = digest(value)
    else:
        path = root / ".runtime" / "runtime.json"
        value = action.strict_json(path.read_bytes())
        if mutation == "runtime":
            value["budget"]["policy_version"] = "unapproved"
        else:
            value["budget"]["usage_mode"] = "observe_only"
        document["runtime_config_sha256"] = digest(value)
    path.write_bytes(canonical(value))
    def forbidden(*args):
        pytest.fail("changed policy opened SQL")
    monkeypatch.setattr(action, "managed_identity_sql_factory", forbidden)
    with pytest.raises(ContractError):
        invoke()


def test_postsuccess_history_drift_is_not_idempotent_success(configured):
    _, _, _, factory, _, invoke, _ = configured
    invoke()
    with factory() as connection:
        connection.execute("UPDATE itops_runtime_workflow SET stop_reason='changed' WHERE workflow_id='historic'")
    before = _dump(factory)
    with pytest.raises(ContractError, match="baseline_drift"):
        invoke()
    assert _dump(factory) == before


def test_failure_log_has_safe_reason_code(configured, caplog):
    env, _, _, _, _, invoke, _ = configured
    env["ITOPS_WATCH_REACTIVE_ENABLED"] = "true"
    with pytest.raises(ContractError):
        invoke()
    assert "reason=budget_amendment_paid_gate_enabled" in caplog.text
    assert action.APPROVAL_SETTING not in caplog.text


@pytest.mark.parametrize("drift", ["new-zero-cost-workflow", "policy", "deadline", "stop-reason", "tokens"])
def test_complete_history_race_is_rejected_inside_amendment_transaction(configured, monkeypatch, drift):
    _, _, old, factory, _, invoke, _ = configured
    original = BudgetLedger.open_workflow
    def race(self, key):
        if drift == "new-zero-cost-workflow":
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(original, old, "concurrent-zero-cost").result(timeout=10)
        else:
            field, value = {
                "policy": ("policy_hash", "d" * 64),
                "deadline": ("deadline_at", "2026-09-23T01:00:00Z"),
                "stop-reason": ("stop_reason", "concurrent-stop"),
                "tokens": ("tokens_accounted", 1),
            }[drift]
            with factory() as connection:
                connection.execute(
                    f"UPDATE itops_runtime_workflow SET {field}=? WHERE workflow_id='historic'", (value,))
        original(self, key)
    monkeypatch.setattr(BudgetLedger, "open_workflow", race)
    with pytest.raises(IntegrityConflict, match="complete workflow"):
        invoke()
    with factory() as connection:
        assert connection.execute(
            "SELECT limit_nanos,accounted_nanos FROM itops_runtime_month").fetchall() == [
                (action.OLD_CAP, action.ORIGINAL_ACCOUNTED)]
        assert connection.execute(
            "SELECT COUNT(*) FROM itops_runtime_workflow WHERE workflow_id='budget-r5'").fetchone()[0] == 0


def test_production_cardinality_approval_is_bounded_and_executes(configured):
    env, document, old, factory, clock, invoke, root = configured
    limits = BudgetLimits("synthetic-historical-policy", "offline prices", 131072, 8192, 1, 1,
                          action.OLD_CAP, 2_000_000_000, api_calls=32, tool_calls=32,
                          deadline_seconds=180)
    small = BudgetLedger(factory, limits, old.scope, dialect="sqlite-local-test", clock=lambda: clock[0])
    ids = ["f" + f"{index:063x}" for index in range(48)]
    for workflow in ids:
        small.open_workflow(workflow)
    # Match retained ledger cardinalities, using synthetic IDs and conservative
    # maximum-length tool names, not reconstructed live dispatch metadata.
    for index in range(241):
        invocation = f"synthetic-call-{index}"
        small.reserve(ids[index % 48], invocation, AgentVersionReference("synthetic-fixture-agent-v1", "1"),
                      "e" * 64)
        small.settle(invocation, 0, 0)
    for index in range(153):
        small.record_tool(ids[index % 48], f"synthetic-tool-call-{index}",
                          ("synthetic_tool_" + str(index)).ljust(128, "x"))
    document["baseline"] = {
        "scope": old.inspect_scope(),
        "workflows": {key: old.inspect_workflow(key, include_dispatches=True)
                      for key in ["historic", *ids]},
    }
    assert document["baseline"]["scope"]["workflow_count"] == 49
    assert document["baseline"]["scope"]["api_calls"] == 242
    assert document["baseline"]["scope"]["tool_calls"] == 153
    approval_bytes = len(canonical(document))
    (root / "approval-size.json").write_bytes(canonical({
        "fixture_type": "synthetic_production_cardinality", "approval_bytes": approval_bytes,
        "workflows": 49, "calls": 242, "tool_dispatches": 153, "tool_name_length": 128,
        "live_baseline_or_platform_delivery_proven": False,
    }))
    assert 32_768 < approval_bytes < 65_536
    assert approval_bytes < action.MAX_APPROVAL_BYTES
    result = invoke()
    assert result["status"] == "verified"
    assert result["original_accounted_nanodollars"] == action.ORIGINAL_ACCOUNTED
    assert len(result["prior_workflows"]) == 49
    assert result["scope"]["workflow_count"] == 50
    assert len(env[action.APPROVAL_SETTING].encode("utf-8")) == approval_bytes
