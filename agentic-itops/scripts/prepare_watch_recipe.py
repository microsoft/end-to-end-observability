"""Offline-only immutable M5 registration, case and execution-plan preparation."""
import argparse
from hashlib import sha256
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentic_itops.consumer.budget import BudgetLimits
from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json, utc
from agentic_itops.registration import project_endpoint
from agentic_itops.watch_agent.budget import validate_watch_budget
from agentic_itops.watch_agent.contracts import profile_identity
from agentic_itops.watch_agent.engine import validate_assessment_envelope
from agentic_itops.watch_agent.registration import prepare_watch_registration
from agentic_itops.watch_recipes.compiler import (
    CandidateApproval, candidate_definition, registered_candidate_runtime_agent,
)
from agentic_itops.watch_recipes.contracts import SAFETY, execution_plan_sha256
from agentic_itops.watch_recipes.evaluation import validate_case, validate_case_prior
from agentic_itops.watch_recipes.proposal import (
    prepare_proposal_registration, proposal_catalogue, proposal_input_sha256,
    registered_proposal_runtime_agent, validate_proposal_envelope,
)

SELECTION_SHA256 = "db8b69622433a4e0d22c68f653abb6bae440d62cc76e7059ae22fdc7d3b8f38f"
LABELS = {"covered_normal": "no_supported_concern", "supported_change": "supported_change",
          "observed_recovery": "observed_recovery"}
CONTEXT_FIELDS = (
    "review_id", "watch_id", "run_id", "snapshot_id", "revision_id", "pack_sha256", "baseline_start",
    "reference_time", "trigger", "evidence_sha256", "source_policy_identity",
)


def read_json(path, expected_sha256=None, *, file_bytes=False, maximum=4_000_000):
    path = Path(path)
    if not path.is_file() or not 0 < path.stat().st_size <= maximum:
        raise ContractError("watch_recipe_preparation_input_missing_or_unbounded")
    raw = path.read_bytes()
    value = strict_json(raw)
    if expected_sha256 is not None and (
        sha256(raw).hexdigest() if file_bytes else digest(value)
    ) != expected_sha256:
        raise ContractError("watch_recipe_preparation_input_hash_differs")
    return value


def capture_envelope(value):
    try:
        data = value["response"]["data"]
        envelope = data["artifact"]["assessment"]
    except (KeyError, TypeError):
        raise ContractError("watch_recipe_retained_assessment_capture_required") from None
    validate_assessment_envelope(envelope)
    if envelope["agent"]["profile_sha256"] != profile_identity("3")["sha256"]:
        raise ContractError("watch_recipe_frozen_baseline_profile_required")
    return data, envelope


def selection_source(root, relative):
    if type(relative) is not str or not relative:
        raise ContractError("watch_recipe_selection_path_invalid")
    path = (Path(root) / Path(relative)).resolve()
    if not path.is_relative_to(Path(root).resolve()):
        raise ContractError("watch_recipe_selection_path_outside_source_root")
    return path


def prior_summary(envelope):
    return {**{key: envelope[key] for key in ("watch_id", "run_id", "review_id", "revision_id")},
            "assessment": envelope["assessment"], "assessment_sha256": digest(envelope)}


