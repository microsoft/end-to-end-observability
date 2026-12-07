from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
from types import SimpleNamespace

import pytest

from agentic_itops.consumer.budget import BudgetExceeded, BudgetLedger
from agentic_itops.consumer.contracts import ContractError, canonical, digest
from agentic_itops.consumer.responses import RuntimeAgent
from agentic_itops.foundry_contracts import AgentVersionReference
from agentic_itops.portfolio_schemas import CONTRACT_VERSION, output_schema
from agentic_itops.runtime import AGENTS, DELEGATIONS, PortfolioRuntime, SPECIALIST_ORDER
from agentic_itops.watch_agent.budget import watch_budget
from agentic_itops.watch_reactive.executor import (
    CandidateEvidence, JournalTransport, guarded_http_client, shared_limits)
from agentic_itops.watch_reactive.store import SqlServerWatchReactiveStore
from tests.test_consumer_responses import EMPTY
from tests.test_portfolio_runtime import example
from tests.test_watch_agent_budget import prior
from tests.test_watch_reactive_backend import reactive, case_pipeline, collector_setup
from tests.test_watch_notifications_store import advance


def test_sdk_rechecks_authority_after_token_acquisition_without_network():
    import httpx2
    from openai import OpenAI
    from agentic_itops.consumer.responses import OpenAIResponsesTransport
    active = [True]

    def token():
        active[0] = False
        return "local-test-token"

    def guard():
        if not active[0]:
            raise ContractError("authority expired during credential acquisition")

    def forbidden(request):
        pytest.fail("expired authority reached provider transport")

    http = guarded_http_client(guard, transport=httpx2.MockTransport(forbidden))
    with OpenAI(api_key=token, base_url="https://unit.services.ai.azure.com/openai",
                http_client=http, max_retries=0) as client:
        agent = SimpleNamespace(reference=AgentVersionReference("triage-dedup", "4"))
        # The SDK may wrap hook failures as connection errors; either way there
        # is no provider send, retry, or weakening of the authority check.
        with pytest.raises(Exception):
            OpenAIResponsesTransport(client).respond(agent, [], 10, 1)
    assert active == [False]


def test_reactive_chat_and_embedding_share_existing_month_and_preserve_uncertain(tmp_path):
    original = prior()
    watch = watch_budget(original)
    authority = SimpleNamespace(monthly_policy_sha256=watch.sha256,
                                monthly_limit_nanodollars=watch.monthly_nanodollars)
    reactive_limits = shared_limits(asdict(watch), {"budget": asdict(original)}, authority, 155)
    assert shared_limits(asdict(watch), {"budget": asdict(original)}, authority, 1800).deadline_seconds == 1740
    assert reactive_limits.usage_mode == "enforced"
    assert reactive_limits.monthly_nanodollars == 9900000000
    assert reactive_limits.api_calls == 40 and reactive_limits.tool_calls == 40
    assert reactive_limits.model_context_tokens == 262144
    assert reactive_limits.workflow_tokens == 40 * reactive_limits.reserved_tokens
    assert reactive_limits.deadline_seconds == 150
    path = tmp_path / "budget.db"
    factory = lambda: sqlite3.connect(path)
    existing = BudgetLedger(factory, watch, digest("exact-existing-project"),
                            dialect="sqlite-local-test")
    existing.migrate()
    existing.open_workflow("old-watch")
    existing.reserve("old-watch", "old-uncertain", AgentVersionReference("midstream-watch", "1"),
                     digest("old-input"))
    existing.settle("old-uncertain")
    before = existing.inspect_month()
    ledger = BudgetLedger(factory, reactive_limits, existing.scope, dialect="sqlite-local-test")
    ledger.open_workflow("reactive")
    ledger.reserve("reactive", "reactive-call", AgentVersionReference("triage-dedup", "4"), digest("input"))
    assert ledger.inspect_month()["accounted_nanodollars"] == (
        before["accounted_nanodollars"] + reactive_limits.reserved_nanodollars)
    assert ledger.inspect_month()["stored_limit_nanodollars"] == before["stored_limit_nanodollars"]
    assert existing.inspect_workflow("old-watch")["call_states"]["unknown"] == 1
    for wrong in (replace(original, monthly_nanodollars=10000000000),
                  replace(original, monthly_nanodollars=1000000000)):
        with pytest.raises(ContractError):
            shared_limits(asdict(watch), {"budget": asdict(wrong)}, authority, 180)
    with pytest.raises(ContractError):
        shared_limits(asdict(watch), {"budget": asdict(original)},
                      SimpleNamespace(monthly_policy_sha256=digest("new-policy"),
                                      monthly_limit_nanodollars=9900000000), 180)


