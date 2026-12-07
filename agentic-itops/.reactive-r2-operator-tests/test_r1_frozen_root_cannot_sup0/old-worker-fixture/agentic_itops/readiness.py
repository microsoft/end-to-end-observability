"""Content-only readback metadata; never an execution or approval receipt."""
from __future__ import annotations

import re

from .consumer.contracts import ContractError, canonical, digest, strict_json, utc


CANDIDATE_VERSION = "candidate-content-without-batch-provenance-v1"
CONFIGURATION_VERSION = "effective-runtime-configuration-v1"
READINESS_VERSION = "job-readiness-v2"
PROVENANCE_FIELDS = (
    "incident_id", "incident_fingerprint", "approval_id", "request_job_id", "requested_at_utc",
)
CONFIGURATION_HASHES = (
    "runtime_config_sha256", "operator_approval_sha256", "embedding_config_sha256",
    "chat_policy_sha256", "embedding_policy_sha256", "source_scope_sha256",
)


def candidate_fingerprint(candidate):
    normalized = strict_json(canonical(candidate))
    if not isinstance(normalized, dict):
        raise ContractError("candidate content must be an object")
    excluded = {key: None for key in PROVENANCE_FIELDS}
    for key in ("incident_id", "incident_fingerprint"):
        excluded[key] = normalized.pop(key, None)
    trigger = normalized.get("trigger")
    if trigger is not None:
        if not isinstance(trigger, dict):
            raise ContractError("candidate trigger must be an object")
        for key in ("approval_id", "request_job_id", "requested_at_utc"):
            excluded[key] = trigger.pop(key, None)
    result = {"version": CANDIDATE_VERSION, "sha256": digest(normalized),
              "excluded_provenance": excluded}
    validate_candidate_fingerprint(result)
    return result


def configuration_fingerprints(runtime_hash, chat_policy, embedding_document, approval_document, scope):
    from .consumer.budget import BudgetLimits
    embedding = BudgetLimits.parse(embedding_document)
    if approval_document is not None and not isinstance(approval_document, dict):
        raise ContractError("readiness approval fingerprint requires an object or an absent approval")
    return {
        "version": CONFIGURATION_VERSION, "runtime_config_sha256": runtime_hash,
        "operator_approval_sha256": digest(approval_document),
        "embedding_config_sha256": digest(embedding_document),
        "chat_policy_sha256": chat_policy.sha256,
        "embedding_policy_sha256": embedding.sha256,
        "source_scope_sha256": digest({"producer_key": scope.producer.key, "run_id": scope.run_id}),
    }


def _hash(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def validate_candidate_fingerprint(value):
    if (not isinstance(value, dict) or set(value) != {"version", "sha256", "excluded_provenance"}
            or value["version"] != CANDIDATE_VERSION or not _hash(value["sha256"])
            or not isinstance(value["excluded_provenance"], dict)
            or set(value["excluded_provenance"]) != set(PROVENANCE_FIELDS)):
        raise ContractError("unsupported bounded candidate fingerprint")
    excluded = value["excluded_provenance"]
    for key in ("incident_id", "incident_fingerprint", "approval_id"):
        item = excluded[key]
        if item is not None and (not isinstance(item, str)
                                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,179}", item)):
            raise ContractError("invalid excluded provenance identifier")
    if excluded["request_job_id"] is not None and not _hash(excluded["request_job_id"]):
        raise ContractError("invalid excluded preparation identity")
    if excluded["requested_at_utc"] is not None:
        if not isinstance(excluded["requested_at_utc"], str) or len(excluded["requested_at_utc"]) > 40:
            raise ContractError("invalid excluded request timestamp")
        utc(excluded["requested_at_utc"])


def validate_configuration_fingerprints(value):
    if (not isinstance(value, dict)
            or set(value) != {"version", "observed_at_utc", *CONFIGURATION_HASHES}
            or value["version"] != CONFIGURATION_VERSION
            or any(not _hash(value[key]) for key in CONFIGURATION_HASHES)
            or not isinstance(value["observed_at_utc"], str) or len(value["observed_at_utc"]) > 40):
        raise ContractError("unsupported bounded runtime configuration fingerprints")
    utc(value["observed_at_utc"])


def validate_build_readiness(value):
    from .release_identity import BuildProofError, validate_running_build
    if value.get("readiness_version") != READINESS_VERSION:
        raise ContractError("unsupported running-build readiness version")
    try:
        build = validate_running_build(value["running_build"])
    except (BuildProofError, KeyError) as exc:
        raise ContractError("invalid running-build readiness proof") from exc
    if (build["service"] != "worker"
            or value.get("status") != ("verified" if build["state"] == "verified" else "build_unverified")):
        raise ContractError("running-build readiness status differs from proof")
    return build