def load_cases(selection_path, selection_sha256, source_root, *, prior_assessments=(), context_exports=()):
    """No timestamp normalization or inferred prior: reconstruction must match original SHA."""
    selection = read_json(selection_path, selection_sha256, file_bytes=True, maximum=65536)
    specs = selection.get("cases") if type(selection) is dict else None
    if (type(selection) is not dict or selection.get("version") != "watch-recipe-case-selection-v1"
            or selection.get("model_calls_issued") != 0 or type(specs) is not list or len(specs) != 4
            or [(item.get("split"), item.get("expected_numerical_behavior")) for item in specs] != [
                ("development", "covered_normal"), ("held_out", "covered_normal"),
                ("held_out", "supported_change"), ("held_out", "observed_recovery"),
            ] or len({item["case_id"] for item in specs}) != 4
            or len({item["review_id"] for item in specs}) != 4):
        raise ContractError("watch_recipe_fixed_development_and_three_holdouts_required")
    if len(prior_assessments) > 8 or len(context_exports) > 4:
        raise ContractError("watch_recipe_preparation_export_bound")
    records, priors, exports = [], {}, {}
    for path in prior_assessments:
        _, envelope = capture_envelope(read_json(path, maximum=512000))
        priors[digest(prior_summary(envelope))] = envelope
    for path in context_exports:
        value = read_json(path, maximum=256000)
        if (type(value) is not dict or set(value) != {"review_id", "context_sha256", "context"}
                or value["context"].get("review_id") != value["review_id"]
                or digest(value["context"]) != value["context_sha256"]
                or value["review_id"] in exports):
            raise ContractError("watch_recipe_original_context_export_invalid")
        exports[value["review_id"]] = value
    for spec in specs:
        data, envelope = capture_envelope(read_json(
            selection_source(source_root, spec["assessment_capture"]), spec["assessment_capture_sha256"],
            file_bytes=True, maximum=512000))
        proof = read_json(selection_source(source_root, spec["numerical_proof"]),
                          spec["numerical_proof_sha256"], file_bytes=True, maximum=2_000_000)
        result = proof["result"]
        if (spec["case_source"] != "retained_synthetic_live_capture"
                or digest(envelope) != spec["baseline_assessment_sha256"]
                or proof["result_sha256"] != digest(result)
                or data["context_sha256"] != spec["context_sha256"]
                or data["profile_identity"] != spec["baseline_profile_identity"]
                or envelope["assessment"]["category"] != spec["baseline_category"]
                or any(envelope[key] != spec[key] for key in (
                    "review_id", "snapshot_id", "revision_id", "pack_sha256", "run_id", "reference_time"))
                or any(proof[key] != spec[key] for key in ("snapshot_id", "revision_id", "pack_sha256", "run_id"))
                or utc(result["reference_time"]) != utc(spec["reference_time"])
                or utc(result["baseline_start"]) != utc(envelope["baseline_start"])
                or result["evidence_sha256"] != envelope["evidence_sha256"]
                or result["pack"]["sha256"] != spec["pack_sha256"]
                or sorted(spec["covered_signal_keys"]) != sorted(
                    row["series_key"] for row in result["profiles"] if row["coverage"] == "covered")):
            raise ContractError("watch_recipe_frozen_capture_or_proof_binding_differs")
        records.append((spec, data, envelope, result))
        priors[digest(prior_summary(envelope))] = envelope
    cases, baseline_by_case = [], {}
    for spec, data, envelope, result in records:
        context = {key: envelope[key] for key in CONTEXT_FIELDS}
        context.update(profiles=result["profiles"], findings=result["findings"], previous_assessment=None)
        retained_prior = None
        if envelope["previous_assessment"] is not None:
            retained_prior = priors.get(envelope["previous_assessment"]["assessment_sha256"])
            if retained_prior is not None:
                context["previous_assessment"] = prior_summary(retained_prior)
        exported = exports.get(spec["review_id"])
        if exported is not None:
            if exported["context_sha256"] != spec["context_sha256"]:
                raise ContractError("watch_recipe_original_context_export_differs")
            context = exported["context"]
        if digest(context) != data["context_sha256"]:
            raise ContractError(
                "watch_recipe_original_context_export_required:"
                f" review_id={spec['review_id']} context_sha256={spec['context_sha256']}")
        if context["profiles"] != result["profiles"] or context["findings"] != result["findings"]:
            raise ContractError("watch_recipe_context_numerical_proof_differs")
        validate_assessment_envelope(envelope, expected_context=context)
        category = LABELS[spec["expected_numerical_behavior"]]
        # Normal predeclares all four ready covered signals. Change/recovery retain
        # the baseline's grounded signal scope, not unrelated normal/uncovered inventory.
        scope = (spec["covered_signal_keys"] if category == "no_supported_concern"
                 else envelope["assessment"]["scope_signal_keys"])
        if not scope or not set(scope) <= set(spec["covered_signal_keys"]):
            raise ContractError("watch_recipe_predeclared_scope_invalid")
        case = {
            "schema_version": "watch-recipe-case-v1", "case_id": spec["case_id"],
            "split": "development" if spec["split"] == "development" else "holdout",
            "source_kind": "retained_synthetic_capture", "target_improvement": spec["split"] == "development",
            "context": context, "context_sha256": spec["context_sha256"],
            "baseline_assessment_sha256": spec["baseline_assessment_sha256"],
            "expectation": {"allowed_categories": [category], "sufficiency_required": True,
                            "required_signal_keys": sorted(scope),
                            "required_methods": ["recovery"] if category == "observed_recovery" else []},
            **SAFETY,
        }
        validate_case(case)
        if retained_prior is not None:
            validate_case_prior(case, retained_prior)
        cases.append(case)
        baseline_by_case[case["case_id"]] = envelope
    if len({case["context"]["pack_sha256"] for case in cases}) != 1:
        raise ContractError("watch_recipe_mixed_pack_cases")
    return cases, baseline_by_case


