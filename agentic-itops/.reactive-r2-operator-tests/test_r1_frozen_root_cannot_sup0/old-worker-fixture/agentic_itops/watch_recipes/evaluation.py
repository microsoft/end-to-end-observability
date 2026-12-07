"""Predeclared deterministic scoring over independently validated reasoning outputs."""
from copy import deepcopy

from ..consumer.contracts import ContractError, canonical, digest, utc
from ..watch_agent.contracts import CATEGORIES, LEGACY_OUTPUT_SCHEMA, METHODS, profile_identity
from ..watch_agent.engine import _PROJECT_FIELDS, validate_assessment_envelope
from .contracts import HASH, KEY, SAFETY, enum, obj, validate, validate_baseline_binding

EXPECTATION_SCHEMA = obj({
    "allowed_categories": {"type": "array", "minItems": 1, "maxItems": 5, "uniqueItems": True,
                           "items": enum(*CATEGORIES)},
    "sufficiency_required": {"type": "boolean"},
    "required_signal_keys": {"type": "array", "maxItems": 16, "uniqueItems": True, "items": HASH},
    "required_methods": {"type": "array", "maxItems": 4, "uniqueItems": True, "items": enum(*METHODS)},
})
CASE_SCHEMA = obj({
    "schema_version": {"const": "watch-recipe-case-v1"}, "case_id": KEY,
    "split": enum("development", "holdout"), "source_kind": enum("retained_synthetic_capture", "offline_fixture"),
    "target_improvement": {"type": "boolean"}, "context": {"type": "object"},
    "context_sha256": HASH, "baseline_assessment_sha256": HASH, "expectation": EXPECTATION_SCHEMA,
    **{key: {"const": value} for key, value in SAFETY.items()},
})
OFFLINE_CASE_SCHEMA = obj({
    **CASE_SCHEMA["properties"], "schema_version": {"const": "watch-recipe-case-v2"},
    "baseline_binding": {"type": "object"}, "offline_only": {"const": True},
    "prior_envelope": {"type": ["object", "null"]},
})
PRIOR_SUMMARY_SCHEMA = obj({
    "watch_id": {"type": "string", "minLength": 1, "maxLength": 256},
    "run_id": {"type": "string", "minLength": 1, "maxLength": 256},
    "review_id": KEY, "revision_id": HASH, "assessment": LEGACY_OUTPUT_SCHEMA, "assessment_sha256": HASH,
})
_CONTEXT = {
    "review_id", "watch_id", "run_id", "snapshot_id", "revision_id", "pack_sha256", "baseline_start",
    "reference_time", "trigger", "profiles", "findings", "previous_assessment",
    "evidence_sha256", "source_policy_identity",
}


def _neutral_context(value):
    allowed = _PROJECT_FIELDS | {
        "missingness_semantics", "episode_id", "evidence_event_ids", "recovery_evidence_event_ids",
        "supersession_key", "revision_semantics",
    }
    if type(value) is dict:
        return all(key in allowed and _neutral_context(child) for key, child in value.items())
    if type(value) is list:
        return len(value) <= 2000 and all(_neutral_context(child) for child in value)
    return type(value) in (str, bool, int, float, type(None))


def _same_instant(left, right):
    try:
        return utc(left) == utc(right)
    except (ContractError, TypeError, ValueError):
        return False


