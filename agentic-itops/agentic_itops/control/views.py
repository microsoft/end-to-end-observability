"""Pure view-models for the Control Center, derived from stored investigation results.

Nothing here calls a model or writes state. Stage results carry no per-agent
timestamps, so agent activity is attributed to the investigation's time.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..tickets.derive import _entity, _ot, _output, _postmortem_actions, _sentence

WATCH_PREFIX = "watch-investigation-"

# Execution order as recorded in coverage.provider_receipts; postmortem runs after closure.
AGENTS = [
    ("industry-signal-pack", "Industry Signal Pack", "Vertical context & safety rules", "#f97316", "\U0001F3ED"),
    ("triage-dedup", "Triage", "Severity & noise suppression", "#3b82f6", "\U0001F6A6"),
    ("runbook-memory", "Runbook Memory", "Have we seen this before?", "#a855f7", "\U0001F4DA"),
    ("rca-investigator", "RCA Investigator", "Ranked root-cause hypotheses", "#ec4899", "\U0001F50E"),
    ("remediation-planner", "Remediation Planner", "Reviewable plan, never executes", "#eab308", "\U0001F6E0"),
    ("incident-comms", "Incident Comms", "Audience-specific updates", "#10b981", "\U0001F4E3"),
    ("ops-orchestrator", "Ops Orchestrator", "Final summary & handoff", "#06b6d4", "\U0001F9ED"),
    ("postmortem-drafter", "Postmortem Drafter", "Blameless postmortem after closure", "#f43f5e", "\U0001F4DD"),
    ("alert-hygiene", "Alert Hygiene", "Noise backlog recommendations", "#84cc16", "\U0001F9F9"),
]
AGENT = {key: {"key": key, "name": n, "role": r, "color": c, "icon": i} for key, n, r, c, i in AGENTS}


def _time(value):
    try:
        return datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def watch_items(incidents):
    return [i for i in incidents if i["result"].get("incident_id", "").startswith(WATCH_PREFIX)]


def _first(*values):
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _chips(output):
    return [c.get("source_id", "")[:12] for c in output.get("citations") or [] if isinstance(c, dict)][:6]


def _message(key, output, result):
    """(headline, bullets) in plain English for one agent's output."""
    if key == "industry-signal-pack":
        frameworks = output.get("control_frameworks") or []
        return (_first(output.get("criticality_adjustment")),
                [p if p.lower().startswith("do not") else f"Do not: {p}"
                 for p in (output.get("additional_prohibitions") or [])[:3]]
                + ([f"Frameworks: {', '.join(frameworks)}"] if frameworks else []))
    if key == "triage-dedup":
        sev = output.get("adjusted_severity", "?")
        return (f"Severity {sev.upper()}" + (" (suppressed as noise)" if output.get("suppress") else "") + ". "
                + _first(output.get("reasoning")), [output["severity_changed_because"]]
                if output.get("severity_changed_because") else [])
    if key == "runbook-memory":
        runbooks, postmortems = output.get("runbooks") or [], output.get("postmortems") or []
        head = (f"Found {len(runbooks)} runbook(s) and {len(postmortems)} prior postmortem(s)."
                if runbooks or postmortems else "No approved runbook or postmortem matched.")
        bullets = [f"Prior lesson: {p.get('lesson')}" for p in postmortems if p.get("lesson")][:2]
        if output.get("coverage_gap"):
            bullets.append(f"Gap: {_sentence(output['coverage_gap'], 220)}")
        return head, bullets
    if key == "rca-investigator":
        hyps = output.get("hypotheses") or []
        bullets = [f"[{h.get('confidence', '?')}] {h.get('hypothesis', '')} \u2192 next: {h.get('next_check', '')}"
                   for h in hyps[:3]]
        if output.get("notable_absence"):
            bullets.append(f"Notable absence: {output['notable_absence']}")
        return f"{len(hyps)} hypothes{'is' if len(hyps) == 1 else 'es'}, ranked by confidence.", bullets
    if key == "remediation-planner":
        plan = output.get("plan") or {}
        action = plan.get("proposed_action") or "none"
        head = ("No automated action proposed." if action == "none"
                else f"Proposed ({plan.get('classification', '?')}): {action}")
        return head + " " + _sentence(plan.get("rationale", ""), 260), [
            b for b in (plan.get("follow_up"), f"Rollback: {plan['rollback']}" if plan.get("rollback")
                        and plan.get("rollback") != "not_applicable" else None) if b]
    if key == "incident-comms":
        return (_first(output.get("engineer_update")),
                [f"Executive: {output['executive_update']}"] if output.get("executive_update") else [])
    if key == "ops-orchestrator":
        return _first(output.get("summary")), [f"Handoff: {output['handoff']}"] if output.get("handoff") else []
    if key == "postmortem-drafter":
        return (_first(output.get("summary"), output.get("lesson")),
                [f"Action: {a['action']}" for a in _postmortem_actions(result)][:4]
                + ([f"Lesson: {output['lesson']}"] if output.get("lesson") else []))
    if key == "alert-hygiene":
        return (_first(output.get("executive_summary")),
                [f"{r.get('rule_name')}: {r.get('proposed_change')}" for r in output.get("recommendations") or []][:4])
    return "", []


