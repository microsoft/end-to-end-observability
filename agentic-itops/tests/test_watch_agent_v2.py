"""Short-selection compiler tests; no live provider, new policy or numerical thresholds."""
from copy import deepcopy
from pathlib import Path

import pytest
from jsonschema import ValidationError

from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json
from agentic_itops.consumer.responses import AgentFailure, RuntimeAgent
from agentic_itops.watch_agent.contracts import (
    V2_FUNCTION_SCHEMAS as FUNCTION_SCHEMAS, INTERPRETATIONS, LEGACY_FUNCTION_SCHEMAS, LEGACY_INSTRUCTIONS,
    LEGACY_OUTPUT_SCHEMA, LEGACY_OUTPUT_VERSION, V2_OUTPUT_SCHEMA as OUTPUT_SCHEMA, V2_OUTPUT_VERSION as OUTPUT_VERSION,
    PROFILE_NAME, model_output, profile_contract, profile_definition,
    profile_identity, profile_version_for_sha256, runtime_agent,
)
from agentic_itops.watch_agent.engine import (
    _model_evidence, _pointer, _resolve_selection, _selection_options, validate_assessment_envelope,
)
from tests.test_watch_agent_engine import call, check_arguments, create, final, initial, run, tool_entry
from tests.test_watch_analysis_math import series


V1_HASH = "ea89357ab41089c47297593958489fea1d94e075582c30de828175badb718cfb"


def signal(history, measurement="vibration_velocity_rms", *, covered=True):
    return next(item["series_key"] for item in initial(history)["document"]["profiles"]
                if item["measurement"] == measurement and (item["coverage"] == "covered") == covered)


def selected_check(method="persistent_deviation", measurement="vibration_velocity_rms", call_id="tool-1"):
    return lambda history: call("run_analytical_check",
                                check_arguments(signal(history, measurement), method), call_id)


def selection(history, category, paths, *, measurement="vibration_velocity_rms",
              entry=None, covered=True, relation="none"):
    entry = entry or tool_entry(history)
    options = {option["path"]: option for option in entry["fact_options"]}
    references = [options[path]["fact_ref"] for path in paths]
    return {
        "category": category, "scope_signal_keys": [signal(history, measurement, covered=covered)],
        "interpretations": [{
            "code": INTERPRETATIONS[category], "fact_refs": references,
        }],
        "alternatives": [{"code": "data_quality_or_gap", "status": "unresolved", "fact_refs": references[:1]}],
        "gaps": ["causation_not_established", "no_engineering_limit_assessed"]
                + (["coverage_unavailable"] if category == "insufficient_evidence" else []),
        "previous_assessment_relation": relation,
    }


def normal_reply(history):
    return final(selection(history, "no_supported_concern", ["/results/0/result/condition"]))


def v2_normal(create, **kwargs):
    return create(replies=[selected_check(), normal_reply], profile_version="2", **kwargs)


def test_versioned_contracts_freeze_legacy_bytes_and_default_to_selections():
    assert OUTPUT_VERSION == "watch-agent-assessment-v2"
    assert profile_identity("1")["sha256"] == V1_HASH
    assert profile_identity("2")["sha256"] == "81cc152355bd87994eb52dfb9481f0a23ecff1c323bd5a1e2f06855a5254f1fc"
    assert profile_version_for_sha256(V1_HASH) == "1"
    assert profile_version_for_sha256(profile_identity("2")["sha256"]) == "2"
    assert profile_definition("approved-model", profile_version="1")["instructions"] == LEGACY_INSTRUCTIONS
    assert profile_definition("approved-model", profile_version="1")["text"]["format"]["schema"] == LEGACY_OUTPUT_SCHEMA
    provenance = {"registration_sha256": "a" * 64}
    previous = RuntimeAgent.create(
        PROFILE_NAME, "7", LEGACY_OUTPUT_SCHEMA, LEGACY_FUNCTION_SCHEMAS,
        {**provenance, "profile_sha256": V1_HASH, "output_contract_version": LEGACY_OUTPUT_VERSION},
    )
    assert runtime_agent("7", provenance, profile_version="1") == previous
    assert runtime_agent("8", provenance, profile_version="2").definition["output_schema"] == OUTPUT_SCHEMA
    assert "facts" not in OUTPUT_SCHEMA["properties"]
    for group in ("interpretations", "alternatives"):
        properties = OUTPUT_SCHEMA["properties"][group]["items"]["properties"]
        assert "fact_refs" in properties and "fact_ids" not in properties
    assert set(FUNCTION_SCHEMAS) == set(LEGACY_FUNCTION_SCHEMAS)
    for version in ("1", "2"):
        detached = profile_contract(version)
        detached["instructions"] = "not the frozen profile"
        assert profile_contract(version)["instructions"] != detached["instructions"]
        definition = profile_definition("gpt-5-6-luna", profile_version=version)
        assert len(canonical(definition)) <= 32768
        assert all(tool["strict"] is True and tool["type"] == "function" for tool in definition["tools"])