def validate_case(case):
    offline = type(case) is dict and case.get("schema_version") == "watch-recipe-case-v2"
    validate(case, OFFLINE_CASE_SCHEMA if offline else CASE_SCHEMA, "watch_recipe_case_invalid",
             max_bytes=256000 if offline else 128000)
    context = case["context"]
    if (set(context) != _CONTEXT or digest(context) != case["context_sha256"]
            or context["trigger"] not in ("periodic", "change")
            or not 0 < (utc(context["reference_time"]) - utc(context["baseline_start"])).total_seconds() <= 7200
            or type(context["profiles"]) is not list or type(context["findings"]) is not list
            or len(context["profiles"]) > 2000
            or not _neutral_context(context["profiles"]) or not _neutral_context(context["findings"])):
        raise ContractError("watch_recipe_case_context_invalid")
    for key in ("snapshot_id", "revision_id", "pack_sha256", "evidence_sha256", "source_policy_identity"):
        validate(context[key], HASH, "watch_recipe_case_scope_invalid")
    keys = [item.get("series_key") for item in context["profiles"]]
    if any(type(key) is not str for key in keys) or len(set(keys)) != len(keys):
        raise ContractError("watch_recipe_case_profiles_invalid")
    if not set(case["expectation"]["required_signal_keys"]) <= set(keys):
        raise ContractError("watch_recipe_expectation_scope_invalid")
    if case["expectation"]["sufficiency_required"] and "insufficient_evidence" in case["expectation"]["allowed_categories"]:
        raise ContractError("watch_recipe_expectation_contradicts_sufficiency")
    if offline:
        binding = case["baseline_binding"]
        validate_baseline_binding(binding)
        if context["watch_id"] != binding["watch_id"] or context["pack_sha256"] != binding["pack_sha256"]:
            raise ContractError("watch_recipe_case_scope_invalid")
        from ..watch_analysis import CompressorPack
        pack = CompressorPack()
        scoped = {item["series_key"] for item in context["profiles"]
                  if item.get("entity_id") == pack.entity_id and item.get("location_id") == pack.location_id
                  and item.get("profile") == pack.profile}
        if not set(case["expectation"]["required_signal_keys"]) <= scoped:
            raise ContractError("watch_recipe_expectation_scope_invalid")
        _validate_offline_prior(case, case["prior_envelope"])
        return
    prior = context["previous_assessment"]
    if prior is not None:
        if type(prior) is dict and set(prior) == set(PRIOR_SUMMARY_SCHEMA["required"]):
            # Original M3 contexts retain this exact summary, not the full prior artifact.
            # The source adapter verifies its hash and cutoff against the immutable prior.
            validate(prior, PRIOR_SUMMARY_SCHEMA, "watch_recipe_prior_summary_invalid", max_bytes=32768)
        else:
            validate_assessment_envelope(prior)
            if (prior["pack_sha256"] != context["pack_sha256"]
                    or utc(prior["reference_time"]) > utc(context["reference_time"])):
                raise ContractError("watch_recipe_future_or_cross_scope_prior")
        if prior["watch_id"] != context["watch_id"] or prior["run_id"] != context["run_id"]:
            raise ContractError("watch_recipe_future_or_cross_scope_prior")


def validate_case_prior(case, prior_envelope):
    """Verify a retained summary against its separately loaded immutable source."""
    validate_case(case)
    if case.get("offline_only"):
        if canonical(prior_envelope) != canonical(case["prior_envelope"]):
            raise ContractError("watch_recipe_prior_source_differs")
        _validate_offline_prior(case, prior_envelope)
        return
    context, prior = case["context"], case["context"]["previous_assessment"]
    if prior is None:
        if prior_envelope is not None:
            raise ContractError("watch_recipe_unexpected_prior")
        return
    validate_assessment_envelope(prior_envelope)
    expected = {
        "watch_id": prior_envelope["watch_id"], "run_id": prior_envelope["run_id"],
        "review_id": prior_envelope["review_id"], "revision_id": prior_envelope["revision_id"],
        "assessment": prior_envelope["assessment"], "assessment_sha256": digest(prior_envelope),
    }
    if (canonical(prior) not in (canonical(expected), canonical(prior_envelope))
            or prior_envelope["watch_id"] != context["watch_id"]
            or prior_envelope["run_id"] != context["run_id"]
            or prior_envelope["pack_sha256"] != context["pack_sha256"]
            or utc(prior_envelope["reference_time"]) > utc(context["reference_time"])):
        raise ContractError("watch_recipe_prior_source_differs")


def _validate_offline_prior(case, prior_envelope):
    context, binding = case["context"], case["baseline_binding"]
    if context["previous_assessment"] is None:
        if prior_envelope is not None:
            raise ContractError("watch_recipe_unexpected_prior")
        return
    if prior_envelope is None:
        raise ContractError("watch_recipe_prior_source_required")
    from ..watch_agent.binding import previous_assessment_summary
    expected = previous_assessment_summary(
        prior_envelope, expected_watch_id=context["watch_id"], expected_run_id=context["run_id"],
        expected_pack_sha256=binding["pack_sha256"], expected_profile_sha256=binding["profile_sha256"],
        reference_time=context["reference_time"])
    if canonical(expected) != canonical(context["previous_assessment"]):
        raise ContractError("watch_recipe_prior_source_differs")


def evaluation_context(case, approval):
    validate_case(case)
    if approval.mode != "evaluation":
        raise ContractError("watch_recipe_evaluation_approval_required")
    if (bool(case.get("offline_only")) != approval.offline_only
            or case.get("baseline_binding") != approval.baseline_binding):
        raise ContractError("watch_recipe_evaluation_baseline_differs")
    context = deepcopy(case["context"])
    approval.binding(context, digest(case))
    context["review_id"] = digest(["watch-recipe-evaluation-v2" if approval.offline_only else "watch-recipe-evaluation-v1", digest(case),
                                   approval.expected_sha256, approval.compiled["profile_sha256"]])
    return context


