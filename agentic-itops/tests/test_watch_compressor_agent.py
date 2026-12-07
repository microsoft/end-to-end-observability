"""Named compressor profile, real pure numerics, scripted provider and immutable replay."""
from copy import deepcopy

import pytest
from jsonschema import ValidationError

from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json
from agentic_itops.watch_agent.binding import previous_assessment_summary
from agentic_itops.watch_agent.contracts import (
    COMPRESSOR_PROFILE_NAME as NAME, profile_contract, profile_definition, profile_identity,
    profile_version_for_sha256, runtime_agent,
)
from agentic_itops.watch_agent.diagnostics import validate_selection_diagnostic
from agentic_itops.watch_agent.engine import WatchAgentEngine, validate_assessment_envelope
from agentic_itops.watch_agent.registration import (
    MODEL_DEPLOYMENT, bind_watch_registration, prepare_watch_registration,
    registered_runtime_agent, verify_remote_watch_profile,
)
from agentic_itops.registration import RegistrationJournal, register_portfolio
from tests.test_watch_agent_engine import create, final, initial, run
from tests.test_watch_agent_registration import ENDPOINT, Service
from tests.test_watch_agent_v2 import selected_check
from tests.test_watch_agent_v3 import selection
from tests.test_watch_compressor_math import PACK, VIBRATION, WATCH, analyze, mixed_rows


@pytest.fixture
def compressor_engine(create):
    def build(rows=None, replies=(), *, previous=None):
        rows = mixed_rows() if rows is None else rows
        unused, context, backend, provider, ledger, clock = create(rows, replies, profile_version="3")
        numerical = analyze(rows)
        context.update(watch_id=WATCH, revision_id=numerical["revision_id"], pack_sha256=PACK.sha256,
                       profiles=numerical["profiles"], findings=numerical["findings"],
                       evidence_sha256=numerical["evidence_sha256"], previous_assessment=previous)
        backend.result = numerical
        agent = runtime_agent("37", {"registration_sha256": digest("offline-compressor-registration")},
                              profile_version="1", profile_name=NAME)
        engine = WatchAgentEngine(backend, agent, provider, ledger)
        return engine, context, backend, provider, ledger, clock
    return build


def answer(history, category="no_supported_concern", paths=None, **kwargs):
    return final(selection(history, category, paths, measurement=VIBRATION, **kwargs))


def test_named_compiler_preserves_frozen_pump_hashes_and_removes_speed_alternative():
    hashes = (
        "ea89357ab41089c47297593958489fea1d94e075582c30de828175badb718cfb",
        "81cc152355bd87994eb52dfb9481f0a23ecff1c323bd5a1e2f06855a5254f1fc",
        "578eb9c948cc9b8669d98a6f866259b372f00aa69b597d943bfb1fbc56a9ed84",
    )
    assert [profile_identity(version)["sha256"] for version in ("1", "2", "3")] == list(hashes)
    assert digest(profile_definition(MODEL_DEPLOYMENT, profile_version="3")) == (
        "e1cc4c5429e847b8e2e1d6d1d016fca7ab3544a5c6355ade4e23c186e67f6864")
    profile = profile_contract("1", profile_name=NAME)
    assert profile["output_version"] == "watch-agent-assessment-v3"
    assert PACK.sha256 in profile["instructions"]
    assert "co_observed_speed_change" not in canonical(profile).decode()
    assert profile["functions"] == profile_contract("3")["functions"]
    sha = profile_identity("1", profile_name=NAME)["sha256"]
    assert profile_version_for_sha256(sha, profile_name=NAME) == "1"
    with pytest.raises(ContractError):
        profile_version_for_sha256(sha)
    with pytest.raises(ContractError):
        profile_contract("3", profile_name=NAME)


