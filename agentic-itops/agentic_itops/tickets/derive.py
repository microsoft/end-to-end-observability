"""Derive action tickets from the agents' stored investigation results.

Pure and deterministic: the same incidents always yield the same ticket IDs,
so re-deriving on every page load never duplicates a ticket. Ticket workflow
state (status/owner/notes) lives separately in ``store.py``.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import re

from . import commands

ENTITY = re.compile(r"\b[A-Z]{2}-[A-Z]{2,6}-\d{2,4}\b")
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
REPEAT_WINDOW = timedelta(days=7)


def _id(kind: str, key: str) -> str:
    return "TK-" + hashlib.sha256(f"{kind}|{key}".encode()).hexdigest()[:10].upper()


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _output(result: dict, agent: str) -> dict:
    stage = (result.get("stage_results") or {}).get(agent) or {}
    return (stage.get("output") or {}) if stage.get("status") == "completed" else {}


def _sentence(text: str, limit: int = 140) -> str:
    first = (text or "").split(". ")[0].strip().rstrip(".")
    return first if len(first) <= limit else first[: limit - 1] + "\u2026"


def _entity(result: dict) -> tuple[str, str]:
    """(stable key, display name). Key is the gate target URN; name is the asset tag if cited."""
    key = (result.get("gate_receipt") or {}).get("target") or result.get("incident_id", "unknown")
    if result.get("entity_name"):
        return key, result["entity_name"]
    text = " ".join([_output(result, "incident-comms").get("engineer_update", ""), result.get("summary", "")])
    match = ENTITY.search(text)
    return key, match.group(0) if match else key.rsplit(":", 1)[-1][:12]


def _ot(result: dict) -> bool:
    if result.get("DataClass") == "real-nonprod":
        return False  # Azure web app watch: no physical/OT assets
    signal = _output(result, "industry-signal-pack")
    return bool(signal.get("safety_critical_asset_classes")) or any(
        "OT boundary" in item for item in signal.get("additional_prohibitions") or [])


def _postmortem_actions(result: dict) -> list[dict]:
    actions = _output(result, "postmortem-drafter").get("actions")
    if actions is None:
        draft = result.get("postmortem_draft") or {}
        try:
            actions = json.loads(draft.get("text") or "{}").get("actions")
        except (TypeError, ValueError):
            actions = None
    return [item for item in actions or [] if isinstance(item, dict) and item.get("action")]


def _base(kind, key, title, entity, severity, created, incidents, agents, recommendations, steps, **extra):
    return {"id": _id(kind, key), "kind": kind, "title": title, "entity": entity,
            "severity": severity, "created_at_utc": created, "incident_ids": incidents,
            "agents": agents, "recommendations": recommendations, "commands": steps,
            "default_status": "new", **extra}


def derive_tickets(incidents: list[dict], now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    tickets, by_entity, gaps = [], {}, {}
    for item in incidents:
        result = item["result"]
        incident_id = result["incident_id"]
        if not incident_id.startswith("watch-investigation-"):
            continue  # legacy pack/diagnostic incidents are not actionable findings
        created = result.get("created_at_utc", "")
        key, entity = _entity(result)
        ot = _ot(result)
        severity = _output(result, "triage-dedup").get("adjusted_severity") or "medium"
        plan = _output(result, "remediation-planner").get("plan") or result.get("proposal") or {}
        signal = _output(result, "industry-signal-pack")
        comms = _output(result, "incident-comms")
        recs = [r for r in (
            ("remediation-planner", plan.get("rationale")),
            ("remediation-planner", plan.get("follow_up")),
            ("industry-signal-pack", "; ".join((signal.get("additional_prohibitions") or [])[:3])),
            ("incident-comms", comms.get("engineer_update")),
        ) if r[1]]
        ticket = _base("reactive", incident_id, f"{entity}: {_sentence(result.get('summary', ''))}",
                       entity, severity, created, [incident_id],
                       ["remediation-planner", "industry-signal-pack", "incident-comms"],
                       recs, (commands.app_reactive(result, plan) if result.get("DataClass") == "real-nonprod"
                              else commands.reactive(entity, ot, plan)), ot=ot,
                       domain=result.get("domain") or (result.get("source") or {}).get("domain"),
                       review_state=item.get("review_state"), revision=result.get("analysis_revision"))
        # Revision 2 (postmortem draft) only exists after a human closed the investigation.
        if item.get("review_state") == "closed" or result.get("postmortem_draft"):
            ticket["default_status"] = "done"
        tickets.append(ticket)
        by_entity.setdefault(key, []).append((created, incident_id, entity, severity))

        for number, action in enumerate(_postmortem_actions(result)):
            tickets.append(_base(
                "postmortem-action", f"{incident_id}|{number}", _sentence(action["action"]), entity,
                "medium", created, [incident_id], ["postmortem-drafter"],
                [("postmortem-drafter", action["action"])], commands.postmortem_action(action["action"]),
                ot=ot))

        runbook = _output(result, "runbook-memory")
        if runbook and not runbook.get("runbooks") and runbook.get("coverage_gap"):
            gap = gaps.setdefault(key, {"entity": entity, "incidents": [], "created": created,
                                        "gap": runbook["coverage_gap"], "ot": ot})
            gap["incidents"].append(incident_id)
            if created >= gap["created"]:
                gap["created"], gap["gap"] = created, runbook["coverage_gap"]

        hygiene = _output(result, "alert-hygiene")
        for number, rec in enumerate(hygiene.get("recommendations") or []):
            tickets.append(_base(
                "alert-hygiene", f"{incident_id}|{rec.get('rule_name', number)}",
                f"Tune alert {rec.get('rule_name', '?')}", entity, "low", created, [incident_id],
                ["alert-hygiene"], [("alert-hygiene", rec.get("proposed_change", ""))],
                commands.alert_hygiene(rec)))

    for key, gap in gaps.items():
        tickets.append(_base(
            "knowledge-gap", key, f"Missing runbook for {gap['entity']}", gap["entity"], "medium",
            gap["created"], sorted(gap["incidents"]), ["runbook-memory"],
            [("runbook-memory", gap["gap"])], commands.knowledge_gap(gap["entity"], _sentence(gap["gap"], 200)),
            ot=gap["ot"]))

    for key, rows in by_entity.items():
        recent = sorted(r for r in rows if r[0] and now - _time(r[0]) <= REPEAT_WINDOW)
        if len(recent) >= 2:
            entity = recent[-1][2]
            worst = min((r[3] for r in recent), key=lambda s: SEVERITY_ORDER.get(s, 9))
            tickets.append(_base(
                "repeat-pattern", key, f"Repeat pattern: {len(recent)} incidents on {entity} in 7 days",
                entity, worst, recent[-1][0], [r[1] for r in recent], ["triage-dedup", "rca-investigator"],
                [("triage-dedup", f"{len(recent)} investigations on the same entity within 7 days.")],
                commands.repeat_pattern(entity, len(recent))))

    tickets.sort(key=lambda t: (t["created_at_utc"], t["id"]), reverse=True)
    return tickets
