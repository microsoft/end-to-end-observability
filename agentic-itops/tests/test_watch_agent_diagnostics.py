from copy import deepcopy

import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest
from agentic_itops.watch_agent.diagnostics import (
    failure_diagnostic, selection_diagnostic_id, validate_failure_diagnostic, validate_selection_diagnostic,
)
from agentic_itops.watch_agent.engine import _pointer, _same_fact_value
from tests.test_watch_agent_engine import create, run
from tests.test_watch_agent_v2 import selected_check
from tests.test_watch_agent_v3 import normal_reply


def test_failure_provenance_keeps_only_allowlisted_code_and_source_location():
    try:
        _pointer({}, "/untrusted-field")
    except ContractError as error:
        value = failure_diagnostic(error)
    validate_failure_diagnostic(value)
    assert value["code"] == "watch_agent_fact_pointer_missing"
    assert value["frames"][-1]["component"] == "agentic_itops.watch_agent.engine"
    assert value["frames"][-1]["line"] > 0
    assert b"untrusted-field" not in canonical(value)


def test_arbitrary_exception_messages_are_never_disclosed():
    value = failure_diagnostic(ContractError("watch_agent_private_arbitrary_detail"))
    validate_failure_diagnostic(value)
    assert value["code"] == "unclassified"
    assert b"private" not in canonical(value)


@pytest.mark.parametrize("expected,proposed,equal", [
    (25, 25.0, True), (25.0, 25, True), (0.0, 0, True),
    (1, True, False), (False, 0, False), (1, "1", False),
    (0.1, 0.10000000000000002, False),
    (9007199254740993, 9007199254740992.0, False),
    ("normal", "normal", True), (None, None, True),
])
def test_exact_fact_values_do_not_use_tolerance_coercion_or_boolean_number_equivalence(expected, proposed, equal):
    assert _same_fact_value(expected, proposed) is equal


@pytest.mark.parametrize("field,value", [
    ("code", "watch_agent_private_arbitrary_detail"), ("error_type", "PrivateClass"),
    ("code", []), ("error_type", {}), ("frames", None),
    ("frames", [{"component": "private.module", "line": 1}]),
    ("frames", [{"component": [], "line": 1}]),
    ("frames", [{"component": "agentic_itops.watch_agent.engine", "line": True}]),
    ("frames", [{"component": "agentic_itops.watch_agent.engine", "line": 1, "locals": {}}]),
    ("frames", [{"component": "agentic_itops.watch_agent.engine", "line": 1}] * 5),
])
def test_diagnostic_boundary_rejects_unapproved_metadata(field, value):
    diagnostic = deepcopy(failure_diagnostic(ContractError("unclassified")))
    diagnostic[field] = value
    with pytest.raises(ContractError, match="failure_diagnostic_invalid"):
        validate_failure_diagnostic(diagnostic)


@pytest.mark.parametrize("code", [
    "watch_agent_signal_reference_unknown", "watch_agent_fact_reference_unknown",
    "watch_agent_duplicate_fact_reference", "watch_agent_evidence_reference_order_invalid",
    "watch_agent_resolved_assessment_differs", "watch_agent_model_output_invalid",
    "watch_agent_profile_unknown", "watch_agent_profile_version_unknown", "watch_agent_profile_not_approved",
    "watch_agent_fact_reference_limit",
])
def test_selection_failures_have_bounded_codes_without_echoing_references(code):
    diagnostic = failure_diagnostic(ContractError(code))
    validate_failure_diagnostic(diagnostic)
    assert diagnostic["code"] == code
    untrusted = failure_diagnostic(ContractError(code + ": e99f999 confidential-value"))
    assert untrusted["code"] == "unclassified"
    assert b"confidential" not in canonical(untrusted) and b"e99f999" not in canonical(untrusted)


