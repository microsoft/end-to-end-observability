"""Real local M1/M2/M3 storage with independent SQL output projection."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json, utc
from agentic_itops.consumer.storage_contract import LostLease
from agentic_itops.watch_outputs.config import WatchOutputsConfig
from agentic_itops.watch_outputs.runner import WatchOutputsRunner
from agentic_itops.watch_outputs.store import OutputIntegrityError, SQLiteWatchOutputsStore, SqlServerWatchOutputsStore
from agentic_itops.watch_scopes import COMPRESSOR, PUMP
from tests.test_watch_scoped_agent import compressor_pipeline
from tests.test_watch_core import setup as collector_setup


@pytest.fixture
def output_pipeline(compressor_pipeline):
    source = compressor_pipeline
    config = WatchOutputsConfig(
        source.config.analysis_config, enabled=True, agent_config=replace(source.config, enabled=False))
    clock = source.original[-1]
    store = SQLiteWatchOutputsStore(source.store.path, clock=lambda: clock[0])
    store.bootstrap_schema()
    runner = WatchOutputsRunner(config, store, source.backends[COMPRESSOR])
    return SimpleNamespace(source=source, config=config, store=store, runner=runner, clock=clock)


@pytest.fixture
def case_pipeline(collector_setup):
    from tests.test_watch_compressor_math import mixed_rows, VIBRATION
    from tests.test_watch_agent_engine import final
    from tests.test_watch_agent_v3 import selection
    with patch("tests.test_watch_scoped_agent.mixed_rows",
               lambda: mixed_rows(values=lambda index: 1.2 if index >= 20 else 0.43)):
        source = compressor_pipeline.__wrapped__(collector_setup)
    source.provider.replies[-1] = lambda history: final(
        selection(history, "supported_change", ["/results/0/result/condition"], measurement=VIBRATION))
    return output_pipeline.__wrapped__(source)


def test_initial_normal_evidence_checkpoints_without_opening_case_or_preview(output_pipeline):
    item = output_pipeline
    assert item.runner.tick()["completed"] == 1
    assert item.store.list_cases(item.config)["cases"] == []
    assert item.store.list_previews(item.config)["previews"] == []
    analysis = Mock(side_effect=AssertionError("unchanged normal checkpoint must not replay"))
    runner = WatchOutputsRunner(item.config, item.store, analysis)
    assert runner.tick()["completed"] == 1
    analysis.invoke.assert_not_called()


def test_recent_revision_bypasses_history_without_advancing_the_historical_cursor(output_pipeline):
    item = output_pipeline
    with item.store.transaction() as cursor:
        current = cursor.execute("SELECT run_key FROM WatchAnalysisRuns WHERE watch_id=?",
                                 (item.config.watch_id,)).fetchone()[0]
        old_keys = [f"{index:064x}" for index in range(1, 18)]
        assert old_keys[-1] < current
        for index, key in enumerate(old_keys):
            cursor.execute("INSERT INTO WatchAnalysisRuns (watch_id,run_key,run_id,body) VALUES (?,?,?,?)",
                           (item.config.watch_id, key, f"historical-{index}",
                            json.dumps({"run_id": f"historical-{index}", "latest_revision_id": None})))
    lease = item.store.acquire(item.config)
    selected = item.store.source_page(item.config, lease)
    assert selected == old_keys[:3] + [current]
    for key in selected:
        item.store.advance_pending(item.config, lease, key)
    with item.store.transaction() as cursor:
        state = item.store.policy(cursor, item.config)
    assert state["cursor"] == old_keys[2]
    item.store.finish(item.config, lease, None)
    restarted = SQLiteWatchOutputsStore(item.store.path, clock=lambda: item.clock[0])
    lease = restarted.acquire(item.config)
    assert restarted.source_page(item.config, lease) == old_keys[3:6] + [current]
    restarted.finish(item.config, lease, None)


def test_numerical_cases_and_unsendable_previews_project_with_ai_paused(case_pipeline):
    item = case_pipeline
    result = item.runner.tick()
    assert result["status"] == "projected" and result["material_revisions"] == 1
    case = item.store.list_cases(item.config)["cases"][0]
    assert case["delivery"] == {"state": "preview_only", "sent": False}
    assert case["human"] == {"state": "open", "actions_enabled": False}
    with closing(sqlite3.connect(item.store.path)) as db:
        persisted = strict_json(db.execute("SELECT body FROM WatchOutputCases").fetchone()[0])
    assert persisted["human_state"] == {"state": "open"}
    assert "human_state" not in persisted["projection"]
    assert "human_state" not in persisted["latest_revision"]
    assert case["ai"]["state"] == "paused"
    assert case["projection"]["assessment"]["status"] == "not_available"
    preview = item.store.list_previews(item.config)["previews"][0]
    assert preview["current_admission_authorized"] is False
    assert preview["delivery"]["sent"] is False
    assert item.source.provider.calls == []


def test_restart_and_repeated_tick_do_not_append_noop_material_revisions(case_pipeline):
    item = case_pipeline
    assert item.runner.tick()["material_revisions"] == 1
    head = item.store.list_cases(item.config)["cases"][0]
    backend = Mock(side_effect=AssertionError("unchanged source must not be recomputed"))
    restarted = WatchOutputsRunner(item.config, SQLiteWatchOutputsStore(item.store.path, clock=lambda: item.clock[0]), backend)
    assert restarted.tick()["material_revisions"] == 0
    retained = item.store.read_case(item.config, head["case_id"])
    assert len(retained["revisions"]) == 1
    assert len(item.store.list_previews(item.config)["previews"]) == 1
    backend.invoke.assert_not_called()


def test_validated_assessment_adds_material_revision_without_projector_model_calls(case_pipeline):
    item = case_pipeline
    assert item.runner.tick()["material_revisions"] == 1
    assert item.source.runner.tick()["completed"] == 1
    calls = len(item.source.provider.calls)
    from agentic_itops.watch_outputs import project_case
    lease = item.store.acquire(item.config)
    prepared = item.store.prepare(item.config, lease, item.store.source_page(item.config, lease)[0])
    pins = {key: prepared["analysis_revision"][key] for key in ("snapshot_id", "revision_id")}
    try:
        profiles = item.source.backends[COMPRESSOR].invoke("profile_signals", pins)
        for key in ("watch_id", "run_id", "snapshot_id", "revision_id", "pack_sha256", "evidence_sha256"):
            assert prepared["assessment"].get(key) == profiles[key], key
        for key in ("baseline_start", "reference_time"):
            assert utc(prepared["assessment"][key]) == utc(profiles[key]), key
        project_case(
            item.config.scope, profiles,
            item.source.backends[COMPRESSOR].invoke("run_analytical_check", {**pins, "method": "recovery"}),
            source_sequence=prepared["analysis_revision"]["sequence"],
            assessment=prepared["assessment"], expected_context=prepared["expected_context"])
    finally:
        item.store.finish(item.config, lease)
    result = item.runner.tick()
    assert result["status"] == "projected"
    assert result["material_revisions"] == 1
    case = item.store.list_cases(item.config)["cases"][0]
    assert case["ai"]["state"] == "validated"
    assert case["human_state"] == {"state": "open"}
    history = item.store.read_case(item.config, case["case_id"])["revisions"]
    assert history[0]["supersedes_revision_id"] == history[1]["revision_id"]
    full = item.store.read_case(item.config, case["case_id"])
    bounded = replace(item.config, max_response_bytes=len(canonical(full)) - len(canonical(history[-1])))
    reduced = item.store.read_case(bounded, case["case_id"])
    assert reduced["truncated"] is True and len(reduced["revisions"]) == 1
    assert len(canonical(reduced)) <= bounded.max_response_bytes
    assert len(item.source.provider.calls) == calls


def test_retained_prior_profile_does_not_block_numerical_projection(case_pipeline):
    item = case_pipeline
    assert item.source.runner.tick()["completed"] == 1
    calls = len(item.source.provider.calls)
    with closing(sqlite3.connect(item.store.path)) as db:
        before = db.execute("SELECT body,body_sha256 FROM WatchAgentAssessments").fetchall()
    active = replace(item.config.agent_config, agent_version="38")
    config = replace(item.config, agent_config=active)
    runner = WatchOutputsRunner(config, item.store, item.source.backends[COMPRESSOR])
    result = runner.tick()
    assert result["status"] == "projected" and result["material_revisions"] == 1
    case = item.store.list_cases(config)["cases"][0]
    assert case["ai"] == {"state": "profile_mismatch", "assessment": {"status": "not_available"}}
    assert case["projection"]["scope"] == config.scope.document()
    assert item.store.read_case(config, case["case_id"])["assessment_history"] == []
    assert runner.tick()["material_revisions"] == 0
    assert len(item.source.provider.calls) == calls
    with closing(sqlite3.connect(item.store.path)) as db:
        assert db.execute("SELECT body,body_sha256 FROM WatchAgentAssessments").fetchall() == before


def test_prior_profile_mismatch_does_not_mask_inconsistent_artifact(case_pipeline):
    item = case_pipeline
    assert item.source.runner.tick()["completed"] == 1
    with closing(sqlite3.connect(item.store.path)) as db, db:
        db.execute("UPDATE WatchAgentReviews SET body=json_set(body,'$.profile_identity',?)",
                   (digest("unbound-profile"),))
    active = replace(item.config.agent_config, agent_version="38")
    config = replace(item.config, agent_config=active)
    result = WatchOutputsRunner(config, item.store, item.source.backends[COMPRESSOR]).tick()
    assert result["error"] == "watch_outputs_invalid_artifact"
    assert item.store.list_cases(config)["cases"] == []


def test_production_facade_paginates_before_complete_gateway_ceiling(output_pipeline):
    from agentic_itops.service_watch_analysis import MAX_RESPONSE_BYTES
    from agentic_itops.service_watch_outputs import WorkerWatchOutputsService
    from agentic_itops.watch_outputs.runtime import WatchOutputsBackend
    from tests.test_watch_analysis_gateway import BUILD

    item = output_pipeline
    values = [{"case_id": digest(index), "payload": "x" * 62238} for index in range(3)]
    values.sort(key=lambda value: value["case_id"])
    store = Mock()

    def page(config, run_id, *, after, limit):
        retained = [value for value in values if after is None or value["case_id"] > after]
        return item.store._bounded_page(config, {"watch_id": COMPRESSOR}, "cases",
                                        retained, limit, identifier="case_id")

    store.list_cases.side_effect = page
    service = WorkerWatchOutputsService(
        Mock(), WatchOutputsBackend(item.config, store, Mock()),
        watch_id=COMPRESSOR, build_probe=lambda: BUILD)
    first = service.invoke({}, "cases", {"limit": 10})
    second = service.invoke({}, "cases", {"limit": 10, "after": first["data"]["next"]})
    for envelope in (first, second):
        complete = {**envelope, "gateway_build": {**BUILD, "service": "review"}}
        assert len(canonical(complete)) <= MAX_RESPONSE_BYTES
    assert first["data"]["cases"] + second["data"]["cases"] == values
    assert first["data"]["next"] == values[1]["case_id"]
    assert second["data"]["next"] is None
    assert item.config.max_response_bytes == 400000


def test_disabled_runner_zero_io_and_constructors_do_not_migrate(output_pipeline, tmp_path):
    item = output_pipeline
    disabled = replace(item.config, enabled=False)
    store, analysis = Mock(), Mock()
    assert WatchOutputsRunner(disabled, store, analysis).tick()["status"] == "disabled"
    assert store.mock_calls == analysis.mock_calls == []
    SqlServerWatchOutputsStore(Mock(side_effect=AssertionError("constructor I/O")))
    path = tmp_path / "not-created.db"
    SQLiteWatchOutputsStore(path)
    assert not path.exists()
    assert item.store.acquire(disabled) is None


def test_projection_lease_is_independent_and_atomically_claimed(output_pipeline):
    item = output_pipeline
    with ThreadPoolExecutor(max_workers=4) as pool:
        leases = list(pool.map(lambda _: item.store.acquire(item.config), range(4)))
    assert sum(lease is not None for lease in leases) == 1
    assert item.runner.tick()["status"] == "waiting"
    # M3 admission is not claimed by the output projector.
    assert item.source.store.acquire(item.source.config) is not None


def test_expired_fence_cannot_advance_or_commit(output_pipeline):
    item = output_pipeline
    lease = item.store.acquire(item.config)
    run_key = item.store.source_page(item.config, lease)[0]
    prepared = item.store.prepare(item.config, lease, run_key)
    item.clock[0] += timedelta(seconds=121)
    newer = item.store.acquire(item.config)
    assert newer.fence > lease.fence
    with pytest.raises(LostLease):
        item.store.advance_unchanged(item.config, lease, prepared)
    assert item.store.list_cases(item.config)["cases"] == []


def test_preview_insert_failure_rolls_back_case_and_revision_and_records_backoff(case_pipeline):
    item = case_pipeline
    with closing(sqlite3.connect(item.store.path)) as db, db:
        db.execute("CREATE TRIGGER reject_preview BEFORE INSERT ON WatchOutputPreviews "
                   "BEGIN SELECT RAISE(ABORT,'offline partial-write test'); END;")
    assert item.runner.tick()["status"] == "error"
    with closing(sqlite3.connect(item.store.path)) as db, db:
        for table in ("WatchOutputCases", "WatchOutputRevisions", "WatchOutputPreviews", "WatchOutputRuns"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        db.execute("DROP TRIGGER reject_preview")
    status = item.store.status(item.config)
    assert status["state"]["total_failures"] == 1
    assert item.runner.tick()["status"] == "waiting"
    item.clock[0] += timedelta(seconds=31)
    assert item.runner.tick()["material_revisions"] == 1


def test_source_change_during_compute_does_not_commit_stale_projection(output_pipeline):
    item = output_pipeline
    backend = item.source.backends[COMPRESSOR]
    class Changed:
        def invoke(self, operation, body):
            result = backend.invoke(operation, body)
            if operation == "run_analytical_check":
                with closing(sqlite3.connect(item.store.path)) as db, db:
                    db.execute("UPDATE WatchAnalysisRuns SET body=json_set(body,'$.last_error','analysis_source_incomplete') "
                               "WHERE watch_id=?", (COMPRESSOR,))
            return result
    result = WatchOutputsRunner(item.config, item.store, Changed()).tick()
    assert result["error"] == "watch_outputs_source_changed"
    assert item.store.list_cases(item.config)["cases"] == []


def test_corrupt_snapshot_is_error_not_healthy_empty_success(output_pipeline):
    item = output_pipeline
    with closing(sqlite3.connect(item.store.path)) as db, db:
        db.execute("UPDATE WatchAnalysisSnapshots SET body=json_set(body,'$.evidence_sha256',?) WHERE watch_id=?",
                   ("0" * 64, COMPRESSOR))
    result = item.runner.tick()
    assert result["status"] == "error"
    assert item.store.list_cases(item.config)["cases"] == []
    assert item.store.status(item.config)["state"]["last_error"] == "watch_outputs_invalid_artifact"


def test_read_freshness_and_pending_source_never_relabel_historical_facts(case_pipeline):
    item = case_pipeline
    item.runner.tick()
    case = item.store.list_cases(item.config)["cases"][0]
    assert len(item.store.list_cases(item.config, run_id=case["run_id"])["cases"]) == 1
    with closing(sqlite3.connect(item.store.path)) as db:
        plan = db.execute("EXPLAIN QUERY PLAN SELECT body FROM WatchOutputCases WHERE watch_id=? "
                          "AND case_id>? AND run_id=? ORDER BY case_id LIMIT 21",
                          (COMPRESSOR, "", case["run_id"])).fetchall()
        assert any("IX_WatchOutputCases_Run" in row[3] for row in plan)
    revision = case["latest_revision"]
    item.clock[0] += timedelta(hours=1)
    stale = item.store.read_case(item.config, case["case_id"])["case"]
    assert stale["current_condition"] == "unknown"
    assert stale["freshness"]["state"] == "stale"
    assert stale["latest_revision"] == revision
    with closing(sqlite3.connect(item.store.path)) as db, db:
        db.execute("UPDATE WatchAnalysisRuns SET body=json_set(body,'$.last_error','analysis_source_incomplete') "
                   "WHERE watch_id=?", (COMPRESSOR,))
    pending = item.store.read_case(item.config, case["case_id"])["case"]
    assert pending["freshness"]["state"] == "source_unavailable"
    assert pending["latest_revision"] == revision


def test_store_scopes_foreign_ids_and_refuses_source_rebinding(case_pipeline):
    from agentic_itops.watch_agent.contracts import runtime_agent, profile_identity
    item = case_pipeline
    item.runner.tick()
    case = item.store.list_cases(item.config)["cases"][0]
    agent = runtime_agent("1", {"registration_sha256": digest("pump")}, profile_version="3")
    pump_analysis = item.source.backends[PUMP].config
    pump_agent = replace(item.source.config, analysis_config=pump_analysis,
                         agent_name=agent.reference.name, agent_version=agent.reference.version,
                         contract_sha256=digest(agent.definition), profile_sha256=profile_identity("3")["sha256"],
                         approved_pack_sha256=pump_analysis.pack_identity)
    pump = WatchOutputsConfig(pump_analysis, agent_config=pump_agent)
    assert item.store.list_cases(pump)["cases"] == []
    assert item.store.list_previews(pump, case["case_id"])["previews"] == []
    with pytest.raises(KeyError):
        item.store.read_case(pump, case["case_id"])
    with closing(sqlite3.connect(item.store.path)) as db, db:
        db.execute("UPDATE WatchAnalysisPolicies SET identity_hash=? WHERE watch_id=?", ("0" * 64, COMPRESSOR))
    with pytest.raises(ContractError, match="scope"):
        item.store.status(item.config)


def test_partial_untracked_schema_is_refused(output_pipeline):
    with pytest.raises(ContractError, match="untracked"):
        output_pipeline.store.bootstrap_schema()


def test_run_cursor_wraps_before_new_high_keys_can_starve_older_runs(output_pipeline):
    item = output_pipeline
    config = replace(item.config, max_runs_per_tick=1)
    lease = item.store.acquire(config)
    first = item.store.source_page(config, lease)
    assert len(first) == 1
    item.store.advance_pending(config, lease, first[0])
    with closing(sqlite3.connect(item.store.path)) as db, db:
        body = db.execute("SELECT body FROM WatchAnalysisRuns WHERE watch_id=? AND run_key=?",
                          (COMPRESSOR, first[0])).fetchone()[0]
        for key in ("0" * 64, "f" * 64):
            db.execute("INSERT INTO WatchAnalysisRuns (watch_id,run_key,run_id,body) VALUES (?,?,?,?)",
                       (COMPRESSOR, key, key, body))
    assert item.store.source_page(config, lease) == ["0" * 64]
    item.store.finish(config, lease)


def test_deadline_after_compute_cannot_write_success(output_pipeline):
    item = output_pipeline
    clock = Mock(side_effect=[0.0, 0.0, 1000.0])
    result = WatchOutputsRunner(item.config, item.store, item.source.backends[COMPRESSOR], monotonic=clock).tick()
    assert result["error"] == "watch_outputs_deadline"
    assert item.store.list_cases(item.config)["cases"] == []
    assert item.source.provider.calls == []


def test_read_bounds_reject_before_sql(output_pipeline, monkeypatch):
    item = output_pipeline
    calls = Mock(side_effect=AssertionError("invalid read must not open SQL"))
    monkeypatch.setattr(item.store, "connection_factory", calls)
    for limit in (0, 21, True, "20"):
        with pytest.raises(ContractError):
            item.store.list_cases(item.config, limit=limit)
    with pytest.raises(ContractError):
        item.store.read_case(item.config, "../foreign")
    with pytest.raises(ContractError):
        item.store.list_previews(item.config, after="unbounded-query")
    calls.assert_not_called()
    config = replace(item.config, max_response_bytes=4096)
    values = [{"case_id": digest(index), "payload": "x" * 2500} for index in range(3)]
    page = item.store._bounded_page(config, {"watch_id": COMPRESSOR}, "cases", values, 3, identifier="case_id")
    assert page["cases"] == values[:1] and page["next"] == values[0]["case_id"]
    assert len(canonical(page)) <= config.max_response_bytes
    with pytest.raises(ContractError, match="response_too_large"):
        item.store._bounded_page(config, {}, "cases", [{"case_id": digest(0), "payload": "x" * 5000}],
                                 1, identifier="case_id")


def test_commit_requires_exact_prepared_numerical_binding(output_pipeline):
    from agentic_itops.watch_outputs import project_case, reduce_case
    item = output_pipeline
    lease = item.store.acquire(item.config)
    prepared = item.store.prepare(item.config, lease, item.store.source_page(item.config, lease)[0])
    source = prepared["analysis_revision"]
    pins = {key: source[key] for key in ("snapshot_id", "revision_id")}
    backend = item.source.backends[COMPRESSOR]
    projection = project_case(
        item.config.scope, backend.invoke("profile_signals", pins),
        backend.invoke("run_analytical_check", {**pins, "method": "recovery"}),
        source_sequence=source["sequence"])
    source["snapshot_id"] = "f" * 64
    with pytest.raises(OutputIntegrityError, match="source_changed"):
        item.store.commit(item.config, lease, prepared, projection, reduce_case(None, projection))
    item.store.finish(item.config, lease)
    assert item.store.list_cases(item.config)["cases"] == []


def test_case_listing_rejects_scope_corruption_even_with_valid_body_hash(case_pipeline):
    item = case_pipeline
    assert item.runner.tick()["material_revisions"] == 1
    with closing(sqlite3.connect(item.store.path)) as db, db:
        body = strict_json(db.execute("SELECT body FROM WatchOutputCases").fetchone()[0])
        body["watch_id"] = PUMP
        db.execute("UPDATE WatchOutputCases SET body=?,body_sha256=?", (json.dumps(body), digest(body)))
    with pytest.raises(OutputIntegrityError, match="invalid_artifact"):
        item.store.list_cases(item.config)


def test_initial_human_state_is_persisted_without_revising_existing_material_history(case_pipeline):
    item = case_pipeline
    assert item.runner.tick()["material_revisions"] == 1
    original = item.store.list_cases(item.config)["cases"][0]
    with closing(sqlite3.connect(item.store.path)) as db, db:
        body = strict_json(db.execute("SELECT body FROM WatchOutputCases").fetchone()[0])
        del body["human_state"]
        db.execute("UPDATE WatchOutputCases SET body=?,body_sha256=?", (json.dumps(body), digest(body)))
    with pytest.raises(OutputIntegrityError, match="human_state_not_initialized"):
        item.store.read_case(item.config, original["case_id"])
    assert item.runner.tick()["material_revisions"] == 0
    retained = item.store.read_case(item.config, original["case_id"])
    assert retained["case"]["human"] == {"state": "open", "actions_enabled": False}
    assert retained["revisions"] == [original["latest_revision"]]
    assert len(item.store.list_previews(item.config)["previews"]) == 1
    assert item.source.provider.calls == []
    with closing(sqlite3.connect(item.store.path)) as db, db:
        body = strict_json(db.execute("SELECT body FROM WatchOutputCases").fetchone()[0])
        body["human_state"] = {"state": "closed"}
        db.execute("UPDATE WatchOutputCases SET body=?,body_sha256=?", (json.dumps(body), digest(body)))
    with pytest.raises(OutputIntegrityError, match="invalid_artifact"):
        item.store.read_case(item.config, original["case_id"])
