from datetime import datetime, timezone
import json

from agentic_itops.review.auth import Principal
from agentic_itops.tickets import derive_tickets
from agentic_itops.tickets.app import create_app
from agentic_itops.tickets.store import TicketStore

NOW = datetime(2026, 9, 26, 18, 0, tzinfo=timezone.utc)
TARGET = "urn:agentic-itops:synthetic-entity:abc"


def stage(output):
    return {"status": "completed", "output": output}


def incident(suffix, created, *, closed=False, postmortem=False, runbooks=()):
    stages = {
        "triage-dedup": stage({"adjusted_severity": "high"}),
        "remediation-planner": stage({"plan": {"proposed_action": "none", "classification": "none",
                                               "rationale": "No approved runbook.", "follow_up": "Escalate.",
                                               "target_resource_id": None, "preconditions": []}}),
        "industry-signal-pack": stage({"additional_prohibitions": [
            "Do not automate any action inside the OT boundary."], "safety_critical_asset_classes": []}),
        "incident-comms": stage({"engineer_update": "Midstream gas compressor 001 (entity MS-COMP-001) deviates."}),
        "runbook-memory": stage({"runbooks": list(runbooks), "coverage_gap": "No runbook for compressor vibration."}),
        "alert-hygiene": {"status": "not-triggered", "output": None},
        "postmortem-drafter": stage({"actions": [{"action": "Obtain the change record.", "owner": None}]})
        if postmortem else {"status": "not-triggered", "output": None},
    }
    return {"review_state": "closed" if closed else "pending", "result": {
        "incident_id": f"watch-investigation-{suffix}", "created_at_utc": created, "analysis_revision": 1,
        "summary": "A synthetic compressor deviation. More text.", "gate_receipt": {"target": TARGET},
        "stage_results": stages}}


INCIDENTS = [incident("a", "2026-09-26T02:39:41Z", closed=True, postmortem=True),
             incident("b", "2026-09-26T15:51:36Z")]
LEGACY = {"review_state": "pending", "result": {**incident("x", "2026-09-26T01:00:00Z")["result"],
                                                  "incident_id": "pack-incident-1"}}


def test_legacy_non_watch_incidents_are_ignored():
    assert derive_tickets([LEGACY], NOW) == []


def test_derives_all_ticket_kinds_deterministically():
    tickets = derive_tickets(INCIDENTS, NOW)
    kinds = sorted(t["kind"] for t in tickets)
    assert kinds == ["knowledge-gap", "postmortem-action", "reactive", "reactive", "repeat-pattern"]
    assert [t["id"] for t in derive_tickets(INCIDENTS, NOW)] == [t["id"] for t in tickets]
    reactive = {t["incident_ids"][0]: t for t in tickets if t["kind"] == "reactive"}
    closed = reactive["watch-investigation-a"]
    assert closed["entity"] == "MS-COMP-001" and closed["ot"] and closed["default_status"] == "done"
    assert any("control room" in c for c in closed["commands"])
    assert ("remediation-planner", "No approved runbook.") in closed["recommendations"]
    gap = next(t for t in tickets if t["kind"] == "knowledge-gap")
    assert gap["incident_ids"] == ["watch-investigation-a", "watch-investigation-b"]


def test_no_gap_when_runbook_exists_and_no_repeat_outside_window():
    tickets = derive_tickets([incident("a", "2026-09-10T00:00:00Z", runbooks=[{"id": "r"}]),
                              incident("b", "2026-09-26T15:00:00Z", runbooks=[{"id": "r"}])], NOW)
    assert sorted(t["kind"] for t in tickets) == ["reactive", "reactive"]


class Repo:
    def __init__(self):
        self.calls = []

    def list_incidents(self, scopes, domains=frozenset()):
        self.calls.append((scopes, domains))
        return INCIDENTS


class Auth:
    roles = frozenset({"Analyst"})

    def authenticate(self, request):
        return Principal("caef45e0-0b85-4991-a3df-eaba0359e71f", self.roles, "easyauth")


def app(roles=frozenset({"Analyst"})):
    auth = Auth()
    auth.roles = roles
    return create_app({"TESTING": True, "PUBLIC_ORIGIN": "https://tickets.example", "SECRET_KEY": "x" * 40,
                       "TEST_AUTHENTICATOR": auth}, repository=Repo(), store=TicketStore(":memory:"),
                      domain_entitlements={"caef45e0-0b85-4991-a3df-eaba0359e71f": {("p", "midstream")}})


def test_board_detail_and_update_with_csrf():
    client = app().test_client()
    board = client.get("/")
    assert board.status_code == 200 and b"MS-COMP-001" in board.data
    ticket = json.loads(client.get("/api/tickets").data)["tickets"][0]
    page = client.get(f"/tickets/{ticket['id']}")
    assert page.status_code == 200
    csrf = page.data.split(b'name="csrf" value="')[1].split(b'"')[0].decode()
    denied = client.post(f"/tickets/{ticket['id']}", data={"status": "done", "csrf": csrf})
    assert denied.status_code == 403
    saved = client.post(f"/tickets/{ticket['id']}", data={"status": "in_progress", "owner": "ops",
                                                        "note": "paged", "csrf": csrf},
                        headers={"Origin": "https://tickets.example"})
    assert saved.status_code == 303
    updated = next(t for t in json.loads(client.get("/api/tickets").data)["tickets"] if t["id"] == ticket["id"])
    assert updated["status"] == "in_progress" and updated["owner"] == "ops"
    assert b"paged" in client.get(f"/tickets/{ticket['id']}").data


def test_viewer_is_read_only():
    client = app(frozenset({"Viewer"})).test_client()
    ticket = json.loads(client.get("/api/tickets").data)["tickets"][0]
    assert b"read-only" in client.get(f"/tickets/{ticket['id']}").data
    assert client.post(f"/tickets/{ticket['id']}", data={"status": "done"},
                       headers={"Origin": "https://tickets.example"}).status_code == 403
