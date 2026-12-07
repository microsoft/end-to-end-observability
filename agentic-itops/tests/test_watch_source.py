"""Offline source contract tests; all runs, no interactive catalog."""
from copy import deepcopy
from datetime import timedelta

import pytest

from agentic_itops.consumer.contracts import ContractError, iso
from agentic_itops.consumer.logs import IncompleteQuery, WindowTooLarge
from agentic_itops.watch import WatchConfig, WatchSource
from tests.test_consumer_observations import SCOPE, response
from tests.test_log_bridge import START, WORKSPACE, row


class Transport:
    def __init__(self, payload):
        self.payload, self.calls = payload, []

    def query(self, workspace, query):
        self.calls.append((workspace, query))
        if isinstance(self.payload, Exception):
            raise self.payload
        return deepcopy(self.payload)


def payload(records, *, ingestion=None):
    value = response(records, dynamic_text=True)
    for item in value["tables"][0]["rows"]:
        if ingestion is not None:
            item[-1] = ingestion
    return value


def source(value):
    transport = Transport(value)
    return WatchSource(SCOPE, WORKSPACE, transport), transport


def test_fixed_ingestion_query_discovers_all_runs_without_timegenerated_or_top10_filter():
    records = [row(number=i) for i in range(15)]
    for i, record in enumerate(records):
        record["RunId"] = f"run-{i}"
        record["TimeGenerated"] = iso(START - timedelta(days=90))
    reader, transport = source(payload(records))
    result = reader.read(START, START + timedelta(minutes=15))
    assert len(result.records) == 15
    workspace, query = transport.calls[0]
    assert workspace == WORKSPACE
    assert 'Surface == "midstream"' in query
    assert "ingestion_time()" in query and "isnull(_IngestedAt)" in query
    assert "where RunId" not in query and "where TimeGenerated" not in query
    assert "take 2001" in query
    assert "scenario" not in query.lower()


def test_empty_response_is_complete_not_healthy():
    reader, _ = source(payload([]))
    assert reader.read(START, START + timedelta(seconds=1)).records == ()


@pytest.mark.parametrize("change", [
    lambda p: p.update(error={"code": "PartialError"}),
    lambda p: p.update(statistics={}),
    lambda p: p["tables"].append(deepcopy(p["tables"][0])),
    lambda p: p["tables"][0].update(name="Unexpected"),
    lambda p: p["tables"][0]["columns"].pop(),
    lambda p: p["tables"][0]["columns"][0].update(type="dynamic"),
    lambda p: p["tables"][0]["rows"][0].pop(),
    lambda p: p["tables"][0]["rows"][0].__setitem__(-1, None),
    lambda p: p["tables"][0]["rows"][0].__setitem__(-1, iso(START - timedelta(seconds=1))),
])
def test_partial_malformed_or_unknown_ingestion_fails(change):
    value = payload([row()])
    change(value)
    reader, _ = source(value)
    with pytest.raises(IncompleteQuery):
        reader.read(START, START + timedelta(minutes=1))


@pytest.mark.parametrize("field,value", [
    ("IsSynthetic", False), ("Domain", "upstream"), ("Surface", "upstream"),
    ("OperationalUse", "allowed"), ("EventId", "not-a-hash"),
])
def test_invalid_source_scope_not_silently_skipped(field, value):
    record = row()
    record[field] = value
    reader, _ = source(payload([record]))
    with pytest.raises(IncompleteQuery):
        reader.read(START, START + timedelta(minutes=1))


def test_control_labels_rejected_and_conflicting_hashes_preserved():
    first, second = row(), row(value=9)
    reader, _ = source(payload([first, second]))
    result = reader.read(START, START + timedelta(minutes=1))
    assert len(result.records) == 2
    assert len({item.observation.source_sha256 for item in result.records}) == 2
    first["Context"]["scenario_id"] = "never-read"
    reader, _ = source(payload([first]))
    with pytest.raises(IncompleteQuery):
        reader.read(START, START + timedelta(minutes=1))


def test_row_and_byte_caps_are_explicit():
    reader, _ = source(payload([row(), row(number=1)]))
    with pytest.raises(WindowTooLarge):
        reader.read(START, START + timedelta(minutes=1), max_rows=1)
    with pytest.raises(WindowTooLarge):
        reader.read(START, START + timedelta(minutes=1), max_response_bytes=1024)


def test_untrusted_error_is_not_leaked():
    reader, _ = source(RuntimeError("secret connection string"))
    with pytest.raises(IncompleteQuery, match="^watch_source_unavailable$"):
        reader.read(START, START + timedelta(minutes=1))


@pytest.mark.parametrize("changes", [
    {"max_slice_seconds": 901}, {"max_batches_per_tick": 0},
    {"max_run_span_seconds": 7201}, {"overlap_seconds": 0},
    {"workspace_id": "arbitrary"}, {"enabled": 1}, {"surfaces": ("upstream",)},
    {"version": ""}, {"activated_at": START.replace(tzinfo=None)}, {"lease_seconds": 119},
])
def test_policy_bounds_fail_closed(changes):
    fields = dict(watch_id="midstream", version="v1", activated_at=START,
                  producer=SCOPE, workspace_id=WORKSPACE)
    with pytest.raises(ContractError):
        WatchConfig(**{**fields, **changes})
