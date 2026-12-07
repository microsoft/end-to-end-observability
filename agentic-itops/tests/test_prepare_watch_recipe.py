"""Offline operator preparation with fictional receipts and scripted providers only."""
from copy import deepcopy
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest, strict_json
from agentic_itops.watch_agent.budget import watch_budget
from agentic_itops.watch_agent.contracts import profile_identity
from agentic_itops.watch_recipes.compiler import candidate_runtime_agent
from agentic_itops.watch_recipes.contracts import execution_plan_sha256
from agentic_itops.watch_recipes.proposal import (
    RecipeProposalEngine, prepare_proposal_registration, proposal_input_sha256, proposal_runtime_agent,
)
from agentic_itops.watch_recipes.runtime import RuntimeArtifacts
from scripts.prepare_watch_recipe import (
    SELECTION_SHA256, immutable_write, load_cases, main, parser, prepare, prior_summary,
)
from tests.test_watch_agent_engine import LIMITS, ScriptedProvider, call, create, final, initial, run
from tests.test_watch_agent_v2 import selected_check
from tests.test_watch_agent_v3 import mixed_rows, selection
from tests.test_watch_recipe_core import RAW

ENDPOINT = "https://offline-test.services.ai.azure.com/api/projects/offline"


@pytest.fixture
def project_files():
    root = Path.cwd() / ".watch-recipe-prepare-tests" / uuid4().hex
    root.mkdir(parents=True)
    yield root
    shutil.rmtree(root)
    if not any(root.parent.iterdir()):
        root.parent.rmdir()


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical(value))
    return path


@pytest.fixture
def frozen(create, project_files):
    specs, prior = [], None
    for index, kind in enumerate(("normal", "normal", "change", "recovery")):
        rows = mixed_rows(kind)
        if index == 1:
            for row in rows:
                if row["Payload"]["measurement"] == "vibration_velocity_rms":
                    row["Payload"]["value"] += 0.01
        category = ("insufficient_evidence" if kind == "normal" else
                    "supported_change" if kind == "change" else "observed_recovery")
        if kind == "normal":
            first = call("profile_signals", {})

            def last(history, relation="none" if prior is None else "revised"):
                return final(selection(history, "insufficient_evidence", ["/profile_count"],
                                       entry=initial(history), relation=relation))
        else:
            first = selected_check("recovery" if kind == "recovery" else "persistent_deviation")
            paths = (["/results/0/result/deviation_transitions/1/kind"] if kind == "recovery" else
                     ["/results/0/result/condition"])

            def last(history, c=category, p=paths):
                return final(selection(history, c, p, relation="revised"))
        engine, context, backend, _, _, _ = create(rows, [first, last], previous=prior, profile_version="3")
        envelope, _ = run(engine, context)
        case_id = ("normal-development", "normal-heldout", "change-heldout", "recovery-heldout")[index]
        capture = {"response": {"data": {
            "context_sha256": digest(context), "profile_identity": digest("source-profile"),
            "artifact": {"assessment": envelope},
        }}}
        result = backend.result
        proof = {"result": result, "result_sha256": digest(result),
                 **{key: context[key] for key in ("snapshot_id", "revision_id", "pack_sha256", "run_id")}}
        capture_path = save(project_files / f"{case_id}-capture.json", capture)
        proof_path = save(project_files / f"{case_id}-proof.json", proof)
        specs.append({
            "case_id": case_id, "case_source": "retained_synthetic_live_capture",
            "split": "development" if index == 0 else "held_out",
            "expected_numerical_behavior": "covered_normal" if kind == "normal" else category,
            "assessment_capture": capture_path.name, "assessment_capture_sha256": sha256(capture_path.read_bytes()).hexdigest(),
            "numerical_proof": proof_path.name, "numerical_proof_sha256": sha256(proof_path.read_bytes()).hexdigest(),
            "baseline_assessment_sha256": digest(envelope), "baseline_category": category,
            "baseline_profile_identity": digest("source-profile"), "context_sha256": digest(context),
            "covered_signal_keys": sorted(row["series_key"] for row in context["profiles"] if row["coverage"] == "covered"),
            **{key: context[key] for key in (
                "review_id", "revision_id", "snapshot_id", "pack_sha256", "run_id", "reference_time")},
        })
        prior = prior_summary(envelope)
    value = {"version": "watch-recipe-case-selection-v1", "model_calls_issued": 0, "cases": specs}
    path = save(project_files / "case-selection.json", value)
    return path, digest(value), project_files


