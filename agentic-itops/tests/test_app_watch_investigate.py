"""Story 94 reactive path: the registered 9-agent contracts over a real-nonprod app-watch case (no model)."""
import json
from pathlib import Path
import sqlite3

import pytest

pytest.importorskip("jsonschema", reason="install requirements-consumer.txt")

from agentic_itops.app_watch import Pack
from agentic_itops.app_watch.investigate import (
    AppInvestigator, InvestigationError, SyncedLedger, bind_agents, budget_limits, build_case, investigate_pending)
from agentic_itops.app_watch.runner import MemoryStore, tick
from agentic_itops.consumer.responses import AgentFailure
from agentic_itops.portfolio_schemas import output_schema
from tests.test_app_watch import NOW, FakeTransport, request_rows
from tests.test_portfolio_runtime import example

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / ".build" / "watch-reactive" / "r30-postmortem-projection" / "operator-worker-root"
pytestmark = pytest.mark.skipif(not (RUNTIME / ".runtime" / "registration-receipt.json").exists(),
                                reason="registered agent receipt is an operator build artifact")
TOOLS = {"triage-dedup": ["getResourceContext"],
         "rca-investigator": ["monitor_observation_context", "monitor_platform_context", "runKqlQuery",
                              "getRecentChanges"],
         "runbook-memory": ["search_approved_knowledge"]}


@pytest.fixture(scope="module")
def pack():
    return Pack.load()


@pytest.fixture(scope="module")
def bound():
    import shutil
    import tempfile
    root = Path(tempfile.mkdtemp())
    for name in ("agents", "tools"):
        shutil.copytree(ROOT / name, root / name)
    shutil.copytree(RUNTIME / ".runtime", root / ".runtime")
    return bind_agents(root)


def queued_case(pack, store=None):
    store = store or MemoryStore()
    changes = [{"changedAt": "2026-09-24T05:40:00Z", "target": "/x/networkSecurityGroups/nsg-quiz", "changeType": "Update",
                "changedBy": "someone", "changes": {"properties.securityRules[0].access":
                                                    {"previousValue": "Allow", "newValue": "Deny"}}}]
    summary = tick(pack, FakeTransport({"requests": request_rows(pack, fail_last=2, app="quiz-nsg")}, changes=changes),
                   store, NOW, reactive_enabled=True)
    candidate = json.loads(store.get(f"candidates/{summary['candidates'][0]}.json"))
    snapshot = json.loads(store.get(candidate["evidence"]["snapshot"]))
    return store, candidate, snapshot


class Agents:
    """Answers every agent with schema-valid output after exercising its mediated tools."""

    def __init__(self, action_target=None):
        self.calls, self.tool_outputs, self.root_turn, self.action_target = [], [], 0, action_target
        self.citation = None

    def respond(self, agent, history, max_output_tokens, timeout_seconds):
        from agentic_itops.runtime import SPECIALIST_ORDER
        name = agent.reference.name
        self.calls.append(name)
        scope = json.loads(history[-1]["content"])["trusted_citation_ids"]
        self.citation = sorted(scope)[0]
        outputs = [json.loads(item["output"]) for item in history if item.get("type") == "function_call_output"]
        response = {"id": f"r{len(self.calls)}", "status": "completed",
                    "usage": {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}}
        wanted = TOOLS.get(name, [])
        if len(outputs) < len(wanted):
            response["output"] = [{"type": "function_call", "name": wanted[len(outputs)],
                                   "call_id": f"{name}-{len(outputs)}", "arguments": "{}"}]
            return response
        if name == "rca-investigator" or name == "runbook-memory" or name == "triage-dedup":
            self.tool_outputs.append((name, outputs))
        if name == "ops-orchestrator" and self.root_turn < 4:
            target = SPECIALIST_ORDER[self.root_turn]
            self.root_turn += 1
            response["output"] = [{"type": "function_call", "name": "delegate_" + target.replace("-", "_"),
                                   "call_id": f"d{self.root_turn}", "arguments": "{}"}]
            return response
        value = example(output_schema(name))
        value["citations"] = [{"source_id": self.citation, "revision": None, "locator": None}]
        if name == "remediation-planner" and self.action_target:
            value["plan"] = example(output_schema(name)["properties"]["plan"]["anyOf"][0])
            value["plan"].update(proposed_action="annotate_incident", source_runbook=None,
                                 target_resource_id=self.action_target)
        if name == "ops-orchestrator":
            value.update(proposed_action="annotate_incident" if self.action_target else "none",
                         gate_decision="deny" if self.action_target else "not_evaluated")
        response["output"] = [{"type": "message", "role": "assistant",
                               "content": [{"type": "output_text", "text": json.dumps(value)}]}]
        return response


def investigator(pack, bound, transport, tmp_path, name="budget.sqlite"):
    portfolio, agents, _ = bound
    ledger = SyncedLedger(MemoryStore(), tmp_path / name).ledger(
        budget_limits(100, "unit-test pricing"), "appwatch-test")
    return AppInvestigator(agents, transport, ledger, portfolio, pack)