def validated_proposal(artifact_path, artifact_sha256, input_path):
    capture = read_json(artifact_path, maximum=512000)
    value = capture
    if type(capture) is dict and "response" in capture:
        data = capture["response"]["data"]
        if data.get("state") != "available":
            raise ContractError("watch_recipe_available_proposal_required")
        value = data["artifact"]
    elif type(capture) is dict and capture.get("schema_version") == "watch-recipe-job-v1":
        if capture.get("state") != "available":
            raise ContractError("watch_recipe_available_proposal_required")
        value = capture["artifact"]
    if digest(value) != artifact_sha256:
        raise ContractError("watch_recipe_proposal_artifact_hash_differs")
    context = read_json(input_path, maximum=512000)
    validate_proposal_envelope(value, expected_context=context)
    return value, context


def immutable_write(output_root, documents):
    root = Path(output_root).resolve()
    if not root.is_relative_to(ROOT):
        raise ContractError("watch_recipe_preparation_output_must_be_in_project")
    encoded = {}
    for relative, document in documents.items():
        target = (root / relative).resolve()
        if not target.is_relative_to(root):
            raise ContractError("watch_recipe_preparation_output_path_invalid")
        content = canonical(document)
        if target.exists() and (not target.is_file() or target.read_bytes() != content):
            raise ContractError("watch_recipe_preparation_immutable_output_conflict")
        encoded[target] = content
    # Preflight the whole set before writing; exclusive creation never overwrites.
    for target, content in encoded.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with target.open("xb") as stream:
                stream.write(content)
        except FileExistsError:
            if target.read_bytes() != content:
                raise ContractError("watch_recipe_preparation_immutable_output_conflict") from None


def case_documents(cases):
    return {Path(".runtime") / "watch-recipes" / f"{digest(case)}.json": case for case in cases}


def budget_preflight(args, *, calls):
    runtime = read_json(args.runtime_config, args.runtime_config_sha256)
    budget = read_json(args.watch_budget, args.watch_budget_sha256, maximum=8192)
    limits = validate_watch_budget(budget, BudgetLimits.parse(runtime["budget"]))
    if (not limits.caps_enforced or limits.monthly_nanodollars > 9_900_000_000
            or not 0 <= args.available_nanodollars <= limits.monthly_nanodollars):
        raise ContractError("watch_recipe_preparation_budget_authority_invalid")
    bound = calls * limits.reserved_nanodollars
    if bound > args.available_nanodollars:
        raise ContractError("watch_recipe_preparation_insufficient_shared_headroom")
    return {"maximum_provider_calls": calls, "maximum_reserved_nanodollars": bound,
            "operator_reported_headroom_nanodollars": args.available_nanodollars,
            "live_ledger_recheck_required": True, "budget_sha256": limits.sha256}


