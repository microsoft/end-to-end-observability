"""Absolute compressor expiry is execution-only, fail-closed, and never renewed."""
from dataclasses import replace
from datetime import timedelta
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentic_itops.consumer.contracts import ContractError, iso
from agentic_itops.watch_agent.runner import WatchAgentRunner
from agentic_itops.watch_scopes import (
    COMPRESSOR, COMPRESSOR_EXPIRY, PUMP, require_compressor_admission,
)
from tests.test_log_bridge import START
from tests.test_watch_core import setup as collector_setup
from tests.test_watch_scoped_agent import compressor_pipeline


def active(expiry):
    value = {"ITOPS_WATCH_COMPRESSOR_AGENT_ENABLED": "true"}
    if expiry is not None:
        value[COMPRESSOR_EXPIRY] = expiry
    return value


@pytest.mark.parametrize("raw,reason", [
    (None, "expiry_missing"), ("", "expiry_missing"),
    ("not-a-timestamp", "expiry_invalid"), (1, "expiry_invalid"),
    ("2026-01-01T12:30:00", "expiry_invalid"),
    ("2026-01-01T12:30:00+00:00", "expiry_invalid"),
    ("2026-01-01 12:30:00Z", "expiry_invalid"),
    ("2026-01-01T12:30:00.000000Z", "expiry_invalid"),
    ("2026-01-01T12:00:00Z", "activation_expired"),
    ("2026-01-01T11:59:59Z", "activation_expired"),
])
def test_invalid_expiry_is_explicit_and_redacted(raw, reason, caplog):
    with pytest.raises(ContractError, match=reason):
        require_compressor_admission(active(raw), COMPRESSOR, now=START)
    assert "watch_compressor_agent_admission_blocked" in caplog.text
    assert "not-a-timestamp" not in caplog.text


def test_absolute_expiry_is_never_extended_and_boundary_is_closed():
    expires = START + timedelta(minutes=45)
    environment = active(iso(expires))
    for offset in (0, 1, 44):
        assert require_compressor_admission(
            environment, COMPRESSOR, now=START + timedelta(minutes=offset)) == expires
    with pytest.raises(ContractError, match="activation_expired"):
        require_compressor_admission(environment, COMPRESSOR, now=expires)
    assert environment[COMPRESSOR_EXPIRY] == iso(expires)


def test_disabled_and_pump_paths_ignore_missing_or_malformed_expiry():
    for raw in (None, "", "invalid"):
        environment = active(raw)
        assert require_compressor_admission(environment, PUMP, now=START) is None
        environment["ITOPS_WATCH_COMPRESSOR_AGENT_ENABLED"] = "false"
        assert require_compressor_admission(environment, COMPRESSOR, now=START) is None
    assert require_compressor_admission({}, COMPRESSOR, now=START) is None


