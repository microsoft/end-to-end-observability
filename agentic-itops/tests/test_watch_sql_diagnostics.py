"""Pinned-driver exception reproduction with no connection or token acquisition."""
import importlib
import logging
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from agentic_itops.consumer.contracts import canonical
from agentic_itops.consumer.sql_connect import managed_identity_sql_factory
from agentic_itops.watch.diagnostics import log_sql_failure, sql_failure_metadata


def mapped_native_error(state, detail="opaque native diagnostic"):
    connection = importlib.import_module("mssql_python.connection")
    with patch.object(connection, "logger"):
        try:
            try:
                raise RuntimeError(f"SQLSTATE:{state}:[Microsoft][ODBC Driver 18 for SQL Server]{detail}")
            except RuntimeError as native:
                connection._raise_connection_error(native)
        except Exception as error:
            return error
    raise AssertionError("native driver mapper did not raise")


@pytest.mark.parametrize("state", ["08001", "HYT00", "28000"])
def test_real_driver_suppressed_context_preserves_original_sqlstate(state):
    error = mapped_native_error(state)
    assert type(error).__name__ == "OperationalError"
    assert error.__suppress_context__ is True
    assert state not in error.driver_error
    assert state not in error.ddbc_error
    assert sql_failure_metadata(error)["sql_states"] == [state]


def test_suppressed_context_logs_only_allowlisted_codes_and_no_traceback(caplog):
    secret = "TOP_SECRET_FAKE_TOKEN"
    detail = f"NativeError=10060 TCP Provider; Server=private.example; Database=private_db; token={secret}"
    error = mapped_native_error("08001", detail)
    with caplog.at_level(logging.WARNING, logger="agentic_itops.watch.sql"):
        log_sql_failure(error, "connect")
    assert len(caplog.records) == 1
    assert not caplog.records[0].exc_info
    assert '"sql_states":["08001"]' in caplog.text
    assert '"native_codes":["10060"]' in caplog.text
    for value in (secret, "private.example", "private_db", "TCP Provider", "Server="):
        assert value not in caplog.text


def test_explicit_cause_is_followed_without_dumping_either_message():
    cause = RuntimeError("SQLSTATE:HYT01:timed out token=SECRET")
    error = RuntimeError("outer private provider string")
    error.__cause__ = cause
    error.__context__ = RuntimeError("SQLSTATE:28000:unrelated")
    value = sql_failure_metadata(error)
    assert value["sql_states"] == ["HYT01"]
    assert value["categories"] == ["timeout"]
    assert b"SECRET" not in canonical(value)
    assert b"private" not in canonical(value)


def test_context_cycle_and_depth_are_bounded():
    first = RuntimeError("SQLSTATE:08001:opaque")
    second = RuntimeError("NativeError=10060 opaque")
    first.__context__, second.__context__ = second, first
    assert sql_failure_metadata(first)["native_codes"] == ["10060"]
    chain = [RuntimeError("opaque") for _ in range(5)]
    for current, following in zip(chain, chain[1:]):
        current.__context__ = following
    chain[-1].args = ("SQLSTATE:28000:outside_four_exception_bound",)
    assert sql_failure_metadata(chain[0])["sql_states"] == []


def test_context_payload_is_bounded_and_missing_codes_are_not_invented():
    inner = RuntimeError("x" * 8192 + " SQLSTATE:28000:outside_part_bound")
    outer = RuntimeError("opaque")
    outer.__context__ = inner
    assert sql_failure_metadata(outer)["sql_states"] == []
    from mssql_python.exceptions import OperationalError
    value = sql_failure_metadata(OperationalError("Connection operation failed", "opaque"))
    assert value == {"provider_error_type": "OperationalError", "sql_states": [],
                     "native_codes": [], "categories": []}


def test_repository_factory_uses_unpooled_fresh_connections_not_a_cached_token(monkeypatch):
    import mssql_python

    pooling = Mock()
    connections = [SimpleNamespace(), SimpleNamespace()]
    connect = Mock(side_effect=connections)
    monkeypatch.setattr(mssql_python, "pooling", pooling)
    monkeypatch.setattr(mssql_python, "connect", connect)
    factory = managed_identity_sql_factory(
        "offline.database.windows.net", "offline_db", "00000000-0000-0000-0000-000000000001")
    connect.assert_not_called()
    pooling.assert_called_once_with(enabled=False)
    assert factory() is connections[0]
    assert factory() is connections[1]
    assert connect.call_count == 2
    for call in connect.call_args_list:
        assert "Authentication=ActiveDirectoryMSI;" in call.args[0]
        assert call.kwargs == {"timeout": 15, "autocommit": False, "native_uuid": False}
    assert all(connection.timeout == 30 for connection in connections)
