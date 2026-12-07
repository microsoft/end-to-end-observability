"""Adversarial reactive tests on the real retained M1/M2/output SQLite pipeline."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest, iso, strict_json, utc
from agentic_itops.consumer.storage_contract import IntegrityConflict, LostLease
from agentic_itops.watch_reactive.candidate import eligibility
from agentic_itops.watch_reactive.config import ReactiveAuthority, WatchReactiveConfig
from agentic_itops.watch_reactive.executor import CandidateEvidence, JournalTransport, PinnedEvidenceBackends
from agentic_itops.watch_reactive.runner import WatchReactiveRunner
from agentic_itops.watch_reactive.runtime import WatchReactiveBackend, validate_request
from agentic_itops.watch_reactive.store import SqliteWatchReactiveStore
from tests.test_watch_outputs_store import case_pipeline, collector_setup
from tests.test_watch_notifications_store import advance


@pytest.fixture
def reactive(case_pipeline):
    item = case_pipeline
    assert item.runner.tick()["material_revisions"] == 1
    now = item.clock[0]
    authority = ReactiveAuthority(
        digest("activation"), digest("build"), digest(item.config.scope.document()),
        item.config.identity, item.config.analysis_config.pack_identity,
        iso(now - timedelta(seconds=120)), iso(now + timedelta(minutes=30)),
        iso(now - timedelta(seconds=120)), 9900000000, digest("existing-month-policy"))
    config = WatchReactiveConfig(item.config, enabled=True, execution_enabled=True, authority=authority)
    store = SqliteWatchReactiveStore(item.store.path, clock=lambda: item.clock[0])
    store.migrate()
    assert store.claim(config) is None
    advance(item)
    now = item.clock[0]
    with store.transaction() as cursor:
        case_id = cursor.execute("SELECT case_id FROM WatchOutputCases").fetchone()[0]
        head, snapshot, revision = store._source(cursor, config, case_id)
        assert eligibility(config, head, snapshot, revision, now) == "eligible"
    return SimpleNamespace(config=config, store=store, output=item, clock=item.clock)


def test_original_bound_case_claim_and_durable_dedup(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    assert claim is not None
    candidate = item.store.candidate(item.config, claim)
    assert candidate["watch_provenance"]["case_id"] == claim["case_id"]
    assert candidate["watch_provenance"]["operator_requested"] is False
    assert "trigger" not in candidate
    assert candidate["IsSynthetic"] is True and candidate["execution_allowed"] is False
    assert all(ref["source_sha256"] == digest(row)
               for ref, row in zip(candidate["evidence_refs"], candidate["observations"]))
    assert {row["EntityId"] for row in candidate["observations"]} == {
        item.config.output_config.analysis_config.pack.entity_id}
    assert len(candidate["observations"]) < 2000
    for _ in range(3):
        assert item.store.claim(item.config) is None
    restarted = SqliteWatchReactiveStore(item.store.path, clock=lambda: item.clock[0])
    restarted.migrate()
    assert restarted.claim(item.config) is None
    with closing(sqlite3.connect(item.store.path)) as db:
        assert db.execute("SELECT COUNT(*) FROM WatchReactiveInvestigations").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM WatchReactiveDecisions").fetchone()[0] == 1


def test_parallel_claims_atomically_allow_only_one(reactive):
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(lambda _: reactive.store.claim(reactive.config), range(4)))
    assert sum(item is not None for item in claims) == 1


def test_old_material_case_cannot_enroll_on_recent_reference(reactive):
    item = reactive
    authority = replace(item.config.authority,
                        activation_id=digest("new-activation"),
                        enrollment_watermark=iso(item.clock[0] - timedelta(seconds=1)))
    config = replace(item.config, authority=authority)
    assert item.store.claim(config) is None
    assert item.store.claim(config) is None
    with closing(sqlite3.connect(item.store.path)) as db:
        decision = strict_json(db.execute("SELECT body FROM WatchReactiveDecisions").fetchone()[0])
    assert decision["reason"] in ("before_enrollment_watermark", "observations_before_enrollment_watermark")


def test_current_numerical_reference_does_not_hide_old_observed_events(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    with item.store.transaction() as cursor:
        head, snapshot, revision = item.store._source(cursor, item.config, claim["case_id"])
    # Pure decision test: source binding checks are exercised separately by claims.
    for row in snapshot["rows"]:
        row["ObservedAt"] = iso(item.clock[0] - timedelta(minutes=20))
    head["projection"]["source"]["reference_time"] = iso(item.clock[0])
    assert eligibility(item.config, head, snapshot, revision, item.clock[0]) == "observations_stale_or_future"


@pytest.mark.parametrize("state", ["unknown", "recovery_observed", "no_current_concern"])
def test_non_active_never_triggers(reactive, state):
    item = reactive
    claim = item.store.claim(item.config)
    with item.store.transaction() as cursor:
        head, snapshot, revision = item.store._source(cursor, item.config, claim["case_id"])
    head["projection"]["observed"]["condition"] = state
    assert eligibility(item.config, head, snapshot, revision, item.clock[0]) == "condition_not_active"


def test_expiry_and_execution_switch_fence_every_call(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    item.store.intent(item.config, claim)
    transport = Mock()
    transport.respond.return_value = {"status": "completed"}
    current = [item.config]

    def guard():
        return item.store.guard(current[0], claim)
    wrapped = JournalTransport(transport, item.store, item.config, claim, guard)
    agent = SimpleNamespace(reference=SimpleNamespace(extra_body=lambda: {"agent_reference": "unit"}))
    wrapped.respond(agent, [], 1, 5)
    current[0] = replace(item.config, execution_enabled=False)
    with pytest.raises(ContractError):
        wrapped.respond(agent, [], 1, 5)
    assert transport.respond.call_count == 1
    current[0] = item.config
    item.clock[0] += timedelta(seconds=item.config.lease_seconds)
    with pytest.raises(LostLease):
        wrapped.respond(agent, [], 1, 5)
    assert transport.respond.call_count == 1


def test_paid_intent_precedes_provider_and_unknown_never_retries(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    item.store.intent(item.config, claim)
    agent = SimpleNamespace(reference=SimpleNamespace(extra_body=lambda: {}))

    def provider(*args):
        # A separate reader succeeds: no network-spanning transaction.
        with closing(sqlite3.connect(item.store.path)) as db:
            assert db.execute("SELECT COUNT(*) FROM WatchReactiveCalls").fetchone()[0] == 1
            assert strict_json(db.execute("SELECT body FROM WatchReactiveInvestigations").fetchone()[0])[
                "invocation_intent"] is True
        raise TimeoutError("unknown provider result")
    transport = SimpleNamespace(respond=provider)
    wrapped = JournalTransport(transport, item.store, item.config, claim,
                               lambda: item.store.guard(item.config, claim))
    with pytest.raises(TimeoutError):
        wrapped.respond(agent, [], 10, 5)
    assert item.store.finish(item.config, claim, "failed")["state"] == "uncertain"
    assert item.store.claim(item.config) is None
    assert item.store.claim(item.config) is None


def test_abandoned_claim_becomes_uncertain_without_retry(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    item.store.intent(item.config, claim)
    item.clock[0] += timedelta(seconds=item.config.lease_seconds + 1)
    assert item.store.claim(item.config) is None
    value = item.store.read_investigation(item.config, claim["investigation_id"])
    assert value["investigation"]["state"] == "uncertain"
    assert value["investigation"]["error"] == "lease_expired_no_automatic_retry"


def test_partial_stages_retained_and_read_after_expiry(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    item.store.event(item.config, claim, "stage_validated", {
        "agent": "triage-dedup", "output": {"summary": "retained", "execution_allowed": False}})
    item.store.event(item.config, claim, "stage_failed", {
        "agent": "rca-investigator", "error": ValueError("PRIVATE raw provider body")})
    item.store.finish(item.config, claim, "failed", "AgentFailure")
    item.clock[0] = utc(item.config.authority.expires_at) + timedelta(seconds=1)
    backend = WatchReactiveBackend(item.config, item.store)
    result = backend.invoke("read_investigation", {"investigation_id": claim["investigation_id"]})
    assert result["investigation"]["state"] == "failed"
    assert result["stages"][0]["kind"] == "stage_validated"
    assert "PRIVATE" not in canonical(result).decode()
    failure = strict_json(result["stages"][1]["content_json_chunk"])
    assert failure["diagnostic"] == {"exception_class": "unclassified", "boundary": "agent_execution"}
    assert backend.invoke("status", {})["current_execution_authorized"] is False


def test_stage_pagination_below_gateway_limit_and_foreign_cursor_rejected(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    expected = {}
    for index in range(8):
        payload = {"agent": "unit", "output": "😀\\\"" * 13000, "index": index}
        expected[digest(payload)] = payload
        item.store.event(item.config, claim, "stage_validated", payload)
    backend = WatchReactiveBackend(item.config, item.store)
    after, seen, events = None, [], {}
    while True:
        args = {"investigation_id": claim["investigation_id"], "limit": 20}
        if after:
            args["after"] = after
        page = backend.invoke("read_investigation", args)
        assert len(canonical(page)) <= 126976
        seen.extend(record["stage_id"] for record in page["stages"])
        for record in page["stages"]:
            events.setdefault(record["event_sha256"], []).append(record)
        after = page["next"]
        if after is None:
            break
    assert len(seen) == len(set(seen)) and len(seen) > 20
    assert events.keys() == expected.keys()
    for identity, records in events.items():
        assert len(records) == records[0]["parts"] >= 3
        assert [record["part"] for record in records] == list(range(1, len(records) + 1))
        assert all(record["content_json_chunk"] for record in records)
        serialized = "".join(record["content_json_chunk"] for record in records)
        assert serialized.encode("utf-8") == canonical(expected[identity])
        restored = strict_json(serialized)
        assert restored == expected[identity]
        assert digest(restored) == identity
    with pytest.raises(ContractError):
        backend.invoke("read_investigation", {"investigation_id": claim["investigation_id"],
                                              "after": digest("foreign-stage")})


def test_disabled_admission_and_execution_are_independent(reactive):
    item = reactive
    executor = Mock(side_effect=AssertionError("no provider"))
    disabled = replace(item.config, enabled=False)
    assert WatchReactiveRunner(disabled, None, executor).tick()["status"] == "disabled"
    paused = replace(item.config, execution_enabled=False)
    runner = WatchReactiveRunner(paused, item.store, executor, build_guard=lambda _: None)
    result = runner.tick()
    assert result["status"] == "blocked"
    executor.assert_not_called()
    assert item.store.claim(item.config) is None


def test_no_runtime_authority_factory_constructs_no_sql_or_identity(reactive):
    from agentic_itops.watch_reactive.runtime import create_backend, load_configuration
    from agentic_itops.watch_scopes import COMPRESSOR
    config = replace(reactive.config, authority=None, enabled=False, execution_enabled=False)
    with patch("agentic_itops.watch_reactive.runtime.load_configuration", return_value=config), \
            patch("agentic_itops.watch_reactive.runtime.verify_sql_native_runtime",
                  side_effect=AssertionError("disabled SQL construction")):
        backend = create_backend({})
    assert backend.invoke("status", {})["persisted_state_loaded"] is False
    assert backend.invoke("investigations", {})["investigations"] == []
    assert backend.tick()["status"] == "disabled"
    with patch("agentic_itops.watch_reactive.runtime.select_environment", return_value=(COMPRESSOR, {})), \
            patch("agentic_itops.watch_reactive.runtime.output_configuration",
                  return_value=reactive.config.output_config):
        scoped = load_configuration({"ITOPS_WATCH_REACTIVE_ENABLED": "true"})
    assert scoped.enabled is False and scoped.authority is None


@pytest.mark.parametrize("operation,body", [
    ("status", {"run_id": "invented"}),
    ("investigations", {"limit": True}), ("investigations", {"limit": 21}),
    ("investigations", {"case_id": "*"}), ("read_investigation", {}),
    ("read_investigation", {"investigation_id": digest("ok"), "after": "invented"}),
    ("execute", {}),
])
def test_closed_model_free_request_contract(operation, body):
    with pytest.raises(ContractError):
        validate_request(operation, body)


def test_candidate_severity_is_deterministic_relative_departure():
    from agentic_itops.watch_reactive.candidate import assigned_severity
    item = lambda change: {"relative_change": change}
    assert assigned_severity([]) is None
    assert assigned_severity([item(None)]) is None
    assert assigned_severity([item(0.1)]) == "low"
    assert assigned_severity([item(0.1), item(0.76)]) == "medium"
    assert assigned_severity([item(1.2)]) == "high"


def test_candidate_evidence_and_tools_reject_substitutions(reactive):
    from agentic_itops.runtime import WorkflowContext
    item = reactive
    claim = item.store.claim(item.config)
    candidate = item.store.candidate(item.config, claim)
    evidence = CandidateEvidence(claim, candidate)
    assert strict_json(evidence.read(evidence.reference)) == candidate
    with pytest.raises(ContractError):
        evidence.read(replace(evidence.reference, sha256=digest("not-the-candidate")))
    tools = PinnedEvidenceBackends(candidate)
    context = WorkflowContext(claim["investigation_id"], candidate)
    rows = tools.call("runKqlQuery", context)
    assert rows["row_count"] == len(candidate["observations"])
    assert "watch_snapshot" in rows["query_authority"]
    resource = tools.call("getResourceContext", context)
    assert resource["status"] == "found" and resource["resources"] == [candidate["asset_context"]]
    assert candidate["asset_context"]["entity_id"] == candidate["target"]["entity_id"]
    assert tools.call("getRecentChanges", context)["status"] == "not_applicable"
    detector = candidate["detector"]
    assert detector["signals"] and detector["unit"] == detector["baseline"]["unit"]
    assert candidate["severity"] in ("low", "medium", "high")
    assert candidate["severity_basis"].startswith("watch_pack_relative_departure_v1")
    context.candidate = {**candidate, "incident_id": "substituted"}
    with pytest.raises(ContractError):
        tools.call("runKqlQuery", context)


@pytest.mark.parametrize("reason", ["activation_limit", "hourly_limit", "cooldown"])
def test_atomic_strict_small_admission_limits(reactive, reason):
    item = reactive
    with item.store.transaction() as cursor:
        case_id = cursor.execute("SELECT case_id FROM WatchOutputCases").fetchone()[0]
        for index in range(1 if reason == "cooldown" else 2):
            body = {"state": "completed", "IsSynthetic": True, "execution_allowed": False}
            cursor.execute(
                "INSERT INTO WatchReactiveInvestigations "
                "(investigation_id,watch_id,case_id,activation_id,created_at,lease_until,state,"
                "body,body_sha256,candidate_body) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (digest(["prior", index]), item.config.watch_id,
                 case_id if reason == "cooldown" else digest("other-case"),
                 item.config.authority.activation_id if reason == "activation_limit" else digest("prior-activation"),
                 iso(item.clock[0] - timedelta(seconds=1)), iso(item.clock[0]),
                 "completed", canonical(body).decode(), digest(body), "{}"))
    assert item.store.claim(item.config) is None
    with closing(sqlite3.connect(item.store.path)) as db:
        decision = strict_json(db.execute("SELECT body FROM WatchReactiveDecisions").fetchone()[0])
    assert decision["reason"] == reason


def test_cannot_raise_bounds_or_mutate_immutable_candidate_or_stage(reactive):
    item = reactive
    for key, value in (("max_per_activation", 25), ("max_per_hour", 5), ("max_per_tick", 5),
                       ("freshness_seconds", 1801), ("lease_seconds", 1801), ("cooldown_seconds", 0),
                       ("max_per_hour", True)):
        with pytest.raises(ContractError):
            replace(item.config, **{key: value})
    claim = item.store.claim(item.config)
    item.store.event(item.config, claim, "stage_started", {"agent": "triage-dedup"})
    for statement in (
        "UPDATE WatchReactiveInvestigations SET candidate_body='{}'",
        "DELETE FROM WatchReactiveInvestigations",
        "UPDATE WatchReactiveDecisions SET body='{}'",
        "DELETE FROM WatchReactiveStages",
    ):
        with closing(sqlite3.connect(item.store.path)) as db:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement)
            db.rollback()


def test_new_activation_fences_predecessor_even_if_old_process_configuration_stays(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    item.store.intent(item.config, claim)
    replacement = replace(item.config, authority=replace(
        item.config.authority, activation_id=digest("replacement-activation")))
    assert item.store.claim(replacement) is None
    with pytest.raises(ContractError, match="enrollment_superseded"):
        item.store.guard(item.config, claim)
    assert item.store.claim(replacement) is None


def test_changed_source_authority_blocks_next_provider_call(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    item.store.intent(item.config, claim)
    with closing(sqlite3.connect(item.store.path)) as db, db:
        db.execute("UPDATE WatchAnalysisRuns SET body=json_set(body,'$.last_error','changed')")
    provider = Mock()
    transport = JournalTransport(provider, item.store, item.config, claim,
                                 lambda: item.store.guard(item.config, claim))
    agent = SimpleNamespace(reference=SimpleNamespace(extra_body=lambda: {}))
    with pytest.raises(IntegrityConflict):
        transport.respond(agent, [], 1, 5)
    provider.respond.assert_not_called()


def test_returned_provider_with_unknown_usage_remains_uncertain(reactive):
    from agentic_itops.foundry_contracts import AgentVersionReference
    item = reactive
    claim = item.store.claim(item.config)
    item.store.intent(item.config, claim)
    call_id = item.store.call_intent(item.config, claim, "model", digest("input"))
    item.store.call_finished(item.config, claim, call_id)
    ledger = item.output.source.ledger
    ledger.open_workflow(claim["investigation_id"])
    ledger.reserve(claim["investigation_id"], "uncertain-usage",
                   AgentVersionReference("triage-dedup", "4"), digest("request"))
    ledger.settle("uncertain-usage")
    before = ledger.inspect_month()["accounted_nanodollars"]
    assert item.store.finish(item.config, claim, "failed")["state"] == "uncertain"
    assert ledger.inspect_month()["accounted_nanodollars"] == before
    assert ledger.inspect_workflow(claim["investigation_id"])["call_states"]["unknown"] == 1


def test_guard_throttles_full_pinned_source_reverification(reactive, monkeypatch):
    item = reactive
    monkeypatch.setattr(type(item.store), "SOURCE_RECHECK_SECONDS", 60)
    calls = []
    original = type(item.store)._pinned_source
    monkeypatch.setattr(type(item.store), "_pinned_source",
                        lambda self, *args: (calls.append(1), original(self, *args))[1])
    claim = item.store.claim(item.config)
    item.store.intent(item.config, claim)
    first = len(calls)
    assert first == 1
    item.store.guard(item.config, claim)
    item.store.guard(item.config, claim)
    assert len(calls) == first
    item.clock[0] += timedelta(seconds=61)
    item.store.guard(item.config, claim)
    assert len(calls) == first + 1
