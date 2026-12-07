from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from agentic_itops.consumer.contracts import ContractError, digest
from agentic_itops.review.contracts import ReviewError
from agentic_itops.service_backends import OVERLAY
from agentic_itops.service_watch_recipes import (
    VERSION, RemoteWatchRecipe, WorkerWatchRecipeService,
    configure_review_watch_recipes, validate_request,
)
from tests.test_watch_analysis_gateway import BUILD, OID, OTHER, portal


def envelope(operation="status", body=None):
    return {
        **OVERLAY, "recipe_service_version": VERSION, "operation": operation,
        "request_sha256": digest({} if body is None else body),
        "data": {"status": "paused"}, "worker_build": deepcopy(BUILD),
    }


@pytest.mark.parametrize("operation,body", [
    ("run", {}), ("approve", {}), ("submit", {}), ("retry", {}),
    ("promote", {}), ("status", {"enabled": True}), ("status", {"plan_id": "a" * 64}),
    ("plans", {"limit": 21}), ("plans", {"limit": True}), ("plans", {"limit": 0}),
    ("plan", {}), ("plan", {"plan_id": "../other"}),
    ("job", {"job_id": "a" * 64, "execute": True}),
    ("comparison", {"plan_id": "b" * 64, "candidate": "unapproved"}),
])
def test_recipe_read_contract_rejects_execution_and_unbounded_input(operation, body):
    with pytest.raises(ContractError):
        validate_request(operation, body)


@pytest.mark.parametrize("operation,body", [
    ("status", {}), ("plans", {}), ("plans", {"limit": 20}),
    ("plan", {"plan_id": "a" * 64}), ("job", {"job_id": "b" * 64}),
    ("comparison", {"plan_id": "c" * 64}),
])
def test_recipe_read_contract_accepts_only_bounded_exact_identifiers(operation, body):
    assert validate_request(operation, body) is body


def test_recipe_authorization_precedes_backend_and_build_probe():
    auth, backend, build = Mock(), Mock(), Mock()
    auth.authenticate.side_effect = ReviewError("unauthorized", 401)
    with pytest.raises(ReviewError):
        WorkerWatchRecipeService(auth, backend, build_probe=build).invoke({}, "status", {})
    backend.invoke.assert_not_called()
    backend.tick.assert_not_called()
    build.assert_not_called()


def test_recipe_view_never_ticks_and_has_separate_response_binding():
    auth, backend = Mock(), Mock()
    backend.invoke.return_value = {"status": "paused"}
    result = WorkerWatchRecipeService(auth, backend, build_probe=lambda: BUILD).invoke({}, "status", {})
    assert result.pop("server_time").endswith("Z")
    assert result == envelope()
    auth.authenticate.assert_called_once_with({}, "Worker.Invoke")
    backend.tick.assert_not_called()


def test_recipe_dependency_failure_is_explicit_without_private_message(caplog):
    backend = Mock()
    backend.invoke.side_effect = RuntimeError("private-runtime-configuration")
    with pytest.raises(ReviewError, match="watch_recipe_unavailable"):
        WorkerWatchRecipeService(Mock(), backend, build_probe=lambda: BUILD).invoke({}, "status", {})
    assert "watch_recipe_read_failed" in caplog.text
    assert "private-runtime-configuration" not in caplog.text


@pytest.mark.parametrize("mutation", [
    lambda value: value.update(recipe_service_version="watch-agent-views-v1"),
    lambda value: value.update(execution_allowed=True),
    lambda value: value.update(operation="plan"),
    lambda value: value.update(request_sha256="b" * 64),
    lambda value: value["worker_build"].update(service="review"),
])
def test_recipe_remote_rejects_unbound_result(mutation):
    result = envelope()
    mutation(result)
    credential = Mock()
    credential.get_token.return_value = SimpleNamespace(token="test-only")
    remote = RemoteWatchRecipe(
        "https://worker.example", f"api://{OID}/.default", credential,
        httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=result))),
    )
    with pytest.raises(ReviewError):
        remote.invoke("status", {})


def test_recipe_remote_uses_private_read_path():
    credential = Mock()
    credential.get_token.return_value = SimpleNamespace(token="test-only")

    def transport(request):
        assert str(request.url) == "https://worker.example/api/watch/recipes/status"
        assert request.method == "POST" and request.content == b"{}"
        return httpx.Response(200, json=envelope())

    remote = RemoteWatchRecipe(
        "https://worker.example", f"api://{OID}/.default", credential,
        httpx.Client(transport=httpx.MockTransport(transport)),
    )
    assert remote.invoke("status", {}) == envelope()


def test_disabled_recipe_ui_never_constructs_dependencies(monkeypatch):
    identity = Mock(side_effect=AssertionError("disabled recipe UI cannot create identity"))
    monkeypatch.setattr("agentic_itops.service_runtime._identity", identity)
    configure_review_watch_recipes(Mock(), {})
    identity.assert_not_called()


def test_recipe_routes_preserve_viewer_acl_and_cannot_submit_work(portal):
    from agentic_itops.service_watch_analysis import register_analysis_routes

    client, remote = portal
    remote.invoke.return_value = envelope()
    register_analysis_routes(
        client.application, remote, [OID], validate=validate_request,
        prefix="/api/watch/recipes", endpoint_prefix="watch_recipe",
        ui_flag="WATCH_RECIPE_UI_ENABLED", build_probe=lambda: {**BUILD, "service": "review"},
    )
    assert client.get("/api/watch/recipes").status_code == 401
    assert client.get("/api/watch/recipes", headers={"Test-Identity": OTHER}).status_code == 403
    remote.invoke.assert_not_called()
    headers = {"Test-Identity": OID}
    result = client.get("/api/watch/recipes", headers=headers)
    assert result.status_code == 200 and result.json["data"]["status"] == "paused"
    assert result.headers["Cache-Control"] == "no-store"
    assert client.post("/api/watch/recipes", headers=headers).status_code == 405
    assert client.get("/api/watch/recipes/promote", headers=headers).status_code == 422
    assert client.get("/api/watch/recipes/plans?limit=1&limit=2", headers=headers).status_code == 422
    assert client.get("/api/watch/recipes/plan?plan_id=unknown", headers=headers).status_code == 422


def test_recipe_timer_is_separate_and_disabled_before_factory(monkeypatch):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "services" / "worker" / "function_app.py"
    spec = importlib.util.spec_from_file_location("recipe_timer_host_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    factory, live = Mock(), Mock()
    monkeypatch.setattr(module, "create_worker_watch_recipes", factory)
    monkeypatch.setattr(module, "create_worker_watch_agent", live)
    functions = {item.get_function_name(): item.get_user_function() for item in module.app.get_functions()}
    monkeypatch.delenv("ITOPS_WATCH_RECIPE_ENABLED", raising=False)
    functions["watch_recipe_evaluate"](SimpleNamespace(past_due=False))
    factory.assert_not_called()
    monkeypatch.setenv("ITOPS_WATCH_RECIPE_ENABLED", "true")
    functions["watch_recipe_evaluate"](SimpleNamespace(past_due=False))
    factory.return_value.tick.assert_called_once()
    live.assert_not_called()