@pytest.mark.parametrize("case,method,category", [
    ("normal", "persistent_deviation", "no_supported_concern"),
    ("change", "persistent_deviation", "supported_change"),
    ("recovery", "recovery", "observed_recovery"),
    ("quality", "persistent_deviation", "insufficient_evidence"),
    ("developing", "trend", "developing_pattern"),
])
def test_compressor_numerical_reasoning_and_independent_replay(compressor_engine, case, method, category):
    values = (lambda i: 0.43 + max(0, i - 9) * 0.001) if case == "developing" else (
        lambda i: 3.7 if (case == "change" and i >= 10 or case == "recovery" and 10 <= i < 15) else 0.43)
    rows = mixed_rows(values=values)
    if case == "quality":
        for row in rows:
            if row["Payload"]["measurement"] == VIBRATION:
                row["Payload"]["quality"] = "bad"
    paths = (["/results/0/result/deviation_transitions/1/kind"] if case == "recovery" else
             ["/results/0/result/latest_window/slope_per_second", "/results/0/result/latest_window/movement"]
             if case == "developing" else ["/results/0/result/condition"])
    engine, context, _, provider, ledger, _ = compressor_engine(rows, [
        selected_check(method, VIBRATION), lambda history: answer(history, category, paths)])
    result, events = run(engine, context)
    assert result["assessment"]["category"] == category
    assert result["agent"]["name"] == NAME and result["agent"]["version"] == "37"
    assert result["agent"]["profile_sha256"] == profile_identity("1", profile_name=NAME)["sha256"]
    assert len(context["profiles"]) == 8
    assert len(result["evidence_manifest"][0]["document"]["profiles"]) == 4
    original = {"profiles": context["profiles"], "findings": context["findings"],
                "profile_count": len(context["profiles"]), "finding_count": len(context["findings"])}
    assert result["evidence_manifest"][0]["source_document_sha256"] == digest(original)
    assert all(item["measurement"].startswith("compressor_")
               for item in initial(provider.calls[0])["document"]["profiles"])
    validate_assessment_envelope(strict_json(canonical(result)))
    validate_assessment_envelope(result, expected_context=context, expected_agent=engine.agent)
    diagnostic = next(value for kind, value in events if kind == "proposal_observed")
    validate_selection_diagnostic(diagnostic, expected_context=context)
    assert diagnostic["agent"] == NAME and diagnostic["profile_sha256"] == result["agent"]["profile_sha256"]
    assert ledger.inspect_workflow(context["review_id"])["api_calls"] == 2


@pytest.mark.parametrize("mutation", [
    lambda context: context.update(watch_id="midstream-observations-v1"),
    lambda context: context.update(pack_sha256="0" * 64),
])
def test_cross_pack_or_watch_context_is_rejected_before_provider(compressor_engine, mutation):
    engine, context, _, provider, _, _ = compressor_engine()
    mutation(context)
    with pytest.raises(ContractError, match="profile_pack_binding_differs"):
        run(engine, context)
    assert provider.calls == []


def test_cross_pack_tool_result_is_not_grounding(compressor_engine):
    engine, context, backend, provider, _, _ = compressor_engine(
        replies=[selected_check("persistent_deviation", VIBRATION), answer])
    backend.mutate = lambda value: {**value, "pack_sha256": "0" * 64}
    with pytest.raises(ContractError, match="tool_scope_differs"):
        run(engine, context)
    assert len(provider.calls) == 1


def test_unknown_own_asset_signal_remains_explicitly_uncovered_in_reasoning(compressor_engine):
    from tests.test_watch_compressor_math import compressor_series
    rows = mixed_rows()
    unknown = compressor_series()
    for row in unknown:
        row["EventId"] = digest(["unknown-signal", row["EventId"]])
        row["Payload"]["measurement"] = "unapproved_compressor_channel"
        row["Context"]["measurement"]["measurement"] = "unapproved_compressor_channel"
    engine, context, _, provider, _, _ = compressor_engine(
        rows + unknown, [selected_check("persistent_deviation", VIBRATION), answer])
    result, _ = run(engine, context)
    inventory = initial(provider.calls[0])["document"]["profiles"]
    assert len(inventory) == 5
    assert any(item["measurement"] == "unapproved_compressor_channel" and item["coverage"] == "uncovered"
               for item in inventory)
    validate_assessment_envelope(result, expected_context=context)


