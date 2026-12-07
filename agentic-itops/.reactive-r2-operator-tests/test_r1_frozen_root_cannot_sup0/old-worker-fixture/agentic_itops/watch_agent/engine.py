"""Bounded M3 reasoning over immutable M2 evidence, using the existing paid-call loop."""
from copy import deepcopy
import inspect
import re

from jsonschema import Draft202012Validator

from ..consumer.budget import BudgetLedger
from ..consumer.contracts import ContractError, canonical, digest, utc
from ..consumer.responses import AgentEngine, AgentFailure, RuntimeAgent
from .contracts import (
    CATEGORIES, FUNCTION_SCHEMAS, INTERPRETATIONS, OUTPUT_SCHEMA, OUTPUT_VERSION,
    LEGACY_FUNCTION_SCHEMAS, LEGACY_OUTPUT_SCHEMA, LEGACY_OUTPUT_VERSION, V2_OUTPUT_VERSION,
    PROFILE_NAME, model_output, profile_contract, profile_identity, profile_version_for_sha256,
    COMPRESSOR_PROFILE_NAME, COMPRESSOR_PROFILE_VERSION,
)
from .binding import normalized_previous, scoped_numerical_document, validate_profile_binding
from .diagnostics import (
    SELECTION_DIAGNOSTIC_KIND, SELECTION_DIAGNOSTIC_VERSION, failure_diagnostic,
    selection_diagnostic_id, validate_selection_diagnostic,
)


