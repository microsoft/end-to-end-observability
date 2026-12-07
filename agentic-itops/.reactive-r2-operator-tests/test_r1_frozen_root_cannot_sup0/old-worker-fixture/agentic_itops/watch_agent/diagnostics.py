"""Private typed selection diagnostics and bounded public failure provenance."""
import re

from jsonschema import Draft202012Validator

from ..consumer.contracts import ContractError, canonical, digest
from .contracts import (
    LEGACY_FUNCTION_SCHEMAS, PROFILE_NAME, COMPRESSOR_PROFILE_NAME, COMPRESSOR_PROFILE_VERSION,
    profile_contract, profile_identity,
)


FAILURE_CODES = frozenset("""
watch_agent_requires_a_successful_tool watch_agent_assessment_scope_invalid
watch_agent_assessed_signals_required watch_agent_fact_identity_invalid
watch_agent_fact_pointer_invalid watch_agent_fact_pointer_missing watch_agent_fact_must_be_scalar
watch_agent_duplicate_fact_id watch_agent_fact_cites_prior_assessment
watch_agent_fact_cites_signal_identity watch_agent_fact_cites_audit_hash watch_agent_fact_evidence_unknown
watch_agent_fact_not_exact_numerical_evidence watch_agent_fact_not_a_constrained_value
watch_agent_fact_outside_assessed_signals watch_agent_interpretation_fact_missing
watch_agent_interpretation_category_differs watch_agent_limitations_required
watch_agent_evidence_gap_required watch_agent_previous_relation_invalid
watch_agent_numerical_check_required watch_agent_supported_change_not_grounded
watch_agent_pattern_requires_approved_slope_and_movement watch_agent_assessment_baseline_not_ready
watch_agent_missing_quality_is_not_normal_or_recovery watch_agent_open_finding_is_not_normal_or_recovered
watch_agent_normal_requires_exact_checked_conditions watch_agent_recovery_not_observed
watch_agent_alternative_not_grounded watch_agent_quality_alternative_not_grounded
watch_agent_assessment_envelope_invalid watch_agent_assessment_agent_invalid
watch_agent_assessment_agent_differs watch_agent_assessment_scope_differs
watch_agent_assessment_previous_differs watch_agent_assessment_manifest_invalid
watch_agent_assessment_evidence_differs watch_agent_assessment_initial_evidence_invalid
watch_agent_assessment_tool_request_invalid watch_agent_assessment_tool_scope_differs
watch_agent_assessment_tool_method_differs watch_agent_assessment_initial_evidence_missing
watch_agent_assessment_initial_context_differs watch_agent_assessment_profiles_invalid
watch_agent_assessment_previous_invalid watch_agent_invalid_output
watch_agent_signal_reference_unknown watch_agent_fact_reference_unknown
watch_agent_fact_reference_limit
watch_agent_duplicate_fact_reference watch_agent_evidence_reference_order_invalid
watch_agent_resolved_assessment_differs watch_agent_selection_registry_required
watch_agent_model_output_invalid watch_agent_profile_unknown watch_agent_profile_version_unknown
watch_agent_profile_not_approved
watch_agent_selection_profile_invalid watch_agent_selection_diagnostic_invalid
watch_agent_selection_audit_missing_invocation watch_agent_selection_audit_required
watch_agent_profile_pack_binding_differs watch_agent_previous_scope_invalid
""".split())
ERROR_TYPES = frozenset((
    "ContractError", "IntegrityConflict", "ValidationError", "BudgetExceeded",
    "AgentFailure", "TimeoutError", "OSError", "unclassified",
    "BadRequestError", "APIConnectionError", "APITimeoutError", "APIStatusError",
    "AuthenticationError", "PermissionDeniedError", "RateLimitError", "NotFoundError",
    "InternalServerError",
))
COMPONENTS = frozenset(
    "agentic_itops." + name for name in (
        "watch_agent.engine", "watch_agent.contracts", "watch_agent.diagnostics", "watch_agent.store", "watch_agent.runtime",
        "watch_analysis.runtime", "consumer.responses", "consumer.budget",
    )
)


