"""Register one hash-approved proposer/candidate without invoking or activating it."""
import argparse
from pathlib import Path
import sys
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentic_itops.consumer.contracts import canonical, strict_json
from agentic_itops.registration import FoundryVersionService, RegistrationJournal, register_portfolio
from agentic_itops.watch_agent.registration import prepare_watch_registration, verify_remote_watch_profile
from agentic_itops.watch_recipes.compiler import candidate_definition, registered_candidate_runtime_agent
from agentic_itops.watch_recipes.proposal import (
    prepare_proposal_registration, registered_proposal_runtime_agent, verify_remote_proposal_profile,
)


def registration_plan(kind, endpoint, compiled=None):
    if kind == "proposal":
        if compiled is not None:
            raise ValueError("proposal registration cannot carry a candidate")
        return prepare_proposal_registration(endpoint)
    if kind != "candidate" or compiled is None:
        raise ValueError("candidate registration requires exact compiled recipe")
    return prepare_watch_registration(endpoint, candidate_definition(compiled), compiled["profile_sha256"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "register"))
    parser.add_argument("--kind", choices=("proposal", "candidate"), required=True)
    parser.add_argument("--project-endpoint", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--compiled", type=Path)
    parser.add_argument("--tenant-id")
    parser.add_argument("--approved-sha256")
    args = parser.parse_args(argv)
    directory = args.output_dir.resolve()
    if not directory.is_relative_to((ROOT / ".build").resolve()):
        raise ValueError("registration artifacts must remain in ignored project .build")
    compiled = strict_json(args.compiled.read_bytes()) if args.compiled else None
    plan = registration_plan(args.kind, args.project_endpoint, compiled)
    directory.mkdir(parents=True, exist_ok=True)
    plan_path = directory / "watch-recipe-registration-plan.json"
    receipt_path = directory / "watch-recipe-registration-receipt.json"
    if args.action == "prepare":
        if args.approved_sha256 or args.tenant_id:
            raise ValueError("offline preparation does not accept execution credentials or approval")
        with plan_path.open("xb") as stream:
            stream.write(canonical(plan.document))
        print(canonical({"kind": args.kind, "plan_sha256": plan.sha256,
                         "model_calls_issued": 0, "production_activation": False}).decode())
        return
    if not args.tenant_id or args.approved_sha256 != plan.sha256 or receipt_path.exists():
        raise ValueError("explicit tenant, exact plan approval and unused receipt required")
    if strict_json(plan_path.read_bytes()) != plan.document:
        raise ValueError("retained plan differs from current compiled source")
    tenant = str(UUID(args.tenant_id))
    from azure.ai.projects import AIProjectClient
    from azure.identity import AzureCliCredential

    journal = RegistrationJournal(directory / "watch-recipe-registration.sqlite", plan)
    try:
        with AzureCliCredential(tenant_id=tenant) as credential, AIProjectClient(
            endpoint=args.project_endpoint, credential=credential, retry_total=0,
            connection_timeout=10, read_timeout=30,
        ) as project:
            service = FoundryVersionService(project)
            receipt = register_portfolio(plan, journal, service, approved_sha256=args.approved_sha256)
            if args.kind == "proposal":
                agent, bound = registered_proposal_runtime_agent(args.project_endpoint, plan.document, receipt)
                verify_remote_proposal_profile(service, bound, agent.reference)
            else:
                agent, bound = registered_candidate_runtime_agent(
                    args.project_endpoint, compiled, plan.document, receipt)
                verify_remote_watch_profile(service, bound, agent.reference)
        with receipt_path.open("xb") as stream:
            stream.write(canonical(receipt))
        print(canonical({"kind": args.kind, "plan_sha256": plan.sha256,
                         "versions": receipt["versions"], "status": receipt["status"],
                         "model_calls_issued": 0, "production_activation": False}).decode())
    finally:
        journal.close()


if __name__ == "__main__":
    main()