def test_v2_guidance_prioritizes_relevant_covered_checks_without_forcing_conclusions():
    instructions = profile_contract("2")["instructions"]
    for requirement in (
        "initial profiles already establish readiness", "Avoid repeating profile_signals",
        "Prefer targeted trend", "not the entire inventory",
        "affected covered signals", "not forced conclusions",
        "explicitly select the recovery method",
        "server-bound signal_ref", "coverage_unavailable as a gap without selecting facts",
    ):
        assert requirement in instructions
    assert profile_identity("1")["sha256"] == V1_HASH
    assert "Avoid repeating profile_signals" not in LEGACY_INSTRUCTIONS


@pytest.mark.parametrize("value", ["", "f" * 64, None, 1, {}, []])
def test_only_known_profiles_are_resolved(value):
    with pytest.raises(ContractError, match="profile_not_approved"):
        profile_version_for_sha256(value)


@pytest.mark.parametrize("version", ["4", "", 1, None])
def test_unknown_profile_versions_never_fall_back(version):
    with pytest.raises(ContractError, match="profile_version_unknown"):
        profile_identity(version)


@pytest.mark.parametrize("case,method,category", [
    ("normal", "persistent_deviation", "no_supported_concern"),
    ("anomaly", "persistent_deviation", "supported_change"),
    ("recovery", "recovery", "observed_recovery"),
    ("pattern", "trend", "developing_pattern"),
    ("poor_quality", "persistent_deviation", "insufficient_evidence"),
])
def test_selection_resolution_routes_real_hashes_and_preserves_category_rules(create, case, method, category):
    measurement = "bearing_temperature" if case == "pattern" else "vibration_velocity_rms"
    rows = (series(measurement, values=lambda i: 36.2 + max(0, i - 9) * 0.08) if case == "pattern"
            else series(values=lambda i: 2.01 if (
                case == "anomaly" and i >= 10 or case == "recovery" and 10 <= i < 15) else 1.37))
    if case == "poor_quality":
        for row in rows[15:]:
            row["Payload"]["quality"] = "bad"
    paths = (["/results/0/result/deviation_transitions/1/kind"] if case == "recovery" else
             ["/results/0/result/latest_window/slope_per_second", "/results/0/result/latest_window/movement"]
             if case == "pattern" else ["/results/0/result/condition"])
    engine, context, backend, provider, ledger, _ = create(
        rows, [selected_check(method, measurement),
               lambda history: final(selection(history, category, paths, measurement=measurement))],
        profile_version="2",
    )
    result, events = run(engine, context)
    raw = model_output(result)
    expected = next(item["series_key"] for item in context["profiles"]
                    if item["coverage"] == "covered" and item["measurement"] == measurement)
    assert result["schema_version"] == OUTPUT_VERSION
    assert result["assessment"]["category"] == raw["category"] == category
    assert raw["scope_signal_keys"][0].startswith("s")
    assert result["assessment"]["scope_signal_keys"] == [expected]
    assert backend.calls[0][1]["signal_key"] == expected
    assert backend.calls[0][1]["snapshot_id"] == context["snapshot_id"]
    assert backend.calls[0][1]["revision_id"] == context["revision_id"]
    assert "facts" not in raw
    assert all("fact_refs" in item and "fact_ids" not in item
               for item in raw["interpretations"] + raw["alternatives"])
    assert all(set(fact) == {"fact_id", "evidence_id", "path", "value"} for fact in result["assessment"]["facts"])
    assert result["receipts"][0]["output_sha256"] == digest(raw)
    assert result["receipts"][0]["output_sha256"] != digest(result["assessment"])
    assert events[-1][1]["output"] == raw
    assert events[-1][1]["validated_assessment"] == result
    assert [entry["model_reference"] for entry in result["evidence_manifest"]] == ["e1", "e2"]
    validate_assessment_envelope(strict_json(canonical(result)), expected_context=context, expected_agent=engine.agent)
    assert ledger.inspect_workflow(context["review_id"])["api_calls"] == 2
    encoded = canonical(provider.calls).decode()
    for entry in result["evidence_manifest"]:
        for key in ("evidence_id", "source_document_sha256", "document_sha256"):
            assert entry[key] not in encoded
    for item in context["profiles"]:
        assert item["series_key"] not in encoded
    assert context["snapshot_id"] not in encoded and context["revision_id"] not in encoded
    assert "review_id" not in strict_json(provider.calls[0][0]["content"])["context"]["review_scope"]