SAFETY = {"IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False}
_REQUIRED = {
    "review_id", "watch_id", "run_id", "snapshot_id", "revision_id", "pack_sha256",
    "baseline_start", "reference_time", "trigger", "profiles", "findings", "previous_assessment",
}
_OPTIONAL = {"evidence_sha256", "source_policy_identity"}
_IDENTITY_FIELDS = ("review_id", "watch_id", "run_id", "snapshot_id", "revision_id", "pack_sha256")
_NUMERICAL_FIELDS = frozenset("""
sample_count valid_sample_count expected_samples_estimate missing_samples_estimate gap_count
latest_age_seconds observed_median_cadence_seconds median mad change_threshold absolute_floor
slope_per_second movement recent_median baseline_median reference_change reference_threshold
value profile_count finding_count late_before_baseline_count
evidence_event_ids_count recovery_evidence_event_ids_count
source_quality_not_accepted source_stale source_clock_ahead source_time_unknown value_unavailable
""".split())
_STATUS_FIELDS = frozenset("""
condition deviation_condition trend_condition observed_state readiness coverage baseline_ready
quality kind reason
""".split())
_TIME_FIELDS = frozenset("onset_at confirmed_at recovered_at start_at end_at observed_at source_time_utc".split())
_STATUS_VALUES = frozenset("""
normal no_material_trend candidate_anomaly candidate_trend insufficient_evidence data_quality
uncovered unsupported ready good bad missing stale uncertain active unknown recovery_observed
fired covered baseline_not_ready expected_signal_absent source_quality_not_accepted
source_stale source_clock_ahead source_time_unknown value_unavailable observation_gap
observations_missing_at_reference_time observed_comparison both_changed left_only_changed
right_only_changed neither_materially_changed reference_range_observed persistent_reference_change
robust_slope_and_absolute_movement movement_floor_not_met no_post_baseline_observations
persistence_not_met recovery_not_yet_supported trend_recovery_not_yet_supported
six_consecutive_valid_post_baseline_samples_required three_valid_nontrend_windows
unsupported_exact_signal_unit_asset_or_profile matching_exact_signal_pair_absent
six_consecutive_valid_exact_aligned_samples_required
""".split())
_PROJECT_FIELDS = _NUMERICAL_FIELDS | _STATUS_FIELDS | _TIME_FIELDS | frozenset("""
schema_version watch_id run_id snapshot_id revision_id pack_sha256 pack_identity evidence_sha256
baseline_start reference_time producer_key source_policy_identity series_key entity_id location_id
measurement unit profile tag_id phase profiles findings signals results result baseline
episodes transitions latest_window deviation_episodes deviation_transitions trend_episodes
quality_counts left right left_series_key right_series_key left_measurement right_measurement
event_key source_sha256 event_id rows simulated_at ingested_at total_count offset next_offset
revisions sequence truncated finding_id method classification projection
IsSynthetic OperationalUse execution_allowed replay_verified
""".split())


def _projection(value, *, depth=0):
    """Explicit neutral projection; lists are never silently shortened."""
    if depth > 16:
        raise ContractError("watch_agent_evidence_depth_exceeded")
    if type(value) is dict:
        result = {}
        for key, child in value.items():
            if key in ("evidence_event_ids", "recovery_evidence_event_ids"):
                if type(child) is not list or any(type(item) is not str for item in child):
                    raise ContractError("watch_agent_event_references_invalid")
                result[key + "_count"] = len(set(child))
            elif key in _PROJECT_FIELDS:
                result[key] = _projection(child, depth=depth + 1)
        return result
    if type(value) is list:
        if len(value) > 2000:
            raise ContractError("watch_agent_evidence_rows_exceeded")
        return [_projection(item, depth=depth + 1) for item in value]
    if type(value) is str and len(value.encode("utf-8")) > 512:
        raise ContractError("watch_agent_evidence_scalar_exceeded")
    canonical(value)
    return value


def _pointer(document, pointer):
    value, ancestors, tokens = document, [], []
    for token in pointer.split("/")[1:]:
        if re.search(r"~(?![01])", token):
            raise ContractError("watch_agent_fact_pointer_invalid")
        token = token.replace("~1", "/").replace("~0", "~")
        ancestors.append(value)
        tokens.append(token)
        try:
            if type(value) is list:
                if not re.fullmatch(r"0|[1-9][0-9]*", token):
                    raise KeyError()
                value = value[int(token)]
            elif type(value) is dict:
                value = value[token]
            else:
                raise KeyError()
        except (KeyError, IndexError):
            raise ContractError("watch_agent_fact_pointer_missing") from None
    if type(value) in (list, dict):
        raise ContractError("watch_agent_fact_must_be_scalar")
    series = next((item["series_key"] for item in reversed(ancestors)
                   if type(item) is dict and "series_key" in item), None)
    if series is None:
        pair = next((item for item in ancestors if type(item) is dict and "left_series_key" in item), None)
        if pair is not None and ("left" in tokens or "right" in tokens):
            series = pair["left_series_key" if "left" in tokens else "right_series_key"]
    return value, tokens[-1], series


def _same_fact_value(expected, proposed):
    if type(expected) in (int, float) and type(proposed) in (int, float):
        return expected == proposed
    return canonical(expected) == canonical(proposed)


_AUDIT_IDENTITIES = frozenset((
    "snapshot_id", "revision_id", "pack_sha256", "pack_identity", "evidence_sha256",
    "source_policy_identity", "producer_key", "event_key", "source_sha256", "event_id", "finding_id",
))


def _model_document(value, aliases=None):
    if type(value) is dict:
        result = {}
        for key, child in value.items():
            if key in _AUDIT_IDENTITIES:
                continue
            if aliases is not None and key in ("series_key", "left_series_key", "right_series_key"):
                reverse = {real: alias for alias, real in aliases.items()}
                if type(child) is not str or child not in reverse:
                    raise ContractError("watch_agent_signal_reference_unknown")
                result[key] = reverse[child]
            else:
                result[key] = _model_document(child, aliases)
        return result
    if type(value) is list:
        return [_model_document(child, aliases) for child in value]
    return value


def _fact_options(document, *, sorted_keys=False):
    options = []

    def visit(value, path, terminal):
        if type(value) is dict:
            for key in sorted(value) if sorted_keys else value:
                visit(value[key], path + "/" + key.replace("~", "~0").replace("/", "~1"), key)
        elif type(value) is list:
            for index, child in enumerate(value):
                visit(child, path + "/" + str(index), str(index))
        elif terminal in _NUMERICAL_FIELDS | _STATUS_FIELDS | _TIME_FIELDS and len(path) <= 256:
            if type(value) is str:
                if terminal in _TIME_FIELDS:
                    utc(value)
                elif value not in _STATUS_VALUES:
                    return
            options.append({"path": path, "value": value})

    visit(document, "", "")
    return options


def _signal_aliases(profiles):
    return {f"s{index}": key for index, key in enumerate(sorted(profiles), 1)}


def _signal_description(alias, profile):
    return {"signal_key": alias, **{key: profile.get(key) for key in (
        "measurement", "unit", "entity_id", "location_id", "coverage", "baseline_ready",
    )}}


def _selection_options(entry, profiles):
    if entry["kind"] == "read_finding_history":
        return []
    aliases = _signal_aliases(profiles)
    reverse = {real: alias for alias, real in aliases.items()}
    options = []
    for index, option in enumerate(_fact_options(entry["document"], sorted_keys=True), 1):
        _, field, key = _pointer(entry["document"], option["path"])
        if key is not None and key not in reverse:
            raise ContractError("watch_agent_signal_reference_unknown")
        options.append({
            "fact_ref": f"{entry['model_reference']}f{index}", **option, "field": field,
            "signal_ref": None if key is None else reverse[key],
            "signal": None if key is None else {
                "signal_key": reverse[key], "measurement": profiles[key].get("measurement"),
                "unit": profiles[key].get("unit"),
            },
        })
    return options


def _model_evidence(entry, profiles=None):
    """Keep audit hashes server-side so they cannot be confused with fact references."""
    if "model_reference" in entry:
        if profiles is None:
            raise ContractError("watch_agent_selection_registry_required")
        return {"model_reference": entry["model_reference"], "kind": entry["kind"],
                "document": _model_document(entry["document"], _signal_aliases(profiles)),
                "fact_options": _selection_options(entry, profiles)}
    return {"evidence_id": entry["evidence_id"], "kind": entry["kind"],
            "document": _model_document(entry["document"]),
            "fact_options": [] if entry["kind"] == "read_finding_history" else _fact_options(entry["document"])}


def _selection_diagnostic(selection, context, profiles, manifest, invocation, *, candidate_approval=None,
                          profile_name=PROFILE_NAME):
    if not invocation:
        raise ContractError("watch_agent_selection_audit_missing_invocation")
    entries = {entry["model_reference"]: entry for entry in manifest.values()}
    options = {option["fact_ref"]: option for entry in manifest.values()
               for option in _selection_options(entry, profiles)}
    references = list(dict.fromkeys(reference for group in ("interpretations", "alternatives")
                                    for claim in selection[group] for reference in claim["fact_refs"]))
    bindings = []
    for reference in references:
        prefix = reference.split("f", 1)[0]
        entry, option = entries.get(prefix), options.get(reference)
        state = ("current" if option is not None else "history_non_citeable"
                 if entry is not None and entry["kind"] == "read_finding_history" else "unknown")
        bindings.append({
            "fact_ref": reference, "binding": state,
            "evidence_ref": prefix if entry is not None else None,
            "signal_ref": option["signal_ref"] if option is not None else None,
            "path": option["path"] if option is not None else None,
        })
    catalogue = {
        "signals": [{"signal_ref": alias, "series_key": key} for alias, key in _signal_aliases(profiles).items()],
        "evidence": [{key: deepcopy(entry[key]) for key in (
            "model_reference", "evidence_id", "kind", "source_document_sha256", "document_sha256", "request",
        )} for entry in manifest.values()],
        "selected_facts": bindings,
    }
    event = {
        **{key: context[key] for key in _IDENTITY_FIELDS},
        **{key: invocation[key] for key in (
            "agent", "agent_version", "contract_sha256", "stage_attempt_id", "invocation_id",
        )},
        "kind": SELECTION_DIAGNOSTIC_KIND, "selection_schema_version": SELECTION_DIAGNOSTIC_VERSION,
        "profile_version": "3", "profile_sha256": (
            profile_identity(COMPRESSOR_PROFILE_VERSION if profile_name == COMPRESSOR_PROFILE_NAME else "3",
                             profile_name=profile_name)["sha256"] if candidate_approval is None else
            candidate_approval.compiled["profile_sha256"]),
        "model_selection": deepcopy(selection), "model_selection_sha256": digest(selection),
        "catalogue": catalogue, "catalogue_sha256": digest(catalogue),
        "diagnostic_only": True, "execution_allowed": False,
    }
    event["event_id"] = selection_diagnostic_id(event)
    validate_selection_diagnostic(event, expected_context=context, candidate_approval=candidate_approval)
    return event


def _resolve_selection(selection, profiles, manifest, *, profile_version="2", profile_name=PROFILE_NAME):
    """Compile explicit current-review selections; never infer or repair a handle."""
    if profile_version not in ("2", "3"):
        raise ContractError("watch_agent_selection_profile_invalid")
    compiler_version = COMPRESSOR_PROFILE_VERSION if profile_name == COMPRESSOR_PROFILE_NAME else profile_version
    Draft202012Validator(profile_contract(compiler_version, profile_name=profile_name)["output_schema"]).validate(selection)
    aliases = _signal_aliases(profiles)
    scope = selection["scope_signal_keys"]
    if len(scope) != len(set(scope)):
        raise ContractError("watch_agent_assessment_scope_invalid")
    if any(key not in aliases for key in scope):
        raise ContractError("watch_agent_signal_reference_unknown")
    references = {}
    for index, entry in enumerate(manifest.values(), 1):
        if (entry.get("model_reference") != f"e{index}"
                or (entry["kind"] == "initial") != (index == 1)):
            raise ContractError("watch_agent_evidence_reference_order_invalid")
        for option in _selection_options(entry, profiles):
            references[option["fact_ref"]] = {
                "evidence_id": entry["evidence_id"], "path": option["path"], "value": option["value"],
            }
    resolved = deepcopy(selection)
    resolved["scope_signal_keys"] = [aliases[key] for key in scope]
    assigned = {}
    resolved["facts"] = []
    for group in ("interpretations", "alternatives"):
        for claim in resolved[group]:
            if profile_version == "3" and group == "interpretations":
                claim["code"] = INTERPRETATIONS[selection["category"]]
            ids = []
            for reference in claim.pop("fact_refs"):
                if reference not in references:
                    raise ContractError("watch_agent_fact_reference_unknown")
                if reference not in assigned:
                    if len(assigned) >= 12:
                        raise ContractError("watch_agent_fact_reference_limit")
                    assigned[reference] = f"f{len(assigned) + 1}"
                    resolved["facts"].append({
                        "fact_id": assigned[reference], **deepcopy(references[reference]),
                    })
                ids.append(assigned[reference])
            claim["fact_ids"] = ids
    if selection["category"] != "insufficient_evidence" and any(
        profiles[key].get("coverage") != "covered" or profiles[key].get("baseline_ready") is not True
        for key in resolved["scope_signal_keys"]
    ):
        raise ContractError("watch_agent_assessment_baseline_not_ready")
    return resolved


class WatchAgentEngine:
    def __init__(self, analytical_backend, agent: RuntimeAgent, transport, ledger: BudgetLedger,
                 *, max_history_bytes=65536, max_tool_bytes=16384, candidate_approval=None, evaluation_case=None):
        if (not callable(getattr(analytical_backend, "invoke", None))
                or not isinstance(agent, RuntimeAgent) or not isinstance(ledger, BudgetLedger)
                or not callable(getattr(transport, "respond", None))):
            raise ContractError("watch_agent_dependency_invalid")
        definition = agent.definition
        self.profile_name = agent.reference.name
        self.candidate_approval, self.evaluation_case = candidate_approval, deepcopy(evaluation_case)
        if candidate_approval is None:
            if evaluation_case is not None:
                raise ContractError("watch_recipe_candidate_approval_required")
            compiler_version = profile_version_for_sha256(
                definition["provenance"].get("profile_sha256"), profile_name=self.profile_name)
            self.profile_version = "3" if self.profile_name == COMPRESSOR_PROFILE_NAME else compiler_version
        else:
            from ..watch_recipes.compiler import CandidateApproval
            from ..watch_recipes.contracts import require_budget
            from ..watch_recipes.evaluation import CaseBackend, evaluation_context
            if not isinstance(candidate_approval, CandidateApproval):
                raise ContractError("watch_recipe_candidate_approval_required")
            require_budget(ledger)
            candidate_approval.validate_agent(agent)
            if ledger.scope != candidate_approval.document["project_scope_sha256"]:
                raise ContractError("watch_recipe_project_budget_scope_differs")
            if candidate_approval.mode == "evaluation":
                evaluation_context(evaluation_case, candidate_approval)
                analytical_backend = CaseBackend(analytical_backend, evaluation_case)
            elif evaluation_case is not None:
                raise ContractError("watch_recipe_production_case_forbidden")
            self.profile_version = "3"
            compiler_version = (candidate_approval.baseline_binding["profile_version"]
                                if candidate_approval.offline_only else "3")
        self.profile_sha256 = (profile_identity(compiler_version, profile_name=self.profile_name)["sha256"] if candidate_approval is None
                               else candidate_approval.compiled["profile_sha256"])
        self.profile = profile_contract(compiler_version, profile_name=self.profile_name)
        if (candidate_approval is not None and self.profile_name != PROFILE_NAME and not candidate_approval.offline_only
                or definition["output_schema"] != self.profile["output_schema"]
                or definition["functions"] != self.profile["functions"]
                or definition["provenance"].get("output_contract_version") != self.profile["output_version"]):
            raise ContractError("watch_agent_profile_not_exactly_bound")
        limits = ledger.limits
        if (not limits.caps_enforced or limits.api_calls > 3 or limits.tool_calls > 6
                or limits.deadline_seconds > 90):
            raise ContractError("watch_agent_hard_budget_required")
        if (type(max_history_bytes) is not int or not 4096 <= max_history_bytes <= 65536
                or type(max_tool_bytes) is not int or not 1024 <= max_tool_bytes <= 32768):
            raise ContractError("watch_agent_context_bounds_invalid")
        self.backend, self.agent, self.transport, self.ledger = analytical_backend, agent, transport, ledger
        self.max_history_bytes, self.max_tool_bytes = max_history_bytes, max_tool_bytes

    def execute(self, review_context: dict, guard, event_sink) -> dict:
        """Emit sink(kind, event), also accepting an explicit one-argument sink.

        Arity is selected before work, never by retrying a failed durable write.
        stage_validated.validated_assessment is the exact returned artifact;
        output remains the raw constrained assessment covered by the receipt.
        """
        if not callable(guard) or not callable(event_sink):
            raise ContractError("watch_agent_guard_and_durable_events_required")
        try:
            signature = inspect.signature(event_sink)
            try:
                signature.bind("stage_started", {})
                two_argument_sink = True
            except TypeError:
                signature.bind({})
                two_argument_sink = False
        except (TypeError, ValueError):
            raise ContractError("watch_agent_event_sink_signature_invalid") from None
        if (type(review_context) is not dict or not _REQUIRED <= review_context.keys()
                or review_context.keys() - _REQUIRED - _OPTIONAL
                or len(canonical(review_context)) > 128000):
            raise ContractError("watch_agent_context_invalid")
        context = deepcopy(review_context)
        candidate_binding = None
        if self.candidate_approval is not None:
            from ..watch_recipes.evaluation import evaluation_context
            if self.candidate_approval.mode == "evaluation":
                if context != evaluation_context(self.evaluation_case, self.candidate_approval):
                    raise ContractError("watch_recipe_evaluation_context_differs")
            candidate_binding = self.candidate_approval.binding(
                context, None if self.evaluation_case is None else digest(self.evaluation_case))
        for name in _IDENTITY_FIELDS:
            value = context[name]
            if (type(value) is not str or not 1 <= len(value) <= 256
                    or any(ord(char) < 32 for char in value)):
                raise ContractError("watch_agent_scope_invalid")
        for name in ("snapshot_id", "revision_id", "pack_sha256", *_OPTIONAL):
            if name in context and (type(context[name]) is not str
                                    or not re.fullmatch("[a-f0-9]{64}", context[name])):
                raise ContractError("watch_agent_scope_hash_invalid")
        if not re.fullmatch("[A-Za-z0-9_-]{1,128}", context["review_id"]):
            raise ContractError("watch_agent_review_id_invalid")
        if context["trigger"] not in ("periodic", "change"):
            raise ContractError("watch_agent_trigger_invalid")
        if not 0 < (utc(context["reference_time"]) - utc(context["baseline_start"])).total_seconds() <= 7200:
            raise ContractError("watch_agent_window_invalid")
        if any(type(context[name]) is not list for name in ("profiles", "findings")):
            raise ContractError("watch_agent_numerical_context_invalid")
        if self.candidate_approval is None:
            validate_profile_binding(profile_name=self.profile_name, profile_sha256=self.profile_sha256,
                                     watch_id=context["watch_id"], pack_sha256=context["pack_sha256"])
        previous = normalized_previous(context, profile_name=self.profile_name)
        identity = {name: context[name] for name in _IDENTITY_FIELDS}
        manifest, successful = {}, []
        selections = self.profile_version in ("2", "3")
        profiles = {}
        projection_name = ("neutral_numerical_fields_compressor_scope_event_ids_replaced_by_exact_unique_counts"
                           if self.profile_name == COMPRESSOR_PROFILE_NAME else
                           "neutral_numerical_fields_event_ids_replaced_by_exact_unique_counts")

        def add_evidence(kind, raw, *, request=None):
            if len(canonical(raw)) > 2_000_000:
                raise ContractError("watch_agent_tool_source_too_large")
            document = _projection(scoped_numerical_document(
                raw, profile_name=self.profile_name, signal_keys=set(profiles)))
            if len(canonical(document)) > self.max_tool_bytes:
                raise ContractError("watch_agent_tool_projection_too_large_narrow_selection")
            source_hash, document_hash = digest(raw), digest(document)
            evidence_id = digest([identity, kind, request, source_hash, document_hash])
            entry = {
                "evidence_id": evidence_id, "kind": kind, "source_document_sha256": source_hash,
                "document_sha256": document_hash, "document": document,
                "request": deepcopy(request),
                "projection": projection_name,
            }
            if selections:
                if evidence_id in manifest:
                    return deepcopy(manifest[evidence_id])
                entry["model_reference"] = f"e{len(manifest) + 1}"
            manifest[evidence_id] = entry
            return deepcopy(entry)

        def evidence_catalog():
            reference_key = "model_reference" if selections else "evidence_id"
            return [{reference_key: entry[reference_key], "kind": entry["kind"],
                     "method": entry["request"].get("method") if entry["request"] else None}
                    for entry in manifest.values()]

        initial = add_evidence("initial", {
            "profiles": context["profiles"], "findings": context["findings"],
            "profile_count": len(context["profiles"]), "finding_count": len(context["findings"]),
        })
        profiles = {}
        for item in initial["document"]["profiles"]:
            if (type(item) is not dict or type(item.get("series_key")) is not str
                    or not re.fullmatch("[a-f0-9]{64}", item["series_key"])
                    or item["series_key"] in profiles):
                raise ContractError("watch_agent_profiles_invalid")
            profiles[item["series_key"]] = item
        payload = {
            "review_scope": {key: identity[key] for key in
                             (("watch_id", "run_id") if selections else ("review_id", "watch_id", "run_id"))},
            "trigger": context["trigger"],
            "baseline_start": context["baseline_start"], "reference_time": context["reference_time"],
            "evidence": [_model_evidence(initial, profiles)],
            "previous_assessment": None if previous is None else {
                key: value for key, value in previous.items()
                if key in ("category", "untrusted_historical_assessment_not_current_evidence")},
            "fact_reference_catalog": evidence_catalog(),
            "bounded_review": {"provider_calls": 3, "tool_calls": 6, "seconds": 90},
        }
        aliases = _signal_aliases(profiles)
        if selections:
            payload["signal_reference_catalog"] = [
                _signal_description(alias, profiles[key]) for alias, key in aliases.items()
            ]

        def dispatch(_agent, operation, arguments):
            bounded_guard()
            body = {key: value for key, value in arguments.items() if value is not None}
            if operation == "run_analytical_check":
                if selections:
                    for key in ("signal_key", "left_signal_key", "right_signal_key"):
                        if key in body:
                            if body[key] not in aliases:
                                raise ContractError("watch_agent_signal_reference_unknown")
                            body[key] = aliases[body[key]]
                method = body["method"]
                if method == "signal_comparison":
                    if ("signal_key" in body or ("left_signal_key" in body) != ("right_signal_key" in body)
                            or ("left_signal_key" in body and body["left_signal_key"] == body["right_signal_key"])):
                        raise ContractError("watch_agent_comparison_selector_invalid")
                elif "left_signal_key" in body or "right_signal_key" in body:
                    raise ContractError("watch_agent_selector_invalid")
                if any(body[key] not in profiles for key in ("signal_key", "left_signal_key", "right_signal_key")
                       if key in body):
                    raise ContractError("watch_agent_selector_outside_review")
            if operation == "read_finding_history":
                body["run_id"] = context["run_id"]
            else:
                body["snapshot_id"] = context["snapshot_id"]
                if operation != "read_watch_evidence":
                    body["revision_id"] = context["revision_id"]
            raw = self.backend.invoke(operation, body)
            if type(raw) is not dict:
                raise ContractError("watch_agent_tool_document_invalid")
            expected = {"run_id": context["run_id"]}
            if operation != "read_finding_history":
                expected.update(watch_id=context["watch_id"], snapshot_id=context["snapshot_id"])
                if operation != "read_watch_evidence":
                    expected.update(revision_id=context["revision_id"], pack_sha256=context["pack_sha256"],
                                    replay_verified=True)
                if "evidence_sha256" in context:
                    expected["evidence_sha256"] = context["evidence_sha256"]
            if any(raw.get(key) != value for key, value in expected.items()):
                raise ContractError("watch_agent_tool_scope_differs")
            if any(raw.get(key) != value for key, value in SAFETY.items()):
                raise ContractError("watch_agent_tool_safety_differs")
            if operation == "read_finding_history":
                raw = deepcopy(raw)
                rows = raw.get("revisions")
                if type(rows) is not list:
                    raise ContractError("watch_agent_history_invalid")
                if any(item.get("run_id") != context["run_id"] for item in rows):
                    raise ContractError("watch_agent_history_cross_run")
                raw["revisions"] = [item for item in rows
                                    if item.get("pack_identity") == context["pack_sha256"]
                                    and utc(item["reference_time"]) <= utc(context["reference_time"])]
                raw["truncated"] = bool(raw.get("truncated")) or len(raw["revisions"]) != len(rows)
            if operation == "run_analytical_check" and raw.get("method") != body["method"]:
                raise ContractError("watch_agent_tool_method_differs")
            def tool_observed(status, evidence_id=None):
                if self.candidate_approval is not None:
                    journal("recipe_tool_returned", {
                        **returned_invocation, "operation": operation, "method": body.get("method"),
                        "request_sha256": digest(body), "status": status, "evidence_id": evidence_id,
                        "projection_bytes": len(canonical(_projection(raw))),
                        "reason": ("numerical_evidence_returned" if status == "complete"
                                   else "narrow_selection_required_no_evidence_returned"),
                    })
            try:
                entry = add_evidence(operation, raw, request=body)
            except ContractError as exc:
                if str(exc) != "watch_agent_tool_projection_too_large_narrow_selection":
                    raise
                tool_observed("unavailable")
                return {"status": "unavailable", "reason": "narrow_selection_required_no_evidence_returned"}
            successful.append((operation, deepcopy(body), entry["evidence_id"]))
            tool_observed("complete", entry["evidence_id"])
            bounded_guard()
            return {"status": "complete", "evidence": _model_evidence(entry, profiles)}

        returned_invocation = {}

        def validate(_agent, assessment):
            bounded_guard()
            if self.profile_version == "3":
                Draft202012Validator(self.profile["output_schema"]).validate(assessment)
                proposal = _selection_diagnostic(
                    assessment, context, profiles, manifest, returned_invocation,
                    candidate_approval=self.candidate_approval, profile_name=self.profile_name)
                journal(SELECTION_DIAGNOSTIC_KIND, proposal)
            if selections:
                assessment = _resolve_selection(assessment, profiles, manifest, profile_version=self.profile_version,
                                                profile_name=self.profile_name)
            self._validate_assessment(assessment, manifest, successful, profiles, initial, previous)

        completed = {}

        def envelope(assessment, receipts):
            raw = deepcopy(assessment)
            if selections:
                assessment = _resolve_selection(raw, profiles, manifest, profile_version=self.profile_version,
                                                profile_name=self.profile_name)
            return {
                "schema_version": self.profile["output_version"], **identity,
                **{key: context[key] for key in _OPTIONAL if key in context},
                "baseline_start": context["baseline_start"], "reference_time": context["reference_time"],
                "trigger": context["trigger"], "agent": {
                    "name": self.agent.reference.name, "version": self.agent.reference.version,
                    "profile_sha256": self.profile_sha256,
                    "contract_sha256": digest(self.agent.definition),
                },
                "previous_assessment": previous, "assessment": assessment, "receipts": receipts,
                **({"model_assessment": raw} if selections else {}),
                **({"candidate_binding": candidate_binding} if candidate_binding is not None else {}),
                "evidence_manifest": [manifest[key] for key in (manifest if selections else sorted(manifest))],
                **SAFETY,
            }

        def journal(kind, event):
            clean = dict(event)
            if isinstance(clean.get("error"), BaseException):
                clean["failure_diagnostic"] = failure_diagnostic(clean["error"])
                clean["error"] = type(clean["error"]).__name__
            if kind == "stage_validated":
                final = envelope(clean["output"], [clean["receipt"]])
                validate_assessment_envelope(final, expected_context=context, expected_agent=self.agent,
                                             candidate_approval=self.candidate_approval)
                clean["validated_assessment"] = final
            record = {
                **clean, **identity, "kind": kind,
                "profile_sha256": self.profile_sha256,
                "event_id": (clean["event_id"] if kind == SELECTION_DIAGNOSTIC_KIND else
                             digest([context["review_id"], kind, clean["stage_attempt_id"],
                                     clean.get("invocation_id")] + (
                                         [clean["operation"], clean["request_sha256"], clean["status"]]
                                         if kind == "recipe_tool_returned" else []))),
            }
            if len(canonical(record)) > 128000:
                raise ContractError("watch_agent_journal_event_byte_bound")
            if two_argument_sink:
                event_sink(kind, record)
            else:
                event_sink(record)
            if kind == "provider_returned":
                returned_invocation.update({key: clean[key] for key in (
                    "agent", "agent_version", "contract_sha256", "stage_attempt_id", "invocation_id",
                )})
            if kind == "stage_validated":
                completed["assessment"] = deepcopy(final)

        guard()
        self.ledger.open_workflow(context["review_id"])
        if self.ledger.inspect_workflow(context["review_id"]).get("api_calls", 0):
            raise AgentFailure("watch_agent_review_already_attempted_no_ambiguous_retry")

        def bounded_guard():
            guard()
            self.ledger.remaining_seconds(context["review_id"])

        def continuation_context():
            remaining = (self.ledger.limits.api_calls
                         - self.ledger.inspect_workflow(context["review_id"])["api_calls"])
            return {
                "remaining_provider_calls": remaining,
                "final_response_required": remaining == 1,
                "fact_reference_catalog": evidence_catalog(),
                "fact_reference_rule": (
                    "Select only current fact_ref handles from fact_options and current sN signal selectors. "
                    "Interpretations and alternatives cite fact_refs directly; never declare facts or fact_ids. "
                    "At most 12 unique references across all claims; repeated citation is allowed. "
                    "Do not output hashes, paths or values. Historical assessment/history references are not facts."
                    if selections else
                    "Every facts[].evidence_id must be copied exactly from this catalog. "
                    "Copy path and value together from that evidence's fact_options. "
                    "These paths are relative to document, not the enclosing evidence wrapper. "
                    "Use each fact_id only once. Signal keys, scope identities and historical "
                    "assessment hashes are never current evidence references."),
                "instruction": (
                    "On the final response, return the registered assessment JSON using only "
                    "the evidence already returned. Tools are disabled on that response. "
                    "Use insufficient_evidence with explicit gaps if support is inadequate."),
            }

        engine = AgentEngine(
            {self.agent.reference.name: self.agent}, self.transport, self.ledger,
            context["review_id"], dispatch, validate, bounded_guard,
            max_history_bytes=self.max_history_bytes, event_sink=journal,
            continuation_context=continuation_context,
            portfolio_citation_guidance=False,
        )
        engine.invoke(self.agent.reference.name, payload)
        if "assessment" not in completed:
            raise AgentFailure("watch_agent_validated_journal_missing")
        return completed["assessment"]

    @staticmethod
    def _validate_assessment(value, manifest, successful, profiles, initial, previous):
        Draft202012Validator(LEGACY_OUTPUT_SCHEMA).validate(value)
        if not successful:
            raise ContractError("watch_agent_requires_a_successful_tool")
        scope = value["scope_signal_keys"]
        if len(scope) != len(set(scope)) or any(key not in profiles for key in scope):
            raise ContractError("watch_agent_assessment_scope_invalid")
        category = value["category"]
        if category != "insufficient_evidence" and not scope:
            raise ContractError("watch_agent_assessed_signals_required")
        facts = {}
        for fact in value["facts"]:
            entry = manifest.get(fact["evidence_id"])
            if fact["fact_id"] in facts:
                raise ContractError("watch_agent_duplicate_fact_id")
            if entry is None:
                if previous is not None and fact["evidence_id"] == previous["assessment_sha256"]:
                    raise ContractError("watch_agent_fact_cites_prior_assessment")
                if fact["evidence_id"] in profiles:
                    raise ContractError("watch_agent_fact_cites_signal_identity")
                if any(fact["evidence_id"] in (item["source_document_sha256"], item["document_sha256"])
                       for item in manifest.values()):
                    raise ContractError("watch_agent_fact_cites_audit_hash")
                raise ContractError("watch_agent_fact_evidence_unknown")
            actual, terminal, series = _pointer(entry["document"], fact["path"])
            if (terminal not in _NUMERICAL_FIELDS | _STATUS_FIELDS | _TIME_FIELDS
                    or not _same_fact_value(actual, fact["value"])
                    or entry["kind"] == "read_finding_history"):
                raise ContractError("watch_agent_fact_not_exact_numerical_evidence")
            if type(actual) is str:
                if terminal in _TIME_FIELDS:
                    utc(actual)
                elif actual not in _STATUS_VALUES:
                    raise ContractError("watch_agent_fact_not_a_constrained_value")
            if series is not None and series not in scope:
                raise ContractError("watch_agent_fact_outside_assessed_signals")
            facts[fact["fact_id"]] = {**fact, "terminal": terminal, "series": series, "kind": entry["kind"]}
        for item in value["interpretations"] + value["alternatives"]:
            if any(key not in facts for key in item["fact_ids"]):
                raise ContractError("watch_agent_interpretation_fact_missing")
        if any(item["code"] != INTERPRETATIONS[category] for item in value["interpretations"]):
            raise ContractError("watch_agent_interpretation_category_differs")
        if not {"causation_not_established", "no_engineering_limit_assessed"} <= set(value["gaps"]):
            raise ContractError("watch_agent_limitations_required")
        if category == "insufficient_evidence" and not set(value["gaps"]) - {
            "causation_not_established", "no_engineering_limit_assessed",
        }:
            raise ContractError("watch_agent_evidence_gap_required")
        relation = value["previous_assessment_relation"]
        if ((previous is None and relation != "none") or (previous is not None and relation == "none")
                or (previous is not None and previous["category"] != category and relation == "consistent")):
            raise ContractError("watch_agent_previous_relation_invalid")
        selected_facts = [facts[key] for item in value["interpretations"] for key in item["fact_ids"]]
        status = lambda fact: fact["terminal"] in (
            "condition", "deviation_condition", "trend_condition", "readiness", "observed_state", "kind", "reason",
        )
        candidates = [fact for fact in selected_facts if status(fact)
                      and fact["value"] in ("candidate_anomaly", "candidate_trend")
                      and fact["kind"] in ("initial", "run_analytical_check")]
        checks = [(body, manifest[eid]["document"]) for op, body, eid in successful
                  if op == "run_analytical_check"]
        if category != "insufficient_evidence" and not checks:
            raise ContractError("watch_agent_numerical_check_required")
        if category == "supported_change" and not candidates:
            raise ContractError("watch_agent_supported_change_not_grounded")
        if category == "developing_pattern":
            current = set()
            for body, document in checks:
                for item in document.get("results", []):
                    if body["method"] == "trend" and item.get("result", {}).get("condition") == "no_material_trend":
                        current.add(item["series_key"])
                    elif body["method"] == "signal_comparison" and item.get("condition") == "observed_comparison":
                        current.update((item["left_series_key"], item["right_series_key"]))
            movement = [fact for fact in selected_facts if fact["kind"] == "run_analytical_check"
                        and fact["terminal"] == "movement" and type(fact["value"]) in (int, float)
                        and fact["value"] != 0]
            slopes = [fact for fact in selected_facts if fact["kind"] == "run_analytical_check"
                      and fact["terminal"] == "slope_per_second" and type(fact["value"]) in (int, float)]
            if not any(left["series"] == right["series"] and left["series"] in current
                       and left["evidence_id"] == right["evidence_id"]
                       and left["path"].rsplit("/", 1)[0] == right["path"].rsplit("/", 1)[0]
                       and left["value"] * right["value"] > 0
                       for left in movement for right in slopes):
                raise ContractError("watch_agent_pattern_requires_approved_slope_and_movement")
        if category in ("no_supported_concern", "observed_recovery", "developing_pattern"):
            if any(profiles[key].get("coverage") != "covered"
                   or profiles[key].get("baseline_ready") is not True for key in scope):
                raise ContractError("watch_agent_assessment_baseline_not_ready")
        if category in ("no_supported_concern", "observed_recovery"):
            if any(type(profiles[key].get("valid_sample_count")) is not int
                   or type(profiles[key].get("sample_count")) is not int
                   or profiles[key].get("valid_sample_count") != profiles[key].get("sample_count")
                   or profiles[key].get("quality_counts") for key in scope):
                raise ContractError("watch_agent_missing_quality_is_not_normal_or_recovery")
            if any(item.get("observed_state") in ("active", "unknown")
                   for item in initial["document"]["findings"]):
                raise ContractError("watch_agent_open_finding_is_not_normal_or_recovered")
        if category == "no_supported_concern":
            normal_keys = {fact["series"] for fact in selected_facts
                           if fact["kind"] == "run_analytical_check" and fact["terminal"] == "condition"
                           and fact["value"] in ("normal", "no_material_trend")}
            if not set(scope) <= normal_keys:
                raise ContractError("watch_agent_normal_requires_exact_checked_conditions")
        if category == "observed_recovery":
            recovered = set()
            for body, document in checks:
                if body["method"] != "recovery":
                    continue
                for item in document.get("results", []):
                    result = item["result"]
                    episodes = result["deviation_episodes"] + result["trend_episodes"]
                    transitions = result["deviation_transitions"]
                    valid = (episodes and all(episode.get("observed_state") == "recovery_observed"
                                             and episode.get("recovered_at") for episode in episodes)
                             and result["deviation_condition"] == "normal"
                             and result["trend_condition"] == "no_material_trend")
                    evidence = any(event.get("kind") == "recovery_observed"
                                   and event.get("evidence_event_ids_count", 0) >= 3 for event in transitions)
                    evidence |= any(episode.get("recovery_evidence_event_ids_count", 0) >= 3 for episode in episodes)
                    if valid and evidence:
                        recovered.add(item["series_key"])
            cited = {fact["series"] for fact in selected_facts if fact["kind"] == "run_analytical_check"
                     and fact["terminal"] in ("kind", "observed_state") and fact["value"] == "recovery_observed"}
            if not set(scope) <= recovered & cited:
                raise ContractError("watch_agent_recovery_not_observed")
        for item in value["alternatives"]:
            if item["status"] == "unresolved":
                continue
            selected = [facts[key] for key in item["fact_ids"]]
            values = {fact["value"] for fact in selected if status(fact)}
            code = item["code"]
            positive, negative = {
                "reference_change": ({"candidate_anomaly"}, {"normal"}),
                "gradual_movement": ({"candidate_trend"}, {"no_material_trend"}),
                "co_observed_speed_change": ({"both_changed", "right_only_changed"},
                                             {"left_only_changed", "neither_materially_changed"}),
                "data_quality_or_gap": ({"data_quality", "baseline_not_ready", "source_stale",
                                         "source_quality_not_accepted", "observation_gap",
                                         "observations_missing_at_reference_time"}, {"normal"}),
                "observed_return_to_reference": ({"recovery_observed"}, {"active", "unknown"}),
                "no_material_change": ({"normal"}, {"candidate_anomaly", "candidate_trend"}),
            }[code]
            if not values & (positive if item["status"] == "supported" else negative):
                raise ContractError("watch_agent_alternative_not_grounded")
            if code == "data_quality_or_gap" and item["status"] == "not_supported":
                if any(profiles[key].get("valid_sample_count") != profiles[key].get("sample_count")
                       or profiles[key].get("quality_counts") for key in scope):
                    raise ContractError("watch_agent_quality_alternative_not_grounded")


def validate_assessment_envelope(value, *, expected_context=None, expected_agent=None, candidate_approval=None) -> None:
    """Validate a journaled final result without a second provider invocation.

    The manifest is trusted only when read from the fenced journal; its internal
    hashes establish consistency, not a cryptographic signature from a provider.
    """
    version = ({LEGACY_OUTPUT_VERSION: "1", V2_OUTPUT_VERSION: "2", OUTPUT_VERSION: "3"}.get(value.get("schema_version"))
               if type(value) is dict else None)
    if version is None:
        raise ContractError("watch_agent_assessment_envelope_invalid")
    profile_name = value.get("agent", {}).get("name") if type(value.get("agent")) is dict else None
    compressor = profile_name == COMPRESSOR_PROFILE_NAME
    if compressor and version != "3":
        raise ContractError("watch_agent_assessment_agent_invalid")
    compiler_version = COMPRESSOR_PROFILE_VERSION if compressor else version
    profile = profile_contract(compiler_version, profile_name=profile_name if compressor else PROFILE_NAME)
    expected_profile_sha = profile_identity(
        compiler_version, profile_name=profile_name if compressor else PROFILE_NAME)["sha256"]
    baseline_profile_sha = expected_profile_sha
    candidate = type(value) is dict and "candidate_binding" in value
    if candidate or candidate_approval is not None:
        from ..watch_recipes.compiler import CandidateApproval
        if (not candidate or version != "3" or not isinstance(candidate_approval, CandidateApproval)
                or compressor != candidate_approval.offline_only):
            raise ContractError("watch_recipe_candidate_approval_required")
        binding = value["candidate_binding"]
        if type(binding) is not dict or binding != candidate_approval.binding(value, binding.get("case_sha256")):
            raise ContractError("watch_recipe_candidate_binding_differs")
        expected_profile_sha = candidate_approval.compiled["profile_sha256"]
        if (value.get("agent", {}).get("contract_sha256") != candidate_approval.document["agent_contract_sha256"]
                or value.get("agent", {}).get("version") != candidate_approval.document["agent_version"]):
            raise ContractError("watch_recipe_candidate_contract_differs")
        if expected_agent is not None:
            candidate_approval.validate_agent(expected_agent)
    required = set(_IDENTITY_FIELDS) | {
        "schema_version", "baseline_start", "reference_time", "trigger", "agent",
        "previous_assessment", "assessment", "receipts", "evidence_manifest", *SAFETY,
    }
    if version in ("2", "3"):
        required.add("model_assessment")
    if candidate:
        required.add("candidate_binding")
    if (type(value) is not dict or not required <= value.keys() or value.keys() - required - _OPTIONAL
            or len(canonical(value)) > 128000
            or any(value[key] != expected for key, expected in SAFETY.items())):
        raise ContractError("watch_agent_assessment_envelope_invalid")
    identity = {key: value[key] for key in _IDENTITY_FIELDS}
    if (any(type(item) is not str or not 1 <= len(item) <= 256 for item in identity.values())
            or not re.fullmatch("[A-Za-z0-9_-]{1,128}", value["review_id"])
            or any(not re.fullmatch("[a-f0-9]{64}", value[key])
                   for key in ("snapshot_id", "revision_id", "pack_sha256"))
            or value["trigger"] not in ("periodic", "change")
            or not 0 < (utc(value["reference_time"]) - utc(value["baseline_start"])).total_seconds() <= 7200):
        raise ContractError("watch_agent_assessment_scope_invalid")
    agent = value["agent"]
    if (type(agent) is not dict or set(agent) != {"name", "version", "profile_sha256", "contract_sha256"}
            or agent["name"] != (COMPRESSOR_PROFILE_NAME if compressor else PROFILE_NAME) or type(agent["version"]) is not str
            or not re.fullmatch("[1-9][0-9]*", agent["version"])
            or agent["profile_sha256"] != expected_profile_sha
            or type(agent["contract_sha256"]) is not str
            or not re.fullmatch("[a-f0-9]{64}", agent["contract_sha256"])):
        raise ContractError("watch_agent_assessment_agent_invalid")
    if not candidate:
        validate_profile_binding(profile_name=agent["name"], profile_sha256=agent["profile_sha256"],
                                 watch_id=value["watch_id"], pack_sha256=value["pack_sha256"])
    if expected_agent is not None and (
        not isinstance(expected_agent, RuntimeAgent)
        or agent["name"] != expected_agent.reference.name
        or agent["version"] != expected_agent.reference.version
        or agent["contract_sha256"] != digest(expected_agent.definition)
        or agent["profile_sha256"] != expected_agent.definition["provenance"].get("profile_sha256")
    ):
        raise ContractError("watch_agent_assessment_agent_differs")
    if expected_context is not None and any(
        value.get(key) != expected_context.get(key)
        for key in (*_IDENTITY_FIELDS, "baseline_start", "reference_time", "trigger", *_OPTIONAL)
    ):
        raise ContractError("watch_agent_assessment_scope_differs")
    if expected_context is not None:
        expected_previous = normalized_previous(expected_context, profile_name=agent["name"])
        if value["previous_assessment"] != expected_previous:
            raise ContractError("watch_agent_assessment_previous_differs")
    entries = value["evidence_manifest"]
    if type(entries) is not list or not 1 <= len(entries) <= 7:
        raise ContractError("watch_agent_assessment_manifest_invalid")
    manifest, successful, initial = {}, [], None
    scope_keys = set()
    projection_name = ("neutral_numerical_fields_compressor_scope_event_ids_replaced_by_exact_unique_counts"
                       if compressor else "neutral_numerical_fields_event_ids_replaced_by_exact_unique_counts")
    entry_fields = {
            "evidence_id", "kind", "source_document_sha256", "document_sha256", "document", "request", "projection",
    } | ({"model_reference"} if version in ("2", "3") else set())
    for index, entry in enumerate(entries, 1):
        if (type(entry) is not dict or set(entry) != entry_fields
                or entry["kind"] not in {"initial", *LEGACY_FUNCTION_SCHEMAS}
                or type(entry["source_document_sha256"]) is not str
                or not re.fullmatch("[a-f0-9]{64}", entry["source_document_sha256"])
                or entry["projection"] != projection_name
                or entry["document"] != _projection(scoped_numerical_document(
                    entry["document"], profile_name=agent["name"], signal_keys=scope_keys))
                or entry["document_sha256"] != digest(entry["document"])
                or entry["evidence_id"] != digest([
                    identity, entry["kind"], entry["request"],
                    entry["source_document_sha256"], entry["document_sha256"],
                ]) or entry["evidence_id"] in manifest):
            raise ContractError("watch_agent_assessment_evidence_differs")
        if version in ("2", "3") and (
            entry["model_reference"] != f"e{index}" or (entry["kind"] == "initial") != (index == 1)
        ):
            raise ContractError("watch_agent_evidence_reference_order_invalid")
        manifest[entry["evidence_id"]] = entry
        if entry["kind"] == "initial":
            if initial is not None or entry["request"] is not None:
                raise ContractError("watch_agent_assessment_initial_evidence_invalid")
            initial = entry
            if compressor:
                try:
                    scope_keys = {item["series_key"] for item in entry["document"]["profiles"]}
                except (KeyError, TypeError):
                    raise ContractError("watch_agent_assessment_profiles_invalid") from None
        else:
            request, document = entry["request"], entry["document"]
            if type(request) is not dict or type(document) is not dict:
                raise ContractError("watch_agent_assessment_tool_request_invalid")
            required_scope = {"run_id": value["run_id"]}
            request_scope = {"run_id": value["run_id"]}
            if entry["kind"] != "read_finding_history":
                request_scope = {"snapshot_id": value["snapshot_id"]}
                required_scope.update(watch_id=value["watch_id"], snapshot_id=value["snapshot_id"])
                if entry["kind"] != "read_watch_evidence":
                    request_scope["revision_id"] = value["revision_id"]
                    required_scope.update(revision_id=value["revision_id"], pack_sha256=value["pack_sha256"],
                                          replay_verified=True)
                if "evidence_sha256" in value:
                    required_scope["evidence_sha256"] = value["evidence_sha256"]
            if (any(document.get(key) != expected for key, expected in required_scope.items())
                    or any(request.get(key) != expected for key, expected in request_scope.items())):
                raise ContractError("watch_agent_assessment_tool_scope_differs")
            arguments = {key: item for key, item in request.items() if key not in request_scope}
            if entry["kind"] == "run_analytical_check":
                for key in ("signal_key", "left_signal_key", "right_signal_key"):
                    arguments.setdefault(key, None)
                if document.get("method") != arguments.get("method"):
                    raise ContractError("watch_agent_assessment_tool_method_differs")
            Draft202012Validator(LEGACY_FUNCTION_SCHEMAS[entry["kind"]]).validate(arguments)
            successful.append((entry["kind"], request, entry["evidence_id"]))
    if initial is None:
        raise ContractError("watch_agent_assessment_initial_evidence_missing")
    if expected_context is not None:
        raw = {"profiles": expected_context["profiles"], "findings": expected_context["findings"],
               "profile_count": len(expected_context["profiles"]), "finding_count": len(expected_context["findings"])}
        if (initial["document"] != _projection(scoped_numerical_document(raw, profile_name=agent["name"]))
                or initial["source_document_sha256"] != digest(raw)):
            raise ContractError("watch_agent_assessment_initial_context_differs")
    try:
        profiles = {item["series_key"]: item for item in initial["document"]["profiles"]}
        if (len(profiles) != len(initial["document"]["profiles"])
                or any(type(key) is not str or not re.fullmatch("[a-f0-9]{64}", key) for key in profiles)):
            raise KeyError()
    except (KeyError, TypeError):
        raise ContractError("watch_agent_assessment_profiles_invalid") from None
    previous = value["previous_assessment"]
    prior_fields = {"category", "assessment_sha256", "untrusted_historical_assessment_not_current_evidence"}
    if compressor:
        prior_fields |= {"watch_id", "run_id", "pack_sha256", "profile_sha256"}
    if previous is not None and (
        type(previous) is not dict or previous.get("category") not in CATEGORIES
        or set(previous) != prior_fields
        or previous["untrusted_historical_assessment_not_current_evidence"] is not True
    ):
        raise ContractError("watch_agent_assessment_previous_invalid")
    if compressor and previous is not None and (
        any(previous[key] != value[key] for key in ("watch_id", "run_id", "pack_sha256"))
        or previous["profile_sha256"] != baseline_profile_sha
        or type(previous["assessment_sha256"]) is not str
        or not re.fullmatch("[a-f0-9]{64}", previous["assessment_sha256"])
    ):
        raise ContractError("watch_agent_assessment_previous_invalid")
    raw = model_output(value)
    Draft202012Validator(profile["output_schema"]).validate(raw)
    if version in ("2", "3"):
        resolved = _resolve_selection(raw, profiles, manifest, profile_version=version, profile_name=agent["name"])
        if canonical(resolved) != canonical(value["assessment"]):
            raise ContractError("watch_agent_resolved_assessment_differs")
    WatchAgentEngine._validate_assessment(value["assessment"], manifest, successful, profiles, initial, previous)
    receipts = value["receipts"]
    if (type(receipts) is not list or len(receipts) != 1 or type(receipts[0]) is not dict
            or receipts[0].get("contract_sha256") != agent["contract_sha256"]
            or receipts[0].get("output_sha256") != digest(raw)
            or receipts[0].get("citation_validation_schema_sha256") != digest(profile["output_schema"])
            or receipts[0].get("agent", {}).get("name") != agent["name"]
            or receipts[0].get("agent", {}).get("version") != agent["version"]):
        raise ContractError("watch_agent_assessment_receipt_differs")
