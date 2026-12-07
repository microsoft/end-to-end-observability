"""'Ask the orchestrator': budget-capped Q&A grounded only on a stored investigation.

The model sees the investigation record (agent findings) and nothing else: no
tools, no telemetry. Every call reserves its worst-case cost against a monthly
cap and a daily question limit *before* calling, then records actual usage.
Rates match the approved Luna DataZone reserve used by the worker ledger.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from threading import Lock

import httpx

INPUT_NANO_PER_TOKEN = 550
OUTPUT_NANO_PER_TOKEN = 1980
MAX_OUTPUT_TOKENS = 1600
MAX_CONTEXT_CHARS = 24_000
MAX_QUESTION_CHARS = 600

SYSTEM = (
    "You are the Ops Orchestrator of an agentic IT/OT operations team. A human operator is asking about ONE "
    "completed investigation. Answer ONLY from the investigation record provided; if the record does not "
    "contain the answer, say so plainly and suggest which evidence would be needed. Attribute claims to the "
    "agent that produced them (e.g. 'RCA Investigator: ...'). The data is SYNTHETIC and operational use is "
    "prohibited: never instruct changes to OT equipment (setpoints, isolation, restart, shutdown); recommend "
    "escalation to qualified operations instead. Be concise: at most 180 words, plain English, short bullets "
    "where helpful."
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS qa (
  qa_id INTEGER PRIMARY KEY AUTOINCREMENT, incident_id TEXT NOT NULL, at_utc TEXT NOT NULL,
  month TEXT NOT NULL, day TEXT NOT NULL, oid TEXT NOT NULL, question TEXT NOT NULL,
  answer TEXT, status TEXT NOT NULL, input_tokens INTEGER, output_tokens INTEGER,
  nanodollars INTEGER NOT NULL);
"""


class QuotaExceeded(Exception):
    pass


class QaLedger:
    def __init__(self, path: str, monthly_usd: float, daily_questions: int):
        self.path, self.lock = path, Lock()
        self.monthly = int(monthly_usd * 1e9)
        self.daily = int(daily_questions)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._memory = sqlite3.connect(path, check_same_thread=False) if path == ":memory:" else None
        with self._db() as db:
            db.executescript(SCHEMA)

    def _db(self):
        return self._memory or sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def _now():
        now = datetime.now(timezone.utc)
        return now.isoformat(timespec="seconds"), now.strftime("%Y-%m"), now.strftime("%Y-%m-%d")

    def usage(self):
        _, month, day = self._now()
        with self.lock, self._db() as db:
            spent = db.execute("SELECT COALESCE(SUM(nanodollars),0) FROM qa WHERE month=?", (month,)).fetchone()[0]
            today = db.execute("SELECT COUNT(*) FROM qa WHERE day=? AND status!='failed'", (day,)).fetchone()[0]
            total = db.execute("SELECT COUNT(*) FROM qa WHERE month=? AND status='answered'", (month,)).fetchone()[0]
        return {"spent_usd": spent / 1e9, "cap_usd": self.monthly / 1e9, "today": today,
                "daily_limit": self.daily, "answered_month": total}

    def reserve(self, incident_id, oid, question, reserve_nano):
        at, month, day = self._now()
        with self.lock, self._db() as db:
            spent = db.execute("SELECT COALESCE(SUM(nanodollars),0) FROM qa WHERE month=?", (month,)).fetchone()[0]
            today = db.execute("SELECT COUNT(*) FROM qa WHERE day=? AND status!='failed'", (day,)).fetchone()[0]
            if today >= self.daily:
                raise QuotaExceeded(f"daily limit of {self.daily} questions reached")
            if spent + reserve_nano > self.monthly:
                raise QuotaExceeded(f"monthly Q&A cap of ${self.monthly / 1e9:.2f} reached")
            cursor = db.execute(
                "INSERT INTO qa (incident_id,at_utc,month,day,oid,question,status,nanodollars) "
                "VALUES (?,?,?,?,?,?,'reserved',?)", (incident_id, at, month, day, oid, question, reserve_nano))
            return cursor.lastrowid

    def settle(self, qa_id, answer, input_tokens, output_tokens):
        cost = input_tokens * INPUT_NANO_PER_TOKEN + output_tokens * OUTPUT_NANO_PER_TOKEN
        with self.lock, self._db() as db:
            db.execute("UPDATE qa SET answer=?, status='answered', input_tokens=?, output_tokens=?, nanodollars=? "
                       "WHERE qa_id=?", (answer, input_tokens, output_tokens, cost, qa_id))
        return cost

    def fail(self, qa_id, message):
        # The reservation is kept: a failed call may still have been billed.
        with self.lock, self._db() as db:
            db.execute("UPDATE qa SET status='failed', answer=? WHERE qa_id=?", (message[:300], qa_id))

    def thread(self, incident_id, limit=20):
        with self.lock, self._db() as db:
            rows = db.execute("SELECT at_utc,oid,question,answer,status FROM qa WHERE incident_id=? "
                              "ORDER BY qa_id DESC LIMIT ?", (incident_id, limit)).fetchall()
        return [{"at_utc": r[0], "oid": r[1], "question": r[2], "answer": r[3], "status": r[4]}
                for r in reversed(rows)]