def test_three_turn_choice_uses_issuance_order_and_complete_bound_context(create):
    engine, context, _, provider, ledger, _ = create(profile_version="2", replies=[
        call("read_watch_evidence", {"offset": 0, "limit": 2}),
        selected_check(call_id="tool-2"), normal_reply,
    ])
    result, _ = run(engine, context)
    assert [entry["kind"] for entry in result["evidence_manifest"]] == [
        "initial", "read_watch_evidence", "run_analytical_check"]
    assert [entry["model_reference"] for entry in result["evidence_manifest"]] == ["e1", "e2", "e3"]
    assert model_output(result)["interpretations"][0]["fact_refs"][0].startswith("e3f")
    assert ledger.inspect_workflow(context["review_id"])["api_calls"] == 3
    assert ledger.inspect_workflow(context["review_id"])["tool_calls"] == 2
    assert all(len(canonical(history)) + len(canonical(OUTPUT_SCHEMA)) <= 65536 for history in provider.calls)


def test_v2_full_context_bound_is_still_enforced_before_paid_call(create):
    engine, context, _, provider, ledger, _ = v2_normal(create, max_history_bytes=4096)
    with pytest.raises(AgentFailure, match="context exceeds"):
        run(engine, context)
    assert provider.calls == []
    assert ledger.inspect_workflow(context["review_id"])["api_calls"] == 0


def test_v2_can_select_twelve_distinct_exact_facts_without_transcribing_values(create):
    def twelve(history):
        entry = tool_entry(history)
        value = selection(history, "no_supported_concern", ["/results/0/result/condition"])
        first = value["interpretations"][0]["fact_refs"][0]
        options = entry["fact_options"] + initial(history)["fact_options"]
        others = [option["fact_ref"] for option in options
                  if option["fact_ref"] != first and (
                      option["signal"] is None or option["signal"]["signal_key"] == value["scope_signal_keys"][0])][:11]
        assert len(others) == 11
        value["interpretations"][0]["fact_refs"].extend(others)
        return final(value)

    engine, context, _, _, _, _ = create(
        profile_version="2", replies=[selected_check(), twelve])
    result, _ = run(engine, context)
    assert len(result["assessment"]["facts"]) == 12
    references = model_output(result)["interpretations"][0]["fact_refs"]
    assert len(references) == 12 and all(len(reference) < 12 for reference in references)
    assert [fact["fact_id"] for fact in result["assessment"]["facts"]] == [f"f{i}" for i in range(1, 13)]
    validate_assessment_envelope(strict_json(canonical(result)), expected_context=context)


def test_server_assigns_fact_ids_from_ordered_union_without_pruning_repeated_citations(create):
    chosen = {}

    def repeated(history):
        value = selection(history, "no_supported_concern", ["/results/0/result/condition"])
        one = value["interpretations"][0]["fact_refs"][0]
        source = initial(history)
        two = next(option["fact_ref"] for option in source["fact_options"] if option["path"] == "/profile_count")
        three = next(option["fact_ref"] for option in source["fact_options"]
                     if option["field"] == "baseline_ready" and option["signal_ref"] == signal(history))
        chosen["references"] = [one, two, three]
        value["interpretations"] = [
            {"code": INTERPRETATIONS["no_supported_concern"], "fact_refs": [one, two, one]},
            {"code": INTERPRETATIONS["no_supported_concern"], "fact_refs": [two]},
        ]
        value["alternatives"][0]["fact_refs"] = [three, one]
        return final(value)

    engine, context, _, _, _, _ = create(profile_version="2", replies=[selected_check(), repeated])
    result, _ = run(engine, context)
    resolved = result["assessment"]
    assert [fact["fact_id"] for fact in resolved["facts"]] == ["f1", "f2", "f3"]
    assert resolved["interpretations"][0]["fact_ids"] == ["f1", "f2", "f1"]
    assert resolved["interpretations"][1]["fact_ids"] == ["f2"]
    assert resolved["alternatives"][0]["fact_ids"] == ["f3", "f1"]
    assert model_output(result)["interpretations"][0]["fact_refs"] == [
        chosen["references"][0], chosen["references"][1], chosen["references"][0],
    ]
    assert "facts" not in model_output(result)
    validate_assessment_envelope(strict_json(canonical(result)), expected_context=context)


