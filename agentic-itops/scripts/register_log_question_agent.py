"""Prepare offline or explicitly create/reconcile one native read-only ops-orchestrator version."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentic_itops.log_question_agent import (
    PROJECT_ENDPOINT, SERVICE_AUDIENCE, GATEWAY_ORIGIN, digest, file_sha, prepare_plan, read_json, reconcile_registration,
    register, require, save_json, validate_plan,
)
from agentic_itops.registration import FoundryVersionService


def artifact(path):
    path = Path(path).resolve()
    require(path.is_relative_to(ROOT / ".build"), "artifacts must remain in the ignored project .build directory")
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "register", "reconcile"))
    parser.add_argument("--baseline-plan", type=Path)
    parser.add_argument("--baseline-receipt", type=Path)
    parser.add_argument("--surface", action="append")
    parser.add_argument("--service-audience", choices=(SERVICE_AUDIENCE, GATEWAY_ORIGIN),
                        default=SERVICE_AUDIENCE)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--approve-plan-sha256")
    parser.add_argument("--attempt-dir", type=Path)
    parser.add_argument("--tenant-id")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "prepare":
        require(args.baseline_plan and args.baseline_receipt and args.surface and args.output,
                "baseline portfolio/native plan and receipt, approved surfaces and new output required")
        require(not args.execute and not args.tenant_id, "offline preparation does not accept execution credentials")
        plan = prepare_plan(read_json(args.baseline_plan), read_json(args.baseline_receipt),
                            surfaces=args.surface, service_audience=args.service_audience)
        output = artifact(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        save_json(output, {"plan": plan, "plan_sha256": digest(plan),
                          "baseline_plan_file_sha256": file_sha(args.baseline_plan),
                          "baseline_receipt_file_sha256": file_sha(args.baseline_receipt),
                          "azure_writes": False, "model_calls_issued": 0})
        print(json.dumps({"state": "prepared_offline", "plan_sha256": digest(plan), "output": str(output)}))
        return 0
    require(args.attempt_dir and args.approve_plan_sha256 and args.tenant_id,
            "exact reviewed plan hash, attempt directory and tenant required")
    attempt = artifact(args.attempt_dir)
    require(args.action != "register" or args.execute, "new version creation requires explicit --execute")
    require(args.action != "reconcile" or not args.execute, "reconciliation is read-only; omit --execute")
    from uuid import UUID
    tenant = str(UUID(args.tenant_id))
    if args.action == "register":
        require(args.plan is not None and not attempt.exists(), "reviewed plan and fresh attempt directory required")
        wrapper = read_json(args.plan)
        plan = wrapper["plan"]
        validate_plan(plan)
        require(digest(plan) == wrapper["plan_sha256"] == args.approve_plan_sha256, "plan digest differs")
    else:
        require(attempt.is_dir(), "existing registration intent directory required")
    from azure.ai.projects import AIProjectClient
    from azure.identity import AzureCliCredential
    with AzureCliCredential(tenant_id=tenant, process_timeout=60) as credential, AIProjectClient(
            endpoint=PROJECT_ENDPOINT, credential=credential, retry_total=0,
            connection_timeout=10, read_timeout=60) as project:
        service = FoundryVersionService(project, max_versions=100)
        receipt = (register(plan, attempt, service, approved_sha256=args.approve_plan_sha256)
                   if args.action == "register" else
                   reconcile_registration(attempt, service, approved_sha256=args.approve_plan_sha256))
    print(json.dumps({"state": receipt["status"], "agent_name": receipt["agent_name"],
                      "agent_version": receipt["agent_version"], "attempt_directory": str(attempt)}))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(json.dumps({"state": "stopped", "error_type": type(exc).__name__,
                          "automatic_retry": False}), file=sys.stderr)
        raise SystemExit(2)
