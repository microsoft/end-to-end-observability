"""Offline recovery qualification from retained numerical receipts, never admission.

Supply either profiles + recovery, or profiles + deviation + trend. The explicit
qualification time makes historical evaluation reproducible; it is not a trusted
live clock. Exit 0 means numerical and freshness checks passed at that supplied
instant, 2 means they did not, and 1 means invalid inputs. No outcome authorizes
execution, replaces an agent assessment, or establishes milestone acceptance.
"""
import argparse
from hashlib import sha256
import math
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentic_itops.consumer.contracts import ContractError, canonical, digest, iso, strict_json, utc
from agentic_itops.watch_analysis import CompressorPack, resolve_pack, validate_watch_pack
from agentic_itops.watch_analysis.analytics import SAFETY
from agentic_itops.watch_agent.binding import validate_profile_binding

SCOPE = ("watch_id", "run_id", "pack_sha256", "snapshot_id", "revision_id",
         "baseline_start", "reference_time", "evidence_sha256")
HASH_FIELDS = ("pack_sha256", "snapshot_id", "revision_id", "evidence_sha256", "replayed_result_sha256")
MAX_BYTES = 4_000_000


def _hash(value):
    return type(value) is str and re.fullmatch("[a-f0-9]{64}", value) is not None


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _list(value, code):
    if type(value) is not list or len(value) > 2000:
        raise ContractError(code)
    return value


def _receipt(value, operation, method=None):
    if type(value) is not dict or len(canonical(value)) > MAX_BYTES:
        raise ContractError("recovery_gate_receipt_invalid")
    response = value.get("response", value)
    if type(response) is not dict:
        raise ContractError("recovery_gate_receipt_invalid")
    if "data" in response:
        if response.get("operation") != operation:
            raise ContractError("recovery_gate_receipt_operation_differs")
        data = response["data"]
    else:
        data = response
    if (type(data) is not dict or not set(SCOPE) <= data.keys()
            or data.get("schema_version") != "watch-analytical-tool-result-v1"
            or data.get("replay_verified") is not True
            or any(type(data.get(key)) is not type(expected) or data[key] != expected
                   for key, expected in SAFETY.items())
            or any(not _hash(data.get(key)) for key in HASH_FIELDS)
            or method is not None and data.get("method") != method):
        raise ContractError("recovery_gate_receipt_invalid")
    if (value.get("requested_watch_id", data["watch_id"]) != data["watch_id"]
            or response.get("watch_id", data["watch_id"]) != data["watch_id"]):
        raise ContractError("recovery_gate_receipt_binding_differs")
    if method is not None:
        _list(data.get("results"), "recovery_gate_results_invalid")
        selection = {key: data[key] for key in ("snapshot_id", "revision_id")}
        selection["method"] = method
        if data.get("result_sha256") != digest(data["results"]) or data.get("selection_sha256") != digest(selection):
            raise ContractError("recovery_gate_result_hash_differs")
    return data


def _scope_matches(data, expected):
    for key in SCOPE:
        if key not in data:
            return False
        if key in ("baseline_start", "reference_time"):
            if utc(data[key]) != utc(expected[key]):
                return False
        elif data[key] != expected[key]:
            return False
    return True


def _indexed(items, pack, *, profiles, failures):
    expected = {signal.measurement: signal.unit for signal in pack.signals}
    covered, seen = {}, set()
    for item in _list(items, "recovery_gate_signals_invalid"):
        if type(item) is not dict or not _hash(item.get("series_key")) or item["series_key"] in seen:
            raise ContractError("recovery_gate_signal_identity_invalid")
        seen.add(item["series_key"])
        own = item.get("entity_id") == pack.entity_id and item.get("location_id") == pack.location_id
        if item.get("coverage") != "covered":
            if own:
                failures.add("expected_asset_has_uncovered_signal")
            continue
        measurement = item.get("measurement")
        if (not own or measurement not in expected or item.get("unit") != expected[measurement]
                or measurement in covered):
            raise ContractError("recovery_gate_covered_signal_set_differs")
        if profiles and (item.get("profile") != pack.profile or item.get("tag_id") is not None
                         or item.get("phase") is not None):
            raise ContractError("recovery_gate_covered_signal_set_differs")
        covered[measurement] = item
    if set(covered) != set(expected):
        failures.add("expected_covered_signal_missing")
    return covered


