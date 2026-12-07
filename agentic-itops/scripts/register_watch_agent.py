"""Prepare or explicitly register one exact, journaled read-only watch profile."""
import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentic_itops.consumer.contracts import canonical, strict_json
from agentic_itops.registration import (
    FoundryVersionService, RegistrationJournal, RegistrationPlan, register_portfolio,
)
from agentic_itops.watch_agent.contracts import (
    COMPRESSOR_PROFILE_NAME, PROFILE_NAME, PROFILE_VERSION, profile_definition, profile_identity,
)
from agentic_itops.watch_agent.registration import MODEL_DEPLOYMENT, prepare_watch_registration


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "register"))
    parser.add_argument("--project-endpoint", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--tenant-id")
    parser.add_argument("--approved-sha256")
    parser.add_argument("--profile-name", choices=(PROFILE_NAME, COMPRESSOR_PROFILE_NAME), default=PROFILE_NAME)
    parser.add_argument("--profile-version", choices=("1", "2", "3"))
    args = parser.parse_args(argv)
    version = args.profile_version or ("1" if args.profile_name == COMPRESSOR_PROFILE_NAME else PROFILE_VERSION)
    identity = profile_identity(version, profile_name=args.profile_name)
    plan = prepare_watch_registration(
        args.project_endpoint,
        profile_definition(MODEL_DEPLOYMENT, profile_version=version, profile_name=args.profile_name),
        identity["sha256"], profile_name=args.profile_name)
    directory = args.output_dir.resolve()
    if not directory.is_relative_to((ROOT / ".build").resolve()):
        raise ValueError("registration artifacts must remain in ignored project .build")
    directory.mkdir(parents=True, exist_ok=True)
    plan_path = directory / "watch-agent-registration-plan.json"
    receipt_path = directory / "watch-agent-registration-receipt.json"
    if args.action == "prepare":
        if args.approved_sha256 or args.tenant_id:
            raise ValueError("prepare does not accept execution credentials or approval")
        with plan_path.open("xb") as stream:
            stream.write(canonical(plan.document))
        print(canonical({"plan_sha256": plan.sha256, "profile_sha256": identity["sha256"],
                         "registered": False, "model_calls_issued": 0}).decode())
        return
    if not args.tenant_id or args.approved_sha256 != plan.sha256 or receipt_path.exists():
        raise ValueError("explicit tenant, exact plan approval and an unused receipt path are required")
    stored = RegistrationPlan(canonical(strict_json(plan_path.read_bytes())).decode())
    if stored != plan:
        raise ValueError("retained registration plan differs from current reviewed source")
    from azure.ai.projects import AIProjectClient
    from azure.identity import AzureCliCredential

    journal = RegistrationJournal(directory / "watch-agent-registration.sqlite", plan)
    try:
        with AzureCliCredential(tenant_id=args.tenant_id) as credential, AIProjectClient(
            endpoint=args.project_endpoint, credential=credential,
            retry_total=0, connection_timeout=10, read_timeout=30,
        ) as project:
            receipt = register_portfolio(
                plan, journal, FoundryVersionService(project), approved_sha256=args.approved_sha256)
        with receipt_path.open("xb") as stream:
            stream.write(canonical(receipt))
        print(canonical(receipt).decode())
    finally:
        journal.close()


if __name__ == "__main__":
    main()
