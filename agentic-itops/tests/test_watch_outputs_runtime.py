from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock
import re
import sqlite3
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentic_itops.watch_outputs import runtime
from agentic_itops.watch_outputs.runner import WatchOutputsRunner
from agentic_itops.watch_outputs.store import SqlServerWatchOutputsStore
from tests.test_watch_outputs_store import output_pipeline, case_pipeline
from tests.test_watch_scoped_agent import compressor_pipeline
from tests.test_watch_core import setup as collector_setup


@pytest.mark.parametrize("enabled", [False, True])
def test_scheduled_projector_is_independent_of_paid_flags_and_default_off(monkeypatch, enabled):
    path = Path(__file__).resolve().parents[1] / "services" / "worker" / "function_app.py"
    spec = importlib.util.spec_from_file_location("offline_output_worker", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tick = next(item.get_user_function() for item in module.app.get_functions()
                if item.get_function_name() == "watch_project_outputs")
    env = {"ITOPS_WATCH_OUTPUTS_ENABLED": str(enabled).lower(),
           "ITOPS_WATCH_AGENT_ENABLED": "false", "ITOPS_WATCH_COMPRESSOR_AGENT_ENABLED": "false",
           "ITOPS_WATCH_COMPRESSOR_AGENT_EXPIRES_AT": "2000-01-01T00:00:00Z"}
    backend, selector = Mock(), Mock(return_value="midstream-compressor-v1")
    forbidden = Mock(side_effect=AssertionError("paid path must not be touched"))
    monkeypatch.setattr(module, "os", SimpleNamespace(environ=env))
    monkeypatch.setattr(module, "next_watch", selector)
    monkeypatch.setattr(module, "watch_output_service", backend)
    monkeypatch.setattr(module, "watch_agent_service", forbidden)
    monkeypatch.setattr(module, "require_compressor_admission", forbidden)
    tick(None)
    if enabled:
        selector.assert_called_once_with("outputs")
        backend.return_value.tick.assert_called_once_with()
    else:
        selector.assert_not_called()
        backend.assert_not_called()
    forbidden.assert_not_called()


def test_sql_only_factory_and_disabled_tick_do_not_construct_external_clients(output_pipeline, monkeypatch):
    item = output_pipeline
    config = replace(item.config, enabled=False)
    connection = Mock(side_effect=AssertionError("constructor must not connect"))
    provider = Mock(side_effect=AssertionError("output projection must never construct a provider"))
    monkeypatch.setattr(runtime, "load_configuration", lambda *args, **kwargs: config)
    monkeypatch.setattr(runtime, "verify_sql_native_runtime", lambda: None)
    monkeypatch.setattr("agentic_itops.consumer.sql_connect.managed_identity_sql_factory", lambda *args: connection)
    monkeypatch.setattr("azure.ai.projects.AIProjectClient", provider)
    backend = runtime.create_backend({"ITOPS_SQL_SERVER": "offline.database.windows.net",
                                      "ITOPS_SQL_DATABASE": "offline", "AZURE_CLIENT_ID": "offline"})
    assert backend.tick()["status"] == "disabled"
    connection.assert_not_called()
    provider.assert_not_called()


def test_native_sql_dialect_executes_full_projection_and_uses_server_time(case_pipeline):
    """Execute the native statement path against a dialect-translating local test cursor."""
    item = case_pipeline
    statements = []
    class Cursor:
        def __init__(self, connection):
            self.cursor = connection.cursor()
            self.clock_result = False
        def execute(self, sql, parameters=()):
            statements.append(sql)
            self.clock_result = sql == "SELECT SYSUTCDATETIME()"
            if self.clock_result:
                return self
            if sql.startswith("SET NOCOUNT"):
                self.cursor.execute("BEGIN IMMEDIATE")
                return self
            limit = re.search(r"SELECT TOP \((\d+)\) ", sql)
            sql = re.sub(r"SELECT TOP \(\d+\) ", "SELECT ", sql)
            sql = sql.replace("dbo.", "")
            sql = re.sub(r" WITH \((?:UPDLOCK,)?HOLDLOCK\)", "", sql)
            if limit:
                sql += " LIMIT " + limit[1]
            self.cursor.execute(sql, parameters)
            return self
        def fetchone(self):
            return (item.clock[0].replace(tzinfo=None),) if self.clock_result else self.cursor.fetchone()
        def fetchall(self):
            return self.cursor.fetchall()
    class Connection:
        autocommit = False
        def __init__(self):
            self.connection = sqlite3.connect(item.store.path, timeout=10)
        def cursor(self):
            return Cursor(self.connection)
        def commit(self):
            self.connection.commit()
        def rollback(self):
            self.connection.rollback()
        def close(self):
            self.connection.close()
    store = SqlServerWatchOutputsStore(Connection)
    runner = WatchOutputsRunner(item.config, store, item.source.backends[item.config.watch_id])
    assert runner.tick(now=item.clock[0] + timedelta(days=1000))["material_revisions"] == 1
    status = store.status(item.config)
    assert status["server_time"].startswith(item.clock[0].strftime("%Y-%m-%d"))
    assert len(store.list_cases(item.config)["cases"]) == 1
    assert len(store.list_previews(item.config)["previews"]) == 1
    assert item.source.runner.tick()["completed"] == 1
    assert runner.tick()["material_revisions"] == 1
    case_id = store.list_cases(item.config)["cases"][0]["case_id"]
    assert len(store.read_case(item.config, case_id)["assessment_history"]) == 1
    assert any("UPDLOCK,HOLDLOCK" in sql for sql in statements)
    assert any("WITH (HOLDLOCK)" in sql and "WatchAnalysisRuns" in sql for sql in statements)
    assert any("TOP (5)" in sql or "TOP (4)" in sql for sql in statements)
    assert not any("CREATE " in sql or "DELETE " in sql or "itops_runtime" in sql or "consumer_jobs" in sql
                   for sql in statements)