def _references(receipt):
    references, keys = {}, {}
    for item in _list(receipt.get("evidence_refs"), "recovery_gate_evidence_refs_invalid"):
        if (type(item) is not dict or not _hash(item.get("event_key")) or not _hash(item.get("source_sha256"))
                or type(item.get("event_id")) is not str or not 0 < len(item["event_id"]) <= 256):
            raise ContractError("recovery_gate_evidence_refs_invalid")
        event_id = item["event_id"]
        if event_id in references and references[event_id] != item:
            raise ContractError("recovery_gate_evidence_refs_conflict")
        if item["event_key"] in keys and keys[item["event_key"]] != item:
            raise ContractError("recovery_gate_evidence_refs_conflict")
        references[event_id] = item
        keys[item["event_key"]] = item
    return references


def _proof(ids, references):
    return (type(ids) is list and len(ids) <= 2000 and all(type(item) is str for item in ids)
            and len(set(ids)) >= 3 and set(ids) <= set(references))


def _body(item):
    if type(item.get("result")) is not dict:
        raise ContractError("recovery_gate_result_invalid")
    return item["result"]


def _agent_policy(configuration, expected_sha256, scope, pack):
    if (type(configuration) is not dict or len(canonical(configuration)) > 65536
            or not _hash(expected_sha256) or digest(configuration) != expected_sha256):
        raise ContractError("recovery_gate_agent_configuration_hash_differs")
    if "agent_configuration" in configuration:
        if (configuration.get("watch_id") != scope["watch_id"]
                or type(configuration.get("source_watch_id")) is not str):
            raise ContractError("recovery_gate_agent_policy_scope_differs")
        validate_watch_pack(watch_id=scope["watch_id"], source_watch_id=configuration["source_watch_id"], pack=pack)
        policy = configuration["agent_configuration"]
    else:
        policy = configuration
    if (type(policy) is not dict or type(policy.get("freshness_seconds")) is not int
            or not 60 <= policy["freshness_seconds"] <= 600
            or policy.get("approved_pack_sha256") != pack.sha256
            or not _hash(policy.get("contract_sha256"))
            or type(policy.get("agent_version")) is not str
            or not re.fullmatch("[1-9][0-9]{0,127}", policy["agent_version"])):
        raise ContractError("recovery_gate_agent_policy_invalid")
    validate_profile_binding(profile_name=policy.get("agent_name"), profile_sha256=policy.get("profile_sha256"),
                             watch_id=scope["watch_id"], pack_sha256=policy["approved_pack_sha256"])
    if utc(scope["reference_time"]) < utc(policy.get("activated_at")):
        raise ContractError("recovery_gate_reference_precedes_agent_activation")
    return policy


def _episodes(episodes, transitions, references, start, cutoff, *, trend, failures):
    seen = set()
    for episode in _list(episodes, "recovery_gate_episodes_invalid"):
        if type(episode) is not dict or not _hash(episode.get("episode_id")) or episode["episode_id"] in seen:
            raise ContractError("recovery_gate_episode_identity_invalid")
        seen.add(episode["episode_id"])
        if episode.get("observed_state") != "recovery_observed" or not episode.get("recovered_at"):
            failures.add("current_episode_not_recovered")
            continue
        onset, confirmed, recovered = (utc(episode.get(key)) for key in ("onset_at", "confirmed_at", "recovered_at"))
        if not start <= onset <= confirmed <= recovered <= cutoff:
            raise ContractError("recovery_gate_episode_time_invalid")
        if trend:
            proved = _proof(episode.get("recovery_evidence_event_ids"), references)
        else:
            proved = any(
                event.get("kind") == "recovery_observed" and event.get("episode_id") == episode["episode_id"]
                and utc(event.get("at")) == recovered and _proof(event.get("evidence_event_ids"), references)
                for event in transitions
            )
        if not proved:
            failures.add("episode_recovery_evidence_missing")