class CaseBackend:
    """Read-only, cutoff-pinned adapter; no tick/checkpoint/admission methods."""
    def __init__(self, backend, case):
        validate_case(case)
        if not callable(getattr(backend, "invoke", None)):
            raise ContractError("watch_recipe_numerical_backend_required")
        self.backend, self.case = backend, deepcopy(case)

    def invoke(self, operation, body):
        context = self.case["context"]
        if operation == "read_finding_history":
            if set(body) != {"run_id", "limit"} or body["run_id"] != context["run_id"]:
                raise ContractError("watch_recipe_tool_scope_differs")
            # Do not read future live history: the approved prior is already supplied separately.
            return {"run_id": context["run_id"], "revisions": [], "truncated": False, **SAFETY}
        if operation not in ("read_watch_evidence", "profile_signals", "run_analytical_check"):
            raise ContractError("watch_recipe_tool_not_allowed")
        if body.get("snapshot_id") != context["snapshot_id"] or (
            operation != "read_watch_evidence" and body.get("revision_id") != context["revision_id"]
        ):
            raise ContractError("watch_recipe_tool_scope_differs")
        result = self.backend.invoke(operation, deepcopy(body))
        if (type(result) is not dict
                or result.get("evidence_sha256") != context["evidence_sha256"]
                or result.get("snapshot_id") != context["snapshot_id"]
                or result.get("run_id") != context["run_id"] or result.get("watch_id") != context["watch_id"]
                or operation != "read_watch_evidence" and (
                    any(result.get(key) != context[key] for key in ("pack_sha256", "revision_id"))
                    or any(not _same_instant(result.get(key), context[key])
                           for key in ("baseline_start", "reference_time")))):
            raise ContractError("watch_recipe_tool_cutoff_or_scope_differs")
        if operation == "read_watch_evidence":
            rows = result.get("rows")
            if type(rows) is not list or len(rows) > body.get("limit", 25):
                raise ContractError("watch_recipe_evidence_page_invalid")
            for row in rows:
                if type(row) is not dict:
                    raise ContractError("watch_recipe_evidence_page_invalid")
                timestamps = [row.get(key) for key in ("observed_at", "simulated_at")]
                measurement = row.get("measurement")
                if type(measurement) is dict:
                    timestamps.append(measurement.get("source_time_utc"))
                if any(stamp is not None and utc(stamp) > utc(context["reference_time"]) for stamp in timestamps):
                    raise ContractError("watch_recipe_future_source_evidence")
        return result


def _score(case, assessment):
    expected, actual = case["expectation"], assessment["assessment"]
    methods = sorted({entry["request"]["method"] for entry in assessment["evidence_manifest"]
                      if entry["kind"] == "run_analytical_check"})
    checks = {
        "category": actual["category"] in expected["allowed_categories"],
        "sufficiency": not expected["sufficiency_required"] or actual["category"] != "insufficient_evidence",
        "scope": set(expected["required_signal_keys"]) <= set(actual["scope_signal_keys"]),
        "methods": set(expected["required_methods"]) <= set(methods),
    }
    return {"passed": all(checks.values()), "checks": checks, "category": actual["category"],
            "scope_signal_keys": actual["scope_signal_keys"], "methods": methods,
            "fact_count": len(actual["facts"]), "assessment_sha256": digest(assessment)}


def compare_case(case, baseline_envelope, candidate_envelope, *, approval):
    validate_case(case)
    baseline_sha = (case["baseline_binding"]["profile_sha256"] if case.get("offline_only")
                    else profile_identity("3")["sha256"])
    if (digest(baseline_envelope) != case["baseline_assessment_sha256"]
            or baseline_envelope.get("agent", {}).get("profile_sha256") != baseline_sha):
        raise ContractError("watch_recipe_baseline_not_exact")
    validate_assessment_envelope(baseline_envelope, expected_context=case["context"])
    candidate_context = evaluation_context(case, approval)
    validate_assessment_envelope(candidate_envelope, expected_context=candidate_context, candidate_approval=approval)
    if candidate_envelope.get("candidate_binding") != approval.binding(candidate_context, digest(case)):
        raise ContractError("watch_recipe_candidate_case_differs")
    baseline, candidate = _score(case, baseline_envelope), _score(case, candidate_envelope)
    result = {"schema_version": "watch-recipe-comparison-v1", "case_id": case["case_id"],
            "case_sha256": digest(case), "split": case["split"], "source_kind": case["source_kind"],
            "target_improvement": case["target_improvement"], "context_sha256": case["context_sha256"],
            "approval_sha256": approval.expected_sha256,
            "candidate_profile_sha256": approval.compiled["profile_sha256"],
            "baseline": baseline, "candidate": candidate,
            "regression": baseline["passed"] and not candidate["passed"],
            "improved": not baseline["passed"] and candidate["passed"], **SAFETY}
    if approval.offline_only:
        result.update(schema_version="watch-recipe-comparison-v2", baseline_binding=approval.baseline_binding,
                      offline_only=True)
    return result


