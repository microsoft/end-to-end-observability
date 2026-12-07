from datetime import datetime, timezone
import json

import pytest

from agentic_itops.control import views
from agentic_itops.control.app import create_app
from agentic_itops.control.qa import QaLedger
from agentic_itops.tickets.store import TicketStore
from tests.test_tickets import INCIDENTS, LEGACY, Auth

NOW = datetime(2026, 9, 26, 18, 0, tzinfo=timezone.utc)
OID = "caef45e0-0b85-4991-a3df-eaba0359e71f"
ORIGIN = "https://control.example"


def rich(item):
    result = json.loads(json.dumps(item["result"]))
    result["stage_results"]["rca-investigator"] = {"status": "completed", "output": {
        "hypotheses": [{"hypothesis": "Bearing wear", "confidence": "medium", "next_check": "Check vibration trend",
                        "evidence": []}], "notable_absence": "No maintenance record.",
        "citations": [{"source_id": "abcdef0123456789"}]}}
    result["stage_results"]["ops-orchestrator"] = {"status": "completed", "output": {
        "summary": "Escalate to the control room.", "handoff": "Shift lead"}}
    return {**item, "result": result}


ITEMS = [rich(i) for i in INCIDENTS]


class Repo:
    def list_incidents(self, scopes, domains=frozenset()):
        return ITEMS + [LEGACY]


class Answerer:
    def __init__(self):
        self.calls = []

    def __call__(self, question, context):
        self.calls.append((question, json.loads(context)))
        return "RCA Investigator: bearing wear is the leading hypothesis.", 1000, 200


class Monitor:
    def snapshot(self):
        return {"source": {"ready": True, "phase": "running", "session_id": "12345678abcd"},
                "budget": {"spent_usd": 3.5, "cap_usd": 200.0},
                "watches": [{"watch_id": "midstream-compressor-v1", "status": {
                    "current_execution_authorized": True, "counts": {"completed": 2}},
                    "runs": [{"created_at": "2026-09-26T15:50:00Z", "state": "completed", "call_count": 7}]}]}


def make(tmp_path, roles=frozenset({"Analyst"}), answerer=None, daily=40):
    auth = Auth()
    auth.roles = roles
    return create_app({"TESTING": True, "PUBLIC_ORIGIN": ORIGIN, "SECRET_KEY": "x" * 40, "TEST_AUTHENTICATOR": auth,
                       "REVIEW_ORIGIN": "https://review.example"}, repository=Repo(),
                      store=TicketStore(":memory:"), ledger=QaLedger(str(tmp_path / "qa.db"), 100, daily),
                      answerer=answerer, monitor=Monitor())


def test_views_are_plain_english_and_ordered():
    turns = views.conversation(ITEMS[1])
    keys = [t["key"] for t in turns]
    assert keys == ["industry-signal-pack", "triage-dedup", "runbook-memory", "rca-investigator",
                    "remediation-planner", "incident-comms", "ops-orchestrator"]
    rca = next(t for t in turns if t["key"] == "rca-investigator")
    assert rca["headline"].startswith("1 hypothesis") and "Bearing wear" in rca["bullets"][0]
    assert rca["citations"] == ["abcdef012345"]
    story = {s["label"]: s for s in views.storyline(ITEMS[1])}
    assert story["Plan"]["text"] == "escalate (OT)" and story["Runbook"]["text"] == "gap"
    stats = {s["key"]: s for s in views.agent_stats(ITEMS, NOW)}
    assert stats["triage-dedup"]["runs"] == 2 and stats["triage-dedup"]["rate"] == 100
    assert stats["alert-hygiene"]["runs"] == 0 and stats["postmortem-drafter"]["runs"] == 1
    heat = views.heatmap(ITEMS, NOW)
    assert heat["events"] == sum(s["runs"] for s in stats.values())
    assert sum(p["value"] for p in views.trend(ITEMS, NOW)) == 2


@pytest.mark.parametrize("path, needle", [
    ("/", b"Command Center"), ("/agents", b"RCA Investigator"), ("/conversations", b"Bearing wear"),
    ("/conversations/watch-investigation-a", b"MS-COMP-001"), ("/tickets", b"To do"), ("/monitor", b"Armed")])
