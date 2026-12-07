"""M4 portal contracts and dependency-free DOM behavior; no cloud or model calls.

The Node harness exercises rendering, fetches and selection races, not browser layout.
Deployed browser visual/accessibility acceptance remains a separate rollout gate.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess

from flask import Flask, render_template
import pytest


ROOT = Path(__file__).resolve().parents[1]
REVIEW = ROOT / "agentic_itops" / "review"


def page(analysis=True, agent=True):
    app = Flask("watch-portal-test", template_folder=str(REVIEW / "templates"))
    app.config.update(WATCH_ANALYSIS_UI_ENABLED=analysis, WATCH_AGENT_UI_ENABLED=agent)
    with app.test_request_context():
        return render_template("watch.html", nonce="test-nonce")


@pytest.mark.parametrize("analysis,agent", [(False, False), (True, False), (False, True), (True, True)])
def test_portal_feature_boundaries_and_accessibility(analysis, agent):
    html = page(analysis, agent)
    assert ('src="/static/watch-analysis.js"' in html) == analysis
    assert ('id="numerical"' in html) == analysis
    assert ('src="/static/watch-agent.js"' in html) == agent
    assert ('id="assessments"' in html) == agent
    assert '<label for="run-filter">' in html
    assert 'class="skip-link" href="#main"' in html
    assert '<main id="main">' in html
    assert 'nonce="test-nonce"' in html
    assert 'aria-live="polite"' in html
    assert 'No automatic page polling' in html
    assert 'Observed recovery is not equipment repair' in html
    ids = re.findall(r'\bid="([^"]+)"', html)
    assert len(ids) == len(set(ids))
    for target in re.findall(r'href="#([^"]+)"', html):
        assert target in ids
    for source in ("watch.js", "watch-analysis.js", "watch-agent.js"):
        script = (REVIEW / "static" / source).read_text(encoding="utf-8")
        assert "innerHTML" not in script
        assert "insertAdjacentHTML" not in script
        assert "setInterval" not in script
        assert not re.search(r"\bmethod\s*:\s*['\"](?:POST|PUT|PATCH|DELETE)", script)
        assert "localStorage" not in script


def test_portal_theme_has_tokens_and_responsive_focus_contract():
    css = (REVIEW / "static" / "watch.css").read_text(encoding="utf-8")
    components = css[css.index("* { box-sizing"):]
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(", components)
    assert "prefers-reduced-motion" in css
    assert ":focus-visible" in css and '[hidden]' in css
    assert "@media (max-width:" in css
    assert "--cp-accent:" in css and 'html[data-theme="dark"]' in css
    assert ".detail-panel .scroll table { min-width: 48rem; }" in css
    assert ".detail-panel td .provenance { min-width: 20rem; }" in css


def test_portal_theme_tracks_system_changes_and_preserves_explicit_override():
    node = shutil.which("node")
    assert node, "Node is required for portal JavaScript behavior validation"
    scripts = re.findall(r'<script nonce="test-nonce">([\s\S]*?)</script>', page())
    harness = r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");
for (const param of ["", "?scoutTheme=light", "?scoutTheme=dark", "?scoutTheme=invalid"]) {
  for (const initialDark of [false, true]) {
    const listeners = [];
    const media = {matches: initialDark, addEventListener: (kind, fn) => {
      assert.equal(kind, "change"); listeners.push(fn);
    }};
    const root = {dataset: {}, setAttribute: (name, value) => {
      assert.equal(name, "data-theme"); root.dataset.theme = value;
    }};
    const location = {search: param};
    const context = vm.createContext({
      URLSearchParams, location, document: {documentElement: root},
      window: {location, matchMedia: query => {
        assert.equal(query, "(prefers-color-scheme: dark)"); return media;
      }},
    });
    scripts.forEach(source => vm.runInContext(source, context));
    const expected = dark => param === "?scoutTheme=light" ? "light" :
      param === "?scoutTheme=dark" ? "dark" : dark ? "dark" : "light";
    assert.equal(root.dataset.theme, expected(initialDark));
    assert.equal(listeners.length, 1);
    for (const dark of [!initialDark, initialDark, !initialDark]) {
      media.matches = dark;
      listeners.forEach(fn => fn({matches: dark}));
      assert.equal(root.dataset.theme, expected(dark));
    }
  }
}
console.log("Theme behavior passed");
"""
    script = "const scripts = " + json.dumps(scripts) + ";\n" + harness
    result = subprocess.run([node, "-"], input=script, encoding="utf-8", capture_output=True, cwd=ROOT, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Theme behavior passed" in result.stdout


def fixtures():
    run = "00000000-0000-0000-0000-000000000001"
    snapshot, revision, review_id = "1" * 64, "2" * 64, "3" * 64
    safety = {"IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False}
    observed = "2026-09-20T12:00:00Z"
    profiles = [{
        "series_key": f"{index + 10:064x}", "measurement": measurement,
        "entity_id": "synthetic-pump-001" if index < 4 else "synthetic-uncovered-001",
        "unit": unit, "coverage": "covered" if index < 4 else "uncovered",
        "readiness": "ready" if index < 4 else "uncovered", "sample_count": 44,
        **({"valid_sample_count": 44, "missing_samples_estimate": 0, "gap_count": 0, "quality_counts": {}}
           if index < 4 else {"reason": "unsupported_exact_signal_unit_asset_or_profile"}),
    } for index, (measurement, unit) in enumerate([
        ("vibration_velocity_rms", "mm/s"), ("active_power", "kW"), ("speed", "rpm"),
        ("bearing_temperature", "Cel"), ("mass_flow", "kg/s"), ("liquid_level", "m"),
        ("inlet_volume_flow", "m3/s"), ("outlet_volume_flow", "m3/s"),
        ("command_position", "%"), ("feedback_position", "%"),
    ])]
    available = {
        **safety, "review_id": review_id, "run_id": run, "state": "available", "outdated": True,
        "revision_outdated": True, "profile_mismatch": False, "snapshot_id": snapshot,
        "revision_id": revision, "observed_at": observed, "admitted_at": observed,
        "policy": {"freshness_seconds": 600}, "pins": {"agent_version": "3"},
    }
    latest = {**available, "review_id": "4" * 64, "state": "failed", "error": "watch_agent_invalid_output"}
    identity = {"snapshot_id": snapshot, "revision_id": revision, "run_id": run,
                "reference_time": observed, "baseline_start": "2026-09-20T11:30:00Z"}
    source_id = "5" * 64
    malicious = "<img src=x onerror=alert(1)>"
    resolved = {
        "category": "observed_recovery",
        "scope_signal_keys": [profiles[0]["series_key"]],
        "facts": [
            {"fact_id": "f1", "evidence_id": source_id, "path": "/results/0/result/deviation_condition", "value": "normal"},
            {"fact_id": "f2", "evidence_id": source_id, "path": "/results/0/result/note", "value": malicious},
        ],
        "interpretations": [{"code": "observed_return_to_reference_not_equipment_repair", "fact_ids": ["f1"]}],
        "alternatives": [{"code": "data_quality_or_gap", "status": "unresolved", "fact_ids": ["f1"]}],
        "gaps": ["coverage_unavailable", "causation_not_established", "no_engineering_limit_assessed"],
        "previous_assessment_relation": "revised",
    }
    engine = {
        **identity, "schema_version": "watch-agent-assessment-v3", "assessment": resolved,
        "model_assessment": {"private_selector": "RAW_SELECTOR_MUST_NOT_RENDER"},
        "agent": {"name": "midstream-watch", "version": "3"}, "trigger": "change",
        "evidence_manifest": [
            {"evidence_id": "6" * 64, "kind": "initial", "request": None, "document": {"profiles": profiles}},
            {"evidence_id": source_id, "kind": "run_analytical_check",
             "request": {**identity, "method": "recovery", "signal_key": profiles[0]["series_key"]},
             "document": {**identity, "method": "recovery", "results": [{
                 **profiles[0], "result": {"deviation_condition": "normal", "note": malicious},
             }]}},
        ],
    }
    values = {"unit": "mm/s", "baseline_median": 1.5, "recent_median": 2.5,
              "reference_change": 1.0, "reference_threshold": 0.2,
              "sample_count": 6, "start_at": "2026-09-20T11:55:00Z", "end_at": observed}

    def envelope(kind, data):
        return {**safety, f"{kind}_service_version":
                "watch-analytics-tools-v1" if kind == "analysis" else "watch-agent-views-v1", "data": data}

    return {
        "run": run, "snapshot": snapshot, "revision": revision, "review_id": review_id,
        "collection": {**safety, "status": "observing", "enabled": True,
            "server_time": "2026-09-20T13:00:00Z", "collection_coverage": "complete_as_queried",
            "runs": [{"run_id": run, "event_count": 490, "observed_end": observed, "coverage": "complete_as_queried"}]},
        "analysis": envelope("analysis", {"status": "observing", "enabled": True, "runs": [{
            "run_id": run, "latest_snapshot_id": snapshot, "latest_revision_id": revision, "reference_time": observed,
        }]}),
        "findings": envelope("analysis", {"findings": [{
            **identity, "entity_id": "synthetic-pump-001", "measurements": ["vibration_velocity_rms"],
            "state": "recovery_observed", "analysis_error": None,
        }], "truncated": True}),
        "profile": envelope("analysis", {**identity, "profiles": profiles, "replay_verified": True,
            "pack_id": "midstream-pump-screening", "pack_version": "1"}),
        "comparison": envelope("analysis", {**identity, "method": "signal_comparison", "results": [{
            "left_measurement": "vibration_velocity_rms", "right_measurement": "speed",
            "left_series_key": profiles[0]["series_key"], "right_series_key": profiles[2]["series_key"],
            "condition": "observed_comparison", "left": values,
            "right": {**values, "unit": "rpm", "baseline_median": 100, "recent_median": 100},
        }]}),
        "agent": envelope("agent", {"status": "paused", "enabled": False, "server_time": "2026-09-20T13:00:00Z",
            "agent_name": "midstream-watch", "agent_version": "3"}),
        "assessments": envelope("agent", {"assessments": [{**latest, "previous_available": available}],
            "truncated": True}),
        "assessment": envelope("agent", {**available, "artifact": {"assessment": engine},
            "events": [{"kind": "stage_started", "recorded_at": observed}], "events_truncated": False}),
        "history": envelope("agent", {"reviews": [latest, available], "truncated": True}),
        "numerical_history": envelope("analysis", {"revisions": [{**identity, "sequence": 7, "interpretation": "reference_or_pack_revision",
            "committed_at": observed}], "truncated": True}),
    }


def test_fixture_matches_public_assessment_facade():
    from unittest.mock import Mock

    from agentic_itops.watch_agent.runtime import WatchAgentBackend

    public = fixtures()["assessments"]["data"]
    latest = {key: value for key, value in public["assessments"][0].items() if key != "previous_available"}
    available = public["assessments"][0]["previous_available"]
    store = Mock()
    store.list_assessments.return_value = {
        **public, "assessments": [{"run_id": latest["run_id"], "latest": latest, "available": available}],
    }
    backend = WatchAgentBackend(config=object(), store=store, runner=None, ledger=None)
    assert backend.invoke("assessments", {}) == public
    assert "latest" not in public["assessments"][0]
    assert public["assessments"][0]["state"] == "failed"
    assert public["assessments"][0]["previous_available"]["state"] == "available"


DOM_HARNESS = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.listeners = {};
    this.attributes = {}; this._text = ""; this.className = ""; this.value = "";
    this.hidden = false; this.parentElement = null; this.open = false;
    this.classList = {
      add: name => { if (!this.className.split(" ").includes(name)) this.className += " " + name; },
      remove: name => { this.className = this.className.split(" ").filter(v => v !== name).join(" "); },
      toggle: (name, on) => on ? this.classList.add(name) : this.classList.remove(name),
    };
  }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map(n => n.textContent).join(""); }
  append(...nodes) {
    for (const node of nodes) {
      const child = node instanceof Element ? node : Object.assign(new Element("#text"), {_text: String(node)});
      this.children.push(child); child.parentElement = this;
    }
  }
  replaceChildren(...nodes) { for (const n of this.children) n.parentElement = null; this.children = []; this._text = ""; this.append(...nodes); }
  setAttribute(key, value) { this.attributes[key] = String(value); }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  dispatchEvent(event) { event.currentTarget = this; for (const fn of this.listeners[event.type] || []) fn(event); }
  focus() { document.activeElement = this; }
  scrollIntoView() {}
  get firstChild() { return this.children[0]; }
  get isConnected() { return Boolean(this.parentElement) || Object.values(nodes).includes(this); }
}
const nodes = {};
for (const id of IDS) { nodes[id] = new Element("div"); nodes[id].id = id; }
global.Node = Element;
global.window = global;
const windowEvents = {};
global.addEventListener = (type, fn) => (windowEvents[type] ||= []).push(fn);
global.location = {origin: "https://portal.test"};
global.Event = class { constructor(type) { this.type = type; } preventDefault() {} };
const events = {};
global.document = {
  createElement: tag => new Element(tag), getElementById: id => nodes[id],
  activeElement: nodes["refresh-all"],
  addEventListener: (type, fn) => (events[type] ||= []).push(fn),
  dispatchEvent: event => (events[event.type] || []).forEach(fn => fn(event)),
};
const requests = [];
let intercept = null;
global.fetch = async (path, options) => {
  requests.push({path, options});
  assert.equal(options.credentials, "same-origin");
  assert.equal(options.cache, "no-store");
  assert.equal(options.redirect, "error");
  assert.equal(options.method, undefined);
  if (intercept) {
    const response = intercept(path, options);
    if (response) return await response;
  }
  const url = new URL(path, location.origin);
  const routes = {
    "/api/watch": F.collection, "/api/watch/analysis": F.analysis,
    "/api/watch/analysis/findings": F.findings, "/api/watch/analysis/profile_signals": F.profile,
    "/api/watch/analysis/run_analytical_check": F.comparison,
    "/api/watch/analysis/read_finding_history": F.numerical_history,
    "/api/watch/agent": F.agent, "/api/watch/agent/assessments": F.assessments,
    "/api/watch/agent/assessment": F.assessment, "/api/watch/agent/history": F.history,
  };
  assert.ok(routes[url.pathname], `Unexpected endpoint ${path}`);
  return {ok: true, status: 200, json: async () => structuredClone(routes[url.pathname])};
};
function find(root, test) {
  if (test(root)) return root;
  for (const node of root.children) { const found = find(node, test); if (found) return found; }
}
function click(root, name) {
  const button = find(root, n => n.tagName === "BUTTON" && n.textContent === name);
  assert.ok(button, `Missing button ${name}`);
  button.dispatchEvent(new Event("click")); return button;
}
async function flush() { for (let i = 0; i < 8; i++) await new Promise(resolve => setImmediate(resolve)); }
for (const file of ["watch.js", "watch-analysis.js", "watch-agent.js"]) {
  vm.runInThisContext(fs.readFileSync("agentic_itops/review/static/" + file, "utf8"), {filename: file});
}
async function test() {
  await flush();
  assert.equal(requests.length, 5, "Initial load must not fetch every run, profile or review");
  assert.match(nodes.runs.textContent, /490/);
  assert.match(nodes.runs.textContent, /1 h 0 min/);
  assert.match(nodes["analysis-bounds"].textContent, /additional records omitted/);
  assert.equal((nodes["analysis-findings"].textContent.match(/Bounded/g) || []).length, 0);
  assert.match(nodes["agent-state"].textContent, /Paused/);
  assert.match(nodes["agent-assessments"].textContent, /Latest attempt.*Failed.*Last available assessment.*Available/s);
  assert.match(nodes["agent-assessments"].textContent, /Evidence stale against review policy/);

  click(nodes["agent-assessments"], "Read last available assessment");
  await flush();
  assert.equal(requests.length, 6);
  assert.match(nodes["agent-detail"].textContent, /Observed recovery — not repair/);
  assert.match(nodes["agent-detail"].textContent, /4 covered · 6 uncovered/);
  assert.match(nodes["agent-detail"].textContent, /Vibration velocity rms \(mm\/s\)/);
  assert.match(nodes["agent-detail"].textContent, /Physical causation not established/);
  assert.match(nodes["agent-detail"].textContent, /Not current/);
  assert.match(nodes["agent-detail"].textContent, /<img src=x onerror=alert\(1\)>/);
  assert.ok(!find(nodes["agent-detail"], n => n.tagName === "IMG"));
  assert.ok(!nodes["agent-detail"].textContent.includes("RAW_SELECTOR_MUST_NOT_RENDER"));
  const citation = find(nodes["agent-detail"], n => n.tagName === "A" && n.textContent.startsWith("Evidence 2"));
  citation.dispatchEvent(new Event("click"));
  assert.equal(requests.length, 6, "Citations use retained documents without fetch fan-out");
  assert.equal(document.activeElement.tagName, "DETAILS");
  assert.equal(document.activeElement.open, true);

  click(nodes["analysis-runs"], "Signal coverage & values");
  await flush();
  assert.equal(requests.length, 8);
  assert.match(nodes["analysis-detail"].textContent, /4 covered · 6 uncovered/);
  assert.match(nodes["analysis-detail"].textContent, /1.5 mm\/s/);
  assert.match(nodes["analysis-detail"].textContent, /2.5 mm\/s/);
  assert.match(nodes["analysis-detail"].textContent, /100 rpm/);
  assert.match(nodes["analysis-detail"].textContent, /Not reported \/ Not reported/);
  assert.match(nodes["analysis-detail"].textContent, /Current means the recent median/);
  click(nodes["analysis-runs"], "Signal coverage & values");
  await flush();
  assert.equal(requests.length, 8, "Same immutable snapshot+revision uses bounded cache");
  nodes["analysis-close"].dispatchEvent(new Event("click"));
  assert.equal(nodes["analysis-panel"].hidden, true);

  // Public API records are flat latest reviews with a separately retained previous_available.
  const originalList = structuredClone(F.assessments.data.assessments);
  const retained = originalList[0].previous_available;
  F.assessments.data.assessments = [{...retained, previous_available: retained}];
  nodes["agent-refresh"].dispatchEvent(new Event("click"));
  await flush();
  nodes["run-filter"].value = F.run;
  nodes["run-filter"].dispatchEvent(new Event("change"));
  assert.match(nodes["agent-assessments"].textContent, /Same review as the latest attempt/);
  click(nodes["agent-assessments"], "Read last available assessment");
  await flush();
  assert.match(nodes["agent-detail-status"].textContent, /Retained review loaded/);
  F.assessments.data.assessments = [{...originalList[0], previous_available: null}];
  nodes["agent-refresh"].dispatchEvent(new Event("click"));
  await flush();
  assert.match(nodes["agent-assessments"].textContent, /No available assessment retained/);
  assert.ok(!find(nodes["agent-assessments"], n => n.tagName === "BUTTON" && n.textContent === "Read last available assessment"));
  assert.ok(find(nodes["agent-assessments"], n => n.tagName === "BUTTON" && n.textContent === "Inspect latest attempt"));
  F.assessments.data.assessments = originalList;
  nodes["agent-refresh"].dispatchEvent(new Event("click"));
  await flush();

  click(nodes["agent-assessments"], "Review timeline");
  await flush();
  assert.match(nodes["agent-detail"].textContent, /Failed.*Available/s);
  assert.match(nodes["agent-detail"].textContent, /maximum 10/);
  assert.match(requests.at(-1).path, /limit=10/);
  click(nodes["analysis-runs"], "Numerical timeline");
  await flush();
  assert.match(nodes["analysis-detail"].textContent, /Revision 7/);
  assert.match(nodes["analysis-detail"].textContent, /additional records omitted/);

  for (const state of ["pending", "running", "uncertain", "failed", "available"]) {
    F.assessments.data.assessments[0].state = state;
    nodes["agent-refresh"].dispatchEvent(new Event("click"));
    await flush();
    assert.match(nodes["agent-assessments"].textContent, new RegExp("Latest attempt.*" + state[0].toUpperCase() + state.slice(1), "s"));
    assert.match(nodes["agent-assessments"].textContent, /Last available assessment.*Available/s);
    assert.equal(nodes["agent-panel"].hidden, true);
  }
  F.assessment.data.profile_mismatch = true;
  click(nodes["agent-assessments"], "Read last available assessment");
  await flush();
  assert.match(nodes["agent-detail"].textContent, /Profile mismatch/);
  for (const version of ["watch-agent-assessment-v1", "watch-agent-assessment-v2"]) {
    F.assessment.data.artifact.assessment.schema_version = version;
    F.assessment.data.artifact.assessment.assessment.category = "insufficient_evidence";
    click(nodes["agent-assessments"], "Read last available assessment");
    await flush();
    assert.match(nodes["agent-detail"].textContent, /Insufficient evidence/);
    assert.ok(!nodes["agent-detail"].textContent.includes("RAW_SELECTOR_MUST_NOT_RENDER"));
  }
  // Failed selection never falls back to an earlier artifact under the latest label.
  const originalId = F.assessment.data.review_id;
  F.assessment.data.review_id = F.assessments.data.assessments[0].review_id;
  F.assessment.data.state = "uncertain";
  const artifact = F.assessment.data.artifact;
  F.assessment.data.artifact = null;
  click(nodes["agent-assessments"], "Inspect latest attempt");
  await flush();
  assert.match(nodes["agent-detail"].textContent, /No available assessment artifact for this uncertain attempt/);
  F.assessment.data.artifact = artifact; F.assessment.data.review_id = originalId;

  // Deliberately ignore abort in transport to verify late completion cannot paint another selection.
  let complete;
  intercept = path => path.includes("/profile_signals") ? new Promise(resolve => { complete = resolve; }) : null;
  const nextSnapshot = "7".repeat(64), nextRevision = "8".repeat(64);
  WatchPortal.openProfile(nextSnapshot, nextRevision);
  await flush();
  const staleRequest = requests.findLast(r => r.path.includes("profile_signals"));
  nodes["run-filter"].value = "00000000-0000-0000-0000-000000000002";
  nodes["run-filter"].dispatchEvent(new Event("change"));
  assert.equal(staleRequest.options.signal.aborted, true);
  complete({ok: true, json: async () => ({...F.profile, data: {...F.profile.data, snapshot_id: nextSnapshot, revision_id: nextRevision}})});
  await flush();
  assert.equal(nodes["analysis-panel"].hidden, true);
  assert.equal(nodes["analysis-detail"].textContent, "");
  assert.match(nodes["agent-assessments"].textContent, /No retained AI reviews/);
  intercept = null;
  nodes["run-filter"].value = "";
  nodes["run-filter"].dispatchEvent(new Event("change"));

  intercept = path => path === "/api/watch" ? Promise.resolve({ok: false, status: 503}) : null;
  nodes.refresh.dispatchEvent(new Event("click"));
  await flush();
  assert.match(nodes["request-status"].textContent, /values below are stale/);
  assert.match(nodes["collection-state"].textContent, /Unavailable/);
  assert.match(nodes["agent-state"].textContent, /Paused/);
  assert.match(nodes["analysis-state"].textContent, /Observing/);
  assert.ok(requests.every(r => r.path.startsWith("/api/watch")));
  intercept = null;
  const controller = new AbortController();
  await assert.rejects(
    WatchPortal.read("/api/watch/analysis/profile_signals?snapshot_id=" + "9".repeat(64) + "&revision_id=" + F.revision, controller.signal, true),
    /does not match the selected snapshot and revision/,
  );
  const timed = WatchPortal.begin("test-timeout");
  timed.controller.abort();
  assert.throws(() => timed.ready(), /Read timed out/);
  timed.finish(); WatchPortal.cancel("test-timeout");
  console.log("DOM behavior passed: states, safe rendering, facts, bounds, cache, races, independent failures");
}
test().catch(error => { console.error(error); process.exitCode = 1; });
"""


def test_portal_dom_behavior():
    node = shutil.which("node")
    assert node, "Node is required for portal JavaScript behavior validation"
    ids = re.findall(r'\bid="([^"]+)"', page())
    script = "const F = " + json.dumps(fixtures()) + ";\nconst IDS = " + json.dumps(ids) + ";\n" + DOM_HARNESS
    result = subprocess.run([node, "-"], input=script, encoding="utf-8", capture_output=True, cwd=ROOT, timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DOM behavior passed" in result.stdout