def qualify_recovery(profile_receipt, *, pack, expected_scope, qualification_time,
                     recovery_receipt=None, deviation_receipt=None, trend_receipt=None,
                     maximum_age_seconds=None, agent_configuration=None,
                     expected_agent_configuration_sha256=None):
    """Deterministic, model-free numerical gate; input receipts are not authenticated here."""
    approved = resolve_pack(pack.pack_id, pack.version, pack.sha256)
    if type(pack) is not type(approved) or pack != approved:
        raise ContractError("recovery_gate_pack_not_approved")
    if type(expected_scope) is not dict or set(expected_scope) != set(SCOPE):
        raise ContractError("recovery_gate_expected_scope_invalid")
    validate_watch_pack(
        watch_id=expected_scope["watch_id"],
        source_watch_id="midstream-observations-v1" if type(pack) is CompressorPack else expected_scope["watch_id"],
        pack=pack)
    if (expected_scope["pack_sha256"] != pack.sha256
            or any(not _hash(expected_scope[key]) for key in HASH_FIELDS if key in expected_scope)
            or type(expected_scope["run_id"]) is not str or not 0 < len(expected_scope["run_id"]) <= 256):
        raise ContractError("recovery_gate_expected_scope_invalid")
    start, cutoff, at = utc(expected_scope["baseline_start"]), utc(expected_scope["reference_time"]), utc(qualification_time)
    if not 0 < (cutoff - start).total_seconds() <= 7200:
        raise ContractError("recovery_gate_window_invalid")
    age_limit = min(pack.policy(signal).maximum_gap_seconds for signal in pack.signals)
    policy = None
    if agent_configuration is not None or expected_agent_configuration_sha256 is not None:
        policy = _agent_policy(agent_configuration, expected_agent_configuration_sha256, expected_scope, pack)
    wall_clock_limit = policy["freshness_seconds"] if policy is not None else age_limit
    maximum_age_seconds = wall_clock_limit if maximum_age_seconds is None else maximum_age_seconds
    if type(maximum_age_seconds) is not int or not 1 <= maximum_age_seconds <= wall_clock_limit:
        raise ContractError("recovery_gate_freshness_bound_invalid")
    combined = recovery_receipt is not None
    if (combined and (deviation_receipt is not None or trend_receipt is not None)
            or not combined and (deviation_receipt is None or trend_receipt is None)):
        raise ContractError("recovery_gate_both_concern_families_required")
    originals = {"profiles": profile_receipt}
    receipts = {"profiles": _receipt(profile_receipt, "profile_signals")}
    if combined:
        originals["recovery"] = recovery_receipt
        receipts["recovery"] = _receipt(recovery_receipt, "run_analytical_check", "recovery")
    else:
        originals.update(deviation=deviation_receipt, trend=trend_receipt)
        receipts.update(deviation=_receipt(deviation_receipt, "run_analytical_check", "persistent_deviation"),
                        trend=_receipt(trend_receipt, "run_analytical_check", "trend"))
    profile = receipts["profiles"]
    for data in receipts.values():
        if (not _scope_matches(data, expected_scope)
                or data["replayed_result_sha256"] != profile["replayed_result_sha256"]
                or data.get("pack_id") != pack.pack_id or data.get("pack_version") != pack.version):
            raise ContractError("recovery_gate_receipt_binding_differs")
    failures, freshness = set(), set()
    cutoff_age = (at - cutoff).total_seconds()
    if cutoff_age < 0:
        freshness.add("qualification_precedes_retained_cutoff")
    elif cutoff_age > maximum_age_seconds:
        freshness.add("retained_cutoff_stale_at_qualification")
    profiles = _indexed(profile.get("profiles"), pack, profiles=True, failures=failures)
    for item in profiles.values():
        count, valid, latest = item.get("sample_count"), item.get("valid_sample_count"), item.get("latest_age_seconds")
        if (item.get("baseline_ready") is not True or item.get("readiness") != "ready"
                or type(count) is not int or not 10 <= count <= pack.maximum_rows
                or type(valid) is not int or count != valid or item.get("quality_counts") != {}
                or type(item.get("gap_count")) is not int or item["gap_count"] != 0
                or type(item.get("missing_samples_estimate")) is not int or item["missing_samples_estimate"] != 0):
            failures.add("profile_not_ready_clean_and_complete")
        if not _number(latest) or not 0 <= latest <= age_limit:
            failures.add("source_not_fresh_at_retained_cutoff")
        elif cutoff_age >= 0 and latest + cutoff_age > maximum_age_seconds:
            freshness.add("last_sample_stale_at_qualification")
    groups = {name: _indexed(data["results"], pack, profiles=False, failures=failures)
              for name, data in receipts.items() if name != "profiles"}
    references = {name: _references(data) for name, data in receipts.items() if name != "profiles"}
    shared_references = {}
    for group in references.values():
        for event_id, reference in group.items():
            if event_id in shared_references and shared_references[event_id] != reference:
                raise ContractError("recovery_gate_evidence_refs_conflict")
            shared_references[event_id] = reference
    signal_results, affected = [], []
    for measurement, item in sorted(profiles.items()):
        if any(measurement not in group for group in groups.values()):
            continue
        if any(group[measurement]["series_key"] != item["series_key"] for group in groups.values()):
            raise ContractError("recovery_gate_signal_binding_differs")
        if combined:
            body = _body(groups["recovery"][measurement])
            deviation_condition, trend_condition = body.get("deviation_condition"), body.get("trend_condition")
            deviations, trends = body.get("deviation_episodes"), body.get("trend_episodes")
            transitions = body.get("deviation_transitions")
            deviation_refs = trend_refs = references["recovery"]
        else:
            deviation, trend = _body(groups["deviation"][measurement]), _body(groups["trend"][measurement])
            deviation_condition, trend_condition = deviation.get("condition"), trend.get("condition")
            deviations, trends = deviation.get("episodes"), trend.get("episodes")
            transitions = deviation.get("transitions")
            deviation_refs, trend_refs = references["deviation"], references["trend"]
        if deviation_condition != "normal":
            failures.add("current_deviation_concern_unresolved")
        if trend_condition != "no_material_trend":
            failures.add("current_trend_concern_unresolved")
        transitions = _list(transitions, "recovery_gate_transitions_invalid")
        if any(type(event) is not dict for event in transitions):
            raise ContractError("recovery_gate_transitions_invalid")
        _episodes(deviations, transitions, deviation_refs, start, cutoff, trend=False, failures=failures)
        _episodes(trends, [], trend_refs, start, cutoff, trend=True, failures=failures)
        if deviations or trends:
            affected.append(item["series_key"])
        signal_results.append({
            "series_key": item["series_key"], "measurement": measurement, "unit": item["unit"],
            "deviation_condition": deviation_condition, "trend_condition": trend_condition,
            "deviation_episode_count": len(deviations), "trend_episode_count": len(trends),
        })
    if not affected:
        failures.add("no_observed_recovery_episodes")
    return {
        "schema_version": "watch-recovery-qualification-v1", "scope": dict(expected_scope),
        "qualification_time": iso(at), "qualification_time_basis": "explicit_operator_supplied_instant_not_live_clock",
        "maximum_age_seconds": maximum_age_seconds, "cutoff_age_seconds": cutoff_age,
        "sample_age_limit_at_reference_seconds": age_limit,
        "wall_clock_freshness_policy": "hash_pinned_agent_configuration" if policy is not None else "conservative_default",
        "agent_configuration_sha256": expected_agent_configuration_sha256,
        "agent_policy_sha256": digest(policy) if policy is not None else None,
        "numerical_recovery_qualified": not failures, "fresh_at_qualification": not freshness,
        "qualification_checks_pass": not failures and not freshness,
        "numerical_failures": sorted(failures), "freshness_failures": sorted(freshness),
        "affected_signal_keys": sorted(affected), "signals": signal_results,
        "receipt_sha256s": {name: digest(value) for name, value in sorted(originals.items())},
        "concern_families": ["persistent_deviation", "robust_trend"],
        "historical_replay": True, "current_admission_authorized": False,
        "agent_recovery_established": False, "milestone_acceptance_established": False,
        "new_agent_outcome_required": True,
        "validation_scope": "retained_receipt_structure_hashes_and_bindings_not_source_replay_or_authentication",
        **SAFETY,
    }