def test_pages_render_without_legacy_or_inline_style(tmp_path, path, needle):
    response = make(tmp_path).test_client().get(path)
    assert response.status_code == 200 and needle in response.data
    assert b"pack-incident-1" not in response.data
    assert b"style=" not in response.data and b"<script>" not in response.data
    assert "script-src 'self'" in response.headers["Content-Security-Policy"]


def ask_client(tmp_path, **kwargs):
    client = make(tmp_path, **kwargs).test_client()
    page = client.get("/conversations/watch-investigation-b").data
    csrf = page.split(b'data-csrf="')[1].split(b'"')[0].decode() if b"data-csrf" in page else ""
    return client, csrf


def post(client, csrf, question="Why no runbook?"):
    return client.post("/api/ask/watch-investigation-b", json={"question": question},
                       headers={"Origin": ORIGIN, "X-CSRF-Token": csrf})


def test_ask_records_cost_and_thread(tmp_path):
    answerer = Answerer()
    client, csrf = ask_client(tmp_path, answerer=answerer)
    response = post(client, csrf)
    body = response.get_json()
    assert response.status_code == 200 and body["answer"].startswith("RCA Investigator")
    assert body["cost_usd"] == pytest.approx((1000 * 550 + 200 * 1980) / 1e9)
    assert body["usage"]["today"] == 1 and body["usage"]["answered_month"] == 1
    grounded = answerer.calls[0][1]
    assert grounded["investigation"]["id"] == "watch-investigation-b"
    assert any(f["agent"] == "RCA Investigator" for f in grounded["agent_findings"])
    assert b"bearing wear is the leading" in client.get("/conversations/watch-investigation-b").data


def test_ask_guards(tmp_path):
    client, csrf = ask_client(tmp_path, answerer=Answerer(), daily=1)
    assert post(client, "wrong").status_code == 403
    assert client.post("/api/ask/watch-investigation-b", json={"question": "hello"},
                       headers={"X-CSRF-Token": csrf}).status_code == 403
    assert post(client, csrf, "x").status_code == 400
    assert post(client, csrf).status_code == 200
    assert post(client, csrf).status_code == 429
    assert post(client, csrf).get_json()["error"].startswith("daily limit")


def test_viewer_cannot_ask_and_unconfigured_hides_box(tmp_path):
    viewer, _ = ask_client(tmp_path, roles=frozenset({"Viewer"}), answerer=Answerer())
    page = viewer.get("/conversations/watch-investigation-b").data
    assert b'id="ask"' not in page and b"Viewer role" in page
    client, _ = ask_client(tmp_path)
    assert b'id="ask"' not in client.get("/conversations").data
    csrf = client.get("/tickets").data.split(b'name="csrf" value="')[1].split(b'"')[0].decode()
    assert post(client, csrf).status_code == 503


def test_expired_session_redirects_pages_but_not_api(tmp_path):
    from agentic_itops.review.contracts import ReviewError

    class Expired:
        def authenticate(self, request):
            raise ReviewError("invalid authentication", 401)

    app = create_app({"TESTING": True, "PUBLIC_ORIGIN": ORIGIN, "SECRET_KEY": "x" * 40, "TEST_AUTHENTICATOR": Expired()},
                     repository=Repo(), store=TicketStore(":memory:"), ledger=QaLedger(":memory:", 100, 40))
    client = app.test_client()
    page = client.get("/monitor?r=1")
    assert page.status_code == 302
    assert page.headers["Location"] == "/.auth/login/aad?post_login_redirect_uri=%2Fmonitor%3Fr%3D1"
    assert client.get("/api/overview").status_code == 401


