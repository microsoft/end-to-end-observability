from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from agentic_itops.consumer.contracts import ContractError, digest
from agentic_itops.review.contracts import ReviewError
from agentic_itops.service_backends import OVERLAY
from agentic_itops.service_watch_agent import (
    VERSION, RemoteWatchAgent, WorkerWatchAgentService, configure_review_watch_agent, validate_request,
)
from tests.test_watch_analysis_gateway import BUILD, OID, OTHER, portal


def envelope(operation="status", body=None):
    return {**OVERLAY, "agent_service_version": VERSION, "operation": operation,
            "request_sha256": digest({} if body is None else body), "data": {"state": "paused"},
            "worker_build": deepcopy(BUILD)}


@pytest.mark.parametrize("operation,body", [
    ("run", {}), ("request_investigation", {}), ("status", {"run_id": OID}),
    ("assessment", {}), ("assessment", {"review_id": "../other"}),
    ("assessments", {"run_id": OID, "limit": 21}),
    ("assessments", {"limit": True}), ("history", {}), ("history", {"run_id": "other"}),
    ("assessment", {"review_id": "a" * 64, "retry": True}),
])
def test_agent_views_reject_writes_unbounded_and_untrusted_scope(operation, body):
    with pytest.raises(ContractError):
        validate_request(operation, body)


def test_agent_worker_authorizes_before_reading_or_building():
    auth, backend, build = Mock(), Mock(), Mock()
    auth.authenticate.side_effect = ReviewError("unauthorized", 401)
    service = WorkerWatchAgentService(auth, backend, build_probe=build)
    with pytest.raises(ReviewError):
        service.invoke({}, "status", {})
    backend.invoke.assert_not_called()
    backend.tick.assert_not_called()
    build.assert_not_called()


def test_agent_worker_read_never_executes_and_has_distinct_version():
    auth, backend = Mock(), Mock()
    backend.invoke.return_value = {"state": "paused"}
    value = WorkerWatchAgentService(auth, backend, build_probe=lambda: BUILD).invoke({}, "status", {})
    assert value.pop("server_time").endswith("Z")
    assert value == envelope()
    auth.authenticate.assert_called_once_with({}, "Worker.Invoke")
    backend.tick.assert_not_called()


def test_agent_dependency_failures_are_explicit_and_redacted(caplog):
    backend = Mock()
    backend.invoke.side_effect = RuntimeError("must-not-expose-private-details")
    with pytest.raises(ReviewError, match="watch_agent_unavailable"):
        WorkerWatchAgentService(Mock(), backend, build_probe=lambda: BUILD).invoke({}, "status", {})
    assert "watch_agent_read_failed" in caplog.text
    assert "must-not-expose" not in caplog.text


@pytest.mark.parametrize("mutation", [
    lambda x: x.update(execution_allowed=True),
    lambda x: x.update(operation="assessment"),
    lambda x: x.update(request_sha256="b" * 64),
    lambda x: x.update(agent_service_version="watch-analytics-tools-v1"),
    lambda x: x["worker_build"].update(service="review"),
])
def test_remote_agent_views_reject_unbound_response(mutation):
    value = envelope()
    mutation(value)
    credential = Mock()
    credential.get_token.return_value = SimpleNamespace(token="test-only")
    remote = RemoteWatchAgent("https://worker.example", f"api://{OID}/.default", credential,
        httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=value))))
    with pytest.raises(ReviewError):
        remote.invoke("status", {})


def test_remote_agent_view_uses_only_private_read_endpoint():
    credential = Mock()
    credential.get_token.return_value = SimpleNamespace(token="test-only")
    def transport(request):
        assert str(request.url) == "https://worker.example/api/watch/agent/status"
        assert request.method == "POST" and request.content == b"{}"
        return httpx.Response(200, json=envelope())
    remote = RemoteWatchAgent("https://worker.example", f"api://{OID}/.default", credential,
                             httpx.Client(transport=httpx.MockTransport(transport)))
    assert remote.invoke("status", {}) == envelope()