def test_thirteen_unique_references_across_claims_fail_instead_of_silently_pruning(create):
    def too_many(history):
        value = selection(history, "no_supported_concern", ["/results/0/result/condition"])
        one = value["interpretations"][0]["fact_refs"][0]
        options = tool_entry(history)["fact_options"] + initial(history)["fact_options"]
        remaining = [option["fact_ref"] for option in options
                     if option["fact_ref"] != one and option["signal_ref"] in (None, signal(history))][:12]
        assert len(remaining) == 12
        value["interpretations"][0]["fact_refs"] = [one] + remaining[:11]
        value["alternatives"][0]["fact_refs"] = remaining[11:]
        return final(value)

    engine, context, _, _, _, _ = create(profile_version="2", replies=[selected_check(), too_many])
    with pytest.raises(ContractError, match="fact_reference_limit"):
        run(engine, context)


@pytest.mark.parametrize("quality", ["missing", "stale"])
def test_v2_historical_recovery_reference_does_not_turn_bad_current_data_into_recovery(create, quality):
    rows = series(values=lambda i: 2.01 if 10 <= i < 15 else 1.37)
    for row in rows[23:]:
        row["Payload"]["quality"] = quality
        if quality == "missing":
            row["Payload"]["value"] = None
    engine, context, _, _, _, _ = create(rows, profile_version="2", replies=[
        selected_check("recovery"),
        lambda history: final(selection(history, "observed_recovery",
                                         ["/results/0/result/deviation_transitions/1/kind"])),
    ])
    with pytest.raises(ContractError, match="missing_quality"):
        run(engine, context)


def test_same_successful_evidence_reuses_alias_without_duplicate_manifest(create):
    def finish(history):
        entry = tool_entry(history, "profile_signals")
        index = next(i for i, item in enumerate(entry["document"]["profiles"])
                     if item["measurement"] == "bearing_temperature")
        return final(selection(history, "insufficient_evidence", [f"/profiles/{index}/baseline_ready"],
                               measurement="bearing_temperature", covered=False, entry=entry))

    engine, context, _, provider, ledger, _ = create(profile_version="2", replies=[
        call("profile_signals", {}, "tool-1"), call("profile_signals", {}, "tool-2"), finish,
    ])
    result, _ = run(engine, context)
    assert [entry["model_reference"] for entry in result["evidence_manifest"]] == ["e1", "e2"]
    assert tool_entry(provider.calls[-1], "profile_signals")["model_reference"] == "e2"
    assert ledger.inspect_workflow(context["review_id"])["tool_calls"] == 2
    validate_assessment_envelope(result, expected_context=context)


def test_short_comparison_pair_maps_exactly_to_server_profiles(create):
    def compare(history):
        return call("run_analytical_check", {
            "method": "signal_comparison", "signal_key": None,
            "left_signal_key": signal(history), "right_signal_key": signal(history, "speed"),
        })

    def finish(history):
        entry = tool_entry(history)
        value = selection(history, "insufficient_evidence", ["/results/0/condition"], entry=entry)
        value["gaps"].append("comparison_unavailable")
        return final(value)

    engine, context, backend, _, _, _ = create(
        series() + series("speed"), [compare, finish], profile_version="2")
    result, _ = run(engine, context)
    keys = {item["measurement"]: item["series_key"] for item in context["profiles"] if item["coverage"] == "covered"}
    assert backend.calls[0][1]["left_signal_key"] == keys["vibration_velocity_rms"]
    assert backend.calls[0][1]["right_signal_key"] == keys["speed"]
    document = result["evidence_manifest"][-1]["document"]
    assert document["results"][0]["left_series_key"] == keys["vibration_velocity_rms"]


