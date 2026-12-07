import sqlite3

import pytest

from agentic_itops.watch_reactive import store as reactive_store


class Flaky:
    def __init__(self, failures, error=sqlite3.OperationalError):
        self.failures, self.error, self.calls = failures, error, 0

    @reactive_store._retry_transient
    def guard(self):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error("deadlock victim")
        return 42


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(reactive_store.time, "sleep", lambda seconds: None)


def test_transient_operational_error_is_retried():
    flaky = Flaky(2)
    assert flaky.guard() == 42 and flaky.calls == 3


def test_retry_is_bounded():
    flaky = Flaky(3)
    with pytest.raises(sqlite3.OperationalError):
        flaky.guard()
    assert flaky.calls == 3


def test_non_transient_errors_are_not_retried():
    flaky = Flaky(1, error=ValueError)
    with pytest.raises(ValueError):
        flaky.guard()
    assert flaky.calls == 1


def test_fenced_store_methods_retry():
    for name in ("guard", "call_intent", "call_finished", "event", "pipeline_guard"):
        assert getattr(reactive_store._ReactiveStore, name).__code__ is \
            reactive_store._retry_transient(lambda self: None).__code__, name