def test_case_is_real_nonprod_bounded_and_citable(pack):
    _, candidate, snapshot = queued_case(pack)
    case = build_case(pack, candidate, snapshot)
    assert case["IsSynthetic"] is False and case["DataClass"] == "real-nonprod" and case["execution_allowed"] is False
    assert case["incident_id"].startswith("watch-investigation-")
    assert case["target"]["id"].endswith("/providers/Microsoft.App/containerApps/quiz-nsg")
    kinds = {row["Kind"] for row in case["observations"]}
    assert {"detector_finding", "signal_bin", "resource_change"} <= kinds
    assert {r["event_id"] for r in case["evidence_refs"]} == {r["EventId"] for r in case["observations"]}
    assert build_case(pack, candidate, snapshot) == case


def test_nine_agents_run_in_order_over_mediated_tools(pack, bound, tmp_path):
    _, candidate, snapshot = queued_case(pack)
    transport = Agents()
    result = investigator(pack, bound, transport, tmp_path).analyze(build_case(pack, candidate, snapshot))
    assert result["status"] == "completed" and result["execution_allowed"] is False
    assert result["DataClass"] == "real-nonprod" and result["entity_name"] == "quiz-nsg"
    order = [c for i, c in enumerate(transport.calls) if i == 0 or transport.calls[i - 1] != c]
    assert order[:2] == ["industry-signal-pack", "triage-dedup"]
    assert {"runbook-memory", "rca-investigator", "remediation-planner", "incident-comms"} <= set(transport.calls)
    rca = dict(transport.tool_outputs)["rca-investigator"]
    assert rca[0]["IsSynthetic"] is False and rca[0]["evidence"]
    assert rca[3]["changes"][0]["Kind"] == "resource_change"
    assert dict(transport.tool_outputs)["runbook-memory"][0]["documents"] == []
    assert result["gate_receipt"]["effect"] == "not_evaluated"
    assert result["stage_results"]["postmortem-drafter"]["status"] == "not-triggered"
    assert result["trusted_identity"]["incident_id"] == result["incident_id"]


def test_action_proposal_is_denied_and_must_target_the_watched_group(pack, bound, tmp_path):
    _, candidate, snapshot = queued_case(pack)
    case = build_case(pack, candidate, snapshot)
    inside = pack.resource_id("quiz-nsg").replace("containerApps/quiz-nsg", "containerApps/quiz-app")
    result = investigator(pack, bound, Agents(action_target=inside), tmp_path).analyze(case)
    assert result["gate_receipt"]["effect"] == "deny" and result["proposal"]["target_resource_id"] == inside
    outside = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/other/providers/x/y"
    with pytest.raises(AgentFailure):
        investigator(pack, bound, Agents(action_target=outside), tmp_path, "second.sqlite").analyze(case)


def test_pending_queue_dedupes_caps_and_records_failures(pack):
    store, candidate, _ = queued_case(pack)
    ran = []

    def run(c, snapshot):
        ran.append(c["candidate_id"])
        return {"status": "completed", "incident_id": "watch-investigation-x", "created_at_utc": "2026-09-24T06:01:00Z"}

    first = investigate_pending(store, lambda: run, NOW)
    assert first[0]["status"] == "completed" and ran == [candidate["candidate_id"]]
    assert json.loads(store.get(f"results/{candidate['candidate_id']}.json"))["status"] == "completed"
    duplicate = dict(candidate, candidate_id="dup", status="queued", created_at="2026-09-24T06:05:00Z")
    store.put("candidates/dup.json", json.dumps(duplicate).encode())
    assert investigate_pending(store, lambda: run, NOW)[0]["status"] == "suppressed_duplicate"
    other = dict(candidate, candidate_id="other", app="quiz-app", status="queued")
    store.put("candidates/other.json", json.dumps(other).encode())
    assert investigate_pending(store, lambda: run, NOW, daily_max=1)[0]["status"] == "deferred_daily_cap"

    def broken(c, snapshot):
        raise InvestigationError("boom")
    assert investigate_pending(store, lambda: broken, NOW, daily_max=5)[0]["status"] == "failed"
    assert "boom" in json.loads(store.get("candidates/other.json"))["error"]


def test_ledger_round_trips_through_the_store_and_enforces_the_month_cap(tmp_path):
    store = MemoryStore()
    synced = SyncedLedger(store, tmp_path / "a.sqlite")
    synced.pull()
    ledger = synced.ledger(budget_limits(100, "unit-test pricing"), "appwatch-test")
    synced.push()
    assert ledger.inspect_month()["effective_limit_nanodollars"] == 100 * 10 ** 9
    restored = SyncedLedger(store, tmp_path / "b.sqlite")
    restored.pull()
    with sqlite3.connect(tmp_path / "b.sqlite") as connection:
        assert connection.execute("SELECT limit_nanos FROM itops_runtime_month").fetchone()[0] == 100 * 10 ** 9
