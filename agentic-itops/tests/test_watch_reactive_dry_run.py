"""Offline dry run of a full live portfolio's call/token profile against the reactive caps.

The profile is pump run 11's recorded provider usage (16 calls through
remediation-planner), extended with the remaining orchestrator delegate/final
turns and incident-comms, plus one retry per stage for margin.
"""
from dataclasses import asdict
import sqlite3
from types import SimpleNamespace

from agentic_itops.consumer.budget import BudgetLedger
from agentic_itops.consumer.contracts import digest
from agentic_itops.foundry_contracts import AgentVersionReference
from agentic_itops.watch_agent.budget import watch_budget
from agentic_itops.watch_reactive.executor import JournalTransport, shared_limits
from tests.test_watch_agent_budget import prior

RUN11 = [("industry-signal-pack", 26488, 89), ("industry-signal-pack", 26934, 872),
         ("triage-dedup", 26543, 27), ("triage-dedup", 26993, 561),
         ("ops-orchestrator", 28072, 30), ("runbook-memory", 27401, 46),
         ("runbook-memory", 27804, 428), ("ops-orchestrator", 28573, 28),
         ("rca-investigator", 28070, 58), ("rca-investigator", 28552, 27),
         ("rca-investigator", 75456, 26), ("rca-investigator", 75906, 1680),
         ("ops-orchestrator", 30182, 26), ("remediation-planner", 29927, 49),
         ("remediation-planner", 30399, 28), ("remediation-planner", 30782, 768)]
REMAINING = [("ops-orchestrator", 31500, 30), ("incident-comms", 31000, 50),
             ("incident-comms", 31500, 30), ("incident-comms", 32000, 900),
             ("ops-orchestrator", 33000, 30), ("ops-orchestrator", 34000, 1200)]
RETRIES = [(name, 76000, 1680) for name in ("industry-signal-pack", "triage-dedup", "runbook-memory",
                                              "rca-investigator", "remediation-planner",
                                              "incident-comms", "ops-orchestrator")]


def test_full_portfolio_profile_fits_reactive_caps(tmp_path):
    original = prior()
    watch = watch_budget(original)
    authority = SimpleNamespace(monthly_policy_sha256=watch.sha256,
                                monthly_limit_nanodollars=watch.monthly_nanodollars)
    limits = shared_limits(asdict(watch), {"budget": asdict(original)}, authority, 1700)
    profile = RUN11 + REMAINING + RETRIES
    assert len(profile) < limits.api_calls
    path = tmp_path / "budget.db"
    ledger = BudgetLedger(lambda: sqlite3.connect(path), limits, digest("project"),
                          dialect="sqlite-local-test")
    ledger.migrate()
    ledger.open_workflow("dry-run")
    for number, (agent, input_tokens, output_tokens) in enumerate(profile):
        call = f"call-{number}"
        ledger.reserve("dry-run", call, AgentVersionReference(agent, "5"), digest([call]))
        assert ledger.settle(call, input_tokens, output_tokens) == "settled"
    assert ledger.inspect_workflow("dry-run")["api_calls"] == len(profile)


def test_largest_recorded_context_passes_byte_token_estimate():
    class Provider:
        def respond(self, *args):
            return {"ok": True}
    agent = SimpleNamespace(reference=SimpleNamespace(name="rca-investigator", extra_body=lambda: {}))
    transport = JournalTransport(Provider(), SimpleNamespace(
        call_intent=lambda *a: "i", call_finished=lambda *a: None), None, {}, lambda: 60,
        input_bound=131072, definitions={"rca-investigator": {"d": "x" * 20_000}})
    # 76k tokens of JSON is at most ~4 bytes/token on the wire.
    history = [{"type": "message", "role": "user", "content": "a" * (76_000 * 4)}]
    assert transport.respond(agent, history, 8192, 30) == {"ok": True}
