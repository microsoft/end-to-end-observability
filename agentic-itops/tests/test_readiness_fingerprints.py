"""Fingerprint equality is evidence comparison, never permission to run a model."""
from copy import deepcopy
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from agentic_itops.consumer.contracts import canonical, digest
from agentic_itops.consumer.storage_contract import IntegrityConflict
from agentic_itops.readiness import candidate_fingerprint, configuration_fingerprints
from agentic_itops.service_runtime import WorkerDependencyReadiness
from tests.test_dependency_readiness import (
    configuration_receipt, probe_receipt, projection_receipt, readiness_fixture,
)
from tests.test_operator_investigation import operator_fixture, prepare


def test_normalization_removes_only_the_five_documented_provenance_paths(tmp_path):
    f = prepare(operator_fixture(tmp_path))
    old = f.operator_candidate
    before = canonical(old)
    fingerprint = candidate_fingerprint(old)
    changed = deepcopy(old)
    changed.update(incident_id="investigation-" + "b" * 64,
                   incident_fingerprint="investigation-" + "b" * 64)
    changed["trigger"].update(approval_id="diagnostic-r2", request_job_id="c" * 64,
                               requested_at_utc="2026-09-18T19:00:00Z")
    assert digest(changed) != digest(old)
    assert candidate_fingerprint(changed)["sha256"] == fingerprint["sha256"]
    assert candidate_fingerprint(changed)["excluded_provenance"] != fingerprint["excluded_provenance"]
    assert canonical(old) == before
    changes = [
        lambda c: c["observations"][0]["Payload"].update(value=999),
        lambda c: c["observations"][0].update(ObservedAt="2026-09-18T00:00:00Z"),
        lambda c: c["observations"].reverse(),
        lambda c: c["evidence_refs"][0].update(source_sha256="d" * 64),
        lambda c: c["evidence_refs"][0].update(event_key="different"),
        lambda c: c["evidence_refs"][0].update(event_id="different"),
        lambda c: c["trigger"]["source_evidence"][0].update(sha256="d" * 64),
        lambda c: c["trigger"]["source_evidence"][0].update(byte_length=1),
        lambda c: c["trigger"].update(reason="Different question"),
        lambda c: c["trigger"].update(requested_by_oid="ffffffff-ffff-ffff-ffff-ffffffffffff"),
        lambda c: c["trigger"].update(kind="not-an-investigation"),
        lambda c: c["target"].update(entity_id="other-pump"),
        lambda c: c["target"].update(location_id="other-location"),
        lambda c: c["source"].update(run_id="other-run"),
        lambda c: c["source"].update(producer_key="other-producer"),
        lambda c: c.update(OperationalUse="allowed"),
        lambda c: c.update(unrecognized_content="must-also-be-hashed"),
        lambda c: c["trigger"].update(unrecognized_content="must-also-be-hashed"),
    ]
    for change in changes:
        altered = deepcopy(old)
        change(altered)
        assert candidate_fingerprint(altered)["sha256"] != fingerprint["sha256"]


def test_readiness_verifies_raw_candidate_bytes_before_fingerprinting_or_probes():
    service, calls, _, _ = readiness_fixture()
    service.evidence = SimpleNamespace(read=lambda _: b'{"unexpected":"content"}')
    with pytest.raises(IntegrityConflict):
        service.read({"Authorization": "unit"}, "a" * 64)
    assert calls == []


def test_old_candidate_inspection_survives_approval_transition_without_reauthorization(tmp_path):
    f = prepare(operator_fixture(tmp_path))
    config = {key: value for key, value in configuration_receipt().items() if key != "observed_at_utc"}
    service = WorkerDependencyReadiness(
        f.scope, f.store, SimpleNamespace(authenticate=lambda *args: None), f.runtime.evidence,
        probe_receipt, projection_receipt, configuration_fingerprints=config)
    before = service.read({}, f.reasoning_id)
    service.configuration_fingerprints["operator_approval_sha256"] = "e" * 64
    after = service.read({}, f.reasoning_id)
    assert before["candidate_content"] == after["candidate_content"]
    assert after["candidate_content"]["excluded_provenance"]["approval_id"] == "offline-one-batch"
    assert before["runtime_configuration"]["operator_approval_sha256"] != (
        after["runtime_configuration"]["operator_approval_sha256"])
    assert not f.transport.calls
    assert f.store.get_job(f.reasoning_id)["status"] == "queued"


def test_configuration_hashes_use_exact_canonical_documents_without_secret_values(tmp_path):
    f = prepare(operator_fixture(tmp_path))
    embedding = asdict(f.runtime.ledger.limits)
    expired = {"approval_id": "old", "expires_at_utc": "2000-01-01T00:00:00Z", "opaque": "not-exposed"}
    result = configuration_fingerprints("a" * 64, f.runtime.ledger.limits, embedding, expired, f.scope)
    assert result["operator_approval_sha256"] == digest(expired)
    assert result["embedding_config_sha256"] == digest(embedding)
    assert "not-exposed" not in canonical(result).decode()
    assert "2000-01-01" not in canonical(result).decode()