def _read(path):
    path = Path(path)
    if not path.is_file() or not 0 < path.stat().st_size <= MAX_BYTES:
        raise ContractError("recovery_gate_input_missing_or_unbounded")
    raw = path.read_bytes()
    return strict_json(raw), sha256(raw).hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profiles", type=Path, required=True)
    parser.add_argument("--recovery", type=Path)
    parser.add_argument("--deviation", type=Path)
    parser.add_argument("--trend", type=Path)
    parser.add_argument("--pack-id", required=True)
    parser.add_argument("--pack-version", required=True)
    for key in SCOPE:
        parser.add_argument("--" + key.replace("_", "-"), required=True)
    parser.add_argument("--qualification-time", required=True)
    parser.add_argument("--agent-configuration", type=Path,
                        help="Frozen scope configuration or extracted agent configuration; requires its canonical SHA256.")
    parser.add_argument("--agent-configuration-sha256",
                        help="Externally pinned canonical JSON digest of the exact supplied configuration document.")
    parser.add_argument(
        "--maximum-age-seconds", type=int,
        help="Wall-clock age bound: defaults to pinned agent freshness (at most 600), or conservatively 90 without policy.",
    )
    args = parser.parse_args(argv)
    try:
        loaded = {name: _read(getattr(args, name)) for name in ("profiles", "recovery", "deviation", "trend")
                  if getattr(args, name) is not None}
        configuration = _read(args.agent_configuration) if args.agent_configuration is not None else None
        result = qualify_recovery(
            loaded["profiles"][0], pack=resolve_pack(args.pack_id, args.pack_version, args.pack_sha256),
            expected_scope={key: getattr(args, key) for key in SCOPE}, qualification_time=args.qualification_time,
            maximum_age_seconds=args.maximum_age_seconds,
            agent_configuration=configuration[0] if configuration is not None else None,
            expected_agent_configuration_sha256=args.agent_configuration_sha256,
            **{name + "_receipt": value[0] for name, value in loaded.items() if name != "profiles"},
        )
        result["input_file_sha256s"] = {name: value[1] for name, value in sorted(loaded.items())}
        if configuration is not None:
            result["input_file_sha256s"]["agent_configuration"] = configuration[1]
        print(canonical(result).decode())
        return 0 if result["qualification_checks_pass"] else 2
    except (ContractError, OSError, ValueError, TypeError, KeyError) as error:
        code = (str(error) if isinstance(error, ContractError)
                and re.fullmatch(r"recovery_gate_[a-z_]+", str(error)) else "invalid_input")
        print(canonical({"error": type(error).__name__, "error_code": code, "qualification_checks_pass": False,
                         "current_admission_authorized": False, **SAFETY}).decode(), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
