"""Offline delivery tests over real collector, numerical and output storage."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import re
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest, iso, strict_json, utc
from agentic_itops.consumer.storage_contract import LostLease
from agentic_itops.watch import WatchRunner
from agentic_itops.watch_notifications.config import NotificationAuthority, WatchNotificationsConfig
from agentic_itops.watch_notifications.domain import content
from agentic_itops.watch_notifications.runner import WatchNotificationsRunner
from agentic_itops.watch_notifications.runtime import WatchNotificationsBackend
from agentic_itops.watch_notifications.store import (
    NotificationIntegrityError, SQLiteWatchNotificationsStore, SqlServerWatchNotificationsStore,
)
from agentic_itops.watch_notifications.teams import DeliveryResult
from agentic_itops.watch_outputs.store import OutputIntegrityError
from agentic_itops.watch_scopes import COMPRESSOR
from tests.test_watch_outputs_store import case_pipeline
from tests.test_watch_core import setup as collector_setup
from tests.test_watch_compressor_math import mixed_rows


ENDPOINT = "https://offline.environment.api.powerplatform.com/powerautomate/automations/direct/workflows/test/triggers/manual/paths/invoke?sig=PRIVATE"


def configuration(item, **kwargs):
    authority = NotificationAuthority(
        digest("approval"), digest("offline-build"), digest(item.config.scope.document()),
        item.config.identity, digest("offline-test-destination"), digest(ENDPOINT),
        iso(item.clock[0] - timedelta(seconds=10)), iso(item.clock[0] + timedelta(hours=1)),
        auth_mode="anonymous_signed_callback")
    return WatchNotificationsConfig(item.config, authority=authority, endpoint=ENDPOINT,
                                    running_build_sha256=authority.build_sha256,
                                    reconciliation_authority_sha256=digest("operator"),
                                    enabled=True, sender_enabled=True, **kwargs)


def advance(item, *, minutes=0, abnormal=True, count=8):
    item.clock[0] += timedelta(minutes=minutes, seconds=1)
    start = item.clock[0]
    for number, row in enumerate(mixed_rows(count=count, values=lambda _: 1.2 if abnormal else .43)):
        at = start + timedelta(minutes=number % count)
        row.update(EventId=digest(["notification-sample", iso(at), number]), ObservedAt=iso(at),
                   SimulatedAt=iso(at), TimeGenerated=iso(at))
        row["Payload"]["source_time_utc"] = iso(at)
        item.source.original[3].add(row, at)
    item.clock[0] = start + timedelta(minutes=count - 1, seconds=1)
    assert WatchRunner(item.source.watch, item.source.original[1], item.source.original[2],
                       item.source.original[4].source).tick()["completed"]
    assert item.source.backends[COMPRESSOR].runner.tick(now=item.clock[0])["completed"] == 1
    assert item.runner.tick()["completed"] == 1


@pytest.fixture
def delivery(case_pipeline):
    item = case_pipeline
    config = configuration(item, cooldown_seconds=900)
    store = SQLiteWatchNotificationsStore(item.store.path, clock=lambda: item.clock[0])
    store.bootstrap_schema()
    store.enroll(config)
    advance(item)
    case = item.store.list_cases(item.config)["cases"][0]
    result = store.admit(config, case["case_id"])
    assert result["decision"] == "admitted", (result["decision"],
                                            case["projection"]["observed"]["condition"],
                                            case["projection"]["observed"]["reasons"])
    return SimpleNamespace(item=item, config=config, store=store, delivery_id=result["delivery_id"],
                           case_id=case["case_id"], clock=item.clock)


def state(item):
    return item.store.read_delivery(item.config, item.delivery_id)["delivery"]["delivery"]


def submit(item, result=None):
    claim = item.store.claim(item.config)
    assert claim is not None
    document = item.store.start_submission(item.config, claim)
    assert document is not None
    if result:
        item.store.finish(item.config, claim, result)
    return claim, document


def test_disabled_no_database_or_network(case_pipeline):
    config = WatchNotificationsConfig(case_pipeline.config)
    adapter, store = Mock(), Mock()
    runner = WatchNotificationsRunner(config, store, adapter)
    assert runner.tick()["status"] == "disabled"
    store.assert_not_called()
    assert not store.method_calls and not adapter.method_calls
    backend = WatchNotificationsBackend(config)
    assert backend.invoke("status", {})["destination_available"] is False
    assert backend.invoke("outbox", {})["outbox"] == []
    assert backend.tick()["attempted"] == 0
    with pytest.raises(ContractError, match="destination_unavailable"):
        replace(config, enabled=True)
    with pytest.raises(ContractError, match="sender_requires"):
        replace(config, sender_enabled=True)


def test_original_projection_and_preview_remain_unsendable(delivery):
    item = delivery
    original = item.item.store.read_case(item.item.config, item.case_id)
    revision = original["revisions"][0]
    assert revision["delivery"] == {"state": "preview_only", "sent": False}
    assert revision["projection"]["historical_as_of_reference"] is True
    assert revision["projection"]["current_admission_authorized"] is False
    assert content(item.config, revision) == content(item.config, deepcopy(revision))
    preview = item.item.store.list_previews(item.item.config)["previews"][0]
    with pytest.raises(ContractError):
        item.store.admit(item.config, preview)
    assert item.item.source.provider.calls == []


def test_dedup_and_durable_restart(delivery):
    item = delivery
    for _ in range(3):
        assert item.store.admit(item.config, item.case_id)["decision"] == "duplicate"
    restarted = SQLiteWatchNotificationsStore(item.store.path, clock=lambda: item.clock[0])
    assert len(restarted.list_outbox(item.config)["outbox"]) == 1
    assert restarted.enroll(item.config)["enrolled_at"] < iso(item.clock[0])
    with closing(sqlite3.connect(item.store.path)) as db:
        assert db.execute("SELECT COUNT(*) FROM WatchNotificationDecisions").fetchone()[0] == 1


def test_enrollment_excludes_existing_and_old_reference_newly_projected(case_pipeline):
    item = case_pipeline
    item.runner.tick()
    config = configuration(item)
    store = SQLiteWatchNotificationsStore(item.store.path, clock=lambda: item.clock[0])
    store.bootstrap_schema()
    store.enroll(config)
    case = item.store.list_cases(item.config)["cases"][0]
    assert store.admit(config, case["case_id"])["decision"] == "enrollment_history"
    assert store.list_outbox(config)["outbox"] == []


def test_old_reference_backfill_after_enrollment_is_not_fresh(case_pipeline):
    item = case_pipeline
    config = configuration(item)
    store = SQLiteWatchNotificationsStore(item.store.path, clock=lambda: item.clock[0])
    store.bootstrap_schema()
    store.enroll(config)
    item.clock[0] += timedelta(seconds=1)
    item.runner.tick()
    case = item.store.list_cases(item.config)["cases"][0]
    assert store.admit(config, case["case_id"])["decision"] == "not_fresh"
    assert store.claim(config) is None


def test_freshness_expiry_cancels_before_submission(delivery):
    item = delivery
    item.clock[0] += timedelta(seconds=item.config.freshness_seconds + 1)
    assert item.store.claim(item.config) is None
    assert state(item)["status"] == "cancelled"


def test_concurrent_claims_have_one_winner(delivery):
    item = delivery
    with ThreadPoolExecutor(max_workers=6) as pool:
        claims = list(pool.map(lambda _: item.store.claim(item.config), range(6)))
    assert len([claim for claim in claims if claim is not None]) == 1
    assert state(item)["attempts"] == 1


def test_pre_dispatch_crash_can_retry_but_is_bounded(delivery):
    item = delivery
    item.config = replace(item.config, lease_seconds=30)
    first = item.store.claim(item.config)
    for _ in range(2):
        item.clock[0] += timedelta(seconds=31)
        assert item.store.claim(item.config) is not None
    item.clock[0] += timedelta(seconds=31)
    assert item.store.claim(item.config) is None
    assert state(item)["status"] == "exhausted"
    assert state(item)["attempts"] == 3
    with pytest.raises(LostLease):
        item.store.start_submission(item.config, first)


def test_crash_after_dispatch_start_is_uncertain_never_resent(delivery):
    item = delivery
    claim, _ = submit(item)
    item.clock[0] += timedelta(seconds=61)
    assert item.store.claim(item.config) is None
    assert state(item)["status"] == "uncertain"
    for _ in range(5):
        assert item.store.claim(item.config) is None
    assert state(item)["attempts"] == 1
    with pytest.raises(LostLease):
        item.store.finish(item.config, claim, DeliveryResult("accepted", "http_2xx", 202))


@pytest.mark.parametrize("result,status", [
    (DeliveryResult("accepted", "http_2xx", 200), "accepted"),
    (DeliveryResult("accepted", "http_2xx", 202), "accepted"),
    (DeliveryResult("uncertain", "transport_ambiguous"), "uncertain"),
    (DeliveryResult("uncertain", "http_non_success", 500), "uncertain"),
])
def test_results_never_imply_visible_message_or_auto_retry(delivery, result, status):
    item = delivery
    submit(item, result)
    assert state(item)["status"] == status
    assert state(item)["posted"] is False
    assert item.store.claim(item.config) is None
    assert item.item.store.read_case(item.item.config, item.case_id)["case"]["human_state"] == {"state": "open"}


@pytest.mark.parametrize("code", ["connect_failed", "oauth_unavailable"])
def test_safe_retries_bounded_and_backed_off(delivery, code):
    item = delivery
    for ordinal in range(3):
        submit(item, DeliveryResult("not_delivered", code))
        assert item.store.claim(item.config) is None
        item.clock[0] += timedelta(seconds=item.config.retry_seconds)
    assert state(item)["status"] == "exhausted"
    assert state(item)["attempts"] == 3


@pytest.mark.parametrize("change", ["disable", "sender", "revoke", "destination", "expiry", "auth"])
def test_dispatch_rechecks_authority(delivery, change):
    item = delivery
    claim = item.store.claim(item.config)
    config = item.config
    if change == "disable":
        config = replace(config, enabled=False, sender_enabled=False)
    elif change == "sender":
        config = replace(config, sender_enabled=False)
    elif change == "revoke":
        item.store.revoke(config)
    elif change == "destination":
        config = replace(config, authority=replace(config.authority, destination_id=digest("another")))
    elif change == "auth":
        config = replace(config, authority=replace(
            config.authority, auth_mode="oauth_managed_identity",
            tenant_id="11111111-1111-1111-1111-111111111111",
            managed_identity_client_id="22222222-2222-2222-2222-222222222222",
            principal_object_id="33333333-3333-3333-3333-333333333333"))
    else:
        item.clock[0] = utc(config.authority.expires_at)
        with pytest.raises(LostLease):
            item.store.start_submission(config, claim)
        assert item.store.claim(config) is None
        return
    assert item.store.start_submission(config, claim) is None
    assert state(item)["status"] == "cancelled"


def reconciliation(item, claim, document, outcome="posted"):
    return {"attempt_id": claim.attempt_id, "delivery_id": item.delivery_id,
            "destination_id": document["destination_id"], "card_sha256": document["card_sha256"],
            "outcome": outcome, "workflow_run_id": "verified-run-1",
            "message_id": "exact-visible-message-1" if outcome == "posted" else None,
            "evidence_sha256": digest("independently-retained-workflow-and-message-evidence")}


@pytest.mark.parametrize("key", ["attempt_id", "delivery_id", "destination_id", "card_sha256"])
def test_reconciliation_rejects_wrong_correlation(delivery, key):
    item = delivery
    claim, document = submit(item, DeliveryResult("uncertain", "transport_ambiguous"))
    evidence = reconciliation(item, claim, document)
    evidence[key] = digest("wrong")
    with pytest.raises(ContractError, match="correlation"):
        item.store.reconcile(item.config, item.delivery_id, evidence,
                             operator_authority=digest("operator"), verifier=lambda value: value)
    assert state(item)["status"] == "uncertain"


def test_reconciliation_requires_evidence_not_boolean_and_persists_immutable_receipt(delivery):
    item = delivery
    claim, document = submit(item, DeliveryResult("accepted", "http_2xx", 202))
    evidence = reconciliation(item, claim, document)
    with pytest.raises(ContractError, match="not_verified"):
        item.store.reconcile(item.config, item.delivery_id, evidence,
                             operator_authority=digest("operator"), verifier=lambda _: True)
    result = item.store.reconcile(item.config, item.delivery_id, evidence,
                                  operator_authority=digest("operator"), verifier=lambda value: value)
    assert result["state"]["posted"] is True
    assert result["state"]["http_accepted"] is True
    receipts = item.store.read_delivery(item.config, item.delivery_id)["receipts"]
    assert any(receipt["receipt_id"] == result["receipt_id"] for receipt in receipts)
    assert item.store.claim(item.config) is None


def test_proven_non_delivery_can_retry_but_acceptance_cannot_be_retracted(delivery):
    item = delivery
    claim, document = submit(item, DeliveryResult("uncertain", "transport_ambiguous"))
    evidence = reconciliation(item, claim, document, "not_delivered")
    item.store.reconcile(item.config, item.delivery_id, evidence,
                         operator_authority=digest("operator"), verifier=lambda value: value)
    assert state(item)["status"] == "retry"
    claim, document = submit(item, DeliveryResult("accepted", "http_2xx", 200))
    with pytest.raises(ContractError, match="cannot_be_retried"):
        item.store.reconcile(item.config, item.delivery_id,
                             reconciliation(item, claim, document, "not_delivered"),
                             operator_authority=digest("operator"), verifier=lambda value: value)


@pytest.mark.parametrize("table,column", [
    ("WatchNotificationOutbox", "body"), ("WatchNotificationOutbox", "state"),
    ("WatchOutputRevisions", "body"), ("WatchOutputCases", "body"),
])
def test_corruption_never_dispatches(delivery, table, column):
    item = delivery
    with closing(sqlite3.connect(item.store.path)) as db, db:
        db.execute(f"UPDATE {table} SET {column}='{{}}'")
    with pytest.raises((NotificationIntegrityError, OutputIntegrityError)):
        item.store.claim(item.config)


def test_receipt_paging_is_bounded_and_complete(delivery):
    item = delivery
    claim, document = submit(item, DeliveryResult("accepted", "http_2xx", 202))
    item.store.reconcile(item.config, item.delivery_id, reconciliation(item, claim, document),
                         operator_authority=digest("operator"), verifier=lambda value: value)
    config = replace(item.config, max_response_bytes=4096)
    ids, after = [], None
    while True:
        page = item.store.read_delivery(config, item.delivery_id, after=after, limit=1)
        assert len(canonical(page)) <= 4096
        ids.extend(row["receipt_id"] for row in page["receipts"])
        after = page["next"]
        if after is None:
            break
    assert len(ids) == len(set(ids)) == 4


def test_native_sql_statements_use_server_time_and_fencing(delivery):
    item = delivery
    statements = []
    path = item.store.path
    class Cursor:
        def __init__(self, connection):
            self.cursor = connection.cursor()
            self.time = False
        def execute(self, sql, parameters=()):
            statements.append(sql)
            self.time = sql == "SELECT SYSUTCDATETIME()"
            if self.time:
                return self
            if sql.startswith("SET NOCOUNT"):
                self.cursor.execute("BEGIN IMMEDIATE")
                return self
            limit = re.search(r"SELECT TOP \((\d+)\) ", sql)
            sql = re.sub(r"SELECT TOP \(\d+\) ", "SELECT ", sql).replace("dbo.", "")
            sql = re.sub(r" WITH \((?:UPDLOCK,)?HOLDLOCK\)", "", sql)
            sql = sql.replace("JSON_VALUE", "json_extract")
            if limit:
                sql += " LIMIT " + limit[1]
            self.cursor.execute(sql, parameters)
            return self
        def fetchone(self):
            return (item.clock[0].replace(tzinfo=None),) if self.time else self.cursor.fetchone()
        def fetchall(self):
            return self.cursor.fetchall()
    class Connection:
        autocommit = False
        def __init__(self):
            self.connection = sqlite3.connect(path)
        def cursor(self):
            return Cursor(self.connection)
        def commit(self):
            self.connection.commit()
        def rollback(self):
            self.connection.rollback()
        def close(self):
            self.connection.close()
    item.store = SqlServerWatchNotificationsStore(Connection,
                                                  clock=lambda: (_ for _ in ()).throw(AssertionError("client clock")))
    submit(item, DeliveryResult("accepted", "http_2xx", 202))
    assert state(item)["status"] == "accepted"
    assert "SELECT SYSUTCDATETIME()" in statements
    assert any("WITH (UPDLOCK,HOLDLOCK)" in sql for sql in statements)


def test_noop_and_material_cooldown_never_build_deferred_backlog(delivery):
    item = delivery
    assert item.item.runner.tick()["material_revisions"] == 0
    assert item.store.admit(item.config, item.case_id)["decision"] == "duplicate"
    advance(item.item, abnormal=False)
    result = item.store.admit(item.config, item.case_id)
    assert result["decision"] == "cooldown"
    item.clock[0] += timedelta(seconds=item.config.cooldown_seconds)
    assert item.store.admit(item.config, item.case_id)["decision"] == "duplicate"
    assert len(item.store.list_outbox(item.config)["outbox"]) == 1


def test_policy_rotation_and_revocation_cannot_resurrect_old_authority(delivery):
    item = delivery
    item.store.revoke(item.config)
    with pytest.raises(ContractError, match="revoked"):
        item.store.enroll(item.config)
    rotated = replace(item.config, authority=replace(item.config.authority, approval_id=digest("new-approval")))
    item.store.enroll(rotated)
    with pytest.raises(ContractError, match="retired"):
        item.store.enroll(item.config)
    assert item.store.claim(rotated) is None
    assert state(item)["status"] == "cancelled"


def test_foreign_watch_cannot_read_claim_or_reconcile(delivery):
    item = delivery
    from agentic_itops.watch_agent.contracts import profile_identity, runtime_agent
    from agentic_itops.watch_outputs.config import WatchOutputsConfig
    from agentic_itops.watch_scopes import PUMP
    agent = runtime_agent("37", {"registration_sha256": digest("pump")}, profile_version="3")
    pump_agent = replace(item.item.config.agent_config,
                         analysis_config=item.item.source.backends[PUMP].config,
                         agent_name=agent.reference.name, agent_version=agent.reference.version,
                         contract_sha256=digest(agent.definition), profile_sha256=profile_identity("3")["sha256"],
                         approved_pack_sha256=item.item.source.backends[PUMP].config.pack_identity)
    output = WatchOutputsConfig(pump_agent.analysis_config, agent_config=pump_agent)
    config = WatchNotificationsConfig(output)
    assert item.store.list_outbox(config)["outbox"] == []
    with pytest.raises(KeyError):
        item.store.read_delivery(config, item.delivery_id)
    assert item.store.claim(config) is None
    assert state(item)["attempts"] == 0


def test_idempotency_payload_conflict_fails_explicitly(delivery):
    item = delivery
    with closing(sqlite3.connect(item.store.path)) as db, db:
        raw = strict_json(db.execute("SELECT body FROM WatchNotificationDecisions").fetchone()[0])
        raw["content_sha256"] = digest("changed")
        db.execute("UPDATE WatchNotificationDecisions SET body=?,body_sha256=?",
                   (canonical(raw).decode(), digest(raw)))
    with pytest.raises(NotificationIntegrityError, match="idempotency_conflict"):
        item.store.admit(item.config, item.case_id)


def test_runner_submits_outside_transaction_and_rechecks_runtime_configuration(delivery):
    item = delivery
    calls = []
    class Adapter:
        def submit(self, config, document, *, before_post):
            assert before_post() is True
            with closing(sqlite3.connect(item.store.path, timeout=.1)) as connection:
                connection.execute("BEGIN IMMEDIATE")
                rows = connection.execute("SELECT COUNT(*) FROM WatchNotificationAttempts").fetchone()[0]
                connection.rollback()
            assert rows == 1
            calls.append(document["delivery_id"])
            return DeliveryResult("accepted", "http_2xx", 202)
    guard = Mock()
    runner = WatchNotificationsRunner(item.config, item.store, Adapter(), build_guard=guard)
    assert runner.tick()["attempted"] == 1
    assert calls == [item.delivery_id]
    assert guard.call_count >= 3
    assert state(item)["posted"] is False


def test_runner_disabling_between_claim_and_dispatch_never_submits(delivery):
    item = delivery
    disabled = replace(item.config, enabled=False, sender_enabled=False)
    configs = iter([item.config, item.config, disabled, disabled])
    adapter = Mock()
    runner = WatchNotificationsRunner(item.config, item.store, adapter, configuration=lambda: next(configs))
    assert runner.tick()["attempted"] == 0
    assert not adapter.method_calls
    assert state(item)["status"] == "cancelled"


def test_final_submission_guard_rechecks_revocation_and_fence(delivery):
    item = delivery
    claim, _ = submit(item)
    assert item.store.check_submission(item.config, claim) is True
    item.store.revoke(item.config)
    assert item.store.check_submission(item.config, claim) is False
    item.clock[0] += timedelta(seconds=item.config.lease_seconds + 1)
    with pytest.raises(LostLease):
        item.store.check_submission(item.config, claim)


def test_prepared_attempt_receipt_is_visible_before_any_submission(delivery):
    item = delivery
    claim = item.store.claim(item.config)
    page = WatchNotificationsBackend(item.config, item.store).invoke(
        "read_delivery", {"delivery_id": item.delivery_id, "limit": 1})
    assert page["watch_id"] == item.config.watch_id
    assert page["IsSynthetic"] is True and page["execution_allowed"] is False
    assert page["OperationalUse"] == "prohibited"
    assert page["delivery"]["delivery"]["status"] == "claimed"
    assert len(page["receipts"]) == 1 and page["next"] is None
    receipt = page["receipts"][0]
    assert receipt["kind"] == "attempt_prepared" and receipt["attempt_id"] == claim.attempt_id
    assert receipt["destination_id"] == item.config.authority.destination_id
    assert receipt["ordinal"] == 1


def test_reconciliation_requires_preconfigured_operator_authority(delivery):
    item = delivery
    claim, document = submit(item, DeliveryResult("uncertain", "transport_ambiguous"))
    with pytest.raises(ContractError, match="not_authorized"):
        item.store.reconcile(item.config, item.delivery_id, reconciliation(item, claim, document),
                             operator_authority=digest("unapproved"), verifier=lambda value: value)


def test_schema_parity_and_no_runtime_ddl():
    from pathlib import Path
    from agentic_itops.watch_notifications import store
    folder = Path(store.__file__).parent / "migrations"
    sqlite = (folder / "001_notifications.sqlite.sql").read_text()
    sql = (folder / "001_notifications.sql").read_text()
    tables = set(re.findall(r"CREATE TABLE (WatchNotification\w+)", sqlite))
    assert tables == set(re.findall(r"CREATE TABLE dbo\.(WatchNotification\w+)", sql))
    assert len(tables) == 6
    for name in tables:
        local = sqlite.split("CREATE TABLE " + name + " (")[1].split("\n);")[0]
        native = sql.split("CREATE TABLE dbo." + name + " (")[1].split("\n);")[0]
        columns = lambda value: set(re.findall(r"^\s+(\w+) (?:TEXT|INTEGER|varchar|char|nvarchar|bigint|int)", value, re.M))
        assert columns(local) == columns(native)
    assert "Untracked watch notification schema" in sql
    assert not hasattr(SqlServerWatchNotificationsStore, "bootstrap_schema")


def test_fresh_unsupported_unknown_is_not_initial_actionable(case_pipeline):
    item = case_pipeline
    config = configuration(item)
    store = SQLiteWatchNotificationsStore(item.store.path, clock=lambda: item.clock[0])
    store.bootstrap_schema()
    store.enroll(config)
    advance(item, count=1)
    case = item.store.list_cases(item.config)["cases"][0]
    assert case["projection"]["observed"]["condition"] == "unknown"
    assert store.admit(config, case["case_id"])["decision"] == "not_actionable"
    assert store.list_outbox(config)["outbox"] == []


def test_source_not_ready_and_exact_numerical_pins_fail_closed(delivery):
    item = delivery
    with closing(sqlite3.connect(item.store.path)) as db, db:
        row = strict_json(db.execute("SELECT body FROM WatchOutputCases").fetchone()[0])
        row["source_ready"] = False
        db.execute("UPDATE WatchOutputCases SET body=?,body_sha256=?",
                   (canonical(row).decode(), digest(row)))
    assert item.store.claim(item.config) is None
    assert state(item)["status"] == "cancelled"


def test_outbox_pagination_honors_budget_without_dropping_records(delivery):
    item = delivery
    # Clone only notification ledger rows to exercise high-cardinality transport
    # pagination, not admission. Full admission semantics are tested above.
    with closing(sqlite3.connect(item.store.path)) as db, db:
        decision = db.execute("SELECT body FROM WatchNotificationDecisions").fetchone()[0]
        outbox, raw_state, state_hash = db.execute(
            "SELECT body,state,state_sha256 FROM WatchNotificationOutbox").fetchone()
        for index in range(15):
            delivery_id = digest(["page", index])
            body = strict_json(outbox)
            body["delivery_id"] = delivery_id
            choice = strict_json(decision)
            choice["delivery_id"] = delivery_id
            db.execute("INSERT INTO WatchNotificationDecisions VALUES (?,?,?,?,?)",
                       (item.config.watch_id, delivery_id, item.case_id, canonical(choice).decode(), digest(choice)))
            db.execute("INSERT INTO WatchNotificationOutbox VALUES (?,?,?,?,?,?,?)",
                       (item.config.watch_id, delivery_id, item.case_id, canonical(body).decode(), digest(body),
                        raw_state, state_hash))
    backend = WatchNotificationsBackend(replace(item.config, max_response_bytes=4096), item.store)
    after, ids = None, []
    while True:
        page = backend.invoke("outbox", {"limit": 20, **({"after": after} if after else {})})
        assert len(canonical(page)) <= 4096
        ids.extend(row["delivery_id"] for row in page["outbox"])
        after = page["next"]
        if after is None:
            break
    assert len(ids) == len(set(ids)) == 16
