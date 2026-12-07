from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from agentic_itops import release_identity
from agentic_itops.readiness import READINESS_VERSION
from agentic_itops.review.advancement import RemoteWorkAdvancer
from agentic_itops.review.contracts import ReviewError
from tests.test_dependency_readiness import JOB, readiness_fixture


def build(verified=True):
    return {
        "version": release_identity.BUILD_VERSION,
        "service": "worker", "state": "verified" if verified else "unverified",
        "content_sha256": "a" * 64 if verified else None,
        "captured_at_utc": datetime.now(timezone.utc).isoformat() if verified else None,
        "reason": None if verified else "startup_not_captured",
    }


def through_bridge(receipt):
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, json=receipt)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = RemoteWorkAdvancer(
            "https://worker.example",
            SimpleNamespace(get_token=lambda scope: SimpleNamespace(token="fixture")),
            client, token_scope="api://00112233-4455-6677-8899-aabbccddeeff/.default").readiness(JOB)
    assert len(requests) == 1 and requests[0].method == "GET"
    return result


@pytest.mark.parametrize("verified", [True, False])
def test_readiness_v2_proves_build_or_truthfully_reports_unverified_without_models(verified):
    service, calls, _, _ = readiness_fixture()
    proof = build(verified)
    service.running_build = lambda: deepcopy(proof)
    result = service.read({"Authorization": "unit"}, JOB)
    assert result["readiness_version"] == READINESS_VERSION
    assert result["running_build"] == proof
    assert result["status"] == ("verified" if verified else "build_unverified")
    assert result["execution_allowed"] is False
    assert through_bridge(result) == result
    assert [item[0] for item in calls] == ["evidence", "projection", "search"]


def test_historical_legacy_readiness_still_reads_without_build_fields():
    service, _, _, _ = readiness_fixture()
    result = service.read({"Authorization": "unit"}, JOB)
    assert "running_build" not in result and "readiness_version" not in result
    assert through_bridge(result) == result


@pytest.mark.parametrize("change", [
    lambda value: value.update(readiness_version="unknown"),
    lambda value: value.pop("running_build"),
    lambda value: value.pop("readiness_version"),
    lambda value: value["running_build"].update(version="unknown"),
    lambda value: value["running_build"].update(content_sha256="bad"),
    lambda value: value["running_build"].update(service="tools"),
    lambda value: value["running_build"].update(state="unverified"),
    lambda value: value["running_build"].update(captured_at_utc="bad"),
    lambda value: value["running_build"].update(extra="must-not-be-exposed"),
    lambda value: value["running_build"].update(service=[]),
])
def test_private_bridge_rejects_malformed_or_unsupported_build_protocol(change):
    service, _, _, _ = readiness_fixture()
    service.running_build = lambda: build()
    result = service.read({"Authorization": "unit"}, JOB)
    change(result)
    with pytest.raises(ReviewError):
        through_bridge(result)


def test_build_metadata_does_not_bypass_authentication_or_candidate_identity():
    service, calls, job, _ = readiness_fixture()
    proof_calls = []
    service.running_build = lambda: proof_calls.append("build") or build()
    with pytest.raises(ReviewError):
        service.read({}, JOB)
    assert not calls and not proof_calls