def selection_args(frozen):
    path, checksum, root = frozen
    return ["--selection", str(path), "--selection-sha256", checksum, "--source-root", str(root)]


def authority_files(root):
    # Fictional test-only rates; production caller supplies the original approved files.
    runtime = {"budget": asdict(LIMITS)}
    budget = asdict(watch_budget(LIMITS))
    runtime_path = save(root / "approved-runtime.json", runtime)
    budget_path = save(root / "approved-watch-budget.json", budget)
    return [
        "--runtime-config", str(runtime_path), "--runtime-config-sha256", digest(runtime),
        "--watch-budget", str(budget_path), "--watch-budget-sha256", digest(budget),
        "--available-nanodollars", str(LIMITS.monthly_nanodollars),
    ]


def receipt(plan, version="11"):
    return {"status": "registered_and_read_back", "plan_sha256": plan.sha256,
            "project_endpoint": plan.document["project_endpoint"],
            "portfolio_sha256": plan.document["portfolio_sha256"],
            "versions": {plan.document["agents"][0]["name"]: version}}


def prepare_proposal(frozen, output):
    root = frozen[2]
    registration = prepare_proposal_registration(ENDPOINT)
    plan_path = save(root / "proposer-plan.json", registration.document)
    receipt_path = save(root / "proposer-receipt.json", receipt(registration))
    args = parser().parse_args([
        "proposal", *selection_args(frozen), "--project-endpoint", ENDPOINT, "--plan-id", "approved-proposal",
        "--registration-plan", str(plan_path), "--registration-receipt", str(receipt_path),
        "--output-root", str(output), *authority_files(root),
    ])
    return prepare(args), args


def test_frozen_four_case_reconstruction_is_exact_and_label_isolation_is_preserved(frozen):
    cases, baselines = load_cases(*frozen)
    assert len(cases) == 4 and [case["split"] for case in cases] == ["development", "holdout", "holdout", "holdout"]
    for case in cases:
        assert digest(case["context"]) == case["context_sha256"]
        assert digest(baselines[case["case_id"]]) == case["baseline_assessment_sha256"]
        assert len(case["context"]["profiles"]) > 4
        assert "expectation" not in case["context"]
    assert cases[1]["context"]["previous_assessment"]["review_id"] == cases[0]["context"]["review_id"]
    assert cases[0]["expectation"]["allowed_categories"] == ["no_supported_concern"]
    assert len(cases[0]["expectation"]["required_signal_keys"]) == 4
    assert cases[-1]["expectation"]["required_methods"] == ["recovery"]


def test_proposal_package_matches_runtime_artifacts_and_contains_only_development(frozen):
    output = frozen[2] / "proposal-package"
    report, args = prepare_proposal(frozen, output)
    artifacts = RuntimeArtifacts(output)
    plan = artifacts.named("watch-recipe-execution-plan.json")
    assert execution_plan_sha256(plan) == report["execution_plan_sha256"]
    assert plan["mode"] == "proposal" and len(plan["jobs"]) == 1
    job = plan["jobs"][0]
    context = artifacts.pinned(job["input_sha256"], proposal=True)
    assert context["plan_sha256"] == digest(plan) and context["job_id"] == "proposal-001"
    assert context["development_evidence"][0]["assessment"]["review_id"] == load_cases(*frozen)[0][0]["context"]["review_id"]
    assert len(context["development_evidence"]) == 1
    encoded = canonical(context).decode()
    assert '"expectation"' not in encoded and '"split"' not in encoded
    assert all(case["context"]["review_id"] not in encoded for case in load_cases(*frozen)[0][1:])
    assert report["budget_preflight"]["maximum_provider_calls"] == 1
    assert len(list((output / ".runtime" / "watch-recipes").glob("*.json"))) == 1
    assert prepare(args) == report


