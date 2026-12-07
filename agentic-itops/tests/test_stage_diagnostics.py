from copy import deepcopy
from types import SimpleNamespace

import pytest

from agentic_itops.review import Principal, SQLiteReviewRepository, create_app
from agentic_itops.review.contracts import OVERLAY, ReviewError
from tests.test_descendant_scope import graph, ROOT, MODEL, UNRELATED
from tests.test_review import OID, ORIGIN, SOURCE


def client_for(queue, calls, *, roles=frozenset({"Operator"}), authenticated=True):
    def authenticate(request):
        if not authenticated:
            raise ReviewError("authentication required", 401)
        return Principal(OID, roles, "bearer")

    repo = SQLiteReviewRepository()
    app = create_app({
        "TESTING": True, "PUBLIC_ORIGIN": ORIGIN, "SECRET_KEY": "offline-stage-" * 4,
        "TEST_AUTHENTICATOR": SimpleNamespace(authenticate=authenticate),
    }, repository=repo, work_submitter=queue,
        stage_diagnostics=lambda job, source: calls.append((job, source)) or {
            "job_id": job, "journal_status": "available", "workflow_status": "failed", "stages": [],
            "acceptance_allowed": False, **OVERLAY},
        entitlements={OID: {(SOURCE["producer_key"], SOURCE["run_id"], SOURCE["domain"])}},
        source_catalog={(SOURCE["producer_key"], SOURCE["run_id"], SOURCE["domain"]): SOURCE})
    return app.test_client(), repo


@pytest.mark.parametrize("roles,authenticated,status", [
    ({"Operator"}, True, 200), ({"Viewer"}, True, 403), ({"Analyst"}, True, 403),
    ({"Operator"}, False, 401),
])
def test_stage_route_requires_authentication_operator_and_root_lineage(graph, roles, authenticated, status):
    calls = []
    client, repo = client_for(graph, calls, roles=frozenset(roles), authenticated=authenticated)
    try:
        response = client.get(f"/job-stages/{MODEL}?root_job_id={ROOT}")
        assert response.status_code == status
        assert len(calls) == (1 if status == 200 else 0)
        if status == 200:
            assert calls[0] == (MODEL, SOURCE)
            assert response.json["acceptance_allowed"] is False
            assert response.headers["Cache-Control"] == "no-store"
    finally:
        repo.close()


@pytest.mark.parametrize("path,status", [
    (f"/job-stages/{MODEL}", 403),
    (f"/job-stages/{UNRELATED}?root_job_id={ROOT}", 403),
    (f"/job-stages/{MODEL}?root_job_id={ROOT}&root_job_id={ROOT}", 422),
    (f"/job-stages/{MODEL}?root_job_id=invalid", 422),
    (f"/job-stages/{MODEL}?root_job_id={ROOT}&output=raw", 422),
    ("/job-stages/invalid", 422),
])
def test_stage_diagnostics_cannot_bypass_existing_scope_checks(graph, path, status):
    calls = []
    client, repo = client_for(graph, calls)
    try:
        assert client.get(path).status_code == status
        assert calls == []
    finally:
        repo.close()


def test_stage_diagnostics_foreign_domain_and_unproven_parent_are_denied(graph):
    calls = []
    client, repo = client_for(graph, calls)
    try:
        graph.jobs[ROOT]["payload"]["source"] = {**deepcopy(SOURCE), "domain": "foreign"}
        assert client.get(f"/job-stages/{MODEL}?root_job_id={ROOT}").status_code == 403
        assert calls == []
    finally:
        repo.close()


def test_stage_ui_is_explicitly_partial_read_only_and_has_root_context(graph):
    client, repo = client_for(graph, [])
    try:
        page = client.get("/")
        assert page.status_code == 200
        assert b'data-kind="job-stages"' in page.data
        assert b"Failed / Incomplete" in page.data
        assert b"Stage root context (optional)" in page.data
        assert b"never enables acceptance" in page.data
    finally:
        repo.close()