def conversation(item):
    result = item["result"]
    turns = []
    for key, *_ in AGENTS:
        stage = (result.get("stage_results") or {}).get(key) or {}
        status = stage.get("status", "absent")
        if status == "not-triggered" or status == "absent":
            continue
        output = stage.get("output") or {}
        if key == "postmortem-drafter" and not output and result.get("postmortem_draft"):
            output = {"summary": "Postmortem drafted after the investigation was closed."}
        head, bullets = _message(key, output, result) if status == "completed" else (
            f"Stage {status}.", [str(stage.get("error") or "")][:1])
        turns.append({**AGENT[key], "status": status, "headline": head, "bullets": [b for b in bullets if b],
                      "citations": _chips(output), "gaps": (output.get("evidence_gaps") or [])[:3],
                      "raw": output})
    return turns


def storyline(item):
    result = item["result"]
    triage = _output(result, "triage-dedup")
    rb = _output(result, "runbook-memory")
    plan = (_output(result, "remediation-planner").get("plan") or {})
    rca = (_output(result, "rca-investigator").get("hypotheses") or [{}])[0]
    closed = item.get("review_state") == "closed" or bool(result.get("postmortem_draft"))
    return [
        {"label": "Detected", "text": _time_label(result.get("created_at_utc")), "tone": "info"},
        {"label": "Triaged", "text": triage.get("adjusted_severity", "?"),
         "tone": "bad" if triage.get("adjusted_severity") in ("critical", "high") else "warn"},
        {"label": "Root cause", "text": f"{rca.get('confidence', '?')} confidence", "tone": "info"},
        {"label": "Runbook", "text": "found" if rb.get("runbooks") else "gap",
         "tone": "ok" if rb.get("runbooks") else "warn"},
        {"label": "Plan", "text": "escalate (OT)" if _ot(result) else (plan.get("proposed_action") or "none"),
         "tone": "bad" if _ot(result) else "info"},
        {"label": "Comms", "text": "drafted" if _output(result, "incident-comms") else "\u2014", "tone": "ok"},
        {"label": "Outcome", "text": "postmortem" if result.get("postmortem_draft") else
         ("closed" if closed else item.get("review_state", "pending")), "tone": "ok" if closed else "warn"},
    ]


def _time_label(value):
    t = _time(value)
    return t.strftime("%b %d %H:%M UTC") if t else "?"


