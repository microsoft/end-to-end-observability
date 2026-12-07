"""Classify known failures without exposing stored exception text or model output."""
from dataclasses import asdict
import json
import re

from ..consumer.responses import ProviderFailureDetails
from ..consumer.schema_diagnostics import KEYWORDS as SCHEMA_KEYWORDS, from_stored_message, schema_fields
from ..runtime import AGENTS, SPECIALIST_ORDER


PORTFOLIO_REASONS = (
    "completed draft requires citations",
    "insufficient evidence requires explicit gaps",
    "nested evidence must appear in citations",
    "citation is not in trusted evidence",
    "document revision must match its citation",
)
AGENT_GUARD_REASONS = frozenset({
    "unbound or recursive agent invocation",
    "complete agent context exceeds the bound; truncation is forbidden",
    "provider response exceeds its supported byte bound",
    "provider response has no supported output",
    "native or unknown tool activity has no proven isolation/budget bound",
    "parallel function dispatch is not authorized",
    "invalid assistant output message",
    "agent refused or returned unsupported message content",
    "agent output text is malformed",
    "agent final result must be a nonempty object",
    "agent requested an unbound function",
    "function arguments must be a JSON string",
    "function arguments must be an object",
    "trusted function returned no explicit result",
    "provider usage is absent; full reservation retained",
    "provider usage is invalid; full reservation retained",
    "knowledge document IDs cannot shadow source observation IDs",
    "retrieved knowledge has no bound eligibility/revocation guard",
    "retrieved knowledge support has expired",
    "knowledge citation revision does not match the approved retrieval",
    "observation citation cannot claim a knowledge document revision",
    "knowledge document was not retrieved at the declared approved revision",
    "agent substituted another incident fingerprint",
    "agent substituted the trusted producer industry",
    "postmortem cannot replace administrative closure with observed recovery",
    "an empty RCA requires explicit notable absence",
    "planner target/radius differs from the single authorized synthetic entity",
    "planner runbook was not returned by approved retrieval",
    "coordinator rewrote the validated proposal, gate or RCA",
    "gate policy changed within a version-bound runtime",
    "synthetic proposal unexpectedly received operational authority",
    "source evidence expired during reasoning",
    "delegation is restricted to the actual coordinator",
    "coordinator violated the required specialist order",
    "communications require the exact finalized planner gate receipt",
    "postmortem changed the trusted closure basis",
    "hygiene invented a quantitative savings estimate",
})
ERROR_CODES = {
    "PortfolioError", "AgentFailure", "ValidationError", "ContractError",
    "RateLimitError", "BudgetExceeded", "IntegrityConflict", "LostLease",
}
SCHEMA_HEADER = re.compile(
    r"\n\nFailed validating '([A-Za-z]+)' in schema"
    r"((?:\[(?:'[A-Za-z_][A-Za-z_0-9]{0,63}'|[0-9]{1,5})\]){0,24}):\n"
)


def _schema_failure(message):
    if not isinstance(message, str) or not message.startswith("ValidationError: ") or len(message) > 2000:
        return None
    try:
        # ConsumerWorker stores a JSON-escaped, bounded exception string.
        decoded = json.loads('"' + message + '"')
    except json.JSONDecodeError:
        return None
    matches = list(SCHEMA_HEADER.finditer(decoded))
    if len(matches) != 1 or matches[0][1] not in SCHEMA_KEYWORDS:
        return None
    match = matches[0]
    parts = re.findall(r"\['([A-Za-z_][A-Za-z_0-9]{0,63})'\]|\[([0-9]{1,5})\]", match[2])
    result = {
        "status": "classified", "error_code": "ValidationError",
        "reason": "schema_validation_failed",
        "diagnostic_basis": "retained_jsonschema_exception_structure",
        "schema_keyword": match[1],
        "schema_path": [
            name if name in schema_fields() else "unclassified" if name else int(index)
            for name, index in parts
        ],
    }
    missing = re.match(r"ValidationError: '([A-Za-z_][A-Za-z_0-9]{0,63})' is a required property\n\n", decoded)
    if match[1] == "required" and missing:
        result["missing_property"] = missing[1] if missing[1] in schema_fields() else "unclassified"
    return result


def _agent_guard_failure(message):
    if type(message) is not str or len(message) > 512:
        return None
    for reason in AGENT_GUARD_REASONS:
        if message == "AgentFailure: " + reason:
            return {"reason": reason, "diagnostic_basis": "exact_runtime_guard_message"}
    match = re.fullmatch(
        r"AgentFailure: coordinator finished before all specialist/gate stages: "
        r"missing_stages=([a-z,-]{1,128}); gate_receipt_present=(True|False)", message)
    if match is None:
        return None
    stages = [] if match[1] == "none" else match[1].split(",")
    if stages != [stage for stage in SPECIALIST_ORDER if stage in stages]:
        return None
    return {
        "reason": "coordinator finished before all specialist/gate stages",
        "diagnostic_basis": "bounded_runtime_progress_message",
        "remaining_specialist_stages": stages,
        "gate_receipt_present": match[2] == "True",
    }


def failure_diagnostic(job: dict) -> dict:
    if job.get("status") != "failed":
        return {"status": "not_failed"}
    code = job.get("error_code")
    if code == "ValidationError":
        structural = from_stored_message(job.get("error_message"))
        if structural is not None:
            return {"status": "classified", "error_code": code,
                    "reason": "schema_validation_failed",
                    "diagnostic_basis": "validation_boundary_metadata", **structural}
        details = _schema_failure(job.get("error_message"))
        if details is not None:
            return details
        message = job.get("error_message")
        if (type(message) is str and len(message) <= 2000
                and message.startswith("ValidationError: ")
                and message.endswith(" [diagnostic text truncated]")):
            return {"status": "unclassified_failure", "error_code": code,
                    "details_unavailable": "stored_diagnostic_truncated"}
    if code == "AgentFailure":
        message = job.get("error_message")
        details = ProviderFailureDetails.from_stored_message(message)
        if message == "AgentFailure: provider response did not complete successfully":
            details = ProviderFailureDetails(None, None, None, None)
        if details is not None:
            return {"status": "classified", "error_code": code,
                    "reason": "provider_response_failed", **asdict(details)}
        guard = _agent_guard_failure(message)
        if guard is not None:
            return {"status": "classified", "error_code": code, **guard}
    if code == "PortfolioError":
        for agent in AGENTS:
            for reason in PORTFOLIO_REASONS:
                if job.get("error_message") == f"PortfolioError: {agent}: {reason}":
                    return {"status": "classified", "error_code": code,
                            "agent": agent, "reason": reason}
    return {"status": "unclassified_failure",
            "error_code": code if type(code) is str and code in ERROR_CODES else "unclassified"}