def test_actual_nine_agent_portfolio_executes_from_pinned_watch_candidate(reactive):
    item = reactive
    claim = item.store.claim(item.config)
    candidate = item.store.candidate(item.config, claim)
    evidence = CandidateEvidence(claim, candidate)
    agents = {
        name: RuntimeAgent.create(
            name, str(index + 1), output_schema(name),
            {function: EMPTY for function in DELEGATIONS} if name == "ops-orchestrator" else {},
            {"portfolio_sha256": digest("test-portfolio"), "output_contract_version": CONTRACT_VERSION},
            function_outputs={function: output_schema(target) for function, target in DELEGATIONS.items()}
            if name == "ops-orchestrator" else {})
        for index, name in enumerate(AGENTS)
    }
    limits = replace(watch_budget(prior()), api_calls=16, tool_calls=16,
                     workflow_tokens=16 * 139264, deadline_seconds=150)
    ledger = BudgetLedger(item.store.connection_factory, limits, digest("shared-project"),
                          dialect="sqlite-local-test")
    ledger.migrate()
    calls = []
    coordinator_turn = [0]

    class Provider:
        def respond(self, agent, history, max_output_tokens, timeout_seconds):
            name = agent.reference.name
            calls.append(name)
            item.clock[0] += timedelta(seconds=2)
            if len(calls) == 4:
                advance(item.output, minutes=1, count=1)
            scope = json.loads(history[-1]["content"])["trusted_citation_ids"]
            assert set(scope) == {ref["event_id"] for ref in candidate["evidence_refs"]}
            response = {"id": "response-" + str(len(calls)), "status": "completed",
                        "usage": {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20}}
            if name == "ops-orchestrator" and coordinator_turn[0] < 4:
                target = SPECIALIST_ORDER[coordinator_turn[0]]
                coordinator_turn[0] += 1
                response["output"] = [{"type": "function_call", "name": "delegate_" + target.replace("-", "_"),
                                       "call_id": "delegate_" + str(coordinator_turn[0]), "arguments": "{}"}]
            else:
                output = example(output_schema(name))
                output["citations"] = [{"source_id": scope[0], "revision": None, "locator": None}]
                if name == "ops-orchestrator":
                    output.update(proposed_action="none", gate_decision="not_evaluated")
                response["output"] = [{"type": "message", "role": "assistant",
                                       "content": [{"type": "output_text", "text": json.dumps(output)}]}]
            return response

    def guard():
        return item.store.guard(item.config, claim)
    item.store.intent(item.config, claim)
    transport = JournalTransport(Provider(), item.store, item.config, claim, guard)
    runtime = PortfolioRuntime(agents, transport, ledger, evidence, {},
                               lambda *args: pytest.fail("unrequested backend operation"))
    result = runtime.analyze(
        claim["investigation_id"], evidence.reference,
        producer_key=candidate["source"]["producer_key"], run_id=candidate["source"]["run_id"],
        analysis_revision=1, evidence_retained_until=datetime.now(timezone.utc) + timedelta(hours=1),
        guard=guard, event_sink=lambda kind, event: item.store.event(item.config, claim, kind, event))
    assert len(calls) == 11
    assert [name for name in calls if name in SPECIALIST_ORDER] == list(SPECIALIST_ORDER)
    assert result["stage_results"]["postmortem-drafter"]["status"] == "not-triggered"
    assert result["stage_results"]["alert-hygiene"]["status"] == "not-triggered"
    assert result["execution_allowed"] is False and result["OperationalUse"] == "prohibited"
    assert result["coverage"]["candidate_evidence"]["sha256"] == claim["candidate_sha256"]
    item.store.event(item.config, claim, "investigation_result", result)
    assert item.store.finish(item.config, claim, "completed")["state"] == "completed"
    after, result_parts = None, []
    while True:
        page = item.store.read_investigation(item.config, claim["investigation_id"], after=after, limit=20)
        result_parts.extend(stage for stage in page["stages"] if stage["kind"] == "investigation_result")
        after = page["next"]
        if after is None:
            break
    assert len(result_parts) > 1
    assert all(part["event_sha256"] == digest(result) for part in result_parts)
    assert "".join(part["content_json_chunk"] for part in result_parts).encode("utf-8") == canonical(result)
    assert ledger.inspect_workflow(claim["investigation_id"])["api_calls"] == 11