def investigation_card(item):
    result = item["result"]
    _, entity = _entity(result)
    return {"id": result["incident_id"], "short": result["incident_id"][len(WATCH_PREFIX):][:8],
            "entity": entity, "ot": _ot(result), "summary": _sentence(result.get("summary", ""), 160),
            "real": result.get("DataClass") == "real-nonprod", "domain": result.get("domain"),
            "severity": _output(result, "triage-dedup").get("adjusted_severity", "medium"),
            "created": result.get("created_at_utc", ""), "when": _time_label(result.get("created_at_utc")),
            "state": "postmortem" if result.get("postmortem_draft") else item.get("review_state", "pending"),
            "revision": result.get("analysis_revision")}


def agent_stats(items, now=None):
    now = now or datetime.now(timezone.utc)
    stats = {key: {**AGENT[key], "runs": 0, "completed": 0, "last": None, "last_line": ""} for key in AGENT}
    for item in sorted(items, key=lambda i: i["result"].get("created_at_utc", "")):
        result = item["result"]
        created = _time(result.get("created_at_utc"))
        for key, stage in (result.get("stage_results") or {}).items():
            if key not in stats or stage.get("status") in ("not-triggered", None):
                continue
            s = stats[key]
            if created and now - created <= timedelta(days=7):
                s["runs"] += 1
                s["completed"] += stage.get("status") == "completed"
            s["last"] = result.get("created_at_utc")
            if stage.get("status") == "completed":
                s["last_line"] = _sentence(_message(key, stage.get("output") or {}, result)[0], 110)
    for s in stats.values():
        s["rate"] = round(100 * s["completed"] / s["runs"]) if s["runs"] else None
        last = _time(s["last"])
        s["ago"] = _ago(now - last) if last else "never"
        s["live"] = bool(last and now - last <= timedelta(hours=24))
    return [stats[key] for key, *_ in AGENTS]


def _ago(delta):
    minutes = int(delta.total_seconds() // 60)
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 48 * 60:
        return f"{minutes // 60} h ago"
    return f"{minutes // 1440} d ago"


def trend(items, now=None, days=7):
    now = now or datetime.now(timezone.utc)
    start = (now - timedelta(days=days - 1)).date()
    buckets = {start + timedelta(days=n): 0 for n in range(days)}
    for item in items:
        t = _time(item["result"].get("created_at_utc"))
        if t and t.date() in buckets:
            buckets[t.date()] += 1
    return [{"label": d.strftime("%a"), "value": v} for d, v in buckets.items()]


def heatmap(items, now=None, days=7):
    """agent x hour-of-day counts over the window (attributed to investigation time)."""
    now = now or datetime.now(timezone.utc)
    grid = {key: [0] * 24 for key, *_ in AGENTS}
    for item in items:
        result = item["result"]
        t = _time(result.get("created_at_utc"))
        if not t or now - t > timedelta(days=days):
            continue
        for key, stage in (result.get("stage_results") or {}).items():
            if key in grid and stage.get("status") not in ("not-triggered", None):
                grid[key][t.hour] += 1
    peak = max([max(row) for row in grid.values()] + [1])
    level = lambda n: 0 if n == 0 else min(5, 1 + (n * 4) // peak)  # noqa: E731
    return {"rows": [{**AGENT[key], "cells": [{"n": n, "lv": level(n)} for n in grid[key]]} for key, *_ in AGENTS],
            "peak": peak, "events": sum(sum(row) for row in grid.values())}


def svg_line(points, width=720, height=180):
    values = [p["value"] for p in points] or [0]
    top = max(values + [1])
    step = width / max(len(points) - 1, 1)
    coords = [(round(i * step, 1), round(height - 20 - (v / top) * (height - 40), 1)) for i, v in enumerate(values)]
    path = " ".join(("M" if i == 0 else "L") + f"{x},{y}" for i, (x, y) in enumerate(coords))
    area = path + f" L{coords[-1][0]},{height - 20} L0,{height - 20} Z"
    return {"path": path, "area": area, "dots": coords, "labels": [p["label"] for p in points],
            "counts": values, "width": width, "height": height, "step": step}
