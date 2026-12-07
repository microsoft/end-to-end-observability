"""Read-time evidence freshness is independent from execution and admission state."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import sqlite3
from unittest.mock import patch

import pytest

from agentic_itops.consumer.contracts import iso
from agentic_itops.watch_reactive.runtime import WatchReactiveBackend
from agentic_itops.watch_reactive.store import SQLiteWatchReactiveStore
from tests.test_watch_reactive_backend import reactive, case_pipeline, collector_setup


def test_reads_age_original_pins_without_source_queries_writes_or_admission(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    candidate = item.store.candidate(item.config, claim)
    assert claim["reference_time"] == candidate["watch_numerical_context"]["reference_time"]
    assert claim["latest_observed_at"] == candidate["watch_provenance"]["latest_observed_at"]
    backend = WatchReactiveBackend(replace(item.config, enabled=False, execution_enabled=False), item.store)
    with closing(sqlite3.connect(item.store.path)) as db:
        before = db.execute("SELECT body,body_sha256 FROM WatchReactiveInvestigations").fetchall()
    with patch.object(item.store, "_source", side_effect=AssertionError("reads must not query new source")):
        fresh = backend.invoke("investigations", {})["investigations"][0]
        assert fresh["freshness"]["state"] == "fresh"
        assert fresh["freshness"]["reference_time"] == claim["reference_time"]
        assert fresh["freshness"]["latest_observed_at"] == claim["latest_observed_at"]
        item.clock[0] += timedelta(seconds=item.config.freshness_seconds + 1)
        old = backend.invoke("read_investigation", {
            "investigation_id": claim["investigation_id"]})["investigation"]
    assert old["state"] == fresh["state"] == "claimed"
    assert old["freshness"]["state"] == "stale"
    assert old["freshness"]["viewed_at"] != fresh["freshness"]["viewed_at"]
    assert old["freshness"]["reference_time"] == fresh["freshness"]["reference_time"]
    assert old["freshness"]["freshness_seconds"] == claim["freshness_seconds"]
    assert old["execution_allowed"] is False
    with closing(sqlite3.connect(item.store.path)) as db:
        assert db.execute("SELECT body,body_sha256 FROM WatchReactiveInvestigations").fetchall() == before


@pytest.mark.parametrize("mutation,expected", [
    ({}, "fresh"),
    ({"reference_time": "2026-09-22T08:00:00Z"}, "stale"),
    ({"latest_observed_at": "2026-09-22T08:00:00Z"}, "stale"),
    ({"reference_time": "2026-09-22T10:00:00Z"}, "unknown"),
    ({"latest_observed_at": "2026-09-22T10:00:00Z"}, "unknown"),
    ({"latest_observed_at": None}, "unknown"),
    ({"reference_time": "not-a-timestamp"}, "unknown"),
    ({"freshness_seconds": True}, "unknown"),
    ({"freshness_seconds": None}, "unknown"),
])
def test_freshness_is_conservative_for_missing_future_or_invalid_pins(mutation, expected):
    now = datetime(2026, 9, 22, 9, tzinfo=timezone.utc)
    value = {"reference_time": iso(now), "latest_observed_at": iso(now),
             "freshness_seconds": 120, **mutation}
    result = SQLiteWatchReactiveStore.public(value, at=now)
    assert result["freshness"]["state"] == expected
    assert "owner" not in result
