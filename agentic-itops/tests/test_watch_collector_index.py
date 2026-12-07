from datetime import timedelta
from unittest.mock import Mock

import pytest

from agentic_itops.consumer.contracts import digest, strict_json
from agentic_itops.consumer.logs import IncompleteQuery
from agentic_itops.watch import SQLiteWatchStore
from tests.test_watch_core import setup
from tests.test_log_bridge import START, row


@pytest.mark.parametrize("count", [2000, 2001])
def test_index_memory_is_bounded_without_truncating_the_event_set_hash(tmp_path, count):
    pairs = [[f"{number:064x}", f"{number + 3000:064x}"] for number in range(count)]
    cursor = Mock()
    chunks = [pairs[start:start + 1000] for start in range(0, count, 1000)] + [[]]
    cursor.fetchmany.side_effect = chunks
    store = SQLiteWatchStore(tmp_path / "unused.db")
    index = []
    fingerprint, actual = store._event_set(cursor, Mock(watch_id="source"), "run", identities=index)
    assert fingerprint == digest(pairs) and actual == count
    assert len(index) == min(2000, count)
    published = index if actual <= 2000 else None
    assert (published is None) == (count > 2000)


def test_publication_is_atomic_and_private_index_is_not_a_public_run_field(setup, monkeypatch):
    config, store, evidence, transport, runner, clock = setup
    transport.add(row(), START + timedelta(minutes=1))
    original = store._event_set
    def fail_after_acceptance(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("publication interrupted")
    monkeypatch.setattr(store, "_event_set", fail_after_acceptance)
    with pytest.raises(IncompleteQuery, match="watch_internal_failure"):
        runner.tick()
    with store.transaction() as cursor:
        assert cursor.execute("SELECT COUNT(*) FROM WatchEvents").fetchone()[0] == 0
        assert cursor.execute("SELECT COUNT(*) FROM WatchRuns").fetchone()[0] == 0
    monkeypatch.setattr(store, "_event_set", original)
    clock[0] += timedelta(minutes=5)
    runner.tick()
    with store.transaction() as cursor:
        runs = [strict_json(raw[0]) for raw in cursor.execute("SELECT body FROM WatchRuns").fetchall()]
    assert runs
    for run in runs:
        assert len(run["_accepted_event_index"]) == run["unique_count"] == run["event_count"]
        assert digest(run["_accepted_event_index"]) == run["event_set_sha256"]
    assert all("_accepted_event_index" not in run for run in store.status(config)["runs"])
