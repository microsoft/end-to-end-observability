"""Story 94 reactive path: the same 9 registered Foundry agent versions investigate one app-watch candidate.

Evidence is the redacted, pinned app-watch snapshot; every tool answers from it (no free-form KQL,
no ARM writes). Results use the portfolio result shape so the Control Center and tickets render them.
The synthetic-scope checks of ``runtime.PortfolioRuntime`` are replaced by real-nonprod ones here;
the pinned worker path is unchanged.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import time
from typing import Any, Callable

from ..consumer.contracts import canonical, digest, iso
from ..consumer.responses import AgentEngine, AgentFailure, RuntimeAgent
from ..model_context import model_candidate
from ..portfolio_schemas import CONTRACT_VERSION, ActionPlan, validate_stage_output
from ..runtime import AGENTS, DELEGATIONS, SPECIALIST_ORDER, WorkflowContext
from .pack import OVERLAY as PACK_OVERLAY, Pack

# Agents never act on this data; proposals are advisory text for a human.
OVERLAY = {**PACK_OVERLAY, "OperationalUse": "prohibited", "execution_allowed": False}
SERIES_BINS = 12
GATE_POLICY = {"version": "appwatch-read-only-v1", "execution_allowed": False,
               "rule": "every proposal is denied automatic execution; a human reviews it as a ticket"}
INDUSTRY = "public_sector"
POSTMORTEM, HYGIENE = "postmortem-drafter", "alert-hygiene"


class InvestigationError(RuntimeError):
    pass


def _rows_for(snapshot: dict, signal: str, entity: dict, since: str) -> list[dict]:
    rows = []
    for row in snapshot.get("signals", {}).get(signal, []):
        if all(str(row.get(k) or "") == str(v or "") for k, v in entity.items()) and str(row.get("bin", ""))[:19] >= since:
            rows.append(row)
    return sorted(rows, key=lambda r: str(r.get("bin")))


def build_case(pack: Pack, candidate: dict, snapshot: dict) -> dict:
    """Immutable case document: candidate + bounded evidence rows, each with a citable EventId."""
    app = candidate["app"]
    findings = candidate["findings"] if candidate["trigger"] == "alert" else [
        f for f in candidate["findings"] if f["app"] == app]
    apps = sorted({app} | {f["app"] for f in findings})
    end = datetime.fromisoformat(snapshot["window"]["end"].replace("Z", "+00:00"))
    since = iso(end - pack.bin * SERIES_BINS)[:19]
    rows: list[dict] = []
    seen: set[str] = set()

    def add(kind: str, subject: str, payload: dict) -> None:
        row = {"Kind": kind, "App": subject, "Payload": payload}
        row["EventId"] = "zv-" + digest(row)[:20]
        if row["EventId"] not in seen:
            seen.add(row["EventId"])
            rows.append(row)

    if candidate.get("alert"):
        add("fired_alert", app, candidate["alert"])
    for finding in findings:
        add("detector_finding", finding["app"], {k: finding[k] for k in (
            "signal", "entity", "severity", "bins", "evidence", "baseline_bins")})
        signal = "console" if finding["signal"] == "console" else finding["signal"]
        for row in _rows_for(snapshot, signal, finding["entity"], since):
            add("signal_bin", finding["app"], {"signal": signal, **row})
    for sample in snapshot.get("console_samples", []):
        if sample.get("app") in apps:
            add("console_signature", sample["app"], sample)
    for change in (candidate.get("changes") or snapshot.get("changes", []))[:10]:
        add("resource_change", str(change.get("target", "")).rstrip("/").split("/")[-1], change)
    for alert in snapshot.get("alerts", [])[:5]:
        add("fired_alert", str(alert.get("alertName", "")), alert)
    if snapshot.get("errors"):
        add("collection_gap", app, {"errors": snapshot["errors"]})
    if not rows:
        raise InvestigationError("candidate has no evidence rows")
    target_id = pack.resource_id(app)
    identity = "watch-investigation-" + digest(["appwatch", pack.id, candidate["candidate_id"]])
    return {
        "schema_version": "1", "incident_id": identity, "incident_fingerprint": identity,
        "source": {"producer_key": "appwatch:" + pack.id, "run_id": pack.sha256,
                   "domain": pack.document["domain"], "surfaces": ["azure_app"]},
        "target": {"kind": "azure_resource", "id": target_id, "name": app, "component": "app_watch_signal_pack",
                   "resource_group": pack.document["resource_group"]},
        "trigger": {"kind": "fired_alert" if candidate["trigger"] == "alert" else "detector_breach",
                    "candidate_id": candidate["candidate_id"], "created_at": candidate["created_at"]},
        "severity": candidate["severity"], "affected_apps": apps,
        "detector": {"policy_id": pack.id, "policy_sha256": pack.sha256,
                     "rule": f"breach in {pack.document['consecutive_bins']} consecutive "
                             f"{pack.document['bin_minutes']}-min bins vs a {pack.document['baseline_bins']}-bin baseline"},
        "observed_lifecycle": "active", "window": snapshot["window"],
        "evidence_snapshot": candidate["evidence"],
        "evidence_refs": [{"event_id": r["EventId"], "event_key": r["Kind"], "source_sha256": digest(r)} for r in rows],
        "observations": rows,
        "observation_projection": "redacted app-watch snapshot rows (fixed signal pack; no AppGenAIContent)",
        **OVERLAY,
    }


class AppContext(WorkflowContext):
    def model_input(self) -> dict:
        case = self.candidate
        return {
            "industry": INDUSTRY,
            "industry_note": ("Zava Learning is an education/learning SaaS web app; public_sector is the closest "
                              "supported industry value. There are no OT, physical or safety-instrumented assets."),
            "incident": model_candidate(case),
            "trusted_incident_identity": self.incident_identity(),
            "validated_stages": self.stages, "gate_receipt": self.gate_receipt,
            "required_specialist_order": list(SPECIALIST_ORDER),
            "coordinator_progress": self.coordinator_progress(),
            "no_action_gate_result": "not_evaluated; execution remains prohibited",
            "root_hypotheses_rule": "Copy validated RCA hypotheses exactly, without additions or rewriting.",
            "trigger_provenance": case["trigger"],
            "knowledge_scope_rule": "No approved runbooks are indexed for this domain yet; an empty retrieval is expected.",
            "investigation_rule": "Preserve the bound deterministic detector breach or fired alert.",
            "prototype_scope_rule": (
                "This is a REAL non-production Azure web application (Azure Container Apps, Application Gateway, "
                "PostgreSQL, Key Vault, NSGs) in resource group " + case["target"]["resource_group"] + ". Entities are "
                "Azure resources identified by ARM resource ID, not physical assets. Evidence is redacted Log "
                "Analytics / Resource Graph data from a fixed signal pack. IsSynthetic=false is expected. You are "
                "read-only and advisory: execution_allowed=false, and any proposed action is reviewed by a human as "
                "a ticket. A remediation target may be any resource in this resource group. Return completed when "
                "the supplied rows support this stage's output; reserve insufficient_evidence for missing or "
                "contradictory rows that output needs."),
            **OVERLAY,
        }


def _relax(schema: Any) -> Any:
    """Tool output contracts pin the synthetic overlay; accept the real-nonprod overlay locally."""
    if isinstance(schema, dict):
        out = {}
        for key, value in schema.items():
            if key == "properties" and isinstance(value, dict):
                props = {k: _relax(v) for k, v in value.items()}
                if "IsSynthetic" in props:
                    props["IsSynthetic"] = {"type": "boolean"}
                if "OperationalUse" in props:
                    props["OperationalUse"] = {"type": "string"}
                for name in ("query_type", "index_name"):
                    if name in props:
                        props[name] = {"type": "string", "minLength": 1}
                if "documents" in props:
                    props.setdefault("reason", {"type": "string"})
                props.setdefault("DataClass", {"type": "string"})
                out[key] = props
            else:
                out[key] = _relax(value)
        return out
    if isinstance(schema, list):
        return [_relax(v) for v in schema]
    return schema


def app_agents(agents: dict[str, RuntimeAgent]) -> dict[str, RuntimeAgent]:
    rebound = {}
    for name, agent in agents.items():
        definition = agent.definition
        definition["function_outputs"] = {k: _relax(v) for k, v in definition["function_outputs"].items()}
        rebound[name] = RuntimeAgent(agent.reference, canonical(definition))
    return rebound


class AppBackends:
    """Answers every mediated tool from the immutable case; never queries or changes Azure."""

    def __init__(self, portfolio, pack: Pack):
        self.portfolio, self.pack = portfolio, pack

    def __call__(self, agent: str, function: str, arguments: dict, context: WorkflowContext) -> dict:
        if arguments != {}:
            raise AgentFailure("models may not supply trusted backend arguments")
        functions = {item.name: item for item in self.portfolio.functions_for(agent)}
        if function not in functions:
            raise AgentFailure("function is not declared for this exact agent")
        requirement = functions[function]
        if requirement.source_tool == "search_knowledge":
            return {"status": "complete", "snapshot_id": "appwatch-" + self.pack.id, "query_type": "none",
                    "index_name": "none (domain not indexed)", "request_id": "appwatch-no-index",
                    "embedding_request_id": "appwatch-no-embedding", "documents": [], "rejected_documents": [],
                    "reason": "no runbooks are approved for the zava-learning domain yet", **OVERLAY}
        return self.call(requirement.backend_operation, context)

    def call(self, operation: str, context: WorkflowContext) -> dict:
        case = context.candidate
        rows = case["observations"]
        by_kind = lambda *kinds: [r for r in rows if r["Kind"] in kinds]  # noqa: E731
        source = {**case["source"], "workspace_id": self.pack.document["workspace_id"]}
        if operation == "normalizeSignals":
            return {"incidents": [{k: case[k] for k in ("incident_id", "severity", "target", "trigger",
                                                         "affected_apps", "detector", "window")}],
                    "failures": [], "report": {"status": "normalized_app_watch_candidate",
                                               "trigger_provenance": case["trigger"],
                                               "observation_count": len(rows), "candidate_sha256": digest(case)},
                    **OVERLAY}
        if operation == "runKqlQuery":
            return {"status": "immutable_query_evidence", "table": "app-watch snapshot",
                    "columns": ["EventId", "Kind", "App", "Payload"],
                    "rows": [[r["EventId"], r["Kind"], r["App"], r["Payload"]] for r in rows],
                    "row_count": len(rows), "source": source,
                    "query_authority": f"fixed signal pack {self.pack.id} ({self.pack.sha256[:12]}); no arbitrary KQL",
                    **OVERLAY}
        if operation == "getResourceContext":
            return {"status": "found", "found": True, "target": case["target"]["id"], "source": source,
                    "resources": [{"id": self.pack.resource_id(app), "name": app,
                                   "resource_group": self.pack.document["resource_group"]}
                                  for app in case["affected_apps"]],
                    "environment": "non-production", "criticality": "unknown (no CMDB record)", **OVERLAY}
        if operation == "getRecentChanges":
            changes = by_kind("resource_change")
            return {"status": "found" if changes else "no_changes_in_6h", "target": case["target"]["id"],
                    "source": source, "changes": changes,
                    "coverage": "Azure Resource Graph resourcechanges for the resource group, last 6 h", **OVERLAY}
        if operation == "evaluateChangeRequest":
            receipt = context.gate_receipt
            if receipt is None or receipt.get("effect") == "not_evaluated":
                return {"status": "deferred", "reason": "No finalized action proposal; execution remains prohibited."}
            return receipt
        if operation == "analyzeAlertHygiene":
            alerts = by_kind("fired_alert")
            return {"status": "insufficient_alert_history", "reason": "only alerts fired in the last 2 h are pinned",
                    "detector_policy": case["detector"], "observed_transition_count": len(alerts),
                    "observed_transitions": alerts, "rule_noise_scores": [],
                    "estimated_volume_reduction_pct": None, "intervention_or_auto_resolution_proven": False,
                    **OVERLAY}
        if operation == "get_observation_context":
            return {"status": "evidence_context", "reason": "redacted_app_watch_snapshot_rows", "source": source,
                    "evidence": rows, **OVERLAY}
        if operation == "get_platform_context":
            platform = by_kind("fired_alert", "resource_change", "collection_gap")
            return {"status": "evidence_context" if platform else "not_applicable",
                    "reason": "fired alerts, resource changes and collection gaps from the pinned snapshot",
                    "source": source, "evidence": platform, **OVERLAY}
        raise AgentFailure("operation is not in the reviewed backend registry")


class AppInvestigator:
    """Runs the same orchestration order as PortfolioRuntime.analyze over a real-nonprod case."""

    def __init__(self, agents, transport, ledger, portfolio, pack: Pack, *,
                 guard: Callable[[], None] = lambda: None, contract_version: str | None = None,
                 event_sink: Callable[[str, dict], None] | None = None):
        if set(agents) != set(AGENTS):
            raise InvestigationError("all nine registered agents must be bound")
        self.agents, self.transport, self.ledger = app_agents(agents), transport, ledger
        self.portfolio, self.pack, self.guard, self.event_sink = portfolio, pack, guard, event_sink
        self.contract_version = contract_version or portfolio.contract_version
        self.backends = AppBackends(portfolio, pack)
        self.policy_hash = digest(GATE_POLICY)

    def _validate(self, name: str, value: dict, context: AppContext) -> None:
        validated = validate_stage_output(name, value, known_citations=context.citation_ids,
                                          contract_version=self.contract_version)
        events = {item["event_id"]: item for item in context.candidate["evidence_refs"]}
        for citation in value["citations"]:
            if citation["revision"] is not None and citation["revision"] != events[citation["source_id"]]["source_sha256"]:
                raise AgentFailure("observation citation cannot claim a knowledge document revision")
        if name == "rca-investigator" and not value["hypotheses"] and not value["notable_absence"].strip():
            raise AgentFailure("an empty RCA requires explicit notable absence")
        if isinstance(validated.plan, ActionPlan):
            prefix = f"/subscriptions/{self.pack.document['subscription_id']}/resourceGroups/{self.pack.document['resource_group']}/"
            if not value["plan"]["target_resource_id"].lower().startswith(prefix.lower()):
                raise AgentFailure("planner target is outside the watched resource group")
            if value["plan"]["source_runbook"] is not None:
                raise AgentFailure("planner cited a runbook that no approved retrieval returned")
        if name == "ops-orchestrator":
            progress = context.coordinator_progress()
            if not progress["final_output_allowed"]:
                raise AgentFailure(
                    "coordinator finished before all specialist/gate stages: "
                    f"missing_stages={','.join(progress['remaining_specialist_stages']) or 'none'}; "
                    f"gate_receipt_present={progress['gate_receipt_present']}")
            proposal = context.stages["remediation-planner"]["plan"]
            if (value["proposed_action"] != proposal["proposed_action"]
                    or value["gate_decision"] != context.gate_receipt["effect"]
                    or value["hypotheses"] != context.stages["rca-investigator"]["hypotheses"]):
                raise AgentFailure("coordinator rewrote the validated proposal, gate or RCA")

    def _gate(self, context: AppContext) -> dict:
        proposal = context.stages["remediation-planner"]["plan"]
        none = proposal["proposed_action"] == "none"
        receipt = {
            "effect": "not_evaluated" if none else "deny",
            "reason": "no_action_proposed" if none else "app_watch_read_only_human_review_required",
            "evaluated_at": iso(datetime.now(timezone.utc)), "workflow_id": context.workflow_id,
            "proposal_sha256": digest(proposal), "evidence_sha256": digest(context.candidate["evidence_refs"]),
            "policy_sha256": self.policy_hash, "target": context.candidate["target"]["id"],
            "audit_id": "appwatch-gate-" + context.workflow_id[:24], "policy_version": GATE_POLICY["version"],
            **OVERLAY,
        }
        receipt["receipt_sha256"] = digest(receipt)
        return receipt

    def analyze(self, case: dict) -> dict:
        workflow_id = digest(["appwatch-investigation-v1", case["incident_id"]])
        context = AppContext(workflow_id, case, contract_version=self.contract_version)
        self.ledger.open_workflow(workflow_id)
        engine: AgentEngine

        def dispatch(agent_name, function_name, arguments):
            if function_name in DELEGATIONS:
                if agent_name != "ops-orchestrator" or arguments:
                    raise AgentFailure("delegation is restricted to the actual coordinator")
                completed = [n for n in SPECIALIST_ORDER if n in context.stages]
                expected = SPECIALIST_ORDER[len(completed)] if len(completed) < 4 else None
                target = DELEGATIONS[function_name]
                if target != expected:
                    raise AgentFailure("coordinator violated the required specialist order")
                if target == "incident-comms" and context.gate_receipt is None:
                    raise AgentFailure("communications require the finalized planner gate receipt")
                output = engine.invoke(target, context.model_input())
                context.stages[target] = output
                if target == "remediation-planner":
                    self.guard()
                    context.gate_receipt = self._gate(context)
                return output
            return self.backends(agent_name, function_name, arguments, context)

        engine = AgentEngine(self.agents, self.transport, self.ledger, workflow_id, dispatch,
                             lambda name, value: self._validate(name, value, context), self.guard,
                             continuation_context=lambda: {
                                 "trusted_incident_identity": context.incident_identity(),
                                 "gate_receipt": context.gate_receipt,
                                 "coordinator_progress": context.coordinator_progress()},
                             citation_scope=lambda: context.citation_ids, event_sink=self.event_sink,
                             citation_retries=1)
        started = time.monotonic()
        for name in ("industry-signal-pack", "triage-dedup"):
            context.stages[name] = engine.invoke(name, context.model_input())
        context.stages["ops-orchestrator"] = engine.invoke("ops-orchestrator", context.model_input())
        completed = all(value["status"] == "completed" for value in context.stages.values())
        result = {
            "schema_version": "1", "result_id": workflow_id, "workflow_id": workflow_id,
            "incident_id": case["incident_id"], "analysis_revision": 1,
            "status": "completed" if completed else "incomplete", "source": case["source"],
            "evidence_refs": [{"evidence_id": r["event_id"], "sha256": r["source_sha256"], "verified": True}
                              for r in case["evidence_refs"]],
            "stage_results": {
                name: {"status": "completed" if output["status"] == "completed" else "incomplete",
                       "output": output, "agent_version": self.agents[name].reference.version,
                       "evidence_refs": [ref["source_id"] for ref in output["citations"]]}
                for name, output in context.stages.items()},
            "versions": {**{n: a.reference.version for n, a in self.agents.items()},
                         "gate_policy_sha256": self.policy_hash, "budget_policy_sha256": self.ledger.limits.sha256,
                         "portfolio_sha256": self.portfolio.content_sha256, "pack_sha256": self.pack.sha256},
            "created_at_utc": iso(datetime.now(timezone.utc)), "observed_lifecycle": "active",
            "summary": context.stages["ops-orchestrator"]["summary"],
            "proposal": context.stages["remediation-planner"]["plan"], "gate_receipt": context.gate_receipt,
            "coverage": {"candidate_evidence": case["evidence_snapshot"], "trigger": case["trigger"],
                         "provider_receipts": engine.receipts, "duration_seconds": round(time.monotonic() - started, 1)},
            "entity_name": case["target"]["name"], "domain": case["source"]["domain"],
            "affected_apps": case["affected_apps"], "trigger": case["trigger"], "severity": case["severity"],
            **OVERLAY,
        }
        if self.contract_version == CONTRACT_VERSION:
            forbidden = {"incident_fingerprint", "incident_id", "workflow_id", "trusted_identity"}
            if any(forbidden & set(stage["output"]) for stage in result["stage_results"].values()):
                raise AgentFailure("analytical payload cannot supply application identity")
            identity = {"schema_version": "1", "contract_version": CONTRACT_VERSION,
                        "authority": "immutable_candidate", "workflow_id": workflow_id,
                        "incident_id": case["incident_id"], "incident_fingerprint": case["incident_fingerprint"],
                        "candidate_evidence": case["evidence_snapshot"]}
            result["schema_version"] = "2"
            result["versions"]["output_contract_version"] = CONTRACT_VERSION
            result["trusted_identity"] = identity
            for stage in result["stage_results"].values():
                stage["identity_sha256"] = digest(identity)
        for name in (POSTMORTEM, HYGIENE):
            result["stage_results"][name] = {"status": "not-triggered", "triggered": False}
        return result


def covered_apps(candidate: dict) -> set[str]:
    return {candidate["app"]} | ({f["app"] for f in candidate["findings"]} if candidate["trigger"] == "alert" else set())


def investigate_pending(store, run_factory: Callable[[], Callable[[dict, dict], dict]], now: datetime | None = None, *,
                        daily_max: int = 100, dedupe_minutes: int = 60, time_budget_seconds: float = 600,
                        stale_minutes: int = 30) -> list[dict]:
    """Investigate queued candidates oldest-first; one investigation per fault (dedupe window)."""
    import json
    now = now or datetime.now(timezone.utc)
    started = time.monotonic()
    run = None
    ledger = json.loads(store.get("investigations.json") or b"{}")
    recent = ledger.setdefault("recent", [])
    days = ledger.setdefault("days", {})
    today = now.strftime("%Y-%m-%d")
    candidates = [json.loads(store.get(name)) for name in store.list("candidates/")]
    for c in candidates:
        if c["status"] == "investigating" and now - _at(c.get("investigation_started_at")) > timedelta(minutes=stale_minutes):
            c.update(status="failed", error="investigation did not finish (host stopped)")
            store.put(f"candidates/{c['candidate_id']}.json", canonical(c))
    queued = sorted((c for c in candidates if c["status"] == "queued"), key=lambda c: c["created_at"])
    outcomes = []
    for c in queued:
        if time.monotonic() - started > time_budget_seconds:
            break
        window = now - timedelta(minutes=dedupe_minutes)
        duplicate = next((r for r in recent if _at(r["at"]) >= window and set(r["apps"]) & covered_apps(c)), None)
        if duplicate:
            c.update(status="suppressed_duplicate", duplicate_of=duplicate["incident_id"])
            store.put(f"candidates/{c['candidate_id']}.json", canonical(c))
            outcomes.append({"candidate": c["candidate_id"], "status": c["status"]})
            continue
        if days.get(today, 0) >= daily_max:
            outcomes.append({"candidate": c["candidate_id"], "status": "deferred_daily_cap"})
            break
        c.update(status="investigating", investigation_started_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
        store.put(f"candidates/{c['candidate_id']}.json", canonical(c))
        days[today] = days.get(today, 0) + 1
        snapshot = json.loads(store.get(c["evidence"]["snapshot"]))
        try:
            run = run or run_factory()
            result = run(c, snapshot)
            store.put(f"results/{c['candidate_id']}.json", canonical(result))
            c.update(status=result["status"], incident_id=result["incident_id"])
            recent.insert(0, {"incident_id": result["incident_id"], "apps": sorted(covered_apps(c)),
                              "at": result["created_at_utc"]})
        except Exception as exc:  # recorded on the candidate; the next candidate still runs
            c.update(status="budget_exhausted" if type(exc).__name__ == "BudgetExceeded" else "failed",
                     error=f"{type(exc).__name__}: {str(exc)[:500]}")
        store.put(f"candidates/{c['candidate_id']}.json", canonical(c))
        ledger["recent"] = recent[:100]
        ledger["days"] = {k: v for k, v in days.items() if k >= (now - timedelta(days=7)).strftime("%Y-%m-%d")}
        store.put("investigations.json", canonical(ledger))
        outcomes.append({"candidate": c["candidate_id"], "status": c["status"], "error": c.get("error")})
        if c["status"] == "budget_exhausted":
            break
    return outcomes


def _at(value: str | None) -> datetime:
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# ---- live wiring (Function host) -------------------------------------------------------------
RUNTIME_FILES = ("bindings.json", "registration-receipt.json", "runtime.json")
LEDGER_BLOB = "ledger/budget.sqlite"


def budget_limits(monthly_usd: int, pricing_reference: str):
    from ..consumer.budget import BudgetLimits
    context, output = 262144, 8192
    return BudgetLimits(
        policy_version=f"appwatch-zava-bounded-{monthly_usd}usd-v1", pricing_reference=pricing_reference,
        model_context_tokens=context, max_output_tokens=output, input_nanodollars_per_token=550,
        output_nanodollars_per_token=1980, monthly_nanodollars=monthly_usd * 10 ** 9,
        workflow_tokens=30 * (context + output), api_calls=30, tool_calls=24, deadline_seconds=900)


class SyncedLedger:
    """SQLite budget ledger persisted as one blob; the investigate timer is a singleton."""

    def __init__(self, store, path):
        self.store, self.path = store, path

    def pull(self) -> None:
        data = self.store.get(LEDGER_BLOB)
        if data:
            self.path.write_bytes(data)
        elif self.path.exists():
            self.path.unlink()

    def push(self) -> None:
        if self.path.exists():
            self.store.put(LEDGER_BLOB, self.path.read_bytes())

    def ledger(self, limits, scope: str):
        import sqlite3
        from ..consumer.budget import BudgetLedger
        ledger = BudgetLedger(lambda: sqlite3.connect(self.path), limits, scope, dialect="sqlite-local-test")
        ledger.migrate()
        ledger.ensure_month_limit()
        return ledger


def bind_agents(root):
    """The exact registered versions (receipt) over the portfolio they were registered from."""
    import json
    from ..portfolio import compile_portfolio
    from ..runtime import bind_runtime_agents
    runtime = root / ".runtime"
    receipt = json.loads((runtime / "registration-receipt.json").read_text(encoding="utf-8"))
    portfolio = compile_portfolio(root, json.loads((runtime / "bindings.json").read_text(encoding="utf-8")),
                                  mode="trusted_dispatch")
    if portfolio.content_sha256 != receipt["portfolio_sha256"] or receipt["status"] != "registered_and_read_back":
        raise InvestigationError("packaged portfolio differs from the registered agent versions")
    return portfolio, bind_runtime_agents(portfolio, receipt["versions"]), receipt


def live_run(root, store, pack: Pack, credential, environment, log: Callable[[str], None] = lambda _: None):
    """Returns run(candidate, snapshot) -> result for investigate_pending, and a status snapshot."""
    import json
    import tempfile
    from pathlib import Path
    from azure.ai.projects import AIProjectClient
    from ..consumer.responses import OpenAIResponsesTransport
    endpoint = environment["ITOPS_PROJECT_ENDPOINT"]
    portfolio, agents, receipt = bind_agents(root)
    if receipt["project_endpoint"].rstrip("/") != endpoint.rstrip("/"):
        raise InvestigationError("registered agents live in a different Foundry project")
    pricing = json.loads((root / ".runtime" / "runtime.json").read_text(encoding="utf-8"))["budget"]["pricing_reference"]
    limits = budget_limits(int(environment.get("ITOPS_APPWATCH_MONTHLY_USD", "100")), pricing)
    synced = SyncedLedger(store, Path(tempfile.gettempdir()) / "appwatch-budget.sqlite")
    synced.pull()
    ledger = synced.ledger(limits, "appwatch-" + pack.id)
    synced.push()

    def run(candidate: dict, snapshot: dict) -> dict:
        case = build_case(pack, candidate, snapshot)
        store.put(f"cases/{candidate['candidate_id']}.json", canonical(case))
        events: list[dict] = []

        def sink(kind, payload):
            events.append({"kind": kind, "agent": payload.get("agent"), "at": iso(datetime.now(timezone.utc))})
            log(f"appwatch agent event {kind} {payload.get('agent')}")

        try:
            with AIProjectClient(endpoint=endpoint, credential=credential, retry_total=0,
                                 connection_timeout=10, read_timeout=120) as project:
                with project.get_openai_client() as client:
                    transport = OpenAIResponsesTransport(client, final_response_required=lambda: (
                        ledger.inspect_workflow(workflow).get("api_calls", 0) >= limits.api_calls))
                    investigator = AppInvestigator(agents, transport, ledger, portfolio, pack, event_sink=sink)
                    workflow = digest(["appwatch-investigation-v1", case["incident_id"]])
                    result = investigator.analyze(case)
        finally:
            synced.push()
        result["coverage"]["events"] = events
        result["coverage"]["budget"] = ledger.inspect_workflow(result["workflow_id"])
        return result

    return run, ledger

