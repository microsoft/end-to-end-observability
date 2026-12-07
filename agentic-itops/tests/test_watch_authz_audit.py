"""Server-side Watch authorization evidence: decisions, policy fingerprint, no identities."""
import logging
from unittest.mock import Mock

import pytest

from agentic_itops import watch_authz_audit
from agentic_itops.review import Principal, SQLiteReviewRepository, create_app
from agentic_itops.review.contracts import ReviewError
from agentic_itops.service_watch import register_watch_routes
from agentic_itops.service_watch_analysis import register_analysis_routes

OID = "00000000-0000-0000-0000-00000000000a"
OTHER = "00000000-0000-0000-0000-00000000000b"


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture
def captured():
    handler = Capture()
    watch_authz_audit.LOGGER.addHandler(handler)
    watch_authz_audit._ANNOUNCED.clear()
    yield handler.lines
    watch_authz_audit.LOGGER.removeHandler(handler)


def _portal(viewers):
    class Auth:
        def authenticate(self, request):
            identity = request.headers.get("Test-Identity")
            if identity is None:
                raise ReviewError("authentication required", 401)
            return Principal(identity, frozenset({"Viewer"}))
    repository = SQLiteReviewRepository()
    app = create_app({"TESTING": True, "TEST_AUTHENTICATOR": Auth(),
                      "PUBLIC_ORIGIN": "https://review.example", "SECRET_KEY": "test-only-secret" * 4},
                     repository=repository)
    remote = Mock()
    remote.read.return_value = {"watch_id": "midstream", "runs": [], "state": "waiting"}
    register_watch_routes(app, remote, viewers, build_probe=lambda: {"state": "verified"})
    analysis = Mock()
    register_analysis_routes(app, analysis, viewers, build_probe=lambda: {"state": "verified"},
                             prefix="/api/watch/reactive", endpoint_prefix="watch_reactive",
                             ui_flag="WATCH_REACTIVE_UI_ENABLED")
    return app.test_client(), repository, analysis


def test_policy_fingerprint_is_order_free_and_changes_with_membership():
    assert (watch_authz_audit.viewer_policy_sha256({OID, OTHER})
            == watch_authz_audit.viewer_policy_sha256({OTHER, OID}))
    assert watch_authz_audit.viewer_policy_sha256({OID}) != watch_authz_audit.viewer_policy_sha256(set())


def test_startup_announces_each_surface_policy_once(captured):
    client, repository, _ = _portal([OID])
    try:
        config = [line for line in captured if line.startswith("watch_authz_config")]
        sha = watch_authz_audit.viewer_policy_sha256({OID})
        assert len(config) == 2 and all("viewer_sha=" + sha in line and "viewers=1" in line
                                        for line in config)
        assert {line.split()[1] for line in config} == {"surface=watch", "surface=watch_reactive"}
        assert all(OID not in line for line in captured)
    finally:
        repository.close()


def test_every_decision_logs_exactly_one_line_without_identity(captured):
    client, repository, analysis = _portal([OID])
    try:
        captured.clear()
        assert client.get("/api/watch", headers={"Test-Identity": OID}).status_code == 200
        denied = client.get("/api/watch/reactive?watch_id=x&&", headers={"Test-Identity": OTHER})
        assert denied.status_code == 403 and denied.json["error"] == "watch scope forbidden"
        analysis.invoke.assert_not_called()
        assert client.get("/api/watch").status_code == 401
        decisions = [line for line in captured if line.startswith("watch_authz decision=")]
        assert len(decisions) == 2
        assert "decision=allow surface=watch " in decisions[0]
        assert "decision=deny surface=watch_reactive " in decisions[1]
        assert "path=/api/watch/reactive?watch_id=x&&" in decisions[1]
        assert all(OID not in line and OTHER not in line for line in captured)
        statuses = [line.split()[1] for line in captured if line.startswith("watch_authz_response")]
        assert statuses == ["status=200", "status=403"]
        failing = client.get("/api/watch/reactive/unknown-op?watch_id=x", headers={"Test-Identity": OID})
        assert any(line.startswith("watch_authz_response status=%d " % failing.status_code)
                   for line in captured)
    finally:
        repository.close()


def test_empty_list_denies_and_is_fingerprinted(captured):
    client, repository, _ = _portal([])
    try:
        assert client.get("/api/watch", headers={"Test-Identity": OID}).status_code == 403
        empty = watch_authz_audit.viewer_policy_sha256(set())
        assert any("viewers=0" in line and empty in line for line in captured)
        assert any("decision=deny" in line and empty in line for line in captured)
    finally:
        repository.close()


def test_logged_fields_are_bounded_printable():
    assert watch_authz_audit._bounded("a b\nc") == "a_b_c"
    assert len(watch_authz_audit._bounded("x" * 1000)) == 300
    assert watch_authz_audit._bounded("") == "-"
