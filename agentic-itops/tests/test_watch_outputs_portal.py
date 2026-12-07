"""Read-only output portal contracts; no live endpoints, AI calls or delivery."""
from contextlib import ExitStack
from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import re
import shutil
import subprocess
from unittest.mock import Mock

from flask import Flask, render_template
import pytest

from tests.test_watch_portal import DOM_HARNESS, fixtures
from tests.test_watch_scope_portal import PUMP, COMPRESSOR, scope_catalog, scope_bootstrap


ROOT = Path(__file__).resolve().parents[1]
REVIEW = ROOT / "agentic_itops" / "review"


def output_view_fixtures():
    """Actual M1/M2/output facade envelopes; no model execution or network calls."""
    from agentic_itops.consumer.contracts import utc
    from agentic_itops.service_watch_outputs import WorkerWatchOutputsService
    from agentic_itops.watch import WatchRunner
    from agentic_itops.watch_outputs.runtime import WatchOutputsBackend
    from tests.test_watch_analysis_gateway import BUILD
    from tests.test_watch_core import setup
    from tests.test_watch_scoped_agent import compressor_pipeline
    from tests.test_watch_outputs_store import output_pipeline
    from tests.test_watch_compressor_math import mixed_rows
    from tests.test_watch_analysis_math import START

    with ExitStack() as stack:
        collector = setup.__wrapped__()
        original = next(collector)
        stack.callback(lambda: next(collector, None))
        source = compressor_pipeline.__wrapped__(original)
        item = output_pipeline.__wrapped__(source)

        def append_samples(start, end):
            rows = mixed_rows(count=end, values=lambda index: 1.2 if 25 <= index < 36 else 0.43)
            at = START + timedelta(minutes=end, seconds=1)
            for row in rows:
                if utc(row["ObservedAt"]) >= START + timedelta(minutes=start):
                    original[3].add(row, at - timedelta(seconds=1))
            item.clock[0] = at
            collector_runner = WatchRunner(source.watch, original[1], original[2], original[4].source)
            capture_attempts = []
            for _ in range(8):
                capture_attempts.append(collector_runner.tick(now=at))
                captured = original[1].status(source.watch, now=at)
                assert not captured.get("last_error"), captured
                if (captured["event_count"] == len(rows) and captured["backlog_seconds"] == 0
                        and captured["pending_intervals"] == 0):
                    break
            else:
                raise AssertionError({"expected_rows": len(rows), "capture": captured, "ticks": capture_attempts})
            backend = source.backends[COMPRESSOR]
            analysis_attempts = []
            for _ in range(8):
                analysis_attempts.append(backend.runner.tick(now=at))
                status = backend.invoke("status", {})
                assert not status.get("last_error"), status
                run = next((run for run in status["runs"] if run.get("latest_snapshot_id")), None)
                if run:
                    snapshot = backend.store.read_snapshot(backend.config, run["latest_snapshot_id"])
                    if len(snapshot["rows"]) == len(rows):
                        break
            else:
                raise AssertionError({"expected_rows": len(rows), "analysis": status, "ticks": analysis_attempts})

        service = WorkerWatchOutputsService(
            Mock(), WatchOutputsBackend(item.config, item.store, item.runner),
            watch_id=COMPRESSOR, build_probe=lambda: BUILD)

        def snapshot(case_id=None):
            calls = {"status": {}, "cases": {"limit": 10},
                     "notification_previews": {"limit": 10}}
            if case_id:
                calls["read_case"] = {"case_id": case_id, "limit": 10}
                calls["notification_previews"]["case_id"] = case_id
            return {operation: service.invoke({}, operation, body) for operation, body in calls.items()}

        quiet = item.runner.tick()
        assert quiet["status"] == "projected" and quiet["material_revisions"] == 0, quiet
        empty = snapshot()
        assert empty["cases"]["data"]["cases"] == []
        assert empty["notification_previews"]["data"]["previews"] == []
        assert empty["status"]["data"]["state"]["last_error"] is None
        append_samples(25, 35)
        assert item.runner.tick()["material_revisions"] == 1
        case_id = item.store.list_cases(item.config)["cases"][0]["case_id"]
        initial = snapshot(case_id)
        assert initial["read_case"]["data"]["case"]["observed_condition"] == "active"
        assert item.runner.tick()["material_revisions"] == 0
        append_samples(35, 36)
        assert item.runner.tick()["material_revisions"] == 0
        no_op = snapshot(case_id)
        assert no_op["read_case"]["data"]["case"]["latest_revision"] == initial["read_case"]["data"]["case"]["latest_revision"]
        assert no_op["read_case"]["data"]["case"]["projection"]["source"]["snapshot_id"] != initial["read_case"]["data"]["case"]["projection"]["source"]["snapshot_id"]
        append_samples(36, 56)
        assert item.runner.tick()["material_revisions"] == 1
        updated = snapshot(case_id)
        assert updated["read_case"]["data"]["case"]["observed_condition"] == "recovery_observed"
        assert updated["read_case"]["data"]["case"]["case_id"] == case_id
        assert updated["read_case"]["data"]["case"]["sequence"] == 2
        assert source.provider.calls == []
        item.clock[0] += timedelta(hours=1)
        stale = snapshot(case_id)
        assert stale["read_case"]["data"]["case"]["current_condition"] == "unknown"
    return {
        "fixture_source": "actual_local_M1_M2_outputs_store_worker_facade_no_model_or_network",
        "watch_id": COMPRESSOR, "empty": empty, "initial": initial, "no_op": no_op, "updated": updated, "stale": stale,
    }