def failure_diagnostic(error):
    frames = []
    trace = error.__traceback__
    while trace is not None:
        component = trace.tb_frame.f_globals.get("__name__")
        if component in COMPONENTS:
            frames.append({"component": component, "line": trace.tb_lineno})
        trace = trace.tb_next
    name = type(error).__name__
    message = str(error)
    return {
        "code": message if isinstance(error, ContractError) and message in FAILURE_CODES else "unclassified",
        "error_type": name if name in ERROR_TYPES else "unclassified",
        "frames": frames[-4:],
    }


def validate_failure_diagnostic(value):
    if (type(value) is not dict or set(value) != {"code", "error_type", "frames"}
            or type(value["code"]) is not str or type(value["error_type"]) is not str
            or value["code"] not in FAILURE_CODES | {"unclassified"}
            or value["error_type"] not in ERROR_TYPES
            or type(value["frames"]) is not list or len(value["frames"]) > 4):
        raise ContractError("watch_agent_failure_diagnostic_invalid")
    for frame in value["frames"]:
        if (type(frame) is not dict or set(frame) != {"component", "line"}
                or type(frame["component"]) is not str
                or frame["component"] not in COMPONENTS
                or type(frame["line"]) is not int or not 1 <= frame["line"] <= 1_000_000):
            raise ContractError("watch_agent_failure_diagnostic_invalid")


SELECTION_DIAGNOSTIC_VERSION = "watch-agent-selection-diagnostic-v1"
SELECTION_DIAGNOSTIC_KIND = "proposal_observed"
MAX_SELECTION_BYTES = 8192
MAX_SELECTION_DIAGNOSTIC_BYTES = 65536


def selection_diagnostic_id(value):
    return digest([value["review_id"], value["invocation_id"], SELECTION_DIAGNOSTIC_KIND,
               value["model_selection_sha256"], value["catalogue_sha256"]])