@pytest.mark.parametrize("tamper", [
    "unknown_fact", "unknown_alternative", "dangling_fact_id", "declared_facts", "unknown_scope", "duplicate_scope",
    "full_hash_scope", "fact_path_override", "prior_hash", "other_signal_fact", "uncovered_scope",
])
def test_unknown_duplicate_and_out_of_scope_model_selections_are_never_repaired(create, tamper):
    def bad(history):
        value = selection(history, "no_supported_concern", ["/results/0/result/condition"])
        if tamper == "unknown_fact":
            value["interpretations"][0]["fact_refs"][0] = "e7f999"
        elif tamper == "unknown_alternative":
            value["alternatives"][0]["fact_refs"] = ["e7f999"]
        elif tamper == "dangling_fact_id":
            value["interpretations"][0]["fact_ids"] = ["f99"]
        elif tamper == "declared_facts":
            value["facts"] = [{"fact_id": "f1", "fact_ref": value["interpretations"][0]["fact_refs"][0]}]
        elif tamper == "unknown_scope":
            value["scope_signal_keys"] = ["s9999"]
        elif tamper == "duplicate_scope":
            value["scope_signal_keys"] *= 2
        elif tamper == "full_hash_scope":
            value["scope_signal_keys"] = ["a" * 64]
        elif tamper == "fact_path_override":
            value["interpretations"][0]["path"] = "/results/0/result/condition"
        elif tamper == "prior_hash":
            value["interpretations"][0]["fact_refs"][0] = "b" * 64
        elif tamper == "other_signal_fact":
            value["scope_signal_keys"] = [signal(history, "bearing_temperature", covered=False)]
            value["category"] = "insufficient_evidence"
            value["interpretations"][0]["code"] = INTERPRETATIONS["insufficient_evidence"]
            value["gaps"].append("coverage_unavailable")
        else:
            value["scope_signal_keys"].append(signal(history, "bearing_temperature", covered=False))
        return final(value)

    engine, context, _, _, _, _ = create(
        profile_version="2", replies=[selected_check(), bad])
    with pytest.raises((ContractError, ValidationError)):
        run(engine, context)


def test_unknown_short_tool_selector_never_reaches_backend(create):
    engine, context, backend, _, _, _ = create(profile_version="2", replies=[
        call("run_analytical_check", check_arguments("s9999")),
    ])
    with pytest.raises(ContractError, match="signal_reference_unknown"):
        run(engine, context)
    assert backend.calls == []


@pytest.mark.parametrize("tamper", [
    "alias_swap", "duplicate_alias", "initial_not_e1", "manifest_reorder", "document_change",
    "resolved_value", "raw_selection", "raw_receipt", "missing_raw", "scope_replay",
])
def test_envelope_replay_independently_reconstructs_and_rejects_tampering(create, tamper):
    engine, context, _, _, _, _ = v2_normal(create)
    result, _ = run(engine, context)
    changed = deepcopy(result)
    entries = changed["evidence_manifest"]
    if tamper == "alias_swap":
        entries[0]["model_reference"], entries[1]["model_reference"] = "e2", "e1"
    elif tamper == "duplicate_alias":
        entries[1]["model_reference"] = "e1"
    elif tamper == "initial_not_e1":
        entries[0]["model_reference"] = "e3"
    elif tamper == "manifest_reorder":
        entries.reverse()
    elif tamper == "document_change":
        entries[0]["document"]["profile_count"] += 1
    elif tamper == "resolved_value":
        changed["assessment"]["facts"][0]["value"] = "candidate_anomaly"
    elif tamper == "raw_selection":
        changed["model_assessment"]["interpretations"][0]["fact_refs"][0] = "e1f1"
    elif tamper == "raw_receipt":
        changed["receipts"][0]["output_sha256"] = digest(changed["assessment"])
    elif tamper == "missing_raw":
        del changed["model_assessment"]
    else:
        changed["snapshot_id"] = "f" * 64
    with pytest.raises((ContractError, ValidationError)):
        validate_assessment_envelope(changed, expected_context=context, expected_agent=engine.agent)