def browser_fixture_payload():
    result = output_view_fixtures()
    historical = assessment_view_fixtures()
    from tests.test_watch_outputs_async import assessment_history_page_fixtures
    pages = assessment_history_page_fixtures()
    catalog = scope_catalog()
    scope = result["initial"]["read_case"]["data"]["case"]["projection"]["scope"]
    for entry in catalog["scopes"]:
        if entry["watch_id"] == result["watch_id"]:
            entry.update(pack_id=scope["pack_id"], pack_version=scope["pack_version"],
                         pack_sha256=scope["pack_sha256"], agent_profile_sha256=scope["profile_sha256"])
    return {
        "fixture_source": result["fixture_source"], "watch_id": result["watch_id"],
        "html": page(watch_id=result["watch_id"], catalog=catalog), "collection": fixtures()["collection"],
        "views": result["initial"], "no_op_views": result["no_op"], "changed_views": result["updated"],
        "escaping_views": escaping_response_views(result["updated"]),
        "assessment_scenarios": [
            {"name": name, "views": value["after"], "expect_delayed": name != "matching_noop"}
            for name, value in historical.items()
        ] + [{"name": f"{name}_before_projector", "views": historical[name]["available"]}
             for name in ("historical_material", "historical_noop")
        ] + [{"name": "manual_pages",
              "views": assessment_page_views(pages),
              "pages": {pages["first_page"]["data"]["assessment_next"]: pages["second_page"]},
              "expect_delayed": False},
             {"name": "escaped_historical_text",
              "views": escaping_assessment_views(historical["historical_noop"]["after"]),
              "expected_literal": "<img src=x onerror=alert(1)>"}],
    }


def escaping_response_views(views):
    """Adversarial display strings, not a domain-generated notification or changed case identity."""
    from agentic_itops.consumer.contracts import digest

    result = deepcopy(views)
    preview = result["notification_previews"]["data"]["previews"][0]
    preview["subject"] = preview["body"] = "<img src=x onerror=alert(1)>"
    preview["deep_link"] = "javascript:alert(1)"
    preview["preview_id"] = digest({key: value for key, value in preview.items() if key != "preview_id"})
    return result


def assessment_view_fixtures():
    from tests.test_watch_outputs_async import async_assessment_view_fixtures

    return {mode: async_assessment_view_fixtures(mode)
            for mode in ("historical_material", "historical_noop", "matching_noop")}


def escaping_assessment_views(views):
    """Adversarial display-only response derived from a real retained contribution."""
    from agentic_itops.consumer.contracts import digest

    result = deepcopy(views)
    item = result["read_case"]["data"]["assessment_history"][0]
    item["assessment"]["interpretations"] = ["<img src=x onerror=alert(1)>"]
    item["contribution_id"] = digest({key: value for key, value in item.items() if key != "contribution_id"})
    return result


def assessment_page_views(pages):
    """Route the backend-owned coherent facade bundle and exact cursor response."""
    assert pages["configured_max_assessment_history"] == 1
    assert pages["first_request"]["limit"] == pages["second_request"]["limit"] == 4
    assert pages["views"]["read_case"] == pages["first_page"]
    return {**pages["views"],
            "_assessment_pages": {pages["first_page"]["data"]["assessment_next"]: pages["second_page"]}}


@pytest.fixture(scope="module")
def actual_outputs():
    return output_view_fixtures()


@pytest.fixture(scope="module")
def actual_assessment_outputs():
    return assessment_view_fixtures()


@pytest.fixture(scope="module")
def actual_assessment_pages():
    from tests.test_watch_outputs_async import assessment_history_page_fixtures
    return assessment_history_page_fixtures()


def page(enabled=True, watch_id=PUMP, catalog=None):
    app = Flask("watch-output-portal-test", template_folder=str(REVIEW / "templates"))
    app.config.update(WATCH_OUTPUTS_UI_ENABLED=enabled)
    with app.test_request_context():
        return render_template("watch.html", nonce="outputs-test-nonce",
                               watch_scope_catalog=catalog or scope_catalog(),
                               selected_watch_id=watch_id)


@pytest.mark.parametrize("watch_id", [PUMP, COMPRESSOR])
@pytest.mark.parametrize("enabled", [False, True])
def test_outputs_are_feature_gated_and_read_only(watch_id, enabled):
    html = page(enabled, watch_id)
    assert ('src="/static/watch-outputs.js"' in html) == enabled
    assert ('id="outputs"' in html) == enabled
    assert ('href="#outputs"' in html) == enabled
    assert scope_bootstrap(html)["capabilities"]["outputs_read"] == enabled
    if enabled:
        assert "Synthetic / nonoperational — preview, not sent." in html
        assert "Observed recovery is not equipment repair or automatic case closure." in html
        assert "Routine normal observations stay quiet" in html
        assert 'id="outputs-request-status" role="status" aria-live="polite"' in html
        assert 'id="outputs-panel" class="detail-panel" hidden tabindex="-1"' in html
        section = html.split('<section id="outputs"', 1)[1].split('</section>', 1)[0]
        assert re.findall(r'<button[^>]*>([^<]+)</button>', section) == ["Refresh cases", "Dismiss case detail"]
    assert 'nonce="outputs-test-nonce"' in html


def test_outputs_deny_unknown_scope_and_explicit_read_capability_denial():
    assert 'src="/static/watch-outputs.js"' not in page(watch_id="unknown")
    catalog = scope_catalog()
    catalog["scopes"][1]["capabilities"]["outputs_read"] = False
    assert 'src="/static/watch-outputs.js"' not in page(watch_id=COMPRESSOR, catalog=catalog)