def test_kanban_move(tmp_path):
    client = make(tmp_path).test_client()
    board = client.get("/tickets").data
    csrf = board.split(b'name="csrf" value="')[1].split(b'"')[0].decode()
    ticket = next(t for t in client.get("/api/tickets").get_json()["tickets"] if t["status"] == "new")
    moved = client.post(f"/tickets/{ticket['id']}", data={"status": "in_progress", "next": "board", "csrf": csrf},
                        headers={"Origin": ORIGIN})
    assert moved.status_code == 303 and moved.headers["Location"].endswith("/tickets")
    after = next(t for t in client.get("/api/tickets").get_json()["tickets"] if t["id"] == ticket["id"])
    assert after["status"] == "in_progress"


def test_appwatch_results_render_as_zava_conversation_and_web_app_ticket(tmp_path):
    pytest.importorskip("jsonschema")
    from tests import test_app_watch_investigate as inv
    if not (inv.RUNTIME / ".runtime" / "registration-receipt.json").exists():
        pytest.skip("registered agent receipt is an operator build artifact")
    from agentic_itops.app_watch import Pack
    from agentic_itops.app_watch.investigate import build_case
    from agentic_itops.control.appwatch import AppWatchResults

    pack = Pack.load()
    _, candidate, snapshot = inv.queued_case(pack)
    result = inv.investigator(pack, _bind(inv), inv.Agents(), tmp_path).analyze(build_case(pack, candidate, snapshot))

    class Blob:
        def __init__(self, name):
            self.name = name

        def readall(self):
            return json.dumps(result).encode()

    class Container:
        def list_blobs(self, name_starts_with):
            return [Blob("results/x.json")]

        def download_blob(self, name):
            return Blob(name)

    auth = Auth()
    auth.roles = frozenset({"Analyst"})
    app = create_app({"TESTING": True, "PUBLIC_ORIGIN": ORIGIN, "SECRET_KEY": "x" * 40, "TEST_AUTHENTICATOR": auth},
                     repository=Repo(), store=TicketStore(":memory:"), ledger=QaLedger(str(tmp_path / "q.db"), 100, 40),
                     monitor=Monitor(), appwatch=AppWatchResults(Container()))
    client = app.test_client()
    page = client.get(f"/conversations/{result['incident_id']}").data.decode()
    assert "quiz-nsg" in page and "real non-prod" in page
    ticket = next(t for t in client.get("/api/tickets").get_json()["tickets"]
                  if result["incident_id"] in t["incident_ids"] and t["kind"] == "reactive")
    assert ticket["entity"] == "quiz-nsg" and ticket["ot"] is False and ticket["domain"] == "zava-learning"
    assert any(c.startswith("az containerapp logs show -g rg-zava-learning-vigil-scus -n quiz-nsg")
               for c in ticket["commands"])


def _bind(inv):
    import shutil
    import tempfile
    from pathlib import Path
    from agentic_itops.app_watch.investigate import bind_agents
    root = Path(tempfile.mkdtemp())
    for name in ("agents", "tools"):
        shutil.copytree(inv.ROOT / name, root / name)
    shutil.copytree(inv.RUNTIME / ".runtime", root / ".runtime")
    return bind_agents(root)

def test_monitor_retries_simulator_soon_after_failure(monkeypatch):
    from agentic_itops.control import monitor as monitor_module

    calls = []

    def fake_get(url, timeout):
        calls.append(timeout)
        if len(calls) == 1:
            raise monitor_module.httpx.ReadTimeout("cold start")

        class Response:
            def raise_for_status(self):
                return self

            def json(self):
                return {"running": True, "ready": True, "phase": "ready", "session_id": "abc12345"}
        return Response()

    clock = iter([0.0, 5.0, 11.0, 11.0, 30.0])
    monkeypatch.setattr(monitor_module.httpx, "get", fake_get)
    monkeypatch.setattr(monitor_module.time, "monotonic", lambda: next(clock))
    watcher = monitor_module.Monitor({}, simulator="https://sim.example")
    assert watcher.snapshot()["errors"] == {"simulator": "ReadTimeout"}
    assert watcher.snapshot()["source"] is None  # still inside the 10 s error cache
    assert watcher.snapshot()["source"]["session_id"] == "abc12345"
    assert watcher.snapshot()["source"]["session_id"] == "abc12345"  # healthy result cached 60 s
    assert len(calls) == 2 and calls[0].read == 35.0