def test_disabled_agent_ui_does_not_construct_credentials_or_services(monkeypatch):
    identity = Mock(side_effect=AssertionError("disabled UI must not create a credential"))
    monkeypatch.setattr("agentic_itops.service_runtime._identity", identity)
    configure_review_watch_agent(Mock(), {})
    identity.assert_not_called()


def test_agent_timer_is_independent_and_disabled_before_construction(monkeypatch):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "services" / "worker" / "function_app.py"
    spec = importlib.util.spec_from_file_location("agent_timer_host_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    factory, analysis, collection, legacy = Mock(), Mock(), Mock(), Mock()
    monkeypatch.setattr(module, "create_worker_watch_agent", factory)
    monkeypatch.setattr(module, "create_worker_analysis", analysis)
    monkeypatch.setattr(module, "create_worker_watch", collection)
    monkeypatch.setattr(module, "create_worker_service", legacy)
    functions = {f.get_function_name(): f.get_user_function() for f in module.app.get_functions()}
    monkeypatch.delenv("ITOPS_WATCH_AGENT_ENABLED", raising=False)
    functions["watch_assess"](SimpleNamespace(past_due=False))
    factory.assert_not_called()
    monkeypatch.setenv("ITOPS_WATCH_AGENT_ENABLED", "true")
    functions["watch_assess"](SimpleNamespace(past_due=False))
    factory.return_value.tick.assert_called_once()
    analysis.assert_not_called()
    collection.assert_not_called()
    legacy.assert_not_called()


def test_assessment_routes_keep_the_exact_viewer_acl_and_never_accept_writes(portal):
    from agentic_itops.service_watch_analysis import register_analysis_routes

    client, remote = portal
    remote.invoke.return_value = envelope()
    register_analysis_routes(
        client.application, remote, [OID], validate=validate_request,
        prefix="/api/watch/agent", endpoint_prefix="watch_agent", ui_flag="WATCH_AGENT_UI_ENABLED",
        build_probe=lambda: {**BUILD, "service": "review"},
    )
    assert client.get("/api/watch/agent").status_code == 401
    assert client.get("/api/watch/agent", headers={"Test-Identity": OTHER}).status_code == 403
    remote.invoke.assert_not_called()
    authorized = {"Test-Identity": OID}
    result = client.get("/api/watch/agent", headers=authorized)
    assert result.status_code == 200 and result.json["data"]["state"] == "paused"
    assert result.headers["Cache-Control"] == "no-store"
    assert client.post("/api/watch/agent", headers=authorized).status_code == 405
    assert client.get("/api/watch/agent/run", headers=authorized).status_code == 422
    assert client.get("/api/watch/agent/assessments?limit=1&limit=2", headers=authorized).status_code == 422


def test_assessment_template_is_independent_and_has_no_manual_model_trigger():
    from pathlib import Path
    from flask import Flask, render_template

    root = Path(__file__).resolve().parents[1] / "agentic_itops" / "review"
    app = Flask("watch-agent-template", template_folder=str(root / "templates"))
    with app.test_request_context():
        before = render_template("watch.html", nonce="test-only")
        app.config.update(WATCH_AGENT_UI_ENABLED=True, WATCH_ANALYSIS_UI_ENABLED=True)
        after = render_template("watch.html", nonce="test-only")
    assert "watch-agent.js" not in before
    assert "watch-agent.js" in after and "Automatic agent assessments" in after
    assert "No investigation request is needed." in after
    assert "No AI interpretation" not in after
    assert "Numerical monitoring" in after and "Collection status" in after
    assert 'id="agent-request-status"' in after and 'aria-live="polite"' in after
    source = (root / "static" / "watch-agent.js").read_text()
    assert "innerHTML" not in source and "method:" not in source
    assert 'cache: "no-store"' in source and 'redirect: "error"' in source
    assert "values below are stale" in source and ".textContent" in source
