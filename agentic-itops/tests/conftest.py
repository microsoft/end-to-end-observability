import pytest

from agentic_itops.watch_reactive import store as reactive_store


@pytest.fixture(autouse=True)
def reactive_source_recheck_every_guard(monkeypatch):
    # Tests assert that each guard sees source changes immediately; production
    # throttles the expensive pinned-source re-verification (SOURCE_RECHECK_SECONDS).
    monkeypatch.setattr(reactive_store._ReactiveStore, "SOURCE_RECHECK_SECONDS", 0)
