from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, iso
from agentic_itops.consumer.storage_contract import IntegrityConflict
from agentic_itops.watch_analysis.runtime import WatchAnalysisBackend, create_backend
from agentic_itops.watch_analysis.pack import WatchPack
from tests.test_watch_analysis_math import series
from tests.test_watch_analysis_store import analysis_setup
from tests.test_watch_core import setup as collector_setup
from tests.test_log_bridge import START

RUN = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


@pytest.fixture
def integrated(analysis_setup):
    config, store, runner, original = analysis_setup
    values = series(count=25, values=lambda index: 2.1 if 10 <= index <= 14 else 1.37)
    for index, row in enumerate(values):
        at = START + timedelta(minutes=index)
        row["RunId"] = RUN
        for key in ("ObservedAt", "SimulatedAt", "TimeGenerated"):
            row[key] = iso(at)
        row["Payload"]["source_time_utc"] = iso(at)
        original[3].add(row, at + timedelta(seconds=1))
    original[-1][0] = START + timedelta(minutes=25)
    for _ in range(3):
        original[4].tick(now=original[-1][0])
        runner.tick(now=original[-1][0])
    revision = store.read_result(config, RUN)
    assert revision is not None
    body = {"snapshot_id": revision["snapshot_id"], "revision_id": revision["revision_id"]}
    return WatchAnalysisBackend(config, store, runner), body, original


def test_real_collection_analysis_and_tools_use_one_retained_revision(integrated):
    backend, body, original = integrated
    profile = backend.invoke("profile_signals", body)
    assert profile["replay_verified"] is True
    vibration = next(item for item in profile["profiles"] if item["coverage"] == "covered")
    assert vibration["baseline_ready"] is True and vibration["sample_count"] == 25
    for method in ("persistent_deviation", "trend", "recovery"):
        request = {**body, "method": method, "signal_key": vibration["series_key"]}
        result = backend.invoke("run_analytical_check", request)
        assert len(result["results"]) == 1
        assert result["snapshot_id"] == body["snapshot_id"] and result["replay_verified"]
        assert backend.invoke("run_analytical_check", request) == result
    recovery = backend.invoke("run_analytical_check", {**body, "method": "recovery"})
    assert recovery["results"]
    findings = backend.invoke("findings", {"run_id": RUN})["findings"]
    assert len(findings) == 1 and findings[0]["state"] == "recovery_observed"
    assert findings[0]["revision_id"] == body["revision_id"]
    assert backend.invoke("read_finding_history", {"run_id": RUN})["revisions"]
    original[-1][0] += timedelta(days=1)
    assert backend.invoke("profile_signals", body) == profile


def test_evidence_is_neutral_paged_and_content_bound(integrated):
    backend, body, _ = integrated
    one = backend.invoke("read_watch_evidence", {"snapshot_id": body["snapshot_id"], "limit": 10})
    two = backend.invoke("read_watch_evidence", {
        "snapshot_id": body["snapshot_id"], "offset": one["next_offset"], "limit": 100})
    assert len(one["rows"]) + len(two["rows"]) == one["total_count"] == 25
    assert two["next_offset"] is None
    encoded = canonical(one).decode()
    assert "Context" not in encoded and "scenario" not in encoded and "receipts" not in encoded
    assert one["evidence_sha256"] == two["evidence_sha256"]
    assert len({item["event_key"] for item in one["rows"] + two["rows"]}) == 25
    with pytest.raises(ContractError, match="offset"):
        backend.invoke("read_watch_evidence", {"snapshot_id": body["snapshot_id"], "offset": 26})


def test_selectors_unknown_revision_and_replay_drift_fail_explicitly(integrated, monkeypatch):
    backend, body, _ = integrated
    with pytest.raises(ContractError):
        backend.invoke("profile_signals", {"snapshot_id": body["snapshot_id"]})
    with pytest.raises(KeyError):
        backend.invoke("profile_signals", {**body, "revision_id": "0" * 64})
    with pytest.raises(ContractError, match="selector"):
        backend.invoke("run_analytical_check", {**body, "method": "trend", "signal_key": "0" * 64})
    with pytest.raises(ContractError, match="selector"):
        backend.invoke("run_analytical_check", {
            **body, "method": "signal_comparison", "left_signal_key": "0" * 64, "right_signal_key": "1" * 64})
    monkeypatch.setattr("agentic_itops.watch_analysis.runtime.analyze_snapshot", Mock(return_value={}))
    with pytest.raises(IntegrityConflict, match="replay_differs"):
        backend.invoke("profile_signals", body)


def test_paused_reads_do_not_advance_either_collector_or_analysis(integrated):
    backend, body, original = integrated
    before = backend.store.status(backend.config)
    backend.config = replace(backend.config, enabled=False)
    assert backend.invoke("status", {})["status"] == "paused"
    assert backend.invoke("profile_signals", body)["replay_verified"]
    assert backend.store.status(backend.config)["revision_count"] == before["revision_count"]
    assert backend.store.status(backend.config)["event_cursor"] == before["event_cursor"]


def test_factory_has_explicit_pack_pin_and_no_constructor_sql_or_evidence_io(monkeypatch, collector_setup):
    from agentic_itops import service_runtime
    from agentic_itops.consumer import sql_connect
    from agentic_itops.watch_analysis import runtime
    factory, evidence, identity = Mock(), Mock(), Mock()
    connection = Mock(side_effect=AssertionError("constructor must not connect"))
    factory.return_value = connection
    monkeypatch.setattr(sql_connect, "managed_identity_sql_factory", factory)
    monkeypatch.setattr(runtime, "verify_sql_native_runtime", Mock())
    monkeypatch.setattr(runtime, "load_watch_configuration", Mock(return_value=collector_setup[0]))
    monkeypatch.setattr(service_runtime, "_evidence", Mock(return_value=evidence))
    monkeypatch.setattr(service_runtime, "_identity", Mock(return_value=identity))
    environment = {
        "ITOPS_WATCH_ANALYSIS_CONFIG_JSON": canonical({"approved_pack_sha256": WatchPack().sha256}).decode(),
        "ITOPS_SQL_SERVER": "sql.example", "ITOPS_SQL_DATABASE": "itops", "AZURE_CLIENT_ID": RUN,
    }
    backend = create_backend(environment)
    assert backend.tick()["status"] == "paused"
    connection.assert_not_called()
    evidence.read.assert_not_called()
    identity.get_token.assert_not_called()
    for config in ({}, {"approved_pack_sha256": "0" * 64},
                   {"approved_pack_sha256": WatchPack().sha256, "workspace_id": RUN}):
        with pytest.raises(ContractError):
            create_backend({**environment, "ITOPS_WATCH_ANALYSIS_CONFIG_JSON": canonical(config).decode()})
