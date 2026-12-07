"""Application-owned identity for validated v2 analytical payloads."""
from dataclasses import asdict

from .consumer.contracts import ContractError, digest
from .portfolio_schemas import CONTRACT_VERSION


def candidate_identity(workflow_id, candidate, reference):
    return {
        "schema_version": "1",
        "contract_version": CONTRACT_VERSION,
        "authority": "immutable_candidate",
        "workflow_id": workflow_id,
        "incident_id": candidate["incident_id"],
        "incident_fingerprint": candidate["incident_fingerprint"],
        "candidate_evidence": asdict(reference),
    }


def validate_result_binding(result, candidate, reference):
    if (result["trusted_identity"] != candidate_identity(result["workflow_id"], candidate, reference)
            or result["source"] != candidate["source"]):
        raise ContractError("result identity differs from its SQL-owned immutable candidate")


def bind_result_identity(result, candidate, reference):
    if (result["incident_id"] != candidate["incident_id"]
            or result["coverage"]["candidate_evidence"] != asdict(reference)):
        raise ContractError("result identity must bind its exact immutable candidate")
    forbidden = {"incident_fingerprint", "incident_id", "workflow_id", "trusted_identity"}
    for stage in result["stage_results"].values():
        if forbidden.intersection(stage.get("output", {})):
            raise ContractError("analytical payload cannot supply application identity")
    identity = candidate_identity(result["workflow_id"], candidate, reference)
    result["schema_version"] = "2"
    result["versions"]["output_contract_version"] = CONTRACT_VERSION
    result["trusted_identity"] = identity
    for stage in result["stage_results"].values():
        if "output" in stage:
            stage["identity_sha256"] = digest(identity)