def test_registration_preparation_never_registers_or_executes(frozen, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("network registration must not occur")
    monkeypatch.setattr("agentic_itops.registration.register_portfolio", forbidden)
    output = frozen[2] / "registration"
    report = prepare(parser().parse_args([
        "prepare-registration", "--kind", "proposer", "--project-endpoint", ENDPOINT,
        "--output-root", str(output),
    ]))
    assert report["registered"] is False and report["model_calls_issued"] == 0
    assert (output / ".runtime" / "watch-recipe-registration-plan.json").is_file()
    assert not (output / ".runtime" / "watch-recipe-registration-receipt.json").exists()


def test_evaluation_package_requires_genuine_validated_proposal_and_separate_four_case_approval(create, frozen):
    root = frozen[2]
    proposal_root = root / "proposal-package"
    prepare_proposal(frozen, proposal_root)
    artifacts = RuntimeArtifacts(proposal_root)
    proposal_plan = artifacts.named("watch-recipe-execution-plan.json")
    input_sha = proposal_plan["jobs"][0]["input_sha256"]
    input_path = proposal_root / ".runtime" / "watch-recipes" / f"{input_sha}.json"
    proposal_context = artifacts.pinned(input_sha, proposal=True)
    _, _, _, _, ledger, _ = create()
    # Scripted provider only in tests. Preparation script never creates model output.
    proposer = proposal_runtime_agent("11", {"registered": "offline-test"})
    value = RecipeProposalEngine(proposer, ScriptedProvider([final(RAW)]), ledger).execute(
        proposal_context, lambda: None, lambda kind, event: None)
    artifact_path = save(root / "returned-proposal.json", value)
    registration_root = root / "candidate-registration"
    prepare(parser().parse_args([
        "prepare-registration", "--kind", "candidate", *selection_args(frozen), "--project-endpoint", ENDPOINT,
        "--proposal-artifact", str(artifact_path), "--proposal-artifact-sha256", digest(value),
        "--proposal-input", str(input_path), "--output-root", str(registration_root),
    ]))
    registration_doc = RuntimeArtifacts(registration_root).named("watch-recipe-registration-plan.json")
    from agentic_itops.registration import RegistrationPlan
    from agentic_itops.watch_recipes.compiler import registered_candidate_runtime_agent
    registration = RegistrationPlan(canonical(registration_doc).decode())
    registered_receipt = receipt(registration, "12")
    receipt_path = save(root / "candidate-receipt.json", registered_receipt)
    agent, _ = registered_candidate_runtime_agent(ENDPOINT, value["compiled"], registration_doc, registered_receipt)
    cases, _ = load_cases(*frozen)
    approval = {
        "schema_version": "watch-recipe-approval-v1", "approval_id": "operator-approved-offline-fixture",
        "mode": "evaluation", "project_scope_sha256": digest(ENDPOINT), "pack_sha256": cases[0]["context"]["pack_sha256"],
        "candidate_profile_sha256": value["compiled"]["profile_sha256"], "recipe_sha256": value["compiled"]["recipe_sha256"],
        "definition_sha256": digest(registration_doc["agents"][0]["definition"]),
        "agent_contract_sha256": digest(agent.definition), "agent_version": "12", "model": "gpt-5-6-luna",
        "compiled": value["compiled"], "case_sha256s": [digest(case) for case in cases],
        "watch_id": None, "run_id": None, "IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False,
    }
    approval_path = save(root / "operator-evaluation-approval.json", approval)
    output = root / "evaluation-package"
    argv = [
        "evaluation", *selection_args(frozen), "--project-endpoint", ENDPOINT, "--plan-id", "approved-evaluation",
        "--registration-plan", str(registration_root / ".runtime" / "watch-recipe-registration-plan.json"),
        "--registration-receipt", str(receipt_path), "--proposal-artifact", str(artifact_path),
        "--proposal-artifact-sha256", digest(value), "--proposal-input", str(input_path),
        "--approval", str(approval_path), "--approval-sha256", digest(approval), "--output-root", str(output),
        *authority_files(root),
    ]
    report = prepare(parser().parse_args(argv))
    assert report["job_count"] == 4 and report["budget_preflight"]["maximum_provider_calls"] == 12
    packaged = RuntimeArtifacts(output)
    plan = packaged.named("watch-recipe-execution-plan.json")
    for job in plan["jobs"]:
        assert packaged.pinned(job["case_sha256"]) in cases
        assert packaged.pinned(job["approval_sha256"]) == approval
        assert job["agent_contract_sha256"] == digest(agent.definition)
    assert len(list((output / ".runtime" / "watch-recipes").glob("*.json"))) == 5
    approval["mode"] = "production"
    save(approval_path, approval)
    argv[argv.index("--approval-sha256") + 1] = digest(approval)
    with pytest.raises(ContractError):
        prepare(parser().parse_args(argv))
    approval["mode"] = "evaluation"
    approval["case_sha256s"].pop()
    save(approval_path, approval)
    argv[argv.index("--approval-sha256") + 1] = digest(approval)
    with pytest.raises(ContractError, match="exact_four_case_evaluation_approval"):
        prepare(parser().parse_args(argv))


@pytest.mark.parametrize("mutation", ["capture_hash", "proof_hash", "context_sha", "labels", "path_escape"])
def test_frozen_selection_mismatches_fail_before_any_output(frozen, mutation):
    selection = strict_json(frozen[0].read_bytes())
    if mutation == "capture_hash":
        selection["cases"][0]["assessment_capture_sha256"] = "a" * 64
    elif mutation == "proof_hash":
        selection["cases"][0]["numerical_proof_sha256"] = "a" * 64
    elif mutation == "context_sha":
        selection["cases"][0]["context_sha256"] = "a" * 64
    elif mutation == "labels":
        selection["cases"][1]["split"] = "development"
    else:
        selection["cases"][0]["assessment_capture"] = "../outside.json"
    changed = save(frozen[2] / "changed-selection.json", selection)
    output = frozen[2] / "blocked-package"
    with pytest.raises(ContractError):
        prepare(parser().parse_args([
            "cases", "--selection", str(changed), "--selection-sha256", digest(selection),
            "--source-root", str(frozen[2]), "--output-root", str(output),
        ]))
    assert not output.exists()


def test_missing_original_prior_requests_exact_readonly_context_export(frozen):
    selection = strict_json(frozen[0].read_bytes())
    spec = selection["cases"][2]
    capture_path = frozen[2] / spec["assessment_capture"]
    capture = strict_json(capture_path.read_bytes())
    # A self-consistent retained baseline can reference a prior absent from local captures.
    capture["response"]["data"]["artifact"]["assessment"]["previous_assessment"]["assessment_sha256"] = "d" * 64
    save(capture_path, capture)
    spec["assessment_capture_sha256"] = sha256(capture_path.read_bytes()).hexdigest()
    spec["baseline_assessment_sha256"] = digest(capture["response"]["data"]["artifact"]["assessment"])
    save(frozen[0], selection)
    with pytest.raises(ContractError, match="original_context_export_required.*" + spec["review_id"]):
        load_cases(frozen[0], digest(selection), frozen[2])


def test_explicit_exact_context_export_is_hashchecked_and_not_rewritten(frozen):
    cases, _ = load_cases(*frozen)
    case = cases[0]
    export = {"review_id": case["context"]["review_id"], "context_sha256": case["context_sha256"],
              "context": case["context"]}
    path = save(frozen[2] / "read-only-export.json", export)
    reread, _ = load_cases(*frozen, context_exports=[path])
    assert reread == cases
    export["context"]["baseline_start"] = "2026-01-01T12:00:00.000000Z"
    save(path, export)
    with pytest.raises(ContractError, match="context_export_invalid"):
        load_cases(*frozen, context_exports=[path])


def test_output_conflicts_are_never_overwritten_or_partially_written(project_files):
    root = project_files / "output"
    immutable_write(root, {Path(".runtime") / "fixed.json": {"approved": 1}})
    with pytest.raises(ContractError, match="immutable_output_conflict"):
        immutable_write(root, {
            Path(".runtime") / "new.json": {"new": True},
            Path(".runtime") / "fixed.json": {"approved": 2},
        })
    assert not (root / ".runtime" / "new.json").exists()
    assert strict_json((root / ".runtime" / "fixed.json").read_bytes()) == {"approved": 1}


def test_insufficient_reported_headroom_blocks_package_without_changing_budget(frozen):
    output = frozen[2] / "successful-package"
    _, args = prepare_proposal(frozen, output)
    args.output_root = frozen[2] / "blocked-package"
    args.available_nanodollars = 0
    with pytest.raises(ContractError, match="insufficient_shared_headroom"):
        prepare(args)
    assert not args.output_root.exists()


def test_cli_has_no_network_or_register_action_and_errors_are_explicit(project_files, capsys):
    with pytest.raises(SystemExit):
        parser().parse_args(["register"])
    result = main(["cases", "--selection", str(project_files / "missing.json"),
                   "--output-root", str(project_files / "not-written")])
    assert result == 2
    assert '"model_calls_issued":0' in capsys.readouterr().err
    assert not (project_files / "not-written").exists()


def test_candidate_registration_cannot_accept_manual_recipe_as_a_model_proposal(project_files):
    recipe = save(project_files / "manual-recipe.json", RAW)
    context = save(project_files / "placeholder-input.json", {})
    output = project_files / "not-registered"
    with pytest.raises(ContractError, match="proposal_envelope_invalid"):
        prepare(parser().parse_args([
            "prepare-registration", "--kind", "candidate", "--project-endpoint", ENDPOINT,
            "--proposal-artifact", str(recipe), "--proposal-artifact-sha256", digest(RAW),
            "--proposal-input", str(context), "--output-root", str(output),
        ]))
    assert not output.exists()


def test_even_valid_provider_proposal_from_holdout_is_rejected_for_candidate_registration(create, frozen):
    root = frozen[2]
    cases, envelopes = load_cases(*frozen)
    context = {"job_id": "wrong-partition", "plan_sha256": digest("fictional-approved-plan"),
               "development_evidence": [{"evidence_ref": "d1", "assessment": envelopes[cases[1]["case_id"]]}]}
    _, _, _, _, ledger, _ = create()
    proposer = proposal_runtime_agent("11", {"registered": "offline-test"})
    proposal = RecipeProposalEngine(proposer, ScriptedProvider([final(RAW)]), ledger).execute(
        context, lambda: None, lambda kind, event: None)
    value_path = save(root / "wrong-partition-proposal.json", proposal)
    context_path = save(root / "wrong-partition-input.json", context)
    output = root / "not-registered"
    with pytest.raises(ContractError, match="only_frozen_development"):
        prepare(parser().parse_args([
            "prepare-registration", "--kind", "candidate", *selection_args(frozen),
            "--project-endpoint", ENDPOINT, "--proposal-artifact", str(value_path),
            "--proposal-artifact-sha256", digest(proposal), "--proposal-input", str(context_path),
            "--output-root", str(output),
        ]))
    assert not output.exists()


def test_actual_retained_r9_cases_reconstruct_original_sql_context_hashes_readonly():
    root = Path(__file__).parents[1]
    selection = root / ".build" / "watch-m5" / "case-selection.json"
    if not selection.exists():
        pytest.skip("protected local acceptance captures are intentionally uncommitted")
    priors = [root / ".build" / "watch-m3" / name for name in (
        "r9-pre-finding-assessment.json", "r9-early-recovery-assessment.json")]
    if not all(path.exists() for path in priors):
        pytest.skip("protected prior captures are not present")
    cases, _ = load_cases(selection, SELECTION_SHA256, root, prior_assessments=priors)
    assert [case["context_sha256"] for case in cases] == [
        "9153aa59f37f30e99296b7768838a4d3924898dc4e170c45a5e95cdaf5092098",
        "2d6f392f8080bf043581979b92eedce8b0e0f2fb5a188d317e2269e775c798bb",
        "9326125eb76cab0218a223da527c661ba11bc07c67304ee39bc8981e4b7bfb64",
        "9424671b20c7c425be9c48dd3f2a135b98d722e2b4b3df681c4c2b928d45c661",
    ]