@pytest.fixture
def proposal(create):
    engine, context, _, _, _, _ = create(profile_version="3", replies=[selected_check(), normal_reply])
    _, events = run(engine, context)
    value = next(event for kind, event in events if kind == "proposal_observed")
    pins = {"agent_name": value["agent"], "agent_version": value["agent_version"],
            "profile_sha256": value["profile_sha256"], "contract_sha256": value["contract_sha256"],
            "approved_pack_sha256": value["pack_sha256"]}
    return value, context, pins


def resign(value):
    value["model_selection_sha256"] = digest(value["model_selection"])
    value["catalogue_sha256"] = digest(value["catalogue"])
    value["event_id"] = selection_diagnostic_id(value)


def test_private_selection_diagnostic_is_immutable_bounded_and_exactly_pinned(proposal):
    value, context, pins = proposal
    validate_selection_diagnostic(value, expected_context=context, expected_pins=pins)
    assert value["event_id"] == selection_diagnostic_id(value)
    assert len(canonical(value)) <= 65536
    assert len(canonical(value["model_selection"])) <= 8192
    assert value["model_selection_sha256"] == digest(value["model_selection"])
    assert value["catalogue_sha256"] == digest(value["catalogue"])
    bad_context = {**context, "run_id": "another-run"}
    with pytest.raises(ContractError, match="selection_diagnostic_invalid"):
        validate_selection_diagnostic(value, expected_context=bad_context)
    for name in pins:
        with pytest.raises(ContractError, match="selection_diagnostic_invalid"):
            validate_selection_diagnostic(value, expected_pins={**pins, name: "different-pin"})


@pytest.mark.parametrize("mutation", [
    lambda v: v.update(private_note="forbidden prose"),
    lambda v: v["model_selection"].update(private_note="forbidden prose"),
    lambda v: v["model_selection"]["interpretations"][0].update(code="persistent_change_from_reference"),
    lambda v: v["catalogue"].update(value=3.14159),
    lambda v: v["catalogue"]["signals"][0].update(description="forbidden prose"),
    lambda v: v["catalogue"]["evidence"][0].update(document={"value": 3.14159}),
    lambda v: v["catalogue"]["evidence"][0].update(request={"prompt": "forbidden prose"}),
    lambda v: v["catalogue"]["evidence"][0].update(kind=[]),
    lambda v: v["catalogue"]["evidence"][1]["request"].update(value=3.14159),
    lambda v: v["catalogue"]["selected_facts"][0].update(value=3.14159),
    lambda v: v["catalogue"]["selected_facts"][0].update(path="/results/0/forbidden_private_key"),
    lambda v: v["catalogue"]["selected_facts"][0].update(signal_ref="s9999"),
    lambda v: v["catalogue"]["selected_facts"][0].update(signal_ref={}),
    lambda v: v.update(diagnostic_only=False),
    lambda v: v.update(execution_allowed=True),
    lambda v: v.update(profile_version="2"),
    lambda v: v["catalogue"]["signals"].reverse(),
    lambda v: v["catalogue"]["evidence"].reverse(),
    lambda v: v["catalogue"]["selected_facts"].append(deepcopy(v["catalogue"]["selected_facts"][0])),
])
def test_private_diagnostic_has_no_freeform_scalar_values_or_unbound_catalogue_fields(proposal, mutation):
    value, _, _ = proposal
    mutation(value)
    resign(value)
    with pytest.raises(ContractError, match="selection_diagnostic_invalid"):
        validate_selection_diagnostic(value)


@pytest.mark.parametrize("boundary", ["event", "raw", "catalogue", "evidence"])
def test_private_diagnostic_hashes_cannot_be_changed_independently(proposal, boundary):
    value, _, _ = proposal
    if boundary == "event":
        value["event_id"] = "a" * 64
    elif boundary == "raw":
        value["model_selection"]["category"] = "supported_change"
    elif boundary == "catalogue":
        value["catalogue"]["selected_facts"][0]["binding"] = "unknown"
    else:
        value["catalogue"]["evidence"][0]["document_sha256"] = "b" * 64
        resign(value)
    with pytest.raises(ContractError, match="selection_diagnostic_invalid"):
        validate_selection_diagnostic(value)