def test_outputs_script_is_bounded_get_only_and_has_no_sender():
    script = (REVIEW / "static" / "watch-outputs.js").read_text(encoding="utf-8")
    for unsafe in ("innerHTML", "insertAdjacentHTML", "setInterval", "localStorage", "sessionStorage"):
        assert unsafe not in script
    assert not re.search(r"\bmethod\s*:\s*['\"](?:POST|PUT|PATCH|DELETE)", script)
    assert 'limit: "10"' in script
    assert "watch-output-views-v1" in script
    assert "current_admission_authorized !== false" in script
    assert "projection.scope?.watch_id !== P.scope.watch_id" in script
    assert "link.href = localCaseLink(caseId)" in script
    assert "link.href = preview.deep_link" not in script


def run_dom(behavior, *, watch_id=PUMP, enabled=True, payloads=None, load_outputs=False, query=None):
    html = page(enabled, watch_id)
    ids = re.findall(r'\bid="([^"]+)"', html)
    harness = DOM_HARNESS.split('for (const file of ["watch.js",')[0]
    script = ("const F=" + json.dumps(fixtures()) + ";\nconst IDS=" + json.dumps(ids)
              + ";\nconst BOOT=" + json.dumps(scope_bootstrap(html))
              + ";\nconst O=" + json.dumps(payloads or {}) + ";\nconst QUERY=" + json.dumps(query) + ";\n" + harness + r"""
nodes["watch-scope-bootstrap"].textContent=JSON.stringify(BOOT);
location.search=QUERY??(BOOT.selected_watch_id==="midstream-observations-v1"?"":"?watch_id="+BOOT.selected_watch_id);
location.assign=()=>{};
let outputDelay=null, failedOutput=null;
intercept=(path, options)=>{
  if(!path.startsWith("/api/watch/outputs")) return null;
  const operation=new URL(path,location.origin).pathname.split("/").at(-1);
  const key=operation==="outputs"?"status":operation;
  if(outputDelay && key==="read_case") return outputDelay(path, options);
  if(failedOutput===key) return Promise.resolve({ok:false,status:503});
  const after=new URL(path,location.origin).searchParams.get("assessment_after");
  if(key==="read_case" && after && O._assessment_pages) {
    assert.ok(O._assessment_pages[after],`Missing actual history page for ${after}`);
    return Promise.resolve({ok:true,json:async()=>structuredClone(O._assessment_pages[after])});
  }
  assert.ok(O[key],`Missing actual output fixture ${key}`);
  return Promise.resolve({ok:true,json:async()=>structuredClone(O[key])});
};
vm.runInThisContext(fs.readFileSync("agentic_itops/review/static/watch.js","utf8"));
""" + (r"""
vm.runInThisContext(fs.readFileSync("agentic_itops/review/static/watch-outputs.js","utf8"));
""" if load_outputs else "") + "\n(async()=>{await flush();\n" + behavior + r"""
console.log("Outputs DOM passed");
})().catch(error=>{console.error(error);process.exitCode=1;});
""")
    node = shutil.which("node")
    assert node
    result = subprocess.run([node, "-"], input=script, encoding="utf-8", capture_output=True,
                            cwd=ROOT, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Outputs DOM passed" in result.stdout


@pytest.mark.parametrize("watch_id", [PUMP, COMPRESSOR])
def test_output_transport_is_scoped_and_feature_gated(watch_id):
    run_dom(r"""
const before=requests.length;
await assert.rejects(WatchPortal.read("/api/watch/outputs",new AbortController().signal),/not available/);
assert.equal(requests.length,before);
""", watch_id=watch_id, enabled=False, load_outputs=True)
    run_dom(r"""
intercept=path=>path.startsWith("/api/watch/outputs")?Promise.resolve({ok:true,json:async()=>({
  IsSynthetic:true,OperationalUse:"prohibited",execution_allowed:false,watch_id:BOOT.selected_watch_id
})}):null;
await WatchPortal.read("/api/watch/outputs/cases?limit=10",new AbortController().signal);
const url=new URL(requests.at(-1).path,location.origin);
assert.equal(url.searchParams.get("watch_id"),BOOT.selected_watch_id==="midstream-observations-v1"?null:BOOT.selected_watch_id);
assert.equal(url.searchParams.get("limit"),"10");
intercept=path=>path.startsWith("/api/watch/outputs")?Promise.resolve({ok:true,json:async()=>({
  IsSynthetic:true,OperationalUse:"prohibited",execution_allowed:false,watch_id:"foreign-scope"
})}):null;
await assert.rejects(WatchPortal.read("/api/watch/outputs/cases?limit=10",new AbortController().signal),/does not match/);
""", watch_id=watch_id)


def test_actual_output_facade_states_links_previews_and_stable_refresh(actual_outputs):
    payloads = {**actual_outputs["initial"], "_stale": actual_outputs["stale"],
                "_updated": actual_outputs["updated"], "_empty": actual_outputs["empty"]}
    run_dom(r"""
assert.equal(requests.filter(r=>r.path.startsWith("/api/watch/outputs")).length,2);
assert.match(nodes["outputs-request-status"].textContent,/Retained case view refreshed/);
assert.equal(nodes["outputs-cases"].children.length,1);
for(const name of ["Numerical condition (current view)","AI assessment state","Delivery state","Human case state"]) {
  assert.ok(nodes["outputs-cases"].textContent.includes(name));
}
assert.match(nodes["outputs-cases"].textContent,/Preview only — not sent/);
assert.match(nodes["outputs-cases"].textContent,/Paused/);
assert.match(nodes["outputs-cases"].textContent,/Open/);
const original=structuredClone(O.read_case.data.case);
let evidenceSelection=null;
WatchPortal.openProfile=(snapshot,revision)=>{evidenceSelection={snapshot,revision};};
nodes["analysis-panel"]=new Element("div");
click(nodes["outputs-cases"],"Read case timeline"); await flush();
assert.match(nodes["outputs-detail-status"].textContent,/Retained case loaded/);
assert.ok(nodes["outputs-detail"].textContent.includes(original.latest_revision.projection.source.snapshot_id));
assert.ok(nodes["outputs-detail"].textContent.includes(original.latest_revision.projection.source.revision_id));
assert.ok(nodes["outputs-detail"].textContent.includes(original.latest_revision.projection.source.pack_sha256));
assert.match(nodes["outputs-detail"].textContent,/Material case timeline/);
assert.match(nodes["outputs-detail"].textContent,/not a current freshness check/);
click(nodes["outputs-detail"],"Inspect pinned numerical evidence");
assert.deepEqual(evidenceSelection,{
  snapshot:original.latest_revision.projection.source.snapshot_id,
  revision:original.latest_revision.projection.source.revision_id,
});
click(nodes["outputs-detail"],"Read notification previews"); await flush();
assert.match(nodes["outputs-detail-status"].textContent,/Nothing was sent, scheduled or acknowledged/);
const preview=O.notification_previews.data.previews[0];
assert.ok(preview);
assert.ok(nodes["outputs-detail"].textContent.includes(preview.subject));
assert.ok(nodes["outputs-detail"].textContent.includes(preview.case_revision_id));
const link=find(nodes["outputs-detail"],n=>n.tagName==="A");
const url=new URL(link.href,location.origin);
assert.equal(url.pathname,"/watch");
assert.equal(url.searchParams.get("watch_id"),BOOT.selected_watch_id);
assert.equal(url.searchParams.get("case_id"),original.case_id);
assert.equal(url.hash,"#outputs");
nodes["outputs-refresh"].dispatchEvent(new Event("click")); await flush();
assert.equal(nodes["outputs-cases"].children.length,1);
assert.equal(nodes["outputs-cases"].children[0].attributes["data-case-id"],original.case_id);
assert.equal(nodes["outputs-panel"].hidden,true);
Object.assign(O,O._updated);
nodes["outputs-refresh"].dispatchEvent(new Event("click")); await flush();
assert.equal(nodes["outputs-cases"].children.length,1);
assert.equal(nodes["outputs-cases"].children[0].attributes["data-case-id"],original.case_id);
assert.match(nodes["outputs-cases"].textContent,/Revision 2/);
assert.match(nodes["outputs-cases"].textContent,/Observed recovery — not equipment repair or case closure/);
assert.match(nodes["outputs-cases"].textContent,/Human case stateOpen/);
click(nodes["outputs-cases"],"Read case timeline"); await flush();
assert.match(nodes["outputs-detail"].textContent,/2 material revisions returned/);
assert.ok(nodes["outputs-detail"].textContent.includes(original.latest_revision.revision_id));
const recovered=structuredClone(O.read_case.data.case);
Object.assign(O,O._stale);
nodes["outputs-refresh"].dispatchEvent(new Event("click")); await flush();
assert.match(nodes["outputs-cases"].textContent,/Unknown \/ insufficient numerical evidence/);
assert.match(nodes["outputs-cases"].textContent,/Stale/);
click(nodes["outputs-cases"],"Read case timeline"); await flush();
assert.ok(nodes["outputs-detail"].textContent.includes(recovered.latest_revision.revision_id),
  "Wall-clock aging must preserve the historical revision");
Object.assign(O,O._empty);
nodes["outputs-refresh"].dispatchEvent(new Event("click")); await flush();
assert.match(nodes["outputs-cases"].textContent,/No retained cases/);
assert.match(nodes["outputs-cases"].textContent,/No case is not a healthy verdict/);
assert.ok(requests.filter(r=>r.path.startsWith("/api/watch/outputs")).every(r=>
  new URL(r.path,location.origin).searchParams.get("watch_id")===BOOT.selected_watch_id));
assert.ok(requests.every(r=>r.options.method===undefined));
""", watch_id=COMPRESSOR, payloads=payloads, load_outputs=True)


def test_actual_output_facade_untrusted_text_and_partial_failures(actual_outputs):
    run_dom(r"""
const unsafe="<img src=x onerror=alert(1)>";
click(nodes["outputs-cases"],"Read case timeline"); await flush();
const canonical=O.read_case.data.case.projection.entity;
assert.equal(find(nodes["outputs-detail"],n=>n.tagName==="H4").textContent,
  `${canonical.entity_id} · ${canonical.location_id}`,"Case heading retains its exact bound entity identity");
click(nodes["outputs-detail"],"Read notification previews"); await flush();
assert.equal(find(nodes["outputs-detail"],n=>n.tagName==="H4").textContent,unsafe,
  "The notification subject must render the exact attack string as text, not merely appear in provenance");
const previewCard=find(nodes["outputs-detail"],n=>n.tagName==="ARTICLE");
assert.equal(find(previewCard,n=>n.tagName==="P").textContent,unsafe,
  "The notification body must render the exact attack string as text");
assert.ok(!find(nodes["outputs-detail"],n=>n.tagName==="IMG"));
assert.ok(find(nodes["outputs-detail"],n=>n.tagName==="A").href.startsWith("/watch?"));
failedOutput="status";
nodes["outputs-refresh"].dispatchEvent(new Event("click")); await flush();
assert.match(nodes["outputs-request-status"].textContent,/Partial or unavailable/);
assert.equal(nodes["outputs-cases"].children.length,1);
failedOutput="cases";
nodes["outputs-refresh"].dispatchEvent(new Event("click")); await flush();
assert.match(nodes["outputs-request-status"].textContent,/Cases unavailable/);
assert.equal(nodes["outputs-cases"].textContent,"");
assert.ok(!nodes["outputs-cases"].textContent.includes("No retained cases"),
  "Failed reads must not become success-shaped empty results");
failedOutput=null;
O.cases.data.cases.push(structuredClone(O.cases.data.cases[0]));
nodes["outputs-refresh"].dispatchEvent(new Event("click")); await flush();
assert.match(nodes["outputs-request-status"].textContent,/Duplicate stable case/);
assert.equal(nodes["outputs-cases"].textContent,"");
""", watch_id=COMPRESSOR, payloads=escaping_response_views(actual_outputs["initial"]), load_outputs=True)


def test_escaping_probe_preserves_case_and_evidence_bindings(actual_outputs):
    from agentic_itops.watch_outputs.contracts import verify_seal

    original = actual_outputs["updated"]
    hostile = escaping_response_views(original)
    for operation in ("status", "cases", "read_case"):
        assert hostile[operation] == original[operation]
    before = original["notification_previews"]["data"]["previews"][0]
    after = hostile["notification_previews"]["data"]["previews"][0]
    for key in before.keys() - {"subject", "body", "deep_link", "preview_id"}:
        assert after[key] == before[key]
    assert before["subject"] != after["subject"]
    verify_seal(after, "preview_id")


@pytest.mark.parametrize("mode", ["success", "failure", "diagnostics-error", "cleanup-error", "combined-errors"])
def test_browser_gate_persists_exclusive_reports_without_browser(tmp_path, mode):
    node = shutil.which("node")
    assert node
    script = r"""
const assert=require("node:assert/strict"), fs=require("node:fs");
const {withReport,errorDetails}=require("./tests/watch_outputs_browser_accept.cjs");
const target=process.argv[2], mode=process.argv[3];
(async()=>{
  const original=new Error("deliberate assertion probe");
  let closed=false;
  const invoke=()=>withReport(target,async state=>{
    state.report.phase="test-phase";
    state.report.requests=["/api/watch/outputs/cases?limit=10"];
    state.browser={close:async()=>{closed=true;if(["cleanup-error","combined-errors"].includes(mode)) throw new Error("cleanup failed");}};
    state.page={evaluate:async()=>{
      if(["diagnostics-error","combined-errors"].includes(mode)) throw new Error("page unavailable");
      return {url:"http://outputs-fixture.local/watch",detail_status:"probe status"};
    }};
    if(["failure","diagnostics-error","combined-errors"].includes(mode)) throw original;
  });
  if(mode==="success") await invoke();
  else if(mode==="cleanup-error") await assert.rejects(invoke,/cleanup failed/);
  else await assert.rejects(invoke,error=>error===original);
  const bytes=fs.readFileSync(target,"utf8"), report=JSON.parse(bytes);
  assert.equal(report.passed,mode==="success");
  assert.equal(report.phase,"test-phase");
  assert.ok(report.started_at && report.completed_at);
  assert.equal(closed,true);
  if(mode==="failure") assert.equal(report.page_diagnostics.detail_status,"probe status");
  if(["diagnostics-error","combined-errors"].includes(mode)) {
    assert.equal(report.failure.message,original.message);
    assert.equal(report.diagnostics_error.message,"page unavailable");
  }
  if(["cleanup-error","combined-errors"].includes(mode)) assert.equal(report.cleanup_error.message,"cleanup failed");
  let called=false;
  await assert.rejects(()=>withReport(target,async()=>{called=true;}),error=>error.code==="EEXIST");
  assert.equal(called,false,"An existing report must be refused before callback/browser startup");
  assert.equal(fs.readFileSync(target,"utf8"),bytes,"Existing evidence bytes must never be overwritten");
  const circular={};circular.self=circular;
  original.actual=circular;
  assert.doesNotThrow(()=>JSON.stringify(errorDetails(original)));
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
    result = subprocess.run([node, "-", str(tmp_path / "report.json"), mode], input=script,
                            encoding="utf-8", capture_output=True, cwd=ROOT, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_browser_gate_persists_startup_failure_before_loading_playwright(tmp_path, monkeypatch):
    node = shutil.which("node")
    assert node
    monkeypatch.delenv("WATCH_PLAYWRIGHT_MODULE", raising=False)
    report = tmp_path / "startup-failure.json"
    result = subprocess.run(
        [node, str(ROOT / "tests" / "watch_outputs_browser_accept.cjs"), "unused-fixture.json", str(report)],
        encoding="utf-8", capture_output=True, cwd=ROOT, timeout=30)
    assert result.returncode == 1, result.stdout + result.stderr
    failure = json.loads(report.read_text(encoding="utf-8"))
    assert failure["passed"] is False
    assert failure["phase"] == "initialization"
    assert "WATCH_PLAYWRIGHT_MODULE" in failure["failure"]["message"]


def test_actual_facade_missing_optional_state_does_not_invent_success(actual_outputs):
    run_dom(r"""
delete O.cases.data.cases[0].human;
delete O.cases.data.cases[0].ai;
delete O.cases.data.cases[0].freshness;
delete O.cases.data.cases[0].current_condition;
O.cases.data.next="a".repeat(64);
nodes["outputs-refresh"].dispatchEvent(new Event("click")); await flush();
assert.match(nodes["outputs-cases"].textContent,/Numerical condition not reported/);
assert.match(nodes["outputs-cases"].textContent,/Human case stateNot reported — no closure inferred/);
assert.match(nodes["outputs-cases"].textContent,/Current source freshnessNot reported/);
assert.match(nodes["outputs-bounds"].textContent,/more cases omitted/);
O.status.output_service_version="invalid-version";
nodes["outputs-refresh"].dispatchEvent(new Event("click")); await flush();
assert.match(nodes["outputs-request-status"].textContent,/Invalid scoped case response/);
assert.equal(nodes["outputs-summary"].textContent,"");
""", watch_id=COMPRESSOR, payloads=actual_outputs["initial"], load_outputs=True)


def test_actual_noop_new_receipt_keeps_historical_material_revision(actual_outputs):
    run_dom(r"""
const head=O.read_case.data.case;
assert.notEqual(head.projection.projection_sha256,head.latest_revision.projection.projection_sha256);
assert.notEqual(head.projection.source.snapshot_id,head.latest_revision.projection.source.snapshot_id);
assert.equal(nodes["outputs-cases"].children.length,1);
assert.match(nodes["outputs-request-status"].textContent,/Retained case view refreshed/);
let selected=null;
WatchPortal.openProfile=(snapshot,revision)=>{selected={snapshot,revision};};
nodes["analysis-panel"]=new Element("div");
click(nodes["outputs-cases"],"Read case timeline"); await flush();
assert.match(nodes["outputs-detail-status"].textContent,/Retained case loaded/);
assert.match(nodes["outputs-detail"].textContent,/Latest observed receipt — separate from material history/);
assert.ok(nodes["outputs-detail"].textContent.includes(head.projection.source.snapshot_id));
assert.ok(nodes["outputs-detail"].textContent.includes(head.latest_revision.projection.source.snapshot_id));
click(nodes["outputs-detail"],"Inspect latest observed numerical receipt");
assert.deepEqual(selected,{snapshot:head.projection.source.snapshot_id,revision:head.projection.source.revision_id});
click(nodes["outputs-detail"],"Inspect pinned numerical evidence");
assert.deepEqual(selected,{snapshot:head.latest_revision.projection.source.snapshot_id,revision:head.latest_revision.projection.source.revision_id});
assert.match(nodes["outputs-detail"].textContent,/1 material revisions returned/);
""", watch_id=COMPRESSOR, payloads=actual_outputs["no_op"], load_outputs=True)


def test_historical_assessment_empty_and_legacy_are_not_healthy(actual_outputs):
    run_dom(r"""
assert.deepEqual(O.read_case.data.assessment_history,[]);
click(nodes["outputs-cases"],"Read case timeline"); await flush();
let section=find(nodes["outputs-detail"],n=>n.id==="outputs-assessments");
assert.ok(section);
assert.match(section.textContent,/No retained historical assessments returned/);
assert.match(section.textContent,/does not establish equipment health/);
assert.equal(find(section,n=>n.id==="outputs-assessments-status").attributes["role"],"status");
assert.equal(find(section,n=>n.tagName==="BUTTON"),undefined,"Empty history must not create paging requests");
const before=requests.length;
await flush();
assert.equal(requests.length,before,"No history polling or eager fan-out");
for(const name of ["assessment_history","assessment_next","assessments_truncated"]) delete O.read_case.data[name];
click(nodes["outputs-cases"],"Read case timeline"); await flush();
section=find(nodes["outputs-detail"],n=>n.id==="outputs-assessments");
assert.match(section.textContent,/was not returned by this service/);
assert.ok(!section.textContent.includes("No retained historical assessments returned"),
  "Legacy missing fields must not become a success-shaped empty history");
O.read_case.data.assessment_history=[];
click(nodes["outputs-cases"],"Read case timeline"); await flush();
section=find(nodes["outputs-detail"],n=>n.id==="outputs-assessments");
assert.match(section.textContent,/Historical assessments unavailable/);
assert.match(nodes["outputs-detail-status"].textContent,/Retained case loaded/);
assert.match(nodes["outputs-detail"].textContent,/Material case timeline/);
""", watch_id=COMPRESSOR, payloads=actual_outputs["initial"], load_outputs=True)


@pytest.mark.parametrize("mode", ["historical_material", "historical_noop", "matching_noop"])
@pytest.mark.parametrize("phase", ["available", "after"])
def test_delayed_assessment_keeps_original_source_and_current_state(actual_assessment_outputs, mode, phase):
    run_dom(r"""
const current=O.read_case.data.case, original=O.read_case.data.assessment_history[0];
let selected=null, review=null;
WatchPortal.openProfile=(snapshot,revision)=>{selected={snapshot,revision};};
WatchPortal.openReview=id=>{review=id;};
nodes["analysis-panel"]=new Element("div");
click(nodes["outputs-cases"],"Read case timeline"); await flush();
const section=find(nodes["outputs-detail"],n=>n.id==="outputs-assessments");
assert.match(section.textContent,/Historical assessment page loaded/);
assert.match(section.textContent,/Historical as of/);
assert.match(section.textContent,/not equipment repair or case closure/);
assert.ok(section.textContent.includes(`Original numerical revision ${original.source.sequence}`));
assert.ok(section.textContent.includes(original.source.snapshot_id));
assert.ok(section.textContent.includes(original.source.revision_id));
assert.ok(section.textContent.includes(original.source.pack_sha256));
assert.ok(section.textContent.includes(original.assessment_artifact_sha256));
assert.ok(nodes["outputs-detail"].textContent.includes(current.projection.source.snapshot_id));
assert.ok(nodes["outputs-detail"].textContent.includes(current.latest_revision.projection.source.snapshot_id));
const state=find(nodes["outputs-detail"],n=>n.tagName==="DL");
const stateText=state.textContent;
const calls=requests.length;
click(section,"Inspect original assessment evidence");
assert.deepEqual(selected,{snapshot:original.source.snapshot_id,revision:original.source.revision_id});
click(section,"Inspect historical AI assessment");
assert.equal(review,original.review_id);
assert.equal(requests.length,calls,"Inspect callbacks bind exact IDs without hidden fetch cascade");
assert.equal(state.textContent,stateText,"Historical rendering must not relabel current AI or freshness");
assert.deepEqual(O.read_case.data.case,current);
assert.equal(find(section,n=>n.tagName==="BUTTON"&&n.textContent==="Read older historical assessments"),undefined);
assert.equal(requests.filter(r=>r.path.includes("/read_case")).length,1);
""", watch_id=COMPRESSOR, payloads=actual_assessment_outputs[mode][phase], load_outputs=True)


def test_historical_assessment_escapes_text_and_rejects_cross_source(actual_assessment_outputs):
    original = actual_assessment_outputs["historical_noop"]["after"]
    hostile = escaping_assessment_views(original)
    assert hostile["read_case"]["data"]["case"] == original["read_case"]["data"]["case"]
    for key in ("source", "review_id", "case_id", "watch_id", "assessment_artifact_sha256", "expected_context_sha256"):
        assert hostile["read_case"]["data"]["assessment_history"][0][key] == original["read_case"]["data"]["assessment_history"][0][key]
    run_dom(r"""
click(nodes["outputs-cases"],"Read case timeline"); await flush();
let section=find(nodes["outputs-detail"],n=>n.id==="outputs-assessments");
assert.ok(find(section,n=>n.tagName==="LI"&&n.textContent==="<img src=x onerror=alert(1)>"),
  "Exact model text must render visibly, not only inside provenance");
assert.ok(!find(section,n=>n.tagName==="IMG"));
const entry=O.read_case.data.assessment_history[0], clean=structuredClone(entry);
for(const mutate of [
  item=>{item.watch_id="foreign";},
  item=>{item.source.run_id="foreign";},
  item=>{item.source.pack_sha256="a".repeat(64);},
  item=>{item.current_admission_authorized=true;},
  item=>{item.assessment.review_id="a".repeat(64);},
]) {
  O.read_case.data.assessment_history=[structuredClone(clean)];
  mutate(O.read_case.data.assessment_history[0]);
  click(nodes["outputs-cases"],"Read case timeline"); await flush();
  section=find(nodes["outputs-detail"],n=>n.id==="outputs-assessments");
  assert.match(section.textContent,/Historical assessments unavailable/);
  assert.ok(!find(section,n=>n.className.includes("historical-assessment")));
  assert.match(nodes["outputs-detail"].textContent,/Material case timeline/);
}
O.read_case.data.assessment_history=[clean,structuredClone(clean)];
click(nodes["outputs-cases"],"Read case timeline"); await flush();
assert.match(find(nodes["outputs-detail"],n=>n.id==="outputs-assessments").textContent,/Invalid bounded historical assessment page/);
""", watch_id=COMPRESSOR, payloads=hostile, load_outputs=True)


def test_historical_assessment_manual_pages_are_scoped_bounded_and_replace_only_history(
        actual_assessment_pages):
    run_dom(r"""
click(nodes["outputs-cases"],"Read case timeline"); await flush();
const detail=nodes["outputs-detail"];
const section=find(detail,n=>n.id==="outputs-assessments");
const first=O.read_case.data.assessment_history[0], cursor=O.read_case.data.assessment_next;
const second=O._assessment_pages[cursor].data.assessment_history[0];
const originalSiblings=detail.children.filter(node=>node!==section).map(node=>[node,node.textContent]);
assert.notEqual(first.review_id,second.review_id);
const calls=requests.length;
await flush();
assert.equal(requests.length,calls,"Next cursor must not trigger automatic paging");
click(section,"Read older historical assessments"); await flush();
assert.equal(requests.length,calls+1);
const url=new URL(requests.at(-1).path,location.origin);
assert.equal(url.pathname,"/api/watch/outputs/read_case");
assert.equal(url.searchParams.get("watch_id"),BOOT.selected_watch_id);
assert.equal(url.searchParams.get("case_id"),O.read_case.data.case.case_id);
assert.equal(url.searchParams.get("assessment_after"),cursor);
assert.match(cursor,/^[a-f0-9]{64}$/,"Assessment cursor is a lowercase hash, not a UUID");
assert.equal(url.searchParams.get("limit"),"4");
assert.ok(find(section,n=>n.attributes["data-review-id"]===second.review_id));
assert.equal(find(section,n=>n.attributes["data-review-id"]===first.review_id),undefined,
  "Paging must replace the bounded history page rather than accumulate cards");
assert.equal(find(section,n=>n.tagName==="BUTTON"&&n.textContent==="Read older historical assessments"),undefined);
assert.match(section.textContent,/No additional assessment page reported/);
assert.equal(document.activeElement.id,"outputs-assessments-status");
for(const [node,content] of originalSiblings) {
  assert.ok(detail.children.includes(node),"Current/material DOM nodes must remain untouched");
  assert.equal(node.textContent,content);
}
click(section,"Read newest historical assessments"); await flush();
assert.equal(new URL(requests.at(-1).path,location.origin).searchParams.get("assessment_after"),null);
assert.ok(find(section,n=>n.attributes["data-review-id"]===first.review_id));
assert.equal(requests.length,calls+2);
""", watch_id=COMPRESSOR,
            payloads=assessment_page_views(actual_assessment_pages),
            load_outputs=True)


def test_historical_assessment_page_failures_retain_previous_facts(
        actual_assessment_pages):
    run_dom(r"""
click(nodes["outputs-cases"],"Read case timeline"); await flush();
const section=find(nodes["outputs-detail"],n=>n.id==="outputs-assessments");
const cursor=O.read_case.data.assessment_next, first=O.read_case.data.assessment_history[0];
const clean=structuredClone(O._assessment_pages[cursor]);
const status=find(section,n=>n.id==="outputs-assessments-status");
const retry=()=>click(section,"Read older historical assessments");
failedOutput="read_case";
retry(); await flush();
assert.match(status.textContent,/HTTP 503/);
assert.match(status.textContent,/Previously displayed assessment page retained/);
assert.ok(find(section,n=>n.attributes["data-review-id"]===first.review_id));
failedOutput=null;
for(const mutate of [
  page=>{page.watch_id="foreign";},
  page=>{page.data.case.case_id="a".repeat(64);},
  page=>{delete page.data.assessment_history;},
  page=>{page.data.assessment_next=cursor;page.data.assessments_truncated=true;},
  page=>{page.data.assessment_history=Array(5).fill(page.data.assessment_history[0]);},
]) {
  O._assessment_pages[cursor]=structuredClone(clean);
  mutate(O._assessment_pages[cursor]);
  retry(); await flush();
  assert.match(status.textContent,/Historical assessments unavailable/);
  assert.ok(find(section,n=>n.attributes["data-review-id"]===first.review_id));
  assert.equal(find(section,n=>n.tagName==="BUTTON"&&n.textContent==="Read older historical assessments").disabled,false);
}
O._assessment_pages[cursor]=clean;
retry(); await flush();
assert.match(status.textContent,/Historical assessment page loaded/);
assert.ok(find(section,n=>n.attributes["data-review-id"]===clean.data.assessment_history[0].review_id));
""", watch_id=COMPRESSOR,
            payloads=assessment_page_views(actual_assessment_pages),
            load_outputs=True)


@pytest.mark.parametrize("leave", ["refresh", "preview", "dismiss", "scope"])
def test_historical_assessment_page_races_cannot_reopen_or_replace_selection(
        actual_assessment_pages, leave):
    run_dom("const LEAVE=" + json.dumps(leave) + r""";
click(nodes["outputs-cases"],"Read case timeline"); await flush();
const section=find(nodes["outputs-detail"],n=>n.id==="outputs-assessments");
const next=O._assessment_pages[O.read_case.data.assessment_next];
let finish;
outputDelay=()=>new Promise(resolve=>{finish=resolve;});
click(section,"Read older historical assessments"); await flush();
const pending=requests.at(-1);
assert.equal(pending.options.signal.aborted,false);
if(LEAVE==="refresh") nodes["outputs-refresh"].dispatchEvent(new Event("click"));
if(LEAVE==="preview") click(nodes["outputs-detail"],"Read notification previews");
if(LEAVE==="dismiss") nodes["outputs-dismiss"].dispatchEvent(new Event("click"));
if(LEAVE==="scope") document.dispatchEvent(new Event("watch:scope"));
await flush();
assert.equal(pending.options.signal.aborted,true);
const previous=nodes["outputs-detail"].textContent, hidden=nodes["outputs-panel"].hidden;
const focus=document.activeElement;
finish({ok:true,json:async()=>structuredClone(next)}); await flush();
assert.equal(nodes["outputs-detail"].textContent,previous,"Stale page completion must not replace the new selection");
assert.equal(nodes["outputs-panel"].hidden,hidden,"Stale page completion must not reopen a dismissed panel");
assert.equal(document.activeElement,focus,"Stale page completion must not steal focus");
""", watch_id=COMPRESSOR,
            payloads=assessment_page_views(actual_assessment_pages),
            load_outputs=True)


def test_actual_output_facade_selection_race_and_binding_rejection(actual_outputs):
    run_dom(r"""
let finish;
outputDelay=()=>new Promise(resolve=>{finish=resolve;});
click(nodes["outputs-cases"],"Read case timeline"); await flush();
const pending=requests.findLast(r=>r.path.includes("/read_case"));
nodes["outputs-refresh"].dispatchEvent(new Event("click")); await flush();
assert.equal(pending.options.signal.aborted,true);
finish({ok:true,json:async()=>structuredClone(O.read_case)}); await flush();
assert.equal(nodes["outputs-panel"].hidden,true);
assert.equal(nodes["outputs-detail"].textContent,"");
outputDelay=null;
O.read_case.data.case.latest_revision.projection.scope.watch_id="midstream-observations-v1";
click(nodes["outputs-cases"],"Read case timeline"); await flush();
assert.match(nodes["outputs-detail-status"].textContent,/does not match/);
assert.equal(nodes["outputs-detail"].textContent,"");
O.cases.watch_id="midstream-observations-v1";
nodes["outputs-refresh"].dispatchEvent(new Event("click")); await flush();
assert.match(nodes["outputs-request-status"].textContent,/does not match/);
assert.equal(nodes["outputs-cases"].textContent,"");
""", watch_id=COMPRESSOR, payloads=actual_outputs["initial"], load_outputs=True)


def test_actual_case_deep_link_is_lazy_bounded_read_only(actual_outputs):
    case_id = actual_outputs["initial"]["read_case"]["data"]["case"]["case_id"]
    run_dom(r"""
assert.equal(requests.filter(r=>r.path.startsWith("/api/watch/outputs")).length,3);
assert.equal(requests.filter(r=>r.path.includes("/read_case")).length,1);
assert.ok(!requests.some(r=>r.path.includes("/notification_previews")));
assert.match(nodes["outputs-detail-status"].textContent,/Retained case loaded/);
assert.equal(nodes["outputs-panel"].hidden,false);
""", watch_id=COMPRESSOR, payloads=actual_outputs["initial"], load_outputs=True,
            query=f"?watch_id={COMPRESSOR}&case_id={case_id}")
    run_dom(r"""
assert.equal(requests.filter(r=>r.path.startsWith("/api/watch/outputs")).length,2);
assert.ok(!requests.some(r=>r.path.includes("/read_case")));
assert.match(nodes["outputs-request-status"].textContent,/Invalid case deep link/);
""", watch_id=COMPRESSOR, payloads=actual_outputs["initial"], load_outputs=True,
            query=f"?watch_id={COMPRESSOR}&case_id=invalid")
