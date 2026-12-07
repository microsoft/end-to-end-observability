"""Recipe storage is independent of production review/collection metadata."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
import shutil
import sqlite3
from uuid import uuid4

import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json
from agentic_itops.consumer.evidence import LocalEvidenceStore
from agentic_itops.consumer.storage_contract import IntegrityConflict, LostLease
from agentic_itops.watch_recipes.store import SQLiteWatchRecipeStore, SqlServerWatchRecipeStore
from tests.test_log_bridge import START


@dataclass(frozen=True)
class StoreConfig:
    plan_id: str
    scope_sha256: str = digest("approved-source")
    mode: str = "proposal"
    enabled: bool = True
    max_cases: int = 20
    lease_seconds: int = 180
    deadline_seconds: int = 90
    max_events: int = 64
    max_event_bytes: int = 128000
    max_artifact_bytes: int = 4000000
    max_response_bytes: int = 256000


@pytest.fixture
def recipe_store():
    root = Path(".test-data") / ("recipes-" + uuid4().hex)
    root.mkdir(parents=True)
    clock = [START]
    evidence = LocalEvidenceStore(root)
    store = SQLiteWatchRecipeStore(root / "state.db", evidence, clock=lambda: clock[0])
    store.bootstrap_schema()
    manifest = {"kind": "proposal", "test_authority": "explicit-local-fake"}
    cases = [{"case_id": "case-1", "context_sha256": digest("context")}]
    approval = {"kind": "evaluation_only", "production_activation": False}
    config = StoreConfig(digest(manifest))
    try:
        yield config, store, manifest, cases, approval, clock, root
    finally:
        shutil.rmtree(root)


def seed_claim(setup):
    config, store, manifest, cases, approval, *_ = setup
    store.seed(config, manifest, cases, approval)
    lease = store.acquire(config)
    return lease, store.claim(config, lease)


def event_chain(config, store, lease, job, result=None):
    invocation = "provider-1"
    store.append_event(config, lease, job["job_id"], "invocation_intent", {"invocation_id": invocation})
    store.append_event(config, lease, job["job_id"], "provider_returned", {"invocation_id": invocation})
    if result is not None:
        store.append_event(config, lease, job["job_id"], "stage_validated",
                           {"invocation_id": invocation, "validated_result": result})
    return store.events(config, job["job_id"])


def test_recipe_constructors_and_disabled_calls_do_not_access_database_or_blobs(recipe_store):
    config, _, manifest, cases, approval, _, root = recipe_store
    config = replace(config, enabled=False)

    def forbidden():
        raise AssertionError("unexpected connection")

    store = SqlServerWatchRecipeStore(forbidden, object())
    assert store.acquire(config) is None
    assert not store.seed(config, manifest, cases, approval)
    SQLiteWatchRecipeStore(root / "not-created.db", object())
    assert not (root / "not-created.db").exists()


def test_recipe_migration_is_additive_and_refuses_existing_partial_schema(recipe_store):
    _, store, *_, root = recipe_store
    with pytest.raises(ContractError, match="untracked"):
        store.bootstrap_schema()
    other = SQLiteWatchRecipeStore(root / "partial.db", store.evidence)
    with closing(sqlite3.connect(other.path)) as connection:
        connection.execute("CREATE TABLE WatchRecipeEvents (x TEXT)")
        connection.commit()
    with pytest.raises(ContractError, match="untracked"):
        other.bootstrap_schema()
    with closing(sqlite3.connect(store.path)) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables == {"WatchRecipePlans", "WatchRecipeJobs", "WatchRecipeEvents", "WatchRecipeApprovals"}
    sql = (Path(__file__).parents[1] / "agentic_itops" / "watch_recipes" /
           "migrations" / "001_recipes.sql").read_text()
    for name in tables:
        assert f"OBJECT_ID(N'dbo.{name}', N'U') IS NOT NULL" in sql
    assert "ALTER TABLE" not in sql and "DELETE FROM" not in sql


def test_recipe_seed_is_atomic_unique_and_reads_never_seed(recipe_store):
    config, store, manifest, cases, approval, *_ = recipe_store
    assert store.status(config)["seeded"] is False
    assert store.list_plans(config)["plans"] == []
    with ThreadPoolExecutor(max_workers=4) as executor:
        outcomes = list(executor.map(lambda _: store.seed(config, manifest, cases, approval), range(4)))
    assert sum(outcomes) == 1
    plan = store.read_plan(config, config.plan_id)
    assert len(plan["jobs"]) == len(plan["approvals"]) == 1
    assert plan["kind"] == "proposal"
    assert store.list_plans(config)["plans"][0]["jobs"][0]["state"] == "pending"
    with pytest.raises(IntegrityConflict, match="seed_differs"):
        store.seed(config, manifest, [{"case_id": "different"}], approval)
    with pytest.raises(ContractError, match="scope"):
        store.read_plan(replace(config, scope_sha256="f" * 64), config.plan_id)


def test_recipe_single_plan_lease_fences_concurrent_claim_and_stale_commit(recipe_store):
    config, store, _, _, _, clock, _ = recipe_store
    lease, job = seed_claim(recipe_store)
    assert store.acquire(config) is None
    clock[0] += timedelta(seconds=config.lease_seconds + 1)
    newer = store.acquire(config)
    recovered = store.claim(config, newer)
    assert recovered["recovering"] and recovered["job_id"] == job["job_id"]
    assert newer.fence == lease.fence + 1
    with pytest.raises(LostLease):
        store.append_event(config, lease, job["job_id"], "stage_started", {})
    with pytest.raises(LostLease):
        store.fail(config, lease, job["job_id"])
    assert store.fail(config, newer, job["job_id"], "interrupted") == "failed"


def test_recipe_terminal_is_bound_to_exact_durable_validation_and_no_double_commit(recipe_store):
    config, store, *_ = recipe_store
    lease, job = seed_claim(recipe_store)
    result = {"trusted": "test-fixture"}
    events = event_chain(config, store, lease, job, result)
    with pytest.raises(IntegrityConflict, match="terminal_result_differs"):
        store.complete(config, lease, job["job_id"], {"trusted": "different"},
                       validated_event_id=events[-1]["event_id"])
    completed = store.complete(config, lease, job["job_id"], result,
                               validated_event_id=events[-1]["event_id"])
    assert completed["state"] == "available"
    assert store.read_job(config, job["job_id"])["artifact"] == result
    with pytest.raises(LostLease):
        store.complete(config, lease, job["job_id"], result,
                       validated_event_id=events[-1]["event_id"])
    assert store.claim(config, lease) is None


def test_recipe_intent_crash_is_uncertain_and_cannot_be_paid_again(recipe_store):
    config, store, _, _, _, clock, _ = recipe_store
    lease, job = seed_claim(recipe_store)
    event = {"invocation_id": "paid-1"}
    store.append_event(config, lease, job["job_id"], "invocation_intent", event)
    store.append_event(config, lease, job["job_id"], "invocation_intent", event)
    assert len(store.events(config, job["job_id"])) == 1
    with pytest.raises(ContractError, match="paid_replay"):
        store.append_event(config, lease, job["job_id"], "invocation_intent", {"invocation_id": "paid-2"})
    clock[0] += timedelta(seconds=config.lease_seconds + 1)
    newer = store.acquire(config)
    store.claim(config, newer)
    assert store.fail(config, newer, job["job_id"], "interrupted") == "uncertain"
    assert store.claim(config, newer) is None
    assert store.read_job(config, job["job_id"])["error"] == "provider_outcome_unknown"


def test_recipe_immutable_events_approval_and_corrupt_blob_fail_closed(recipe_store):
    config, store, *_ = recipe_store
    lease, job = seed_claim(recipe_store)
    events = event_chain(config, store, lease, job, {"trusted": True})
    with closing(sqlite3.connect(store.path)) as connection:
        for table in ("WatchRecipeEvents", "WatchRecipeApprovals"):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                connection.execute(f"DELETE FROM {table}")
            connection.rollback()
    reference = events[-1]["artifact"]
    path = store.evidence.root / "evidence" / (reference["sha256"] + ".json")
    path.write_bytes(b"corrupt")
    with pytest.raises(IntegrityConflict):
        store.read_artifact(config, reference)
    with pytest.raises(IntegrityConflict):
        store.complete(config, lease, job["job_id"], {"trusted": True},
                       validated_event_id=events[-1]["event_id"])


def test_recipe_comparison_requires_terminal_cases_and_is_immutable(recipe_store):
    config, store, *_ = recipe_store
    lease, job = seed_claim(recipe_store)
    with pytest.raises(ContractError, match="incomplete"):
        store.record_comparison(config, lease, {"comparison": "no"})
    store.fail(config, lease, job["job_id"])
    document = {"cases": [{"state": "failed"}], "qualification": "not_qualified"}
    first = store.record_comparison(config, lease, document)
    assert store.record_comparison(config, lease, document) == first
    assert store.read_comparison(config, config.plan_id)["comparison"] == document
    with pytest.raises(IntegrityConflict, match="immutable"):
        store.record_comparison(config, lease, {"different": True})


def test_recipe_artifacts_and_reads_are_byte_bounded(recipe_store):
    config, store, *_ = recipe_store
    lease, job = seed_claim(recipe_store)
    with pytest.raises(ContractError, match="artifact_too_large"):
        store.put_artifact(replace(config, max_artifact_bytes=10), {"too_big": "x" * 10})
    with pytest.raises(ContractError, match="event_invalid"):
        store.append_event(replace(config, max_event_bytes=10), lease, job["job_id"],
                           "stage_started", {"too_big": "x" * 20})
    with pytest.raises(ContractError, match="response_too_large"):
        store.read_plan(replace(config, max_response_bytes=10), config.plan_id)
    for limit in (0, 21, True):
        with pytest.raises(ContractError):
            store.list_plans(config, limit)


@pytest.mark.parametrize("kind", ["recipe_tool_returned", "proposal_observed"])
def test_candidate_only_events_cannot_enter_proposal_journal(recipe_store, kind):
    config, store, *_ = recipe_store
    lease, job = seed_claim(recipe_store)
    event_chain(config, store, lease, job)
    with pytest.raises(ContractError, match="requires_evaluation"):
        store.append_event(config, lease, job["job_id"], kind, {"invocation_id": "provider-1"})
    assert len(store.events(config, job["job_id"])) == 2
