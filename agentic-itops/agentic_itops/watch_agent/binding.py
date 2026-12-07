"""Closed named-profile bindings; no registration, source reads or activation."""
from copy import deepcopy
import re

from jsonschema import Draft202012Validator

from ..consumer.contracts import ContractError, digest, utc
from .contracts import (
    COMPRESSOR_PROFILE_NAME, COMPRESSOR_PROFILE_VERSION, LEGACY_OUTPUT_SCHEMA,
    PROFILE_NAME, profile_identity, profile_version_for_sha256,
)


def validate_profile_binding(*, profile_name, profile_sha256, watch_id, pack_sha256):
    from ..watch_analysis.pack import CompressorPack, WatchPack
    profile_version_for_sha256(profile_sha256, profile_name=profile_name)
    if profile_name == COMPRESSOR_PROFILE_NAME:
        if watch_id != "midstream-compressor-v1" or pack_sha256 != CompressorPack().sha256:
            raise ContractError("watch_agent_profile_pack_binding_differs")
    elif profile_name != PROFILE_NAME or pack_sha256 != WatchPack().sha256:
        raise ContractError("watch_agent_profile_pack_binding_differs")


def previous_assessment_summary(envelope, *, expected_watch_id=None, expected_run_id=None,
                                expected_pack_sha256=None, expected_profile_sha256=None,
                                reference_time=None):
    """Validate retained provenance against explicit current pins and cutoff."""
    from .engine import validate_assessment_envelope
    validate_assessment_envelope(envelope)
    expected = {
        "watch_id": expected_watch_id, "run_id": expected_run_id,
        "pack_sha256": expected_pack_sha256,
        "profile_sha256": expected_profile_sha256,
    }
    compressor = envelope["agent"]["name"] == COMPRESSOR_PROFILE_NAME
    if compressor or any(value is not None for value in expected.values()) or reference_time is not None:
        if (any(value is None for value in expected.values()) or reference_time is None
                or any(envelope[key] != expected[key] for key in ("watch_id", "run_id", "pack_sha256"))
                or envelope["agent"]["profile_sha256"] != expected_profile_sha256
                or utc(envelope["reference_time"]) > utc(reference_time)):
            raise ContractError("watch_agent_previous_scope_invalid")
    result = {
        **{key: envelope[key] for key in ("watch_id", "run_id", "review_id", "revision_id")},
        "assessment": deepcopy(envelope["assessment"]), "assessment_sha256": digest(envelope),
    }
    if compressor:
        result.update(pack_sha256=envelope["pack_sha256"],
                      profile_sha256=envelope["agent"]["profile_sha256"])
    return result


def normalized_previous(context, *, profile_name):
    prior = context["previous_assessment"]
    if prior is None:
        return None
    if type(prior) is not dict or any(
        name in prior and prior[name] != context[name] for name in ("watch_id", "run_id", "pack_sha256")
    ):
        raise ContractError("watch_agent_previous_scope_invalid")
    bindings = {}
    if profile_name == COMPRESSOR_PROFILE_NAME:
        expected_sha = profile_identity(COMPRESSOR_PROFILE_VERSION, profile_name=profile_name)["sha256"]
        if (set(prior) != {"watch_id", "run_id", "review_id", "revision_id", "assessment",
                          "assessment_sha256", "pack_sha256", "profile_sha256"}
                or prior["watch_id"] != context["watch_id"] or prior["run_id"] != context["run_id"]
                or prior["pack_sha256"] != context["pack_sha256"] or prior["profile_sha256"] != expected_sha
                or type(prior["review_id"]) is not str
                or not re.fullmatch("[A-Za-z0-9_-]{1,128}", prior["review_id"])
                or any(type(prior[key]) is not str or not re.fullmatch("[a-f0-9]{64}", prior[key])
                       for key in ("revision_id", "assessment_sha256"))
                or not Draft202012Validator(LEGACY_OUTPUT_SCHEMA).is_valid(prior["assessment"])):
            raise ContractError("watch_agent_previous_scope_invalid")
        bindings = {key: prior[key] for key in ("watch_id", "run_id", "pack_sha256", "profile_sha256")}
    resolved = prior.get("assessment", prior)
    from .contracts import CATEGORIES
    category = resolved.get("category") if type(resolved) is dict else None
    if category not in CATEGORIES:
        raise ContractError("watch_agent_previous_category_invalid")
    return {"category": category, "assessment_sha256": digest(prior),
            "untrusted_historical_assessment_not_current_evidence": True, **bindings}


def scoped_numerical_document(raw, *, profile_name, signal_keys=None):
    """Scope reasoning projections only; original rows and source hashes stay intact."""
    if profile_name != COMPRESSOR_PROFILE_NAME:
        return raw
    from ..watch_analysis.pack import CompressorPack
    pack = CompressorPack()
    result = deepcopy(raw)
    if "profiles" in result:
        result["profiles"] = [
            item for item in result["profiles"]
            if item.get("entity_id") == pack.entity_id and item.get("location_id") == pack.location_id
            and item.get("profile") == pack.profile
        ]
        if "profile_count" in result:
            result["profile_count"] = len(result["profiles"])
    if "findings" in result:
        result["findings"] = [
            item for item in result["findings"]
            if item.get("entity_id") == pack.entity_id and item.get("location_id") == pack.location_id
            and item.get("profile") == pack.profile
        ]
        if "finding_count" in result:
            result["finding_count"] = len(result["findings"])
    if "results" in result:
        if signal_keys is None:
            raise ContractError("watch_agent_assessment_scope_invalid")
        result["results"] = [
            item for item in result["results"]
            if (item.get("series_key") in signal_keys
                or (item.get("left_series_key") in signal_keys and item.get("right_series_key") in signal_keys)
                or (item.get("condition") == "uncovered"
                    and (item.get("left_measurement"), item.get("right_measurement")) in pack.comparison_pairs))
        ]
    if "rows" in result:
        result["rows"] = [item for item in result["rows"] if item.get("entity_id") == pack.entity_id]
    if "revisions" in result:
        result["revisions"] = [
            scoped_numerical_document(item, profile_name=profile_name, signal_keys=signal_keys)
            for item in result["revisions"]
        ]
    return result
