from dataclasses import replace
from unittest.mock import Mock

import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest
from agentic_itops.watch_notifications import runtime
from agentic_itops.watch_notifications.config import WatchNotificationsConfig
from agentic_itops.watch_outputs.contracts import SAFETY
from tests.test_watch_notifications_store import configuration, ENDPOINT
from tests.test_watch_outputs_store import case_pipeline
from tests.test_watch_core import setup as collector_setup


def test_disabled_factory_and_closed_configuration_are_network_and_model_free(case_pipeline, monkeypatch):
    item = case_pipeline
    monkeypatch.setattr(runtime, "output_configuration", lambda *args, **kwargs: item.config)
    monkeypatch.setattr(runtime, "select_environment", lambda env, *args, **kwargs: (item.config.watch_id, env))
    forbidden = Mock(side_effect=AssertionError("disabled runtime must not connect"))
    monkeypatch.setattr(runtime, "verify_sql_native_runtime", forbidden)
    monkeypatch.setattr("agentic_itops.consumer.sql_connect.managed_identity_sql_factory", forbidden)
    monkeypatch.setattr("httpx.Client", forbidden)
    monkeypatch.setattr("httpx.AsyncClient", forbidden)
    monkeypatch.setattr("azure.identity.ManagedIdentityCredential", forbidden)
    backend = runtime.create_backend({})
    assert backend.tick()["status"] == "disabled"
    assert backend.invoke("status", {})["sender_enabled"] is False
    assert backend.invoke("outbox", {})["outbox"] == []
    for result in (backend.tick(), backend.invoke("status", {}), backend.invoke("outbox", {})):
        assert result["watch_id"] == item.config.watch_id
        assert all(result[key] == value for key, value in SAFETY.items())
    assert not forbidden.mock_calls
    for operation, body in (
        ("acknowledge", {}), ("close", {}), ("remediate", {}), ("reconcile", {}),
        ("outbox", {"limit": 21}), ("outbox", {"after": "arbitrary"}), ("status", {"destination": "bad"}),
    ):
        with pytest.raises(ContractError):
            backend.invoke(operation, body)
    for environment in (
        {"ITOPS_WATCH_NOTIFICATIONS_ENABLED": "true"},
        {"ITOPS_WATCH_NOTIFICATION_SEND_ENABLED": "true"},
        {"ITOPS_WATCH_COMPRESSOR_NOTIFICATIONS_CONFIG_JSON": '{"unknown":true}'},
        {"ITOPS_WATCH_COMPRESSOR_NOTIFICATIONS_CONFIG_JSON": '{"authority":{"preview_only":true}}'},
    ):
        with pytest.raises(ContractError):
            runtime.load_configuration(environment)
    assert not forbidden.mock_calls


def test_enabled_config_is_scope_build_endpoint_bound_and_hides_secret(case_pipeline, monkeypatch):
    item = case_pipeline
    config = configuration(item)
    monkeypatch.setattr(runtime, "output_configuration", lambda *args, **kwargs: item.config)
    monkeypatch.setattr(runtime, "select_environment", lambda env, *args, **kwargs: (item.config.watch_id, env))
    env = {"ITOPS_WATCH_NOTIFICATIONS_ENABLED": "true",
           "ITOPS_WATCH_NOTIFICATION_SEND_ENABLED": "false",
           "ITOPS_WATCH_NOTIFICATIONS_BUILD_SHA256": config.authority.build_sha256,
           "ITOPS_WATCH_COMPRESSOR_NOTIFICATIONS_CONFIG_JSON": canonical(
               {"authority": config.authority.document()}).decode(),
           "ITOPS_WATCH_COMPRESSOR_NOTIFICATIONS_WORKFLOW_URL": ENDPOINT}
    loaded = runtime.load_configuration(env)
    assert loaded.watch_id == item.config.watch_id and loaded.enabled and not loaded.sender_enabled
    assert "PRIVATE" not in repr(loaded)
    missing_mode = config.authority.document()
    missing_mode.pop("auth_mode")
    with pytest.raises(ContractError, match="authority_fields_invalid"):
        runtime.load_configuration({**env, "ITOPS_WATCH_COMPRESSOR_NOTIFICATIONS_CONFIG_JSON": canonical(
            {"authority": missing_mode}).decode()})
    unsigned = ENDPOINT.split("?")[0]
    with pytest.raises(ContractError, match="anonymous_signature_required"):
        replace(config, endpoint=unsigned, authority=replace(config.authority, endpoint_sha256=digest(unsigned)))
    for kwargs in (
        {"running_build_sha256": digest("wrong")},
        {"authority": replace(config.authority, scope_sha256=digest("wrong"))},
        {"authority": replace(config.authority, output_identity=digest("wrong"))},
        {"endpoint": ENDPOINT + "other"},
    ):
        with pytest.raises(ContractError):
            replace(config, **kwargs)
    for key, value in (
        ("max_attempts", 0), ("max_attempts", 6), ("max_attempts", True),
        ("freshness_seconds", 601), ("max_response_bytes", 126977),
        ("cooldown_seconds", -1), ("max_per_tick", 17), ("lease_seconds", 29),
    ):
        with pytest.raises(ContractError):
            replace(config, **{key: value})
    assert WatchNotificationsConfig(item.config).enabled is False


def test_facade_reserves_complete_gateway_overhead_and_paginates(case_pipeline):
    from agentic_itops.service_watch_analysis import MAX_RESPONSE_BYTES
    from agentic_itops.watch_notifications.store import SQLiteWatchNotificationsStore
    item = case_pipeline
    config = WatchNotificationsConfig(item.config)
    pages = SQLiteWatchNotificationsStore(item.store.path)
    store = Mock()
    values = sorted([{"delivery_id": digest(index), "payload": "x" * 62238}
                     for index in range(3)], key=lambda row: row["delivery_id"])
    def list_outbox(selected, case_id=None, *, after=None, limit=10):
        assert selected.max_response_bytes == MAX_RESPONSE_BYTES - 4096
        return pages._page(selected, {"watch_id": selected.watch_id}, "outbox",
                           [row for row in values if after is None or row["delivery_id"] > after],
                           limit, "delivery_id")
    store.list_outbox.side_effect = list_outbox
    backend = runtime.WatchNotificationsBackend(config, store)
    first = backend.invoke("outbox", {"limit": 20})
    assert len(canonical(first)) <= MAX_RESPONSE_BYTES - 4096
    assert first["truncated"] and len(first["outbox"]) == 2
    second = backend.invoke("outbox", {"limit": 20, "after": first["next"]})
    assert second["next"] is None and not second["truncated"]
    assert first["outbox"] + second["outbox"] == values