def compare_batch(cases, comparisons):
    if type(cases) is not list or not 1 <= len(cases) <= 8 or len(cases) != len(comparisons):
        raise ContractError("watch_recipe_comparison_batch_incomplete")
    for case in cases:
        validate_case(case)
    offline = cases[0].get("offline_only") is True
    if any(bool(case.get("offline_only")) != offline
           or case.get("baseline_binding") != cases[0].get("baseline_binding") for case in cases):
        raise ContractError("watch_recipe_mixed_baseline_batch")
    if len({digest(case) for case in cases}) != len(cases) or len({case["case_id"] for case in cases}) != len(cases):
        raise ContractError("watch_recipe_duplicate_case")
    if len({tuple(case["context"][key] for key in (
        "snapshot_id", "revision_id", "reference_time", "pack_sha256",
    )) for case in cases}) != len(cases):
        raise ContractError("watch_recipe_case_context_reused")
    for case, result in zip(cases, comparisons):
        if offline and (result.get("schema_version") != "watch-recipe-comparison-v2"
                        or result.get("offline_only") is not True
                        or result.get("baseline_binding") != case["baseline_binding"]):
            raise ContractError("watch_recipe_comparison_batch_differs")
        if (result["case_sha256"] != digest(case) or result["case_id"] != case["case_id"]
                or result["split"] != case["split"] or result["source_kind"] != case["source_kind"]
                or result["context_sha256"] != case["context_sha256"]
                or result["target_improvement"] != case["target_improvement"]
                or result["baseline"]["assessment_sha256"] != case["baseline_assessment_sha256"]
                or any(result[key] != val for key, val in SAFETY.items())):
            raise ContractError("watch_recipe_comparison_batch_differs")
        expected = case["expectation"]
        for side in ("baseline", "candidate"):
            actual = result[side]
            checks = {
                "category": actual["category"] in expected["allowed_categories"],
                "sufficiency": not expected["sufficiency_required"] or actual["category"] != "insufficient_evidence",
                "scope": set(expected["required_signal_keys"]) <= set(actual["scope_signal_keys"]),
                "methods": set(expected["required_methods"]) <= set(actual["methods"]),
            }
            if actual["checks"] != checks or actual["passed"] is not all(checks.values()):
                raise ContractError("watch_recipe_comparison_score_differs")
        if (result["improved"] is not (not result["baseline"]["passed"] and result["candidate"]["passed"])
                or result["regression"] is not (result["baseline"]["passed"] and not result["candidate"]["passed"])):
            raise ContractError("watch_recipe_comparison_score_differs")
    if (len({row["candidate_profile_sha256"] for row in comparisons}) != 1
            or len({row["approval_sha256"] for row in comparisons}) != 1):
        raise ContractError("watch_recipe_mixed_candidate_batch")
    target = [row for row in comparisons if row["target_improvement"]]
    holdout = [row for row in comparisons if row["split"] == "holdout"]
    witnessed_holdout = {row["candidate"]["category"] for row in holdout if row["candidate"]["passed"]}
    qualified = bool(target and {"supported_change", "observed_recovery"} <= witnessed_holdout
                     and any(row["improved"] for row in target)
                     and all(row["candidate"]["passed"] for row in comparisons)
                     and not any(row["regression"] for row in comparisons))
    result = {"schema_version": "watch-recipe-batch-comparison-v1", "qualified": qualified,
            "decision": "eligible_for_separate_approval" if qualified else "reject_or_incomplete",
            "comparison_sha256s": [digest(row) for row in comparisons],
            "case_count": len(cases), "holdout_change_and_recovery_witnessed": (
                {"supported_change", "observed_recovery"} <= witnessed_holdout),
            "production_authorized": False, **SAFETY}
    if offline:
        result.update(schema_version="watch-recipe-batch-comparison-v2", offline_only=True,
                      baseline_binding=cases[0]["baseline_binding"],
                      decision="offline_candidate_supported_not_authorized" if qualified else "reject_or_incomplete")
    return result
