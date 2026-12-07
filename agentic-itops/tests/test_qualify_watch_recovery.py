"""Offline operator gate: complete numerical recovery is separate from authority."""
from copy import deepcopy
from datetime import timedelta

import pytest

from agentic_itops.consumer.contracts import ContractError, digest, iso, strict_json, utc
from scripts.qualify_watch_recovery import SCOPE, main, qualify_recovery
from tests.test_watch_compressor_math import PACK, compressor_series
from tests.test_watch_compressor_recovery_gate import retained_backend, reversal_rows


def receipts(normal_points=7):
    backend, pins, _ = retained_backend(reversal_rows(normal_points), 31 + normal_points)
    result = {"profiles": backend.invoke("profile_signals", pins)}
    for name, method in (("recovery", "recovery"), ("deviation", "persistent_deviation"), ("trend", "trend")):
        result[name] = backend.invoke("run_analytical_check", {**pins, "method": method})
    return result


def qualify(values, *, split=False, at=None, expected=None):
    profile = values["profiles"]
    return qualify_recovery(
        profile, pack=PACK, expected_scope=expected or {key: profile[key] for key in SCOPE},
        qualification_time=at or profile["reference_time"],
        **({"deviation_receipt": values["deviation"], "trend_receipt": values["trend"]} if split else
           {"recovery_receipt": values["recovery"]}),
    )


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("count,ready", [(3, False), (5, False), (6, False), (7, True)])
def test_gate_requires_both_current_concern_families(count, ready, split):
    result = qualify(receipts(count), split=split)
    assert result["numerical_recovery_qualified"] is ready
    assert result["qualification_checks_pass"] is ready
    assert result["fresh_at_qualification"] is True
    assert len(result["signals"]) == 4 and len(result["affected_signal_keys"]) == 3
    assert result["concern_families"] == ["persistent_deviation", "robust_trend"]
    assert result["historical_replay"] is True
    assert result["current_admission_authorized"] is False
    assert result["execution_allowed"] is False
    assert result["agent_recovery_established"] is False
    assert result["milestone_acceptance_established"] is False
    if not ready:
        assert "current_trend_concern_unresolved" in result["numerical_failures"]
        assert all(item["deviation_condition"] == "normal" for item in result["signals"])
    else:
        assert not result["numerical_failures"]
        assert sum(item["trend_episode_count"] for item in result["signals"]) > 0


@pytest.mark.parametrize("seconds,fresh", [(-1, False), (0, True), (90, True), (91, False), (3600, False)])
def test_historical_numeric_qualification_is_not_fresh_or_admission_authority(seconds, fresh):
    values = receipts()
    at = utc(values["profiles"]["reference_time"]) + timedelta(seconds=seconds)
    result = qualify(values, at=at, split=True)
    assert result["numerical_recovery_qualified"] is True
    assert result["fresh_at_qualification"] is fresh
    assert result["qualification_checks_pass"] is fresh
    assert result["current_admission_authorized"] is False
    assert result["execution_allowed"] is False


def test_last_sample_age_is_added_to_cutoff_age_not_hidden_by_recent_revision():
    values = receipts()
    values["profiles"]["profiles"][0]["latest_age_seconds"] = 70
    result = qualify(values, at=utc(values["profiles"]["reference_time"]) + timedelta(seconds=30))
    assert result["numerical_recovery_qualified"] is True
    assert result["fresh_at_qualification"] is False
    assert "last_sample_stale_at_qualification" in result["freshness_failures"]


@pytest.mark.parametrize("key", list(SCOPE) + ["replayed_result_sha256"])
def test_any_cross_receipt_binding_difference_fails_closed(key):
    values = receipts()
    values["trend"][key] = "2026-01-01T12:39:00Z" if key in ("baseline_start", "reference_time") else "0" * 64
    with pytest.raises(ContractError):
        qualify(values, split=True)


def test_explicit_expected_revision_and_equivalent_utc_instants():
    values = receipts()
    expected = {key: values["profiles"][key] for key in SCOPE}
    expected["revision_id"] = "0" * 64
    with pytest.raises(ContractError):
        qualify(values, expected=expected)
    values["profiles"]["reference_time"] = values["profiles"]["reference_time"].replace("Z", ".000000Z")
    assert qualify(values)["numerical_recovery_qualified"] is True