@pytest.mark.parametrize("bad", ["speed", "unsupported_alternative", "wrong_scope", "false_recovery"])
def test_no_speed_or_weakened_semantic_validation(compressor_engine, bad):
    def propose(history):
        value = selection(history, measurement=VIBRATION)
        if bad == "speed":
            value["alternatives"][0]["code"] = "co_observed_speed_change"
        elif bad == "unsupported_alternative":
            value["alternatives"][0].update(code="reference_change", status="supported")
        elif bad == "wrong_scope":
            value["scope_signal_keys"] = ["s999"]
        else:
            value["category"] = "observed_recovery"
        return final(value)
    engine, context, _, _, _, _ = compressor_engine(
        replies=[selected_check("persistent_deviation", VIBRATION), propose])
    with pytest.raises((ContractError, ValidationError)):
        run(engine, context)


def test_prior_summary_has_exact_pack_profile_binding_in_execution_and_replay(compressor_engine):
    def build(previous=None):
        return compressor_engine(replies=[
            selected_check("persistent_deviation", VIBRATION),
            lambda history: answer(history, relation="consistent" if previous else "none"),
        ], previous=previous)
    engine, context, *_ = build()
    first, _ = run(engine, context)
    pins = {
        "expected_watch_id": context["watch_id"], "expected_run_id": context["run_id"],
        "expected_pack_sha256": context["pack_sha256"],
        "expected_profile_sha256": first["agent"]["profile_sha256"], "reference_time": context["reference_time"],
    }
    prior = previous_assessment_summary(first, **pins)
    with pytest.raises(ContractError, match="previous_scope_invalid"):
        previous_assessment_summary(first)
    for key in pins:
        wrong_pins = {**pins, key: "2026-01-01T12:23:00Z" if key == "reference_time" else "wrong"}
        with pytest.raises(ContractError, match="previous_scope_invalid"):
            previous_assessment_summary(first, **wrong_pins)
    assert set(prior) == {"watch_id", "run_id", "review_id", "revision_id", "assessment",
                          "assessment_sha256", "pack_sha256", "profile_sha256"}
    next_engine, next_context, *_ = build(prior)
    second, _ = run(next_engine, next_context)
    validate_assessment_envelope(second)
    validate_assessment_envelope(second, expected_context=next_context)
    for key in ("watch_id", "run_id", "pack_sha256", "profile_sha256"):
        wrong = deepcopy(prior)
        wrong[key] = "0" * 64
        engine, context, _, provider, *_ = build(wrong)
        with pytest.raises(ContractError, match="previous_scope_invalid"):
            run(engine, context)
        assert provider.calls == []
        changed = deepcopy(second)
        changed["previous_assessment"][key] = "0" * 64
        with pytest.raises(ContractError, match="previous_invalid"):
            validate_assessment_envelope(changed)
    missing = {key: value for key, value in prior.items() if key != "pack_sha256"}
    engine, context, *_ = build(missing)
    with pytest.raises(ContractError, match="previous_scope_invalid"):
        run(engine, context)


def test_registration_binds_explicit_name_profile_and_unrelated_remote_version(tmp_path):
    identity = profile_identity("1", profile_name=NAME)
    definition = profile_definition(MODEL_DEPLOYMENT, profile_version="1", profile_name=NAME)
    plan = prepare_watch_registration(ENDPOINT, definition, identity["sha256"], profile_name=NAME)
    service = Service()
    service.created = 36
    journal = RegistrationJournal(tmp_path / "compressor-registration.sqlite", plan)
    try:
        receipt = register_portfolio(plan, journal, service, approved_sha256=plan.sha256)
    finally:
        journal.close()
    reference = bind_watch_registration(plan, plan.document, receipt)
    assert reference.name == NAME and reference.version == "37"
    agent, bound = registered_runtime_agent(ENDPOINT, plan.document, receipt)
    assert agent.reference == reference
    assert agent.definition["provenance"]["profile_sha256"] == identity["sha256"]
    verify_remote_watch_profile(service, bound, reference)
    changed = deepcopy(plan.document)
    changed["agents"][0]["name"] = "midstream-watch"
    with pytest.raises(ContractError):
        registered_runtime_agent(ENDPOINT, changed, receipt)
    with pytest.raises(ContractError):
        prepare_watch_registration(ENDPOINT, definition, "0" * 64, profile_name=NAME)