def prepare(args):
    if args.action == "prepare-registration":
        endpoint = project_endpoint(args.project_endpoint)
        if args.kind == "proposer":
            if args.proposal_artifact or args.proposal_input or args.proposal_artifact_sha256:
                raise ContractError("watch_recipe_proposer_registration_has_no_candidate")
            registration = prepare_proposal_registration(endpoint)
        else:
            if not all((args.proposal_artifact, args.proposal_input, args.proposal_artifact_sha256)):
                raise ContractError("watch_recipe_genuine_proposal_required")
            proposal, context = validated_proposal(
                args.proposal_artifact, args.proposal_artifact_sha256, args.proposal_input)
            cases, baselines = load_cases(args.selection, args.selection_sha256, args.source_root,
                                         prior_assessments=args.prior_assessment, context_exports=args.context_export)
            if context["development_evidence"] != [
                {"evidence_ref": "d1", "assessment": baselines[cases[0]["case_id"]]},
            ]:
                raise ContractError("watch_recipe_proposal_must_use_only_frozen_development")
            compiled = proposal["compiled"]
            registration = prepare_watch_registration(endpoint, candidate_definition(compiled), compiled["profile_sha256"])
        immutable_write(args.output_root, {
            Path(".runtime") / "watch-recipe-registration-plan.json": registration.document,
        })
        return {"registration_plan_sha256": registration.sha256,
                "profile_sha256": registration.document["portfolio_sha256"],
                "registered": False, "model_calls_issued": 0, **SAFETY}
    cases, baselines = load_cases(args.selection, args.selection_sha256, args.source_root,
                                 prior_assessments=args.prior_assessment, context_exports=args.context_export)
    documents = case_documents(cases) if args.action in ("cases", "evaluation") else {}
    report = {"case_selection_sha256": args.selection_sha256,
              "cases": [{"case_id": case["case_id"], "case_sha256": digest(case),
                         "context_sha256": case["context_sha256"], "split": case["split"]} for case in cases],
              "model_calls_issued": 0, **SAFETY}
    if args.action == "cases":
        immutable_write(args.output_root, documents)
        return report
    endpoint = project_endpoint(args.project_endpoint)
    registration = read_json(args.registration_plan, maximum=131072)
    receipt = read_json(args.registration_receipt, maximum=131072)
    plan = {
        "schema_version": "watch-recipe-execution-v1", "plan_id": args.plan_id, "mode": args.action,
        "project_scope_sha256": digest(endpoint), "approved_model": "gpt-5-6-luna",
        "pack_sha256": cases[0]["context"]["pack_sha256"],
        "baseline_profile_sha256": profile_identity("3")["sha256"], "jobs": [], **SAFETY,
    }
    if args.action == "proposal":
        agent, _ = registered_proposal_runtime_agent(endpoint, registration, receipt)
        context = {"job_id": args.job_id, "development_evidence": [
            {"evidence_ref": "d1", "assessment": baselines[cases[0]["case_id"]]},
        ]}
        input_sha = proposal_input_sha256(context)
        plan["jobs"] = [{"job_id": args.job_id, "kind": "proposal", "input_sha256": input_sha,
                         "agent_contract_sha256": digest(agent.definition)}]
        context["plan_sha256"] = execution_plan_sha256(plan)
        proposal_catalogue(context)
        documents[Path(".runtime") / "watch-recipes" / f"{input_sha}.json"] = context
        report["budget_preflight"] = budget_preflight(args, calls=1)
    else:
        proposal, proposal_context = validated_proposal(
            args.proposal_artifact, args.proposal_artifact_sha256, args.proposal_input)
        development = proposal_context["development_evidence"]
        if development != [{"evidence_ref": "d1", "assessment": baselines[cases[0]["case_id"]]}]:
            raise ContractError("watch_recipe_proposal_must_use_only_frozen_development")
        compiled = proposal["compiled"]
        agent, _ = registered_candidate_runtime_agent(endpoint, compiled, registration, receipt)
        approval_doc = read_json(args.approval, args.approval_sha256, maximum=65536)
        approval = CandidateApproval.from_document(approval_doc, args.approval_sha256, mode="evaluation")
        approval.validate_agent(agent)
        if (approval.compiled != compiled or approval_doc["project_scope_sha256"] != digest(endpoint)
                or approval_doc["pack_sha256"] != plan["pack_sha256"]
                or set(approval_doc["case_sha256s"]) != {digest(case) for case in cases}):
            raise ContractError("watch_recipe_exact_four_case_evaluation_approval_required")
        plan["jobs"] = [{
            "job_id": case["case_id"], "kind": "evaluation", "case_sha256": digest(case),
            "candidate_profile_sha256": compiled["profile_sha256"], "approval_sha256": args.approval_sha256,
            "agent_contract_sha256": digest(agent.definition),
        } for case in cases]
        documents[Path(".runtime") / "watch-recipes" / f"{args.approval_sha256}.json"] = approval_doc
        report["budget_preflight"] = budget_preflight(args, calls=12)
    plan_sha = execution_plan_sha256(plan)
    documents.update({
        Path(".runtime") / "watch-recipe-execution-plan.json": plan,
        Path(".runtime") / "watch-recipe-registration-plan.json": registration,
        Path(".runtime") / "watch-recipe-registration-receipt.json": receipt,
    })
    immutable_write(args.output_root, documents)
    return {**report, "execution_plan_sha256": plan_sha, "declared_plan_id": args.plan_id,
            "plan_sha256_environment": "ITOPS_WATCH_RECIPE_PLAN_SHA256", "job_count": len(plan["jobs"]),
            "agent_contract_sha256": digest(agent.definition), "execution_enabled": False}