def test_deviation_alone_or_model_assessment_is_not_a_numerical_gate():
    values = receipts(3)
    options = dict(pack=PACK, expected_scope={key: values["profiles"][key] for key in SCOPE},
                   qualification_time=values["profiles"]["reference_time"])
    with pytest.raises(ContractError, match="both_concern_families"):
        qualify_recovery(values["profiles"], deviation_receipt=values["deviation"], **options)
    with pytest.raises(ContractError, match="receipt_invalid"):
        qualify_recovery({"schema_version": "watch-agent-assessment-v3", "assessment": {}},
                         recovery_receipt=values["recovery"], **options)


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "foreign_covered", "wrong_unit", "bad_quality", "unready"])
def test_exact_expected_covered_set_and_clean_profiles_required(mutation):
    values = receipts()
    profiles = values["profiles"]["profiles"]
    if mutation == "missing":
        profiles.pop()
    elif mutation == "duplicate":
        profiles.append(deepcopy(profiles[0]))
    elif mutation == "foreign_covered":
        profiles[0]["entity_id"] = "another-compressor"
    elif mutation == "wrong_unit":
        profiles[0]["unit"] = "mm/s"
    elif mutation == "bad_quality":
        profiles[0]["valid_sample_count"] -= 1
        profiles[0]["quality_counts"] = {"source_quality_not_accepted": 1}
    else:
        profiles[0]["baseline_ready"] = False
    if mutation in ("duplicate", "foreign_covered", "wrong_unit"):
        with pytest.raises(ContractError):
            qualify(values)
    else:
        assert qualify(values)["numerical_recovery_qualified"] is False


@pytest.mark.parametrize("mutation", ["active", "duplicate_proof", "unreferenced_proof", "future_recovery", "result_hash"])
def test_episode_state_timing_and_distinct_retained_proof_required(mutation):
    values = receipts()
    receipt = values["recovery"]
    body = next(item["result"] for item in receipt["results"] if item["result"]["trend_episodes"])
    episode = body["trend_episodes"][-1]
    if mutation == "active":
        episode.update(observed_state="active", recovered_at=None)
    elif mutation == "duplicate_proof":
        episode["recovery_evidence_event_ids"] = [episode["recovery_evidence_event_ids"][0]] * 3
    elif mutation == "unreferenced_proof":
        episode["recovery_evidence_event_ids"] = ["not-retained-a", "not-retained-b", "not-retained-c"]
    elif mutation == "future_recovery":
        episode["recovered_at"] = iso(utc(receipt["reference_time"]) + timedelta(seconds=1))
    if mutation != "result_hash":
        receipt["result_sha256"] = digest(receipt["results"])
    else:
        receipt["result_sha256"] = "0" * 64
    if mutation in ("future_recovery", "result_hash"):
        with pytest.raises(ContractError):
            qualify(values)
    else:
        assert qualify(values)["numerical_recovery_qualified"] is False


def test_never_affected_normal_signals_are_not_evidence_of_a_recovery():
    rows = [row for signal in PACK.signals for row in compressor_series(signal.measurement)]
    backend, pins, _ = retained_backend(rows, 24)
    values = {"profiles": backend.invoke("profile_signals", pins),
              "recovery": backend.invoke("run_analytical_check", {**pins, "method": "recovery"})}
    result = qualify(values)
    assert result["numerical_failures"] == ["no_observed_recovery_episodes"]
    assert result["numerical_recovery_qualified"] is False


def test_freshness_cannot_be_disabled_or_extended_beyond_pack_guard():
    values = receipts()
    options = dict(pack=PACK, expected_scope={key: values["profiles"][key] for key in SCOPE},
                   qualification_time=values["profiles"]["reference_time"], recovery_receipt=values["recovery"])
    for maximum in (0, 91, 600, True):
        with pytest.raises(ContractError, match="freshness_bound_invalid"):
            qualify_recovery(values["profiles"], maximum_age_seconds=maximum, **options)


def test_conflicting_cross_receipt_source_hash_is_rejected():
    values = receipts()
    shared = {item["event_id"] for item in values["deviation"]["evidence_refs"]}
    reference = next(item for item in values["trend"]["evidence_refs"] if item["event_id"] in shared)
    reference["source_sha256"] = "0" * 64
    with pytest.raises(ContractError, match="evidence_refs_conflict"):
        qualify(values, split=True)


def test_capture_wrappers_and_file_free_cli_are_explicitly_non_executable(monkeypatch, capsys):
    values = receipts()
    captures = {
        name: {"requested_watch_id": values["profiles"]["watch_id"], "response": {
            "operation": "profile_signals" if name == "profiles" else "run_analytical_check", "data": value,
        }} for name, value in values.items()
    }
    monkeypatch.setattr("scripts.qualify_watch_recovery._read", lambda path: (captures[path.name], digest(captures[path.name])))
    args = ["--profiles", "profiles", "--deviation", "deviation", "--trend", "trend",
            "--pack-id", PACK.pack_id, "--pack-version", PACK.version,
            "--qualification-time", values["profiles"]["reference_time"]]
    for key in SCOPE:
        args += ["--" + key.replace("_", "-"), values["profiles"][key]]
    assert main(args) == 0
    output = strict_json(capsys.readouterr().out)
    assert output["numerical_recovery_qualified"] and output["qualification_checks_pass"]
    assert output["execution_allowed"] is False and output["current_admission_authorized"] is False
    args[args.index("--qualification-time") + 1] = iso(utc(values["profiles"]["reference_time"]) + timedelta(hours=1))
    assert main(args) == 2
    output = strict_json(capsys.readouterr().out)
    assert output["numerical_recovery_qualified"] and not output["qualification_checks_pass"]
    assert not output["agent_recovery_established"]
    values["trend"]["replay_verified"] = False
    assert main(args) == 1
    assert strict_json(capsys.readouterr().err)["execution_allowed"] is False