def test_reference_options_are_stable_after_canonical_roundtrip_and_preserve_list_indices(create):
    engine, context, _, provider, _, _ = v2_normal(create)
    result, _ = run(engine, context)
    initial_entry = result["evidence_manifest"][0]
    profiles = {item["series_key"]: item for item in initial_entry["document"]["profiles"]}
    options = _selection_options(initial_entry, profiles)
    restored = strict_json(canonical(initial_entry))
    assert _selection_options(restored, profiles) == options
    assert [item["fact_ref"] for item in options] == [f"e1f{i + 1}" for i in range(len(options))]
    assert len({item["path"] for item in options}) == len(options)
    catalog = strict_json(provider.calls[0][0]["content"])["context"]["signal_reference_catalog"]
    expected_keys = sorted(profiles)
    for index, item in enumerate(catalog, 1):
        assert item["signal_key"] == f"s{index}"
        assert item["measurement"] == profiles[expected_keys[index - 1]]["measurement"]
    assert _model_evidence(initial_entry, profiles)["fact_options"] == options
    reverse = {key: f"s{index}" for index, key in enumerate(sorted(profiles), 1)}
    for option in options:
        _, _, key = _pointer(initial_entry["document"], option["path"])
        assert option["signal_ref"] == (None if key is None else reverse[key])
        if option["signal"] is not None:
            assert option["signal"]["signal_key"] == option["signal_ref"]
    assert next(item for item in options if item["path"] == "/profile_count")["signal_ref"] is None
    assert _resolve_selection(result["model_assessment"], profiles,
                              {item["evidence_id"]: item for item in result["evidence_manifest"]}) == result["assessment"]


def test_history_has_no_fact_handles_and_cannot_supply_historical_facts(create):
    def invalid_history_fact(history):
        entry = tool_entry(history, "read_finding_history")
        assert entry["model_reference"] == "e2" and entry["fact_options"] == []
        value = selection(history, "insufficient_evidence", ["/profile_count"], entry=initial(history))
        value["interpretations"][0]["fact_refs"][0] = "e2f1"
        return final(value)

    engine, context, _, _, _, _ = create(profile_version="2", replies=[
        call("read_finding_history", {"limit": 1}), invalid_history_fact,
    ])
    with pytest.raises(ContractError, match="fact_reference_unknown"):
        run(engine, context)


def test_prior_assessment_is_context_only_and_current_normal_selection_can_revise_it(create):
    previous = {"assessment": {"category": "supported_change"}, "secret_prior_ref": "e99f1"}

    def conclude(history):
        return final(selection(history, "no_supported_concern", ["/results/0/result/condition"],
                               relation="revised"))

    engine, context, _, provider, _, _ = create(profile_version="2", previous=previous,
                                                replies=[selected_check(), conclude])
    result, _ = run(engine, context)
    assert result["assessment"]["previous_assessment_relation"] == "revised"
    assert "e99f1" not in canonical(provider.calls).decode()
    validate_assessment_envelope(result, expected_context=context)


@pytest.mark.parametrize("version", ["1", "2"])
def test_model_output_selects_only_exact_supported_envelope_version(create, version):
    if version == "1":
        from tests.test_watch_agent_engine import assessment as legacy_assessment
        engine, context, _, _, _, _ = create(
            profile_version="1", replies=[
                # Legacy selectors are the full server identity shown in the v1 document.
                selected_check(),
                lambda history: final(legacy_assessment(history, "no_supported_concern", [signal(history)],
                                                         ["/results/0/result/condition"])),
            ])
    else:
        engine, context, _, _, _, _ = v2_normal(create)
    result, _ = run(engine, context)
    assert model_output(result) == result["assessment" if version == "1" else "model_assessment"]
    wrong = {**result, "schema_version": "watch-agent-assessment-v4"}
    with pytest.raises(ContractError, match="model_output_invalid"):
        model_output(wrong)
    if version == "1":
        assert all("model_reference" not in entry for entry in result["evidence_manifest"])
        with pytest.raises(ContractError, match="model_output_invalid"):
            model_output({**result, "model_assessment": result["assessment"]})


@pytest.mark.parametrize("filename", [
    "r5-first-assessment.json", "r7-first-assessment.json", "r7-second-assessment.json",
])
def test_retained_accepted_live_v1_artifacts_replay_read_only(filename):
    path = Path(__file__).parents[1] / ".build" / "watch-m3" / filename
    if not path.exists():
        pytest.skip("local historical capture is intentionally not committed")
    value = strict_json(path.read_bytes())["response"]["data"]["artifact"]["assessment"]
    before = canonical(value)
    assert value["agent"]["profile_sha256"] == V1_HASH
    validate_assessment_envelope(value)
    assert canonical(value) == before
    assert model_output(value) == value["assessment"]
