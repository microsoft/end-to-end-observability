"""Local M3 admission, scope, immutable artifacts and autonomous-rate controls."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
import sqlite3

import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest, iso
from agentic_itops.consumer.storage_contract import LostLease
from agentic_itops.watch_agent.config import WatchAgentConfig
from agentic_itops.watch_agent.contracts import profile_definition, profile_identity, runtime_agent
from agentic_itops.watch_agent.engine import _projection
from agentic_itops.watch_agent.runner import WatchAgentRunner
from agentic_itops.watch_agent.store import SQLiteWatchAgentStore, SqlServerWatchAgentStore
from tests.test_watch_analysis_math import START, RUN, series
from tests.test_watch_analysis_store import analysis_setup, collect
from tests.test_watch_core import setup as collector_setup


SAFETY = {"IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False}
OUTPUT_VERSION = "watch-agent-assessment-v1"
OUTPUT_SCHEMA = profile_definition("offline-legacy-tests", profile_version="1")["text"]["format"]["schema"]


def artifact(config, context, invocation):
    signal = next((item for item in context["profiles"] if not item.get("baseline_ready")),
                  context["profiles"][0])
    identity = {key: context[key] for key in ("review_id", "watch_id", "run_id", "snapshot_id",
                                            "revision_id", "pack_sha256")}

    def evidence(kind, raw, request):
        document = _projection(raw)
        return {"evidence_id": digest([identity, kind, request, digest(raw), digest(document)]),
                "kind": kind, "source_document_sha256": digest(raw), "document_sha256": digest(document),
                "document": document, "request": request,
                "projection": "neutral_numerical_fields_event_ids_replaced_by_exact_unique_counts"}

    initial = evidence("initial", {"profiles": context["profiles"], "findings": context["findings"],
                                  "profile_count": len(context["profiles"]),
                                  "finding_count": len(context["findings"])}, None)
    raw = {key: context[key] for key in ("watch_id", "run_id", "snapshot_id", "revision_id",
                                       "pack_sha256", "evidence_sha256")}
    entry = evidence("profile_signals", {**raw, "profiles": context["profiles"], "replay_verified": True},
                     {key: context[key] for key in ("snapshot_id", "revision_id")})
    index = context["profiles"].index(signal)
    assessment = {
        "category": "insufficient_evidence", "scope_signal_keys": [signal["series_key"]],
        "facts": [{"fact_id": "f1", "evidence_id": entry["evidence_id"],
                   "path": f"/profiles/{index}/baseline_ready", "value": signal.get("baseline_ready", False)}],
        "interpretations": [{"code": "current_evidence_cannot_support_an_assessment", "fact_ids": ["f1"]}],
        "alternatives": [{"code": "data_quality_or_gap", "status": "unresolved", "fact_ids": ["f1"]}],
        "gaps": ["coverage_unavailable", "causation_not_established", "no_engineering_limit_assessed"],
        "previous_assessment_relation": "consistent" if context["previous_assessment"] else "none",
    }
    receipt = {"invocation_id": invocation, "output_sha256": digest(assessment),
               "contract_sha256": config.contract_sha256,
               "citation_validation_schema_sha256": digest(OUTPUT_SCHEMA),
               "agent": {"type": "agent_reference", "name": config.agent_name, "version": config.agent_version}}
    prior = context["previous_assessment"]
    previous = None if prior is None else {
        "category": prior["assessment"]["category"], "assessment_sha256": digest(prior),
        "untrusted_historical_assessment_not_current_evidence": True,
    }
    return {"schema_version": OUTPUT_VERSION,
            **{key: context[key] for key in ("review_id", "watch_id", "run_id", "snapshot_id",
                                            "revision_id", "pack_sha256", "baseline_start",
                                            "reference_time", "trigger")},
            **{key: context[key] for key in ("evidence_sha256", "source_policy_identity")},
            "agent": {"name": config.agent_name, "version": config.agent_version,
                      "contract_sha256": config.contract_sha256, "profile_sha256": config.profile_sha256},
            "previous_assessment": previous, "assessment": assessment, "receipts": [receipt],
            "evidence_manifest": [initial, entry], **SAFETY}


class FakeExecutor:
    def __init__(self, config):
        self.config, self.calls = config, []
        self.after_intent = self.after_return = self.after_validated = lambda context: None
        self.no_validation = False

    def __call__(self, context, guard, sink):
        self.calls.append(context)
        invocation = digest([context["review_id"], "provider-call"])[:32]
        identity = {"invocation_id": invocation, "agent": self.config.agent_name,
                    "agent_version": self.config.agent_version, "contract_sha256": self.config.contract_sha256,
                    "profile_sha256": self.config.profile_sha256}
        guard()
        sink("invocation_intent", {**identity, "request_sha256": digest(context)})
        self.after_intent(context)
        sink("provider_returned", {**identity, "provider_status": "completed",
                                  "usage": {"input_tokens": 100, "output_tokens": 50}})
        self.after_return(context)
        result = artifact(self.config, context, invocation)
        if not self.no_validation:
            sink("stage_validated", {**identity, "output": result["assessment"],
                                    "receipt": result["receipts"][0],
                                    "evidence_manifest": result["evidence_manifest"]})
        self.after_validated(context)
        return result


@pytest.fixture
def agent_setup(analysis_setup):
    analysis, analytical_store, analytical_runner, original = analysis_setup
    agent = runtime_agent("1", {"registration_sha256": digest("watch-agent-store-tests")}, profile_version="1")
    config = WatchAgentConfig(
        analysis, "approved-midstream", "1", START + timedelta(minutes=13),
        agent.reference.name, agent.reference.version, digest(agent.definition),
        profile_identity(profile_version="1")["sha256"], analysis.pack_identity, enabled=True,
    )
    store = SQLiteWatchAgentStore(analytical_store.path, clock=analytical_store.clock)
    store.bootstrap_schema()
    execute = FakeExecutor(config)
    runner = WatchAgentRunner(config, store, analytical_store, execute)
    return config, store, runner, execute, analysis_setup, agent


def seed(setup, rows=None):
    analysis, store, runner, original = setup[4]
    collect(original, series(count=15) if rows is None else rows)
    for _ in range(3):
        runner.tick(now=original[-1][0])


def append_observation(setup, *, bad=False, run_id=RUN):
    _, _, analytical, original = setup[4]
    index = int((original[-1][0] - START).total_seconds() // 60)
    value = dict(series(count=index + 1)[-1], RunId=run_id)
    if bad:
        value["Payload"]["quality"] = "bad"
    original[3].add(value, original[-1][0])
    original[-1][0] += timedelta(minutes=1)
    original[4].tick(now=original[-1][0])
    analytical.tick(now=original[-1][0])


def table_count(store, suffix):
    with closing(sqlite3.connect(store.path)) as connection:
        return connection.execute(f"SELECT COUNT(*) FROM WatchAgent{suffix}").fetchone()[0]


def test_constructor_and_disabled_tick_never_touch_state_or_model(agent_setup):
    config = replace(agent_setup[0], enabled=False)
    called = []

    def forbidden():
        called.append(True)
        raise AssertionError("unexpected I/O")

    store = SqlServerWatchAgentStore(forbidden)
    runner = WatchAgentRunner(config, store, object(), None)
    assert runner.tick()["status"] == "paused"
    assert store.acquire(config) is None
    path = Path(agent_setup[1].path).with_name("agent-not-created.db")
    SQLiteWatchAgentStore(path)
    assert not called and not path.exists()


def test_config_pins_and_autonomous_bounds(agent_setup):
    config = agent_setup[0]
    for change in ({"approved_pack_sha256": "f" * 64}, {"profile_sha256": "f" * 64},
                   {"max_reviews_per_tick": 2}, {"max_reviews_per_hour": 61},
                   {"deadline_seconds": 91}, {"lease_seconds": 149}, {"interval_seconds": 299}):
        with pytest.raises(ContractError):
            replace(config, **change)


def test_new_namespace_refuses_partial_and_existing_schema(agent_setup):
    _, store, _, _, _, _ = agent_setup
    with pytest.raises(ContractError, match="untracked_watch_agent_schema"):
        store.bootstrap_schema()
    source = (Path(__file__).parents[1] / "agentic_itops" / "watch_agent" /
              "migrations" / "001_agent.sql").read_text()
    for suffix in ("Policies", "Runs", "Reviews", "Contexts", "Events", "Assessments"):
        assert f"OBJECT_ID(N'dbo.WatchAgent{suffix}', N'U') IS NOT NULL" in source
    assert "ALTER TABLE" not in source
    assert "WatchAgentEvents_immutable" in source


def test_atomic_claims_and_one_review_per_revision(agent_setup):
    config, store, runner, execute, _, _ = agent_setup
    seed(agent_setup)
    with ThreadPoolExecutor(max_workers=2) as pool:
        leases = list(pool.map(lambda _: store.acquire(config), range(2)))
    acquired = [lease for lease in leases if lease]
    assert len(acquired) == 1
    store.release(config, acquired[0])
    assert runner.tick()["status"] == "available"
    for _ in range(4):
        assert runner.tick()["status"] == "waiting"
    assert len(execute.calls) == table_count(store, "Assessments") == table_count(store, "Reviews") == 1


def test_review_artifacts_immutable_scoped_and_paused_reads_retained(agent_setup):
    config, store, runner, _, _, _ = agent_setup
    seed(agent_setup)
    tick = runner.tick()
    saved = store.read_assessment(config, RUN)
    assert saved["review_id"] == tick["review_id"] and not saved["review"]["outdated"]
    assert store.read_review(config, tick["review_id"])["state"] == "available"
    assert store.read_assessment(config, "other-run", tick["review_id"]) is None
    paused = replace(config, enabled=False)
    assert store.status(paused)["status"] == "paused"
    assert store.read_assessment(paused, RUN) == saved
    with closing(sqlite3.connect(store.path)) as connection:
        for suffix in ("Contexts", "Events", "Assessments"):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(f"UPDATE WatchAgent{suffix} SET body='{{}}'")
            connection.rollback()
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(f"DELETE FROM WatchAgent{suffix}")
            connection.rollback()
    other = replace(config, analysis_config=replace(
        config.analysis_config, watch_config=replace(config.analysis_config.watch_config, version="other")))
    with pytest.raises(ContractError):
        store.status(other)


def test_durable_hourly_admission_limit_and_history_truncation(agent_setup):
    config, store, _, execute, _, _ = agent_setup
    config = replace(config, max_reviews_per_hour=2)
    seed(agent_setup)
    runner = WatchAgentRunner(config, store, agent_setup[4][1], execute)
    assert runner.tick()["status"] == "available"
    append_observation(agent_setup, bad=True)
    assert runner.tick()["status"] == "available"
    for _ in range(5):
        append_observation(agent_setup)
    restarted = WatchAgentRunner(config, SQLiteWatchAgentStore(store.path, clock=store.clock),
                                 agent_setup[4][1], execute)
    assert restarted.tick()["status"] == "waiting"
    assert len(execute.calls) == 2
    assert store.status(config)["reviews_last_hour"] == 2
    history = store.read_history(config, RUN, 1)
    assert len(history["reviews"]) == 1 and history["truncated"]
    with pytest.raises(ContractError):
        store.read_history(config, RUN, 21)


def test_no_intent_pending_claim_can_resume_without_second_admission(agent_setup):
    config, store, runner, execute, _, _ = agent_setup
    seed(agent_setup)
    lease = store.acquire(config)
    candidate = store.source_page(config, lease)[0]
    prepared = runner._candidate_context(candidate, store.server_time(config, lease))
    review = store.admit(config, lease, *prepared)
    store.release(config, lease)
    result = runner.tick()
    assert result["recovered"] == result["completed"] == 1
    assert result["review_id"] == review["review_id"]
    assert len(execute.calls) == table_count(store, "Reviews") == 1


def test_stale_pending_context_does_not_start_paid_work_after_restart(agent_setup):
    config, store, runner, execute, setup, _ = agent_setup
    seed(agent_setup)
    lease = store.acquire(config)
    candidate = store.source_page(config, lease)[0]
    store.admit(config, lease, *runner._candidate_context(candidate, store.server_time(config, lease)))
    store.release(config, lease)
    setup[-1][-1][0] += timedelta(seconds=config.freshness_seconds + 1)
    assert runner.tick()["status"] == "failed"
    assert not execute.calls


def test_public_review_keeps_artifact_without_duplicate_validated_journal_output(agent_setup):
    config, store, runner, _, _, _ = agent_setup
    seed(agent_setup)
    review_id = runner.tick()["review_id"]
    compact = store.read_review(config, review_id)
    full = store.read_review(config, review_id, include_events=True)
    assert compact["artifact"] == full["artifact"]
    assert compact["event_view"] == "audit" and full["event_view"] == "full"
    assert compact["event_count"] == len(full["events"])
    assert all("output" not in event for event in compact["events"])
    assert full["events"][-1]["output"] == compact["artifact"]["assessment"]
    bound = (len(canonical(compact)) + len(canonical(full))) // 2
    bounded = replace(config, max_response_bytes=bound)
    assert store.read_review(bounded, review_id)["artifact"] == compact["artifact"]
    with pytest.raises(ContractError, match="watch_agent_response_too_large"):
        store.read_review(bounded, review_id, include_events=True)
    with pytest.raises(ContractError, match="watch_agent_event_view_invalid"):
        store.read_review(config, review_id, include_events=1)
    audit_bound = len(canonical({**compact, "events": []})) + 10
    truncated = store.read_review(replace(config, max_response_bytes=audit_bound), review_id)
    assert truncated["artifact"] == compact["artifact"] and truncated["events_truncated"]
    assert len(truncated["events"]) < truncated["event_count"]
