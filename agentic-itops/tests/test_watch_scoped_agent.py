"""Real retained M1/M2/M3 compressor pipeline with only a scripted provider."""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import sqlite3

import pytest

from agentic_itops.consumer.budget import BudgetLedger
from agentic_itops.consumer.contracts import ContractError, digest
from agentic_itops.watch_agent.config import WatchAgentConfig
from agentic_itops.watch_agent.contracts import (
    COMPRESSOR_PROFILE_NAME, profile_identity, runtime_agent,
)
from agentic_itops.watch_agent.engine import WatchAgentEngine
from agentic_itops.watch_agent.runner import WatchAgentRunner
from agentic_itops.watch_agent.store import SQLiteWatchAgentStore
from agentic_itops.watch_scopes import COMPRESSOR, PUMP
from tests.test_log_bridge import START
from tests.test_watch_agent_engine import LIMITS, ScriptedProvider, final
from tests.test_watch_agent_v2 import selected_check
from tests.test_watch_agent_v3 import selection
from tests.test_watch_compressor_math import mixed_rows, VIBRATION, RUN
from tests.test_watch_core import setup as collector_setup
from tests.test_watch_scoped_store import build_two_watch_backend


@pytest.fixture
def compressor_pipeline(collector_setup):
    original = collector_setup
    original[-1][0] = START + timedelta(minutes=25)
    backends, watch, analysis_store = build_two_watch_backend(original, rows=mixed_rows())
    for backend in backends.values():
        assert backend.runner.tick(now=original[-1][0])["completed"] == 1
    ledger = BudgetLedger(
        lambda: sqlite3.connect(analysis_store.path, timeout=10, isolation_level=None),
        LIMITS, "offline-shared-project", dialect="sqlite-local-test", clock=lambda: original[-1][0])
    ledger.migrate()
    agent = runtime_agent("37", {"registration_sha256": digest("offline-compressor-registration")},
                          profile_version="1", profile_name=COMPRESSOR_PROFILE_NAME)
    config = WatchAgentConfig(
        backends[COMPRESSOR].config, "compressor-test", "1", START,
        agent.reference.name, agent.reference.version, digest(agent.definition),
        profile_identity("1", profile_name=COMPRESSOR_PROFILE_NAME)["sha256"],
        backends[COMPRESSOR].config.pack_identity, enabled=True)
    store = SQLiteWatchAgentStore(analysis_store.path, clock=lambda: original[-1][0])
    store.bootstrap_schema()
    provider = ScriptedProvider([
        selected_check("persistent_deviation", VIBRATION),
        lambda history: final(selection(history, "no_supported_concern",
                                        ["/results/0/result/condition"], measurement=VIBRATION)),
    ])
    engine = WatchAgentEngine(backends[COMPRESSOR], agent, provider, ledger)
    runner = WatchAgentRunner(config, store, analysis_store, engine.execute)
    return SimpleNamespace(config=config, store=store, runner=runner, provider=provider,
                           backends=backends, original=original, ledger=ledger, watch=watch)


def test_compressor_available_assessment_validates_v3_diagnostics_and_foreign_reads(compressor_pipeline):
    item = compressor_pipeline
    result = item.runner.tick()
    assert result["completed"] == 1
    retained = item.store.read_assessment(item.config, RUN)
    envelope = retained["assessment"]
    assert envelope["schema_version"] == "watch-agent-assessment-v3"
    assert envelope["agent"]["name"] == COMPRESSOR_PROFILE_NAME
    assert envelope["assessment"]["category"] == "no_supported_concern"
    assert len(item.provider.calls) == 2
    events = item.store.read_review(item.config, retained["review_id"], include_events=True)["events"]
    assert next(event for event in events if event["kind"] == "proposal_observed")[
        "selection_diagnostic"]["profile_version"] == "3"
    pump_agent = runtime_agent("1", {"registration_sha256": digest("offline-pump")}, profile_version="3")
    pump = replace(item.config, analysis_config=item.backends[PUMP].config,
                   agent_name=pump_agent.reference.name, agent_version=pump_agent.reference.version,
                   contract_sha256=digest(pump_agent.definition), profile_sha256=profile_identity("3")["sha256"],
                   approved_pack_sha256=item.backends[PUMP].config.pack_identity, enabled=False)
    assert item.store.read_review(pump, retained["review_id"]) is None
    assert item.store.read_assessment(pump, RUN, retained["review_id"]) is None
    assert item.store.status(pump)["shared_reviews_last_hour"] == 1
    def forbidden(*args):
        raise AssertionError("shared hourly admission ceiling was bypassed")
    limited = replace(pump, enabled=True, max_reviews_per_hour=1)
    assert WatchAgentRunner(limited, item.store, item.backends[PUMP].store, forbidden).tick()[
        "completed"] == 0
    assert item.runner.tick()["status"] == "waiting"
    assert len(item.provider.calls) == 2


def test_compressor_retained_prior_summary_is_eight_keys_and_exact_hash(compressor_pipeline):
    from agentic_itops.watch import WatchRunner
    from agentic_itops.consumer.contracts import iso
    from agentic_itops.watch_agent.binding import previous_assessment_summary

    item = compressor_pipeline
    assert item.runner.tick()["completed"] == 1
    previous = item.store.read_assessment(item.config, RUN)["assessment"]
    at = START + timedelta(minutes=30)
    for number, row in enumerate(mixed_rows(count=1)):
        row.update(EventId=digest(["new-compressor-sample", number]), ObservedAt=iso(at),
                   SimulatedAt=iso(at), TimeGenerated=iso(at))
        row["Payload"]["source_time_utc"] = iso(at)
        item.original[3].add(row, at)
    item.original[-1][0] = at + timedelta(seconds=1)
    assert WatchRunner(item.watch, item.original[1], item.original[2], item.original[4].source).tick()["completed"]
    assert item.backends[COMPRESSOR].runner.tick(now=item.original[-1][0])["completed"] == 1
    lease = item.store.acquire(item.config)
    candidate = item.store.source_page(item.config, lease)[0]
    context, _, _ = item.runner._candidate_context(candidate, item.original[-1][0])
    assert context["previous_assessment"] == previous_assessment_summary(
        previous, expected_watch_id=COMPRESSOR, expected_run_id=RUN,
        expected_pack_sha256=item.config.approved_pack_sha256,
        expected_profile_sha256=item.config.profile_sha256, reference_time=context["reference_time"])
    assert len(context["previous_assessment"]) == 8
    assert context["previous_assessment"]["assessment_sha256"] == digest(previous)
    item.store.release(item.config, lease)


def test_wrong_profile_name_hash_or_pack_never_authorizes_compressor(compressor_pipeline):
    config = compressor_pipeline.config
    for change in ({"agent_name": "midstream-watch"},
                   {"profile_sha256": profile_identity("3")["sha256"]},
                   {"approved_pack_sha256": compressor_pipeline.backends[PUMP].config.pack_identity}):
        with pytest.raises(ContractError):
            replace(config, **change)