def worker():
    path = Path(__file__).resolve().parents[1] / "services" / "worker" / "function_app.py"
    spec = importlib.util.spec_from_file_location("offline_expiry_worker", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    function = next(item.get_user_function() for item in module.app.get_functions()
                    if item.get_function_name() == "watch_assess")
    return module, function


@pytest.mark.parametrize("expiry", [None, "invalid", iso(START)])
def test_scheduled_expiry_failure_precedes_backend_construction(monkeypatch, expiry):
    module, tick = worker()
    environment = active(expiry)
    monkeypatch.setattr(module, "os", SimpleNamespace(environ=environment))
    monkeypatch.setattr(module, "next_watch", lambda stage: COMPRESSOR)
    backend = Mock(side_effect=AssertionError("must reject before backend construction"))
    monkeypatch.setattr(module, "watch_agent_service", backend)
    monkeypatch.setattr(module, "require_compressor_admission",
                        lambda env, watch: require_compressor_admission(env, watch, now=START))
    with pytest.raises(ContractError):
        tick(None)
    backend.assert_not_called()


def test_each_scheduled_tick_rechecks_even_if_backend_was_cached(monkeypatch):
    module, tick = worker()
    now = [START]
    environment = active(iso(START + timedelta(minutes=1)))
    monkeypatch.setattr(module, "os", SimpleNamespace(environ=environment))
    monkeypatch.setattr(module, "next_watch", lambda stage: COMPRESSOR)
    backend = Mock()
    monkeypatch.setattr(module, "watch_agent_service", backend)
    monkeypatch.setattr(module, "require_compressor_admission",
                        lambda env, watch: require_compressor_admission(env, watch, now=now[0]))
    tick(None)
    now[0] += timedelta(minutes=1)
    with pytest.raises(ContractError, match="activation_expired"):
        tick(None)
    backend.assert_called_once_with(COMPRESSOR)
    backend.return_value.tick.assert_called_once_with()


def test_disabled_timer_performs_no_backend_or_expiry_work(monkeypatch):
    module, tick = worker()
    monkeypatch.setattr(module, "os", SimpleNamespace(environ={}))
    backend, guard = Mock(), Mock()
    monkeypatch.setattr(module, "watch_agent_service", backend)
    monkeypatch.setattr(module, "require_compressor_admission", guard)
    tick(None)
    backend.assert_not_called()
    guard.assert_not_called()


def test_disabled_runner_ignores_expiry_and_expired_enabled_runner_has_zero_io(compressor_pipeline):
    item = compressor_pipeline
    guard = Mock(side_effect=ContractError("watch_compressor_agent_activation_expired"))
    store, execute = Mock(), Mock()
    paused = WatchAgentRunner(replace(item.config, enabled=False), store, object(), execute,
                              admission_guard=guard)
    assert paused.tick()["status"] == "paused"
    guard.assert_not_called()
    enabled = WatchAgentRunner(item.config, store, object(), execute, admission_guard=guard)
    with pytest.raises(ContractError, match="activation_expired"):
        enabled.tick()
    store.acquire.assert_not_called()
    execute.assert_not_called()


def test_expiry_rechecked_after_preparation_before_admission(compressor_pipeline):
    item = compressor_pipeline
    guard = Mock(side_effect=[
        item.original[-1][0] + timedelta(minutes=1),
        ContractError("watch_compressor_agent_activation_expired"),
    ])
    runner = WatchAgentRunner(item.config, item.store, item.backends[COMPRESSOR].store,
                              item.runner.execute, admission_guard=guard)
    with pytest.raises(ContractError, match="activation_expired"):
        runner.tick()
    assert item.provider.calls == []
    assert item.store.status(item.config)["shared_reviews_last_hour"] == 0
    assert guard.call_count == 2


def test_transaction_clock_fences_expired_admission(compressor_pipeline):
    item = compressor_pipeline
    lease = item.store.acquire(item.config)
    candidate = item.store.source_page(item.config, lease)[0]
    context, fingerprint, observed = item.runner._candidate_context(candidate, item.original[-1][0])
    with pytest.raises(ContractError, match="activation_expired"):
        item.store.admit(item.config, lease, context, fingerprint, observed,
                         expires_at=item.original[-1][0])
    assert item.store.status(item.config)["shared_reviews_last_hour"] == 0
    assert item.provider.calls == []
    item.store.release(item.config, lease)


def test_expiry_crossed_during_admission_checks_rolls_back(compressor_pipeline, monkeypatch):
    item = compressor_pipeline
    lease = item.store.acquire(item.config)
    candidate = item.store.source_page(item.config, lease)[0]
    context, fingerprint, observed = item.runner._candidate_context(candidate, item.original[-1][0])
    expires = item.original[-1][0] + timedelta(seconds=1)
    original_run = item.store._run
    def delayed(*args, **kwargs):
        result = original_run(*args, **kwargs)
        item.original[-1][0] += timedelta(seconds=2)
        return result
    monkeypatch.setattr(item.store, "_run", delayed)
    with pytest.raises(ContractError, match="activation_expired"):
        item.store.admit(item.config, lease, context, fingerprint, observed, expires_at=expires)
    assert item.store.status(item.config)["shared_reviews_last_hour"] == 0
    assert item.provider.calls == []
    item.store.release(item.config, lease)


def test_already_admitted_review_can_finish_existing_deadline(compressor_pipeline):
    item = compressor_pipeline
    environment = active(iso(item.original[-1][0] + timedelta(seconds=1)))
    respond = item.provider.respond
    def progressing(*args, **kwargs):
        item.original[-1][0] += timedelta(seconds=2)
        return respond(*args, **kwargs)
    item.provider.respond = progressing
    guard = lambda: require_compressor_admission(environment, COMPRESSOR, now=item.original[-1][0])
    runner = WatchAgentRunner(item.config, item.store, item.backends[COMPRESSOR].store,
                              item.runner.execute, admission_guard=guard)
    assert runner.tick()["completed"] == 1
    assert len(item.provider.calls) == 2
    with pytest.raises(ContractError, match="activation_expired"):
        runner.tick()
    assert len(item.provider.calls) == 2
