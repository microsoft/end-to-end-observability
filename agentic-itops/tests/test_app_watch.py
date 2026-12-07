import json
from datetime import datetime, timedelta, timezone

import pytest

from agentic_itops.app_watch import OVERLAY, Pack
from agentic_itops.app_watch import redact
from agentic_itops.app_watch.detect import candidates, detect
from agentic_itops.app_watch.pack import iso
from agentic_itops.app_watch.runner import MemoryStore, status, tick

NOW = datetime(2026, 9, 24, 6, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def pack():
    return Pack.load()


def bins(pack, now=NOW):
    start, end = pack.window(now)
    out, at = [], start
    while at < end:
        out.append(at)
        at += pack.bin
    return start, end, out


def request_rows(pack, fail_last=0, app="quiz-pool", n=60):
    _, _, all_bins = bins(pack)
    rows = []
    for i, b in enumerate(all_bins):
        failed = 30 if i >= len(all_bins) - fail_last else 1
        rows.append({"app": app, "bin": iso(b), "n": n, "failed": failed, "p95": 120.0})
    return rows


class FakeTransport:
    def __init__(self, signals=None, alerts=(), changes=()):
        self.signals, self.alerts, self.changes = signals or {}, list(alerts), list(changes)
        self.queries = []

    def logs(self, workspace_id, query):
        self.queries.append(query)
        name = {"AppRequests": "requests", "AppDependencies": "dependencies",
                "ContainerAppSystemLogs_CL": "containers"}.get(query.split("\n")[0])
        if query.startswith("ContainerAppConsoleLogs_CL"):
            name = "console_samples" if "signature" in query else "console"
        if "AppExceptions" in query:
            name = "exceptions"
        if "AzureDiagnostics" in query:
            name = "gateway"
        return self.signals.get(name, [])

    def graph(self, subscription_id, query):
        self.queries.append(query)
        return self.alerts if query.startswith("alertsmanagementresources") else self.changes


def test_pack_is_hashed_bounded_and_excludes_genai_content(pack):
    assert len(pack.sha256) == 64 and pack.sha256 == Pack.load().sha256
    start, end = pack.window(NOW)
    assert end == datetime(2026, 9, 24, 5, 55, tzinfo=timezone.utc)
    assert end - start == timedelta(hours=24)
    for query in pack.queries(start, end).values():
        assert "TimeGenerated >= datetime(" in query and "AppGenAIContent" not in query
        assert " kind " not in query and "withsource" not in query


def test_two_consecutive_breached_bins_make_one_finding(pack):
    start, end, _ = bins(pack)
    assert detect(pack, {"requests": request_rows(pack, fail_last=1)}, start, end) == []
    findings = detect(pack, {"requests": request_rows(pack, fail_last=2)}, start, end)
    assert [(f["signal"], f["app"], f["evidence"][-1]["metric"]) for f in findings] == [
        ("requests", "quiz-pool", "failure_rate")]


def test_chronic_noise_is_baseline_not_incident(pack):
    start, end, all_bins = bins(pack)
    chronic = [{"app": "quiz-nsg", "category": "ProbeFailed", "bin": iso(b), "n": 30} for b in all_bins]
    assert detect(pack, {"containers": chronic}, start, end) == []
    spike = chronic[:-2] + [dict(r, n=200) for r in chronic[-2:]]
    assert [f["entity"] for f in detect(pack, {"containers": spike}, start, end)] == [
        {"app": "quiz-nsg", "category": "ProbeFailed"}]


def test_candidates_dedupe_by_cooldown_and_alert(pack):
    start, end, _ = bins(pack)
    findings = detect(pack, {"requests": request_rows(pack, fail_last=2)}, start, end)
    state = {}
    first = candidates(pack, findings, [], state, NOW)
    assert [c["trigger"] for c in first] == ["detector"]
    assert candidates(pack, findings, [], state, NOW + timedelta(minutes=5)) == []
    alert = {"alertId": "/a/1", "alertRule": "/rules/Zava-quiz-launch-failing", "severity": "Sev1"}
    later = candidates(pack, findings, [alert], state, NOW + timedelta(minutes=40))
    assert [(c["trigger"], c["app"], c["severity"]) for c in later] == [("alert", "learner-portal", "high")]
    assert candidates(pack, [], [alert], state, NOW + timedelta(minutes=80)) == []


def test_redaction_removes_planted_secrets_and_pii():
    planted = ("user alice.smith@contoso.edu from 10.1.2.3 Authorization: Bearer abc.def-ghi "
               "AccountKey=Zm9vYmFy==;EndpointSuffix=core PGPASSWORD=hunter2 "
               "token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig https://x.io/cb?code=secret123")
    out = redact.text(planted, limit=1000)
    for secret in ("alice.smith", "10.1.2.3", "abc.def-ghi", "Zm9vYmFy", "hunter2", "eyJhbGci", "secret123"):
        assert secret not in out
    assert "10.1.2.x" in out and len(redact.text("x" * 1000)) <= 301


def test_tick_records_redacted_snapshot_and_candidate_without_reactive(pack):
    store = MemoryStore()
    changes = [{"changedAt": "2026-09-24T05:40:00Z", "target": "/nsg/nsg-nsglane", "changeType": "Update",
                "changedBy": "ops@contoso.com",
                "changes": {"properties.securityRules[0].access": {"previousValue": "Allow", "newValue": "Deny"}}}]
    transport = FakeTransport({"requests": request_rows(pack, fail_last=2),
                               "console_samples": [{"app": "quiz-pool", "signature": "error pwd=abc from 1.2.3.4",
                                                    "n": 9}]}, changes=changes)
    summary = tick(pack, transport, store, NOW)
    assert summary["findings"] == 1 and len(summary["candidates"]) == 1 and summary["errors"] == {}
    snapshot = json.loads(store.get(summary["snapshot"]))
    candidate = json.loads(store.get(f"candidates/{summary['candidates'][0]}.json"))
    assert snapshot["pack_sha256"] == pack.sha256 and snapshot["IsSynthetic"] is False
    assert candidate["status"] == "recorded" and candidate["execution_allowed"] is False
    assert candidate["evidence"]["snapshot"] == summary["snapshot"]
    assert candidate["changes"][0]["changes"]["properties.securityRules[0].access"]["after"] == "Deny"
    text = store.get(summary["snapshot"]).decode()
    assert "ops@contoso.com" not in text and "pwd=abc" not in text and "1.2.3.4" not in text
    assert all("AppGenAIContent" not in q for q in transport.queries)
    report = status(store, {"ITOPS_APPWATCH_ENABLED": "true"})
    assert report["enabled"] is True and report["reactive_enabled"] is False
    assert report["recent_candidates"][0]["app"] == "quiz-pool" and report["DataClass"] == OVERLAY["DataClass"]


def test_failed_query_is_reported_not_hidden(pack):
    class Broken(FakeTransport):
        def logs(self, workspace_id, query):
            from agentic_itops.app_watch.source import SourceError
            raise SourceError("HTTP 403")
    summary = tick(pack, Broken(), MemoryStore(), NOW)
    assert set(summary["errors"]) >= {"requests", "dependencies", "gateway"} and summary["candidates"] == []