def test_combined_cli_distinguishes_invalid_600_second_bound_from_unqualified_active_receipt(monkeypatch, capsys):
    values = receipts(3)
    captures = {
        name: {"requested_watch_id": values["profiles"]["watch_id"], "response": {
            "operation": "profile_signals" if name == "profiles" else "run_analytical_check", "data": value,
        }} for name, value in values.items()
    }
    monkeypatch.setattr("scripts.qualify_watch_recovery._read",
                        lambda path: (captures[path.name], digest(captures[path.name])))
    args = ["--profiles", "profiles", "--recovery", "recovery",
            "--pack-id", PACK.pack_id, "--pack-version", PACK.version,
            "--qualification-time", values["profiles"]["reference_time"], "--maximum-age-seconds", "600"]
    for key in SCOPE:
        args += ["--" + key.replace("_", "-"), values["profiles"][key]]
    assert main(args) == 1
    error = strict_json(capsys.readouterr().err)
    assert error["error_code"] == "recovery_gate_freshness_bound_invalid"
    assert error["execution_allowed"] is False
    args[args.index("--maximum-age-seconds") + 1] = "90"
    assert main(args) == 2
    result = strict_json(capsys.readouterr().out)
    assert result["fresh_at_qualification"] is True
    assert result["numerical_recovery_qualified"] is False
    assert "current_trend_concern_unresolved" in result["numerical_failures"]


def approved_agent_policy(values):
    from agentic_itops.watch_agent.contracts import COMPRESSOR_PROFILE_NAME, profile_identity
    return {
        "agent_name": COMPRESSOR_PROFILE_NAME, "agent_version": "1",
        "profile_sha256": profile_identity("1", profile_name=COMPRESSOR_PROFILE_NAME)["sha256"],
        "approved_pack_sha256": PACK.sha256, "contract_sha256": digest("frozen-agent-contract"),
        "activated_at": values["profiles"]["baseline_start"], "freshness_seconds": 600,
    }


@pytest.mark.parametrize("age,fresh", [(120, True), (480, True), (600, True), (601, False)])
def test_hash_pinned_agent_policy_separates_wall_age_from_sample_age(age, fresh):
    values = receipts()
    configuration = approved_agent_policy(values)
    result = qualify_recovery(
        values["profiles"], recovery_receipt=values["recovery"], pack=PACK,
        expected_scope={key: values["profiles"][key] for key in SCOPE},
        qualification_time=utc(values["profiles"]["reference_time"]) + timedelta(seconds=age),
        agent_configuration=configuration, expected_agent_configuration_sha256=digest(configuration),
        maximum_age_seconds=600,
    )
    assert result["numerical_recovery_qualified"] is True
    assert result["fresh_at_qualification"] is fresh
    assert result["maximum_age_seconds"] == 600
    assert result["sample_age_limit_at_reference_seconds"] == 90
    assert result["current_admission_authorized"] is False
    assert result["execution_allowed"] is False


@pytest.mark.parametrize("mutation", ["hash", "pack", "profile", "name", "oversized", "watch"])
def test_agent_policy_requires_exact_hash_and_named_scope_binding(mutation):
    values = receipts()
    policy = approved_agent_policy(values)
    config = {"watch_id": values["profiles"]["watch_id"], "source_watch_id": "midstream-observations-v1",
              "agent_configuration": policy}
    if mutation == "pack":
        policy["approved_pack_sha256"] = "0" * 64
    elif mutation == "profile":
        policy["profile_sha256"] = "0" * 64
    elif mutation == "name":
        policy["agent_name"] = "midstream-watch"
    elif mutation == "oversized":
        policy["freshness_seconds"] = 900
    elif mutation == "watch":
        config["watch_id"] = "another-watch"
    with pytest.raises(ContractError):
        qualify_recovery(
            values["profiles"], recovery_receipt=values["recovery"], pack=PACK,
            expected_scope={key: values["profiles"][key] for key in SCOPE},
            qualification_time=values["profiles"]["reference_time"], agent_configuration=config,
            expected_agent_configuration_sha256="0" * 64 if mutation == "hash" else digest(config),
        )


def test_policy_600_does_not_relax_pack_sample_age_at_reference():
    values = receipts()
    policy = approved_agent_policy(values)
    values["profiles"]["profiles"][0]["latest_age_seconds"] = 91
    result = qualify_recovery(
        values["profiles"], recovery_receipt=values["recovery"], pack=PACK,
        expected_scope={key: values["profiles"][key] for key in SCOPE},
        qualification_time=utc(values["profiles"]["reference_time"]) + timedelta(seconds=120),
        agent_configuration=policy, expected_agent_configuration_sha256=digest(policy),
    )
    assert result["maximum_age_seconds"] == 600
    assert result["numerical_recovery_qualified"] is False
    assert "source_not_fresh_at_retained_cutoff" in result["numerical_failures"]
