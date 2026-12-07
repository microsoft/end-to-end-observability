"""Offline fixed-query adapter tests; no live Azure or model calls."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from agentic_itops.consumer.contracts import (
    COLUMNS, ContractError, Observation, canonical, digest, iso, utc,
)
from agentic_itops.consumer.logs import IncompleteQuery, WindowTooLarge
from agentic_itops.log_bridge import CATALOG_COLUMNS, LogBridge, MAX_RESPONSE_BYTES
from tests.test_consumer_observations import ROWS, SCOPE, response


NOW = datetime(2026, 1, 1, 13, tzinfo=timezone.utc)
START = NOW - timedelta(hours=1)
WORKSPACE = "00000000-0000-0000-0000-000000000002"


def row(*, surface="midstream", number=0, at=None, value=4, quality="good", unit=None):
    value_row = deepcopy(next(value for value in ROWS if value["Surface"] == surface))
    at = at or START + timedelta(seconds=number)
    value_row.update(
        RunId="bridge-run", EventId=digest(["log-bridge-test", number]),
        ObservedAt=iso(at), SimulatedAt=iso(at), TimeGenerated=iso(at))
    payload = value_row["Payload"]
    payload["value" if value_row["RecordType"] == "telemetry" else "quantity"] = value
    payload["quality"] = quality
    if "source_time_utc" in payload:
        payload["source_time_utc"] = iso(at)
    if unit is not None:
        payload["unit" if value_row["RecordType"] == "telemetry" else "uom"] = unit
        if "measurement" in value_row["Context"]:
            value_row["Context"]["measurement"]["unit"] = unit
    return value_row


def evidence_response(rows, *, dynamic_text=False):
    value = response([])
    value["tables"][0]["columns"].pop()
    value["tables"][0]["rows"] = [
        [json.dumps(record[key]) if dynamic_text and key in ("Payload", "Context")
         else record[key] for key in COLUMNS] for record in rows]
    return value


def request(**changes):
    return {
        "surface": "midstream", "run_id": "bridge-run",
        "start_utc": iso(START), "end_utc": iso(START + timedelta(minutes=30)), **changes,
    }


def catalog_row(run_id="bridge-run", *, generated=None, count=3, **changes):
    return {
        "RunId": run_id, "Domain": "midstream", "Surface": "midstream",
        "ObservedStart": iso(START), "ObservedMax": iso(START + timedelta(minutes=20)),
        "LastGenerated": iso(generated or NOW - timedelta(minutes=1)),
        "RowCount": count, "InvalidRowCount": 0, **changes,
    }


def catalog_response(rows):
    return {"tables": [{
        "name": "PrimaryResult",
        "columns": [{"name": name, "type": kind} for name, kind in CATALOG_COLUMNS.items()],
        "rows": [[value[name] for name in CATALOG_COLUMNS] for value in rows],
    }]}


class Transport:
    def __init__(self, payload):
        self.payload, self.calls = payload, []

    def query(self, workspace_id, kql):
        self.calls.append((workspace_id, kql))
        if isinstance(self.payload, Exception):
            raise self.payload
        return deepcopy(self.payload)


def setup(payload=None, *, surfaces=("midstream",), clock=None):
    transport = Transport(evidence_response([]) if payload is None else payload)
    return LogBridge(SCOPE, WORKSPACE, surfaces, transport, clock=clock or (lambda: NOW)), transport


def test_fixed_query_has_full_neutral_projection_and_two_independent_time_bounds():
    bridge, transport = setup(evidence_response([row()]))
    value = bridge.query(request())
    workspace, query = transport.calls[0]
    assert workspace == WORKSPACE
    assert query.startswith("EnergyObservations_CL\n")
    assert '| where Surface == "midstream" and Domain == "midstream"' in query
    assert "| project " + ", ".join(COLUMNS) in query
    assert f"TimeGenerated >= datetime({iso(NOW - timedelta(days=7))})" in query
    assert f"TimeGenerated < datetime({iso(NOW)})" in query
    assert f"ObservedAt >= datetime({iso(START)})" in query
    assert "isnull(ObservedAt)" in query
    assert query.endswith("| take 2001")
    assert value["status"] == "observations_present"
    assert value["counts"] == {"received_rows": 1, "unique_events": 1, "identical_duplicates": 0, "series": 1}
    assert value["source"]["producer_key"] == SCOPE.key
    assert value["execution_allowed"] is False
    assert value["coverage"]["context"] == "full_payload_and_context_validated_and_source_hashed_not_reproduced"
    assert len(canonical(value)) <= MAX_RESPONSE_BYTES


@pytest.mark.parametrize("change", [
    {"workspace_id": WORKSPACE}, {"table": "AnotherTable"}, {"kql": "union *"},
    {"row_limit": 1}, {"domain": "foreign"}, {"surface": "upstream"}, {"surface": None},
    {"run_id": ""}, {"run_id": "x" * 257}, {"run_id": "bad\nquery"}, {"run_id": "bad\x7f"},
    {"entity_id": ""}, {"entity_id": ["asset"]}, {"entity_id": "bad\u202e"},
    {"start_utc": "2026-01-01T12:00:00"}, {"end_utc": "bad"}, {"start_utc": START},
    {"end_utc": iso(START)}, {"end_utc": iso(START - timedelta(seconds=1))},
    {"end_utc": iso(NOW + timedelta(microseconds=1))},
    {"start_utc": iso(NOW - timedelta(hours=2, microseconds=1)), "end_utc": iso(NOW)},
    {"start_utc": iso(NOW - timedelta(days=7, microseconds=1)),
     "end_utc": iso(NOW - timedelta(days=7) + timedelta(minutes=1))},
], ids=[
    "workspace", "table", "kql", "row-limit", "domain", "surface", "null-surface",
    "empty-run", "long-run", "control-run", "del-run", "empty-entity", "bad-entity",
    "format-control", "naive-time", "bad-time", "non-json-time", "zero-window",
    "reversed", "future-end", "over-two-hours", "older-than-seven-days",
])
def test_invalid_request_never_contacts_source(change):
    bridge, transport = setup()
    with pytest.raises(ContractError):
        bridge.query(request(**change))
    assert transport.calls == []


@pytest.mark.parametrize("body", [None, [], "request", {}, {"surface": "midstream"}])
def test_query_requires_exact_required_fields(body):
    bridge, transport = setup()
    with pytest.raises(ContractError):
        bridge.query(body)
    assert transport.calls == []


@pytest.mark.parametrize("body", [{}, {"surface": "unknown"}, {"surface": "upstream"},
                                  {"surface": "midstream", "workspace_id": WORKSPACE}])
def test_catalog_accepts_only_exact_server_surface(body):
    bridge, transport = setup()
    with pytest.raises(ContractError):
        bridge.catalog(body)
    assert transport.calls == []


def test_offset_timestamps_normalize_and_null_entity_equals_absent():
    bridge, _ = setup(evidence_response([row()]))
    first = bridge.query(request())
    second = bridge.query(request(
        start_utc="2026-01-01T08:00:00-04:00", end_utc="2026-01-01T08:30:00-04:00", entity_id=None))
    assert first == second
    assert first["window"] == {
        "start_utc": iso(START), "end_utc": iso(START + timedelta(minutes=30)), "end_exclusive": True}


@pytest.mark.parametrize("start,end", [
    (NOW - timedelta(hours=2), NOW),
    (NOW - timedelta(days=7), NOW - timedelta(days=7) + timedelta(microseconds=1)),
])
def test_exact_window_bounds_are_permitted(start, end):
    bridge, _ = setup()
    assert bridge.query(request(start_utc=iso(start), end_utc=iso(end)))["status"] == "no_data"


def test_malicious_opaque_literals_remain_quoted_and_cannot_choose_scope():
    run = 'opaque" | union OtherTable // \\\\ ending'
    entity = "asset'; union SecretTable // \""
    record = row()
    record["RunId"], record["EntityId"] = run, entity
    bridge, transport = setup(evidence_response([record]))
    result = bridge.query(request(run_id=run, entity_id=entity))
    kql = transport.calls[0][1]
    assert "RunId == " + json.dumps(run) in kql
    assert "EntityId == " + json.dumps(entity) in kql
    assert result["source"]["run_id"] == run and result["source"]["entity_id"] == entity
    assert kql.count("\nEnergyObservations_CL") == 0
    assert kql.startswith("EnergyObservations_CL\n")


@pytest.mark.parametrize("mutation", [
    lambda payload: payload.update(error={"code": "PartialError", "message": "SECRET"}),
    lambda payload: payload.update(partial=True),
    lambda payload: payload.update(status="PartialFailure"),
    lambda payload: payload.update(tables=[]),
    lambda payload: payload["tables"].append(deepcopy(payload["tables"][0])),
    lambda payload: payload["tables"][0].update(name="WrongTable"),
    lambda payload: payload["tables"][0].pop("rows"),
    lambda payload: payload["tables"][0].update(rows=[{}]),
    lambda payload: payload["tables"][0]["columns"].pop(),
    lambda payload: payload["tables"][0]["columns"].append({"name": "GroundTruth", "type": "string"}),
    lambda payload: payload["tables"][0]["columns"].__setitem__(1, payload["tables"][0]["columns"][0]),
    lambda payload: payload["tables"][0]["columns"][0].update(type="string"),
    lambda payload: payload["tables"][0]["rows"][0].pop(),
], ids=[
    "partial-error", "partial-flag", "partial-status", "missing-table", "extra-table",
    "wrong-table", "missing-rows", "bad-row", "missing-column", "extra-column",
    "duplicate-column", "column-type", "short-row",
])
def test_query_rejects_incomplete_or_malformed_source_responses(mutation):
    payload = evidence_response([row()])
    mutation(payload)
    bridge, _ = setup(payload)
    with pytest.raises(IncompleteQuery) as caught:
        bridge.query(request())
    assert "SECRET" not in str(caught.value)


@pytest.mark.parametrize("payload", [None, [], "provider failure", {"error": None}, {"tables": None}])
def test_invalid_response_envelopes(payload):
    bridge, transport = setup()
    transport.payload = payload
    with pytest.raises(IncompleteQuery):
        bridge.query(request())


def test_dynamic_json_and_column_order_normalize_to_same_packet():
    records = [row(), row(number=1)]
    direct, _ = setup(evidence_response(records))
    payload = evidence_response(records, dynamic_text=True)
    table = payload["tables"][0]
    table["columns"].reverse()
    for values in table["rows"]:
        values.reverse()
    for column in table["columns"]:
        if column["name"] == "IsSynthetic":
            column["type"] = "bool"
    dynamic, _ = setup(payload)
    assert dynamic.query(request()) == direct.query(request())


@pytest.mark.parametrize("mutation", [
    lambda record: record.update(SchemaVersion=1),
    lambda record: record.update(IsSynthetic=False),
    lambda record: record.update(OperationalUse="allowed"),
    lambda record: record.update(EventId="invalid"),
    lambda record: record.update(Domain="upstream"),
    lambda record: record.update(Surface="upstream"),
    lambda record: record.update(Portal="inventory"),
    lambda record: record.update(RunId="different"),
    lambda record: record.update(ObservedAt=None),
    lambda record: record.update(ObservedAt=iso(START - timedelta(microseconds=1))),
    lambda record: record.update(ObservedAt=iso(START + timedelta(minutes=30))),
    lambda record: record.update(TimeGenerated=iso(NOW)),
    lambda record: record.update(TimeGenerated=iso(NOW - timedelta(days=7, microseconds=1))),
    lambda record: record["Payload"].update(value=True),
    lambda record: record["Payload"].update(value=float("nan")),
    lambda record: record["Payload"].update(value=float("inf")),
    lambda record: record["Payload"].update(tag_id=1),
    lambda record: record["Payload"].update(unit="conflicting-rich-context"),
    lambda record: record["Context"].update(extra="x" * 48001),
    lambda record: record["Context"].update(extra={"Scenario": "SECRET"}),
    lambda record: record["Context"].update(extra=[{"nested": {"ground_truth": "SECRET"}}]),
    lambda record: record["Payload"].update(detector_verdict="SECRET"),
], ids=[
    "schema-version", "not-synthetic", "operational", "bad-event", "domain", "surface",
    "portal", "run", "null-observed", "before-observed", "observed-end-exclusive",
    "generated-end-exclusive", "generated-old", "bool-value", "nan", "infinity",
    "identity-component", "rich-context", "oversized-field", "scenario", "nested-truth", "verdict",
])
def test_full_neutral_observation_validation_cannot_be_bypassed(mutation):
    record = row()
    mutation(record)
    bridge, _ = setup(evidence_response([record]))
    with pytest.raises(IncompleteQuery) as caught:
        bridge.query(request())
    assert str(caught.value) == "log_bridge_source_observation_invalid"
    assert "SECRET" not in str(caught.value)


def test_entity_filter_is_enforced_again_on_returned_rows():
    bridge, _ = setup(evidence_response([row()]))
    with pytest.raises(IncompleteQuery):
        bridge.query(request(entity_id="different-entity"))


def test_conflicting_duplicate_event_id_fails_without_returning_partial_statistics():
    first, second = row(), row(value=19)
    assert first["EventId"] == second["EventId"]
    bridge, _ = setup(evidence_response([first, second]))
    with pytest.raises(IncompleteQuery, match="conflicting_event_id"):
        bridge.query(request())


def test_duplicate_delivery_time_changes_deduplicate_without_changing_source_hash():
    first, duplicate = row(), row()
    duplicate["TimeGenerated"] = iso(utc(first["TimeGenerated"]) + timedelta(seconds=1))
    bridge, _ = setup(evidence_response([duplicate, first]))
    value = bridge.query(request())
    source = Observation.parse(SCOPE, first)
    assert value["counts"]["identical_duplicates"] == 1
    assert value["source_evidence_index"] == [{
        "event_id": first["EventId"], "source_sha256": source.source_sha256}]
    assert value["series"][0]["statistics"]["count"] == 1
    one, _ = setup(evidence_response([first]))
    assert value["packet_id"] == one.query(request())["packet_id"]


def test_packet_citations_are_stable_across_row_order_and_capture_time_but_bind_full_context():
    records = [row(number=1, value=9), row(number=0, value=2)]
    first, _ = setup(evidence_response(records))
    later, _ = setup(evidence_response(list(reversed(records))), clock=lambda: NOW + timedelta(minutes=1))
    a, b = first.query(request()), later.query(request())
    assert a["captured_at_utc"] != b["captured_at_utc"]
    assert a["packet_sha256"] == b["packet_sha256"]
    assert a["series"] == b["series"] and a["source_evidence_index"] == b["source_evidence_index"]
    assert a["summary_citation"] == a["packet_id"] + ":summary"
    assert a["series"][0]["citation"] == a["packet_id"] + ":s1"
    records[0]["Context"]["opaque_source_detail"] = "changed neutral context"
    changed, _ = setup(evidence_response(records))
    assert changed.query(request())["packet_sha256"] != a["packet_sha256"]


def test_statistics_preserve_null_zero_and_deterministic_event_witnesses():
    records = [
        row(number=0, value=None), row(number=1, value=0), row(number=2, value=-2),
        row(number=3, value=9), row(number=4, value=9),
    ]
    bridge, _ = setup(evidence_response(list(reversed(records))))
    packet = bridge.query(request())
    series = packet["series"][0]
    stats = series["statistics"]
    assert (stats["count"], stats["numeric_count"], stats["missing_count"]) == (5, 4, 1)
    assert stats["min"]["value"] == -2 and stats["max"]["value"] == 9
    assert stats["first"]["value"] is None and stats["last"]["value"] == 9
    assert stats["max"]["observed_at_utc"] == records[3]["ObservedAt"]
    for witness in ("min", "max", "first", "last"):
        ref = packet["source_evidence_index"][stats[witness]["evidence_index"]]
        original = next(record for record in records if record["EventId"] == ref["event_id"])
        assert ref["source_sha256"] == Observation.parse(SCOPE, original).source_sha256
        assert stats[witness]["observed_at_utc"] == original["ObservedAt"]
    assert series["evidence_indices"] == [0, 1, 2, 3, 4]


def test_signal_identity_unit_and_quality_never_merge():
    records = [
        row(number=0, value=5, quality="good", unit="kg/s"),
        row(number=1, value=8, quality="stale", unit="kg/s"),
        row(number=2, value=12, quality="good", unit="t/h"),
        row(number=3, value=None, quality="missing", unit="kg/s"),
        row(number=4, value=2, quality="good", unit="kg/s"),
        row(number=5, value=3, quality="good", unit="kg/s"),
    ]
    records[4]["EntityId"], records[4]["LocationId"] = "a|b", "c"
    records[5]["EntityId"], records[5]["LocationId"] = "a", "b|c"
    bridge, _ = setup(evidence_response(records))
    packet = bridge.query(request())
    assert len(packet["series"]) == 6
    assert {item["quality"] for item in packet["series"]} == {"good", "stale", "missing"}
    assert {item["unit"] for item in packet["series"]} == {"kg/s", "t/h"}
    assert sum(item["statistics"]["count"] for item in packet["series"]) == 6
    missing = next(item for item in packet["series"] if item["quality"] == "missing")
    assert missing["statistics"]["min"] is missing["statistics"]["max"] is None


def test_tag_and_phase_are_distinct_signal_identity_components():
    records = [row(number=i) for i in range(3)]
    records[0]["Payload"].update(tag_id="tag-a", phase="a")
    records[1]["Payload"].update(tag_id="tag-a", phase="b")
    records[2]["Payload"].update(tag_id="tag-b", phase="a")
    bridge, _ = setup(evidence_response(records))
    assert len(bridge.query(request())["series"]) == 3


def test_inventory_quantity_uom_and_quality_are_preserved():
    records = [row(surface="midstream-inventory", number=0, value=0),
               row(surface="midstream-inventory", number=1, value=None, quality="unavailable")]
    bridge, _ = setup(evidence_response(records), surfaces=("midstream-inventory",))
    packet = bridge.query(request(surface="midstream-inventory"))
    assert packet["source"]["domain"] == "midstream"
    assert all(series["value_field"] == "quantity" for series in packet["series"])
    assert all(series["unit"] == records[0]["Payload"]["uom"] for series in packet["series"])
    assert {series["statistics"]["first"]["value"] for series in packet["series"]} == {0, None}


def test_no_data_is_explicit_complete_query_not_normal_operation():
    bridge, _ = setup()
    packet = bridge.query(request())
    assert packet["status"] == "no_data" and packet["series"] == []
    assert packet["source_evidence_index"] == []
    assert packet["coverage"]["query_complete"] is True
    assert packet["counts"]["unique_events"] == 0
    assert "no data does not establish absence" in packet["caveat"]
    assert packet["window"]["start_utc"] == iso(START)


def test_raw_overflow_rejected_even_when_rows_are_identical_duplicates():
    bridge, _ = setup(evidence_response([row()] * 2001))
    with pytest.raises(WindowTooLarge, match="source_row_limit"):
        bridge.query(request())


def test_exact_raw_row_bound_can_succeed_without_truncation():
    bridge, _ = setup(evidence_response([row()] * 2000))
    packet = bridge.query(request())
    assert packet["counts"] == {"received_rows": 2000, "unique_events": 1,
                                "identical_duplicates": 1999, "series": 1}


def test_response_limit_rejects_complete_evidence_instead_of_omitting_references():
    records = [row(number=number) for number in range(900)]
    bridge, _ = setup(evidence_response(records))
    with pytest.raises(WindowTooLarge, match="packet_byte_limit"):
        bridge.query(request())


def test_response_limit_also_covers_json_escaped_unicode_and_standard_http_serialization():
    record = row()
    record["EntityId"] = "\U0001f600" * 11000
    Observation.parse(SCOPE, record)
    bridge, _ = setup(evidence_response([record]))
    with pytest.raises(WindowTooLarge, match="packet_byte_limit"):
        bridge.query(request())


@pytest.mark.parametrize("exception,expected,category", [
    (RuntimeError("Bearer SECRET; private query"), IncompleteQuery, "log_bridge_source_unavailable"),
    (IncompleteQuery("private partial payload"), IncompleteQuery, "log_bridge_source_unavailable"),
    (WindowTooLarge("private large payload"), WindowTooLarge, "log_bridge_source_byte_limit"),
])
def test_transport_failure_messages_are_not_reflected(exception, expected, category):
    bridge, _ = setup(exception)
    with pytest.raises(expected) as caught:
        bridge.query(request())
    assert str(caught.value) == category


def test_catalog_fixed_aggregates_are_explicitly_bounded_discovery_not_validated_evidence():
    rows = [catalog_row(f"run-{number:02}", generated=NOW - timedelta(minutes=number + 1))
            for number in range(11)]
    bridge, transport = setup(catalog_response(list(reversed(rows))))
    result = bridge.catalog({"surface": "midstream"})
    assert len(result["runs"]) == 10
    assert result["runs"][0]["run_id"] == "run-00" and result["runs"][-1]["run_id"] == "run-09"
    assert result["discovery_scope"]["additional_runs_present"] is True
    assert result["discovery_scope"]["complete_historical_inventory"] is False
    assert result["discovery_scope"]["full_observation_validation"] is False
    assert result["runs"][0]["observed_end_utc"] == iso(
        utc(rows[0]["ObservedMax"]) + timedelta(microseconds=1))
    assert result["query_limits"]["max_window_seconds"] == 7200
    assert result["query_limits"]["max_raw_rows"] == 2000
    kql = transport.calls[0][1]
    assert kql.startswith("EnergyObservations_CL\n") and kql.endswith("| take 11")
    assert "TimeGenerated >=" in kql and "InvalidRowCount=countif(" in kql
    assert "LastGenerated desc, RunId asc" in kql


def test_empty_catalog_is_not_a_claim_of_complete_historical_absence():
    bridge, _ = setup(catalog_response([]))
    value = bridge.catalog({"surface": "midstream"})
    assert value["status"] == "no_data" and value["runs"] == []
    assert value["discovery_scope"]["complete_historical_inventory"] is False
    assert value["discovery_scope"]["additional_runs_present"] is False


@pytest.mark.parametrize("change", [
    {"Domain": "upstream"}, {"Surface": "upstream"}, {"RunId": ""},
    {"RunId": "x" * 257}, {"RowCount": 0}, {"RowCount": True}, {"InvalidRowCount": 1},
    {"InvalidRowCount": False}, {"ObservedStart": None},
    {"ObservedStart": "2026-01-01T12:00:00"},
    {"ObservedStart": iso(NOW)}, {"LastGenerated": iso(NOW)},
    {"LastGenerated": iso(NOW - timedelta(days=8))},
], ids=["domain", "surface", "empty-run", "long-run", "zero-count", "bool-count",
        "invalid-source", "bool-invalid-count", "null-observed", "naive-observed", "reversed", "future", "old"])
def test_catalog_rejects_invalid_or_unsafe_aggregates(change):
    bridge, _ = setup(catalog_response([catalog_row(**change)]))
    with pytest.raises(IncompleteQuery):
        bridge.catalog({"surface": "midstream"})


def test_catalog_rejects_duplicate_runs_and_unexpected_overflow():
    bridge, _ = setup(catalog_response([catalog_row(), catalog_row()]))
    with pytest.raises(IncompleteQuery):
        bridge.catalog({"surface": "midstream"})
    bridge, _ = setup(catalog_response([catalog_row(f"run-{number}") for number in range(12)]))
    with pytest.raises(WindowTooLarge):
        bridge.catalog({"surface": "midstream"})


@pytest.mark.parametrize("surface,domain", [
    ("power-grid", "power-grid"), ("upstream", "upstream"), ("midstream", "midstream"),
    ("downstream", "downstream"), ("downstream-portfolio", "downstream"),
    ("power-grid-inventory", "power-grid"), ("upstream-inventory", "upstream"),
    ("midstream-inventory", "midstream"), ("downstream-inventory", "downstream"),
])
def test_each_server_surface_has_exact_domain_and_full_neutral_validation(surface, domain):
    record = row(surface=surface)
    bridge, transport = setup(evidence_response([record]), surfaces=(surface,))
    packet = bridge.query(request(surface=surface))
    assert packet["source"]["domain"] == domain
    assert f'Domain == "{domain}"' in transport.calls[0][1]


def test_domain_filter_comes_from_authoritative_schema_not_surface_name(monkeypatch):
    from agentic_itops import log_bridge
    schema = {"oneOf": [{"properties": {
        "Surface": {"const": "midstream-inventory"}, "Domain": {"const": "energy"},
    }}]}
    monkeypatch.setattr(log_bridge, "source_validator", lambda: SimpleNamespace(schema=schema))
    bridge, transport = setup(catalog_response([
        catalog_row(Surface="midstream-inventory", Domain="energy")]),
        surfaces=("midstream-inventory",))
    result = bridge.catalog({"surface": "midstream-inventory"})
    assert result["source"]["domain"] == "energy"
    assert 'Surface == "midstream-inventory" and Domain == "energy"' in transport.calls[0][1]


@pytest.mark.parametrize("rules", [[], [
    {"properties": {"Surface": {"const": "midstream"}, "Domain": {"const": "midstream"}}},
    {"properties": {"Surface": {"const": "midstream"}, "Domain": {"const": "energy"}}},
]], ids=["absent-rule", "ambiguous-rule"])
def test_missing_or_ambiguous_domain_authority_fails_before_source_query(monkeypatch, rules):
    from agentic_itops import log_bridge
    monkeypatch.setattr(log_bridge, "source_validator", lambda: SimpleNamespace(schema={"oneOf": rules}))
    bridge, transport = setup()
    with pytest.raises(ContractError, match="surface_contract_invalid"):
        bridge.catalog({"surface": "midstream"})
    assert not transport.calls


@pytest.mark.parametrize("changes", [
    {"producer": "not-a-producer"}, {"workspace_id": "bad"}, {"workspace_id": None},
    {"workspace_id": "00000000-0000-0000-0000-000000000000"},
    {"surfaces": []}, {"surfaces": ()}, {"surfaces": ("midstream", "midstream")},
    {"surfaces": ("unknown",)}, {"transport": object()}, {"clock": "not-a-clock"},
])
def test_constructor_requires_explicit_server_owned_dependencies(changes):
    parameters = {"producer": SCOPE, "workspace_id": WORKSPACE, "surfaces": ("midstream",),
                  "transport": SimpleNamespace(query=lambda *args: None)}
    with pytest.raises(ContractError):
        LogBridge(**{**parameters, **changes})
