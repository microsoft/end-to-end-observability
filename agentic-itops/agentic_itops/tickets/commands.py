"""Deterministic suggested commands. Suggestions only: nothing here is ever executed."""
from __future__ import annotations

OT_CHECKLIST = (
    "Escalate to the control room / qualified operations for physical assessment of {entity}.",
    "Share the incident-comms engineer update with the on-shift operator.",
    "Do NOT change setpoints, isolate, restart or shut down {entity} via automation (OT boundary).",
    "Obtain the authorized operating-state / change record for the onset window and attach it here.",
    "When assessed, close the investigation in the review portal so a postmortem is drafted.",
)


def reactive(entity: str, ot: bool, plan: dict) -> list[str]:
    if ot:
        return [step.format(entity=entity) for step in OT_CHECKLIST]
    target = plan.get("target_resource_id")
    action = plan.get("proposed_action") or "none"
    steps = []
    if target:
        steps += [f"az resource show --ids {target}",
                  f"az monitor activity-log list --resource-id {target} --offset 6h"]
    if action != "none":
        steps.append(f"Proposed action ({plan.get('classification', 'unclassified')}): {action} "
                     f"-- requires human approval; rollback: {plan.get('rollback', 'n/a')}")
    steps += [f"Precondition: {item}" for item in plan.get("preconditions") or []]
    return steps or [f"Review the incident for {entity}; the remediation-planner proposed no action."]


def app_reactive(result: dict, plan: dict) -> list[str]:
    """Read-only diagnostics for an Azure web-app finding (real non-prod); a human decides any change."""
    target = (result.get("gate_receipt") or {}).get("target") or plan.get("target_resource_id") or ""
    parts = target.split("/")
    group = parts[4] if len(parts) > 4 else "<resource-group>"
    steps = []
    for app in result.get("affected_apps") or [result.get("entity_name", "<app>")]:
        steps += [f"az containerapp revision list -g {group} -n {app} -o table",
                  f"az containerapp logs show -g {group} -n {app} --tail 100"]
    if target:
        steps.append(f"az monitor activity-log list --resource-id {target} --offset 6h -o table")
    steps.append(f"az monitor activity-log list -g {group} --offset 6h --query \"[?operationName.value!='']\" -o table")
    action = plan.get("proposed_action") or "none"
    if action != "none":
        steps.append(f"Agent proposal ({plan.get('classification', 'unclassified')}): {action} "
                     "-- advisory only; execution_allowed=false")
    steps.append("Compare with the rca-investigator hypotheses, then close the ticket with the confirmed cause.")
    return steps


def knowledge_gap(entity: str, symptom: str) -> list[str]:
    return [
        f"Author a runbook covering: {symptom}",
        f"Scope it to the asset class of {entity}; list safe diagnostics and escalation contacts.",
        "Submit it for knowledge approval so runbook-memory can retrieve it next time.",
    ]


def repeat_pattern(entity: str, count: int) -> list[str]:
    return [
        f"Open a problem record: {count} incidents on {entity} within 7 days.",
        "Compare the rca-investigator hypotheses across the linked incidents for a common cause.",
        "Decide whether detector thresholds or maintenance scheduling need to change.",
    ]


def postmortem_action(action: str) -> list[str]:
    return [action, "Assign an owner and due date, then mark done here when complete."]


def alert_hygiene(recommendation: dict) -> list[str]:
    return [f"Rule {recommendation.get('rule_name', '?')}: {recommendation.get('proposed_change', '')}",
            "Apply via the alert rule's owning IaC (AMBA parameters) after review; do not edit in portal."]