def parser():
    root = argparse.ArgumentParser(description=__doc__)
    sub = root.add_subparsers(dest="action", required=True)
    registration = sub.add_parser("prepare-registration")
    registration.add_argument("--kind", choices=("proposer", "candidate"), required=True)
    registration.add_argument("--project-endpoint", required=True)
    registration.add_argument("--output-root", type=Path, required=True)
    registration.add_argument("--selection", type=Path, default=ROOT / ".build" / "watch-m5" / "case-selection.json")
    registration.add_argument("--selection-sha256", default=SELECTION_SHA256)
    registration.add_argument("--source-root", type=Path, default=ROOT)
    registration.add_argument("--prior-assessment", type=Path, action="append", default=[])
    registration.add_argument("--context-export", type=Path, action="append", default=[])
    for key in ("proposal-artifact", "proposal-input"):
        registration.add_argument("--" + key, type=Path)
    registration.add_argument("--proposal-artifact-sha256")
    for action in ("cases", "proposal", "evaluation"):
        command = sub.add_parser(action)
        command.add_argument("--selection", type=Path, default=ROOT / ".build" / "watch-m5" / "case-selection.json")
        command.add_argument("--selection-sha256", default=SELECTION_SHA256)
        command.add_argument("--source-root", type=Path, default=ROOT)
        command.add_argument("--prior-assessment", type=Path, action="append", default=[])
        command.add_argument("--context-export", type=Path, action="append", default=[])
        command.add_argument("--output-root", type=Path, required=True)
        if action == "cases":
            continue
        command.add_argument("--project-endpoint", required=True)
        command.add_argument("--plan-id", required=True)
        for key in ("registration-plan", "registration-receipt", "runtime-config", "watch-budget"):
            command.add_argument("--" + key, type=Path, required=True)
        command.add_argument("--runtime-config-sha256", required=True)
        command.add_argument("--watch-budget-sha256", required=True)
        command.add_argument("--available-nanodollars", type=int, required=True)
        if action == "proposal":
            command.add_argument("--job-id", default="proposal-001")
        else:
            for key in ("proposal-artifact", "proposal-input", "approval"):
                command.add_argument("--" + key, type=Path, required=True)
            command.add_argument("--proposal-artifact-sha256", required=True)
            command.add_argument("--approval-sha256", required=True)
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        report = prepare(args)
    except (ContractError, KeyError, TypeError, ValueError, OSError) as error:
        message = str(error) if isinstance(error, ContractError) else "watch_recipe_preparation_failed"
        print(canonical({"status": "blocked", "error": message, "model_calls_issued": 0}).decode(), file=sys.stderr)
        return 2
    print(canonical(report).decode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