def validate_selection_diagnostic(value, *, expected_context=None, expected_pins=None, candidate_approval=None):
    """Validate private metadata only; never authorize it as an assessment."""
    invalid = "watch_agent_selection_diagnostic_invalid"
    identity_fields = ("review_id", "watch_id", "run_id", "snapshot_id", "revision_id", "pack_sha256")
    required = set(identity_fields) | {
        "kind", "event_id", "profile_sha256", "agent", "agent_version", "contract_sha256",
        "stage_attempt_id", "invocation_id", "selection_schema_version", "profile_version",
        "model_selection", "model_selection_sha256", "catalogue", "catalogue_sha256",
        "diagnostic_only", "execution_allowed",
    }
    if (type(value) is not dict or set(value) != required
        or len(canonical(value)) > MAX_SELECTION_DIAGNOSTIC_BYTES
        or value["kind"] != SELECTION_DIAGNOSTIC_KIND
        or value["selection_schema_version"] != SELECTION_DIAGNOSTIC_VERSION
        or value["profile_version"] != "3" or value["diagnostic_only"] is not True
        or value["execution_allowed"] is not False or value["agent"] not in (PROFILE_NAME, COMPRESSOR_PROFILE_NAME)):
        raise ContractError(invalid)
    hex_digest = lambda item: type(item) is str and re.fullmatch("[a-f0-9]{64}", item) is not None
    for key in ("event_id", "snapshot_id", "revision_id", "pack_sha256", "profile_sha256",
            "contract_sha256", "model_selection_sha256", "catalogue_sha256"):
        if not hex_digest(value[key]):
            raise ContractError(invalid)
    compressor = value["agent"] == COMPRESSOR_PROFILE_NAME
    compiler_version = COMPRESSOR_PROFILE_VERSION if compressor else "3"
    expected_profile_sha = profile_identity(compiler_version, profile_name=value["agent"])["sha256"]
    baseline_profile_sha = expected_profile_sha
    if candidate_approval is not None:
        from ..watch_recipes.compiler import CandidateApproval
        if (not isinstance(candidate_approval, CandidateApproval)
                or compressor != candidate_approval.offline_only):
            raise ContractError(invalid)
        expected_profile_sha = candidate_approval.compiled["profile_sha256"]
        if (value["contract_sha256"] != candidate_approval.document["agent_contract_sha256"]
                or value["agent_version"] != candidate_approval.document["agent_version"]
                or value["pack_sha256"] != candidate_approval.document["pack_sha256"]):
            raise ContractError(invalid)
    if compressor:
        from .binding import validate_profile_binding
        validate_profile_binding(
            profile_name=value["agent"],
            profile_sha256=baseline_profile_sha if candidate_approval is not None else value["profile_sha256"],
            watch_id=value["watch_id"], pack_sha256=value["pack_sha256"])
    if (value["profile_sha256"] != expected_profile_sha
        or any(type(value[key]) is not str or not 1 <= len(value[key].encode("utf-8")) <= 256
               or any(ord(char) < 32 for char in value[key]) for key in ("watch_id", "run_id"))
        or type(value["review_id"]) is not str
        or not re.fullmatch("[A-Za-z0-9_-]{1,128}", value["review_id"])
        or type(value["agent_version"]) is not str
        or not re.fullmatch("[1-9][0-9]{0,127}", value["agent_version"])
        or type(value["stage_attempt_id"]) is not str
        or not re.fullmatch("[a-f0-9]{32}", value["stage_attempt_id"])
        or type(value["invocation_id"]) is not str
        or not re.fullmatch("[A-Za-z0-9_.:-]{1,128}", value["invocation_id"])):
        raise ContractError(invalid)
    if expected_context is not None and (
        type(expected_context) is not dict
        or any(value[key] != expected_context.get(key) for key in identity_fields)
    ):
        raise ContractError(invalid)
    pin_fields = {"agent_name": "agent", "agent_version": "agent_version",
              "contract_sha256": "contract_sha256", "profile_sha256": "profile_sha256",
              "approved_pack_sha256": "pack_sha256"}
    if expected_pins is not None and (
        type(expected_pins) is not dict
        or any(expected_pins.get(pin) != value[key] for pin, key in pin_fields.items())
    ):
        raise ContractError(invalid)
    selection, catalogue = value["model_selection"], value["catalogue"]
    if (len(canonical(selection)) > MAX_SELECTION_BYTES
        or not Draft202012Validator(profile_contract(compiler_version, profile_name=value["agent"])["output_schema"]).is_valid(selection)
        or value["model_selection_sha256"] != digest(selection)
        or type(catalogue) is not dict or set(catalogue) != {"signals", "evidence", "selected_facts"}
        or value["catalogue_sha256"] != digest(catalogue)
        or value["event_id"] != selection_diagnostic_id(value)):
        raise ContractError(invalid)
    signals, evidence, bindings = (catalogue[key] for key in ("signals", "evidence", "selected_facts"))
    if (type(signals) is not list or len(signals) > 2000
        or type(evidence) is not list or not 1 <= len(evidence) <= 7
        or type(bindings) is not list or len(bindings) > 84):
        raise ContractError(invalid)
    signal_keys = []
    for index, item in enumerate(signals, 1):
        if (type(item) is not dict or set(item) != {"signal_ref", "series_key"}
            or item["signal_ref"] != f"s{index}" or not hex_digest(item["series_key"])):
            raise ContractError(invalid)
        signal_keys.append(item["series_key"])
    if signal_keys != sorted(set(signal_keys)):
        raise ContractError(invalid)
    aliases = {item["signal_ref"] for item in signals}
    identity = {key: value[key] for key in identity_fields}
    evidence_by_ref, evidence_ids = {}, set()
    for index, item in enumerate(evidence, 1):
        if (type(item) is not dict or set(item) != {
        "model_reference", "evidence_id", "kind", "source_document_sha256", "document_sha256", "request",
        } or item["model_reference"] != f"e{index}"
            or type(item["kind"]) is not str or item["kind"] not in {"initial", *LEGACY_FUNCTION_SCHEMAS}
            or (item["kind"] == "initial") != (index == 1)
            or any(not hex_digest(item[key]) for key in
                   ("evidence_id", "source_document_sha256", "document_sha256"))
            or item["evidence_id"] in evidence_ids):
            raise ContractError(invalid)
        evidence_ids.add(item["evidence_id"])
        evidence_by_ref[item["model_reference"]] = item
        request = item["request"]
        if item["kind"] == "initial":
            if request is not None:
                raise ContractError(invalid)
        else:
            if type(request) is not dict:
                raise ContractError(invalid)
            scope = ({"run_id": value["run_id"]} if item["kind"] == "read_finding_history"
                     else {"snapshot_id": value["snapshot_id"]})
            if item["kind"] in ("profile_signals", "run_analytical_check"):
                scope["revision_id"] = value["revision_id"]
            if any(request.get(key) != expected for key, expected in scope.items()):
                raise ContractError(invalid)
            arguments = {key: child for key, child in request.items() if key not in scope}
            if item["kind"] == "run_analytical_check":
                for key in ("signal_key", "left_signal_key", "right_signal_key"):
                    arguments.setdefault(key, None)
            if not Draft202012Validator(LEGACY_FUNCTION_SCHEMAS[item["kind"]]).is_valid(arguments):
                raise ContractError(invalid)
        if item["evidence_id"] != digest([
        identity, item["kind"], request, item["source_document_sha256"], item["document_sha256"],
        ]):
            raise ContractError(invalid)
    references = list(dict.fromkeys(reference for group in ("interpretations", "alternatives")
                                for claim in selection[group] for reference in claim["fact_refs"]))
    if len(bindings) != len(references):
        raise ContractError(invalid)
    # Import only the shared field vocabulary, never evidence values or model execution.
    from .engine import _NUMERICAL_FIELDS, _PROJECT_FIELDS, _STATUS_FIELDS, _TIME_FIELDS
    fact_fields = _NUMERICAL_FIELDS | _STATUS_FIELDS | _TIME_FIELDS
    for reference, item in zip(references, bindings):
        if (type(item) is not dict or set(item) != {
        "fact_ref", "binding", "evidence_ref", "signal_ref", "path",
        } or item["fact_ref"] != reference or item["binding"] not in (
        "current", "unknown", "history_non_citeable",
        )):
            raise ContractError(invalid)
        prefix = reference.split("f", 1)[0]
        source = evidence_by_ref.get(prefix)
        if item["evidence_ref"] != (prefix if source is not None else None):
            raise ContractError(invalid)
        if item["binding"] != "current":
            expected = ("history_non_citeable" if source is not None
                        and source["kind"] == "read_finding_history" else "unknown")
            if item["binding"] != expected or item["signal_ref"] is not None or item["path"] is not None:
                raise ContractError(invalid)
            continue
        path = item["path"]
        if (source is None or source["kind"] == "read_finding_history"
            or item["signal_ref"] is not None and (
                type(item["signal_ref"]) is not str or item["signal_ref"] not in aliases)
            or type(path) is not str or not 2 <= len(path) <= 256 or not path.startswith("/")):
            raise ContractError(invalid)
        parts = path.split("/")[1:]
        if (not 1 <= len(parts) <= 16 or parts[-1] not in fact_fields
            or any(part not in _PROJECT_FIELDS and not re.fullmatch("0|[1-9][0-9]*", part)
                   for part in parts)):
            raise ContractError(invalid)