def context_for(card, turns, prior):
    record = {
        "investigation": {"id": card["id"], "asset": card["entity"], "severity": card["severity"],
                          "state": card["state"], "detected": card["when"], "ot_asset": card["ot"],
                          "summary": card["summary"]},
        "agent_findings": [{"agent": t["name"], "finding": t["headline"], "details": t["bullets"],
                            "evidence_gaps": t["gaps"]} for t in turns],
        "earlier_questions": [{"q": p["question"], "a": p["answer"]} for p in prior if p["status"] == "answered"][-4:],
    }
    return json.dumps(record, ensure_ascii=False)[:MAX_CONTEXT_CHARS]


class FoundryAnswerer:
    """Azure OpenAI Responses API with a dedicated managed identity (Cognitive Services OpenAI User)."""

    def __init__(self, endpoint: str, deployment: str, client_id: str, *, client=None, credential=None):
        from azure.identity import ManagedIdentityCredential

        self.url = endpoint.rstrip("/") + "/openai/v1/responses"
        self.deployment = deployment
        self.credential = credential or ManagedIdentityCredential(client_id=client_id)
        self.client = client or httpx.Client(timeout=90)

    def __call__(self, question: str, context: str) -> tuple[str, int, int]:
        token = self.credential.get_token("https://cognitiveservices.azure.com/.default").token
        response = self.client.post(self.url, headers={"Authorization": f"Bearer {token}"}, json={
            "model": self.deployment, "instructions": SYSTEM, "max_output_tokens": MAX_OUTPUT_TOKENS,
            "reasoning": {"effort": "low"}, "store": False,
            "input": f"INVESTIGATION RECORD (JSON):\n{context}\n\nOPERATOR QUESTION:\n{question}"})
        if response.status_code != 200:
            raise RuntimeError(f"model call failed with HTTP {response.status_code}")
        data = response.json()
        text = "".join(part.get("text", "") for item in data.get("output") or [] if item.get("type") == "message"
                       for part in item.get("content") or [] if part.get("type") == "output_text").strip()
        usage = data.get("usage") or {}
        return text or "(no answer returned)", int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))


def ask(ledger: QaLedger, answerer, card, turns, oid, question):
    question = " ".join((question or "").split())[:MAX_QUESTION_CHARS]
    if len(question) < 3:
        raise ValueError("question too short")
    context = context_for(card, turns, ledger.thread(card["id"]))
    reserve = (len(context) // 3 + 800) * INPUT_NANO_PER_TOKEN + MAX_OUTPUT_TOKENS * OUTPUT_NANO_PER_TOKEN
    qa_id = ledger.reserve(card["id"], oid, question, reserve)
    try:
        answer, tokens_in, tokens_out = answerer(question, context)
    except Exception as exc:
        ledger.fail(qa_id, str(exc))
        raise
    cost = ledger.settle(qa_id, answer, tokens_in, tokens_out)
    return {"question": question, "answer": answer, "input_tokens": tokens_in, "output_tokens": tokens_out,
            "cost_usd": cost / 1e9}