def test_sql_server_claim_guard_and_history_use_server_time_and_lock_hints(reactive):
    item = reactive
    statements = []

    class Cursor:
        def __init__(self, connection):
            self.cursor = connection.cursor()
            self.time = False
        def execute(self, sql, parameters=()):
            statements.append(sql)
            self.time = sql == "SELECT SYSUTCDATETIME()"
            if self.time:
                return self
            if sql.startswith("SET NOCOUNT"):
                self.cursor.execute("BEGIN IMMEDIATE")
                return self
            limit = re.search(r"SELECT TOP \((\d+)\) ", sql)
            sql = re.sub(r"SELECT TOP \(\d+\) ", "SELECT ", sql).replace("dbo.", "")
            sql = re.sub(r" WITH \((?:UPDLOCK,)?HOLDLOCK\)", "", sql)
            if limit:
                sql += " LIMIT " + limit[1]
            self.cursor.execute(sql, parameters)
            return self
        def fetchone(self):
            return (item.clock[0].replace(tzinfo=None),) if self.time else self.cursor.fetchone()
        def fetchall(self):
            return self.cursor.fetchall()
        def fetchmany(self, count):
            return self.cursor.fetchmany(count)

    class Connection:
        autocommit = False
        def __init__(self):
            self.connection = sqlite3.connect(item.store.path)
        def cursor(self):
            return Cursor(self.connection)
        def commit(self):
            self.connection.commit()
        def rollback(self):
            self.connection.rollback()
        def close(self):
            self.connection.close()
    store = SqlServerWatchReactiveStore(
        Connection, clock=lambda: pytest.fail("SQL may not use caller clock"))
    claim = store.claim(item.config)
    assert claim is not None
    store.intent(item.config, claim)
    before_guard = len(statements)
    assert store.guard(item.config, claim) > 0
    collector = re.compile(r"dbo\.Watch(?:Events|Receipts|Intervals|Runs|Policies)\b")
    guard_reads = [sql for sql in statements[before_guard:] if collector.search(sql)]
    assert guard_reads and not any("HOLDLOCK" in sql for sql in guard_reads)
    store.event(item.config, claim, "stage_validated", {"output": {"summary": "SQL parity"}})
    assert store.finish(item.config, claim, "completed")["state"] == "completed"
    assert store.read_investigation(item.config, claim["investigation_id"])["stages"]
    assert store.investigations(item.config)["investigations"][0]["investigation_id"] == claim["investigation_id"]
    assert "SELECT SYSUTCDATETIME()" in statements
    assert any("WITH (UPDLOCK,HOLDLOCK)" in sql for sql in statements)
