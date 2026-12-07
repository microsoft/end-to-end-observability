"""Read-only AI timeline derived from retained M3 artifacts and their original M2 evidence."""
from ..consumer.contracts import ContractError, canonical, digest
from .contracts import SAFETY, seal
from .projection import project_case


def assessment_contribution(config, retained, analysis_backend):
    artifact, context, revision = (retained[key] for key in ("artifact", "context", "revision"))
    selectors = {key: revision[key] for key in ("snapshot_id", "revision_id")}
    projection = project_case(
        config.scope, analysis_backend.invoke("profile_signals", selectors),
        analysis_backend.invoke("run_analytical_check", {**selectors, "method": "recovery"}),
        source_sequence=revision["sequence"], assessment=artifact["assessment"], expected_context=context)
    if (projection["source"]["replayed_result_sha256"] != revision["result_sha256"]
            or projection["assessment"]["review_id"] != artifact["review_id"]):
        raise ContractError("watch_outputs_assessment_history_binding_differs")
    result = seal({
        "schema_version": "watch-output-assessment-contribution-v1",
        "case_id": projection["case_id"], "watch_id": config.watch_id,
        "run_id": revision["run_id"], "review_id": artifact["review_id"],
        "available_at": artifact["available_at"], "source": projection["source"],
        "assessment": projection["assessment"],
        "assessment_artifact_sha256": digest(artifact), "expected_context_sha256": digest(context),
        "timeline_role": "historical_assessment", "historical_as_of_reference": True,
        "current_admission_authorized": False, **SAFETY,
    }, "contribution_id")
    if len(canonical(result)) > 8192:
        raise ContractError("watch_outputs_assessment_history_too_large")
    return result
