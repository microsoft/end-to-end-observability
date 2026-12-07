"""Issue one explicitly authorized native Foundry Responses request; never dispatch tools locally."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentic_itops.log_question_agent import (
    MAX_OUTPUT_TOKENS, MAX_TOOL_CALLS, PROJECT_ENDPOINT, TIMEOUT_SECONDS,
    ask_once, file_sha, read_json, require, validate_receipt,
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registration-receipt", required=True, type=Path)
    parser.add_argument("--receipt-sha256", required=True)
    parser.add_argument("--question", required=True)
    parser.add_argument("--attempt-dir", required=True, type=Path)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--max-output-tokens", type=int, default=4096)
    parser.add_argument("--max-tool-calls", type=int, default=MAX_TOOL_CALLS)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    require(args.execute, "one paid native request requires explicit --execute; old r3 approval is not reused")
    require(file_sha(args.registration_receipt) == args.receipt_sha256, "exact verified registration receipt required")
    receipt = validate_receipt(read_json(args.registration_receipt))
    attempt = args.attempt_dir.resolve()
    require(attempt.is_relative_to(ROOT / ".build") and not attempt.exists(),
            "fresh exclusive attempt directory inside ignored .build required")
    require(256 <= args.max_output_tokens <= MAX_OUTPUT_TOKENS
            and 1 <= args.max_tool_calls <= MAX_TOOL_CALLS, "technical request bounds exceeded")
    tenant = str(UUID(args.tenant_id))
    from azure.ai.projects import AIProjectClient
    from azure.identity import AzureCliCredential
    with AzureCliCredential(tenant_id=tenant, process_timeout=60) as credential, AIProjectClient(
            endpoint=PROJECT_ENDPOINT, credential=credential, retry_total=0,
            connection_timeout=10, read_timeout=TIMEOUT_SECONDS) as project:
        with project.get_openai_client(max_retries=0, timeout=TIMEOUT_SECONDS) as client:
            outcome = ask_once(receipt, args.question, attempt, client,
                               receipt_sha256=args.receipt_sha256,
                               max_output_tokens=args.max_output_tokens, max_tool_calls=args.max_tool_calls)
    print(json.dumps({"state": outcome["state"], "attempt_directory": str(attempt),
                      "automatic_retry": False, "acceptance_allowed": False}))
    return 0 if outcome["state"] == "structured_answer_received" else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(json.dumps({"state": "stopped", "error_type": type(exc).__name__,
                          "automatic_retry": False}), file=sys.stderr)
        raise SystemExit(2)
