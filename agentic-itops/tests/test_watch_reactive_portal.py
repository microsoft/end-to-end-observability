"""Read-only portal tests use real reactive backend pages and the existing Node DOM runner."""
import json
import re
import shutil
import subprocess
from contextlib import ExitStack
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

from flask import Flask, render_template
import pytest

from tests.test_watch_portal import DOM_HARNESS, ROOT, REVIEW, fixtures
from tests.test_watch_scope_portal import PUMP, COMPRESSOR, scope_catalog, scope_bootstrap


@pytest.fixture(scope="module")
def reactive_views():
    from agentic_itops.consumer.contracts import canonical
    from agentic_itops.service_watch_reactive import WorkerWatchReactiveService
    from agentic_itops.watch_reactive.runtime import WatchReactiveBackend
    from agentic_itops.watch_reactive.config import WatchReactiveConfig
    from agentic_itops.watch_outputs.config import WatchOutputsConfig
    from tests.test_watch_analysis_gateway import BUILD
    from tests.test_watch_core import setup
    from tests.test_watch_outputs_store import case_pipeline
    from tests.test_watch_reactive_backend import reactive

    with ExitStack() as stack:
        collector = setup.__wrapped__()
        original = next(collector)
        stack.callback(lambda: next(collector, None))
        item = reactive.__wrapped__(case_pipeline.__wrapped__(original))
        claim = item.store.claim(item.config)
        assert claim is not None
        config = replace(item.config, max_response_bytes=25000)
        backend = WatchReactiveBackend(config, item.store)
        service = WorkerWatchReactiveService(Mock(), backend, watch_id=config.watch_id, build_probe=lambda: BUILD)
        item.store.event(config, claim, "stage_validated", {
            "agent": "rca-investigator", "output": {
                "hypotheses": [{"hypothesis": "<img src=x onerror=alert(1)> bounded hypothesis",
                                "confidence": "low", "evidence": ["original-case"],
                                "contradicting_evidence": [], "next_check": "Review source observations"}],
                "evidence_gaps": ["Physical causation remains unverified"],
            }})
        item.store.event(config, claim, "stage_validated", {
            "agent": "remediation-planner", "output": {
                "plan": {"proposed_action": "none", "rationale": "Review evidence; no action authorized"}}})
        item.store.event(config, claim, "stage_validated", {
            "agent": "incident-comms", "output": {"engineer_update": "bounded retained text " * 1800}})
        for index in range(22):
            item.store.event(config, claim, "stage_started", {"agent": "unit", "index": index})
        item.store.finish(config, claim, "completed")

        def capture(service):
            values, after = {}, None

            def invoke(operation, body):
                value = service.invoke({}, operation, body)
                value["gateway_build"] = {**BUILD, "service": "review"}
                values[operation + "|" + canonical(body).decode()] = value
                return value

            invoke("status", {})
            invoke("investigations", {"limit": 20})
            invoke("investigations", {"limit": 20, "case_id": claim["case_id"]})
            while True:
                body = {"investigation_id": claim["investigation_id"], "limit": 20}
                if after:
                    body["after"] = after
                value = invoke("read_investigation", body)
                after = value["data"]["next"]
                if after is None:
                    break
            return values

        initial = capture(service)
        item.clock[0] += timedelta(hours=1)
        stale = capture(service)
        disabled = WorkerWatchReactiveService(
            Mock(), WatchReactiveBackend(replace(config, enabled=False, execution_enabled=False, authority=None)),
            watch_id=config.watch_id, build_probe=lambda: BUILD)
        disabled_status = disabled.invoke({}, "status", {})
        disabled_status["gateway_build"] = {**BUILD, "service": "review"}
        disabled_list = disabled.invoke({}, "investigations", {"limit": 20})
        disabled_list["gateway_build"] = {**BUILD, "service": "review"}
        pump = WorkerWatchReactiveService(
            Mock(), WatchReactiveBackend(WatchReactiveConfig(
                WatchOutputsConfig(item.output.source.backends[PUMP].config))),
            watch_id=PUMP, build_probe=lambda: BUILD)
        pump_disabled = {}
        for operation, body in (("status", {}), ("investigations", {"limit": 20})):
            value = pump.invoke({}, operation, body)
            value["gateway_build"] = {**BUILD, "service": "review"}
            pump_disabled[operation + "|" + canonical(body).decode()] = value
        assert item.output.source.provider.calls == []
        return {"watch_id": config.watch_id, "case_id": claim["case_id"],
                "investigation_id": claim["investigation_id"], "initial": initial, "stale": stale,
                "pump_disabled": pump_disabled,
                "disabled": {"status|{}": disabled_status, 'investigations|{"limit":20}': disabled_list}}


def page(watch_id=PUMP, enabled=True, capability=True):
    catalog = scope_catalog()
    for item in catalog["scopes"]:
        item["capabilities"]["reactive_read"] = capability
    app = Flask("reactive-portal", template_folder=str(REVIEW / "templates"))
    app.config.update(WATCH_REACTIVE_UI_ENABLED=enabled)
    with app.test_request_context():
        return render_template("watch.html", nonce="reactive-test",
                               watch_scope_catalog=catalog, selected_watch_id=watch_id)


@pytest.mark.parametrize("watch_id", [PUMP, COMPRESSOR])
@pytest.mark.parametrize("enabled,capability", [(False, True), (True, False), (True, True)])
def test_visibility_requires_independent_ui_flag_and_scope_capability(watch_id, enabled, capability):
    html = page(watch_id, enabled, capability)
    shown = enabled and capability
    assert ('src="/static/watch-reactive.js"' in html) == shown
    assert ('id="reactive"' in html) == shown
    assert scope_bootstrap(html)["capabilities"]["reactive_read"] == shown
    if shown:
        assert "Completed means retained investigation output, not approved or accepted" in html
        assert "Observed recovery is not equipment repair or case closure" in html
        assert "cannot trigger, execute, retry, reconcile, send, remediate, accept or close anything" in html
        section = html.split('<section id="reactive"', 1)[1].split("</section>", 1)[0]
        assert re.findall(r'<button[^>]*>([^<]+)</button>', section) == [
            "Refresh investigations", "Dismiss investigation detail"]


def test_script_has_no_mutations_polling_or_unsafe_html():
    script = (REVIEW / "static" / "watch-reactive.js").read_text("utf-8")
    for unsafe in ("innerHTML", "insertAdjacentHTML", "setInterval", "localStorage", "sessionStorage"):
        assert unsafe not in script
    assert not re.search(r"\bmethod\s*:\s*['\"](?:POST|PUT|PATCH|DELETE)", script)
    assert 'limit: "20"' in script


def run_dom(views, behavior, *, enabled=True, query=None, mode="initial"):
    html = page(views["watch_id"], enabled)
    harness = DOM_HARNESS.split('for (const file of ["watch.js",')[0]
    script = ("const F=" + json.dumps(fixtures()) + ";\nconst IDS="
              + json.dumps(re.findall(r'\bid="([^"]+)"', html))
              + ";\nconst BOOT=" + json.dumps(scope_bootstrap(html))
              + ";\nconst V=" + json.dumps(views) + ";\n" + harness
              + "\nlocation.search=" + json.dumps(query if query is not None else "?watch_id=" + views["watch_id"]) + ";"
              + "\nlet mode=" + json.dumps(mode) + ";" + r"""
nodes["watch-scope-bootstrap"].textContent=JSON.stringify(BOOT);
location.assign=()=>{};
global.crypto=require("node:crypto").webcrypto;
let corrupt=null, offline=false, delayed=null;
intercept=(path,options)=>{
 if(!path.startsWith("/api/watch/reactive")) return null;
 if(delayed) return delayed(path,options);
 if(offline) return Promise.resolve({ok:false,status:503});
 const url=new URL(path,location.origin), op=url.pathname.split("/").at(-1);
 const body=Object.fromEntries([...url.searchParams].filter(([key])=>key!=="watch_id")
   .sort(([a],[b])=>a.localeCompare(b)).map(([key,value])=>[key,key==="limit"?Number(value):value]));
 const original=V[mode][op+"|"+JSON.stringify(body)];
 assert.ok(original,`Missing actual backend fixture ${op}|${JSON.stringify(body)}`);
 const response=structuredClone(original);
 if(corrupt) corrupt(response,op);
 return Promise.resolve({ok:true,json:async()=>response});
};
vm.runInThisContext(fs.readFileSync("agentic_itops/review/static/watch.js","utf8"));
vm.runInThisContext(fs.readFileSync("agentic_itops/review/static/watch-reactive.js","utf8"));
const buttons=node=>node.children.flatMap(child=>[...(child.tagName==="BUTTON"?[child]:[]),...buttons(child)]);
const all=node=>[node,...node.children.flatMap(all)];
async function settle(){
 for(let index=0;index<50;index++){
   await new Promise(resolve=>setTimeout(resolve,5));
   if(nodes["reactive-request-status"]?.textContent.match(/Reactive investigation page loaded\.|Reactive reads unavailable/)) break;
 }
 await flush();
}
async function detailReady(){
 for(let index=0;index<50;index++){
   await new Promise(resolve=>setTimeout(resolve,5));
   if(nodes["reactive-detail-status"]?.textContent.match(/Reactive investigation page loaded\.|Reactive reads unavailable/)) break;
 }
 await flush();
}
(async()=>{await settle();
""" + behavior + r"""
console.log("Reactive DOM passed");
})().catch(error=>{console.error(error);process.exitCode=1;});
""")
    node = shutil.which("node")
    assert node
    result = subprocess.run([node, "-"], input=script, encoding="utf-8", capture_output=True,
                            cwd=ROOT, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_real_backend_scoped_initial_reads_are_manual_and_read_only(reactive_views):
    run_dom(reactive_views, r"""
assert.equal(nodes["reactive-request-status"].textContent,"Reactive investigation page loaded.");
assert.match(nodes["reactive-investigations"].textContent,/Completed.*not approved or accepted/);
const reads=requests.filter(item=>item.path.startsWith("/api/watch/reactive"));
assert.equal(reads.length,2);
for(const item of reads){
 assert.equal(new URL(item.path,location.origin).searchParams.get("watch_id"),V.watch_id);
 assert.ok(!item.options.method || item.options.method==="GET");
}
await flush();assert.equal(requests.filter(item=>item.path.startsWith("/api/watch/reactive")).length,2);
const link=all(nodes["reactive-investigations"]).find(item=>item.tagName==="A" && item.textContent==="Stable case investigation link");
assert.match(link.href,new RegExp("watch_id="+V.watch_id));
assert.match(link.href,new RegExp("case_id="+V.case_id));
assert.ok(link.href.endsWith("#reactive"));
""")


def test_disabled_backend_preserves_unknown_backlog_and_ui_disabled_never_fetches(reactive_views):
    run_dom(reactive_views, r"""
assert.equal(nodes["reactive-request-status"].textContent,"Reactive investigation page loaded.");
assert.match(nodes["reactive-summary"].textContent,/Not queried.*backlog unknown/);
assert.match(nodes["reactive-investigations"].textContent,/does not prove there is no retained backlog/);
""", mode="disabled")
    run_dom(reactive_views, r"""
assert.equal(requests.filter(item=>item.path.startsWith("/api/watch/reactive")).length,0);
await assert.rejects(WatchPortal.read("/api/watch/reactive/status",new AbortController().signal),/not available/);
""", enabled=False)


def test_real_pump_disabled_reads_do_not_route_to_compressor_or_enable_recipes(reactive_views):
    run_dom({**reactive_views, "watch_id": PUMP, "initial": reactive_views["pump_disabled"]}, r"""
assert.equal(nodes["reactive-request-status"].textContent,"Reactive investigation page loaded.");
assert.match(nodes["reactive-summary"].textContent,/Not queried.*backlog unknown/);
for(const request of requests.filter(item=>item.path.startsWith("/api/watch/reactive"))) {
 assert.equal(new URL(request.path,location.origin).searchParams.get("watch_id"),null);
}
""", query="")


def test_actual_stage_pages_render_findings_as_text_and_replace_bounded_partials(reactive_views):
    run_dom(reactive_views, r"""
buttons(nodes["reactive-investigations"]).find(item=>item.textContent==="Read investigation stages").dispatchEvent(new Event("click"));
await detailReady();
assert.equal(nodes["reactive-detail-status"].textContent,"Reactive investigation page loaded.",nodes["reactive-detail-error"].textContent);
assert.match(nodes["reactive-detail"].textContent,/Likely-cause findings/);
assert.match(nodes["reactive-detail"].textContent,/<img src=x onerror=alert\(1\)>/);
assert.match(nodes["reactive-detail"].textContent,/Recommendations.*not approved or executable/);
assert.ok(!all(nodes["reactive-detail"]).some(item=>item.tagName==="IMG"));
assert.match(nodes["reactive-detail"].textContent,/Partial stage content/);
assert.match(nodes["reactive-detail"].textContent,new RegExp(V.investigation_id));
let count=0;
while(true){
 const more=buttons(nodes["reactive-detail"]).find(item=>item.textContent==="Read next stage page");
 if(!more) break;
 more.dispatchEvent(new Event("click"));await detailReady();
 assert.equal(nodes["reactive-detail-status"].textContent,"Reactive investigation page loaded.",nodes["reactive-detail-error"].textContent);
 assert.ok(requests.at(-1).path.includes("after="));
 assert.ok(++count<10);
}
assert.ok(count>0);
assert.ok(!nodes["reactive-detail"].textContent.includes("<img src=x"));
buttons(nodes["reactive-detail"]).find(item=>item.textContent==="Read first stage page").dispatchEvent(new Event("click"));
await detailReady();
assert.match(nodes["reactive-detail"].textContent,/Likely-cause findings/);
nodes["reactive-dismiss"].dispatchEvent(new Event("click"));
assert.equal(nodes["reactive-panel"].hidden,true);
""")


@pytest.mark.parametrize("corruption", [
    'value.watch_id="foreign"', 'value.data.watch_id="foreign"',
    'value.operation="execute"', 'value.request_sha256="a".repeat(64)',
    'value.execution_allowed=true', 'value.gateway_build.state="unverified"',
    'if(op==="investigations") value.data.next="invalid"',
    'if(op==="investigations") {value.data.next="b".repeat(64);value.data.truncated=true;}',
    'if(op==="investigations") value.data.investigations.push(value.data.investigations[0])',
    'if(op==="investigations") value.data.investigations[0].snapshot_id="not-a-hash"',
    'if(op==="investigations") value.data.investigations[0].state="accepted"',
])
def test_corrupt_envelopes_scope_original_hashes_and_cursors_fail_explicitly(reactive_views, corruption):
    run_dom(reactive_views, "corrupt=(value,op)=>{" + corruption + r"""};
const prior=nodes["reactive-investigations"].textContent;
nodes["reactive-refresh"].dispatchEvent(new Event("click"));await settle();
assert.equal(nodes["reactive-request-status"].textContent,"Reactive reads unavailable");
assert.match(nodes["reactive-request-error"].textContent,/No empty backlog/);
assert.equal(nodes["reactive-investigations"].textContent,prior);
""")


def test_case_deep_link_binds_exact_case_and_duplicate_selector_never_fetches(reactive_views):
    run_dom(reactive_views, r"""
assert.equal(nodes["reactive-request-status"].textContent,"Reactive investigation page loaded.");
assert.ok(requests.some(item=>item.path.includes("case_id="+V.case_id)));
""", query="?watch_id=" + reactive_views["watch_id"] + "&case_id=" + reactive_views["case_id"])
    run_dom(reactive_views, r"""
assert.equal(nodes["reactive-request-status"].textContent,"Reactive reads unavailable");
assert.equal(requests.filter(item=>item.path.startsWith("/api/watch/reactive")).length,0);
""", query="?watch_id=" + reactive_views["watch_id"] + "&case_id=" + reactive_views["case_id"] + "&case_id=" + "a" * 64)


def test_failure_preserves_retained_pages_without_outcome_claim(reactive_views):
    run_dom(reactive_views, r"""
const prior=nodes["reactive-investigations"].textContent;
offline=true;
nodes["reactive-refresh"].dispatchEvent(new Event("click"));await settle();
assert.equal(nodes["reactive-request-status"].textContent,"Reactive reads unavailable");
assert.match(nodes["reactive-request-error"].textContent,/503/);
assert.equal(nodes["reactive-investigations"].textContent,prior);
assert.equal(nodes["reactive-refresh"].disabled,false);
""")


def test_pinned_freshness_is_independent_of_completed_progress(reactive_views):
    for mode, freshness in (("initial", "Fresh"), ("stale", "Stale")):
        run_dom(reactive_views, r"""
assert.equal(nodes["reactive-request-status"].textContent,"Reactive investigation page loaded.");
assert.match(nodes["reactive-investigations"].textContent,/Completed.*not approved or accepted/);
assert.match(nodes["reactive-investigations"].textContent,/Original evidence freshness""" + freshness + r"""/);
""", mode=mode)
    run_dom(reactive_views, r"""
corrupt=(value,op)=>{if(op==="investigations") value.data.investigations[0].freshness.state="fresh";};
nodes["reactive-refresh"].dispatchEvent(new Event("click"));await settle();
assert.equal(nodes["reactive-request-status"].textContent,"Reactive reads unavailable");
assert.match(nodes["reactive-request-error"].textContent,/freshness does not match/);
""", mode="stale")


@pytest.mark.parametrize("corruption", [
    'value.data.stages[0].content_json_chunk+=" "',
    'value.data.stages[0].stage_id="invalid"',
    'value.data.stages[0].sequence=99999',
    'value.data.investigation.case_id="b".repeat(64)',
    'value.data.stages[0].execution_allowed=true',
    'value.data.stages[0].parts=0',
    'value.data.next="c".repeat(64);value.data.truncated=true',
])
def test_stage_content_identity_and_cursor_tampering_are_explicit(reactive_views, corruption):
    run_dom(reactive_views, "corrupt=(value,op)=>{if(op==='read_investigation') {" + corruption + r"""}};
buttons(nodes["reactive-investigations"]).find(item=>item.textContent==="Read investigation stages").dispatchEvent(new Event("click"));
await detailReady();
assert.equal(nodes["reactive-detail-status"].textContent,"Reactive reads unavailable");
assert.match(nodes["reactive-detail-error"].textContent,/No empty backlog/);
assert.equal(nodes["reactive-detail"].children.length,0);
""")


def test_failed_manual_next_stage_read_retains_prior_page_without_retry(reactive_views):
    run_dom(reactive_views, r"""
buttons(nodes["reactive-investigations"]).find(item=>item.textContent==="Read investigation stages").dispatchEvent(new Event("click"));
await detailReady();
assert.equal(nodes["reactive-detail-status"].textContent,"Reactive investigation page loaded.");
const prior=nodes["reactive-detail"].textContent, count=requests.length;
offline=true;
buttons(nodes["reactive-detail"]).find(item=>item.textContent==="Read next stage page").dispatchEvent(new Event("click"));
await detailReady();
assert.equal(nodes["reactive-detail-status"].textContent,"Reactive reads unavailable");
assert.equal(nodes["reactive-detail"].textContent,prior);
assert.equal(requests.length,count+1);
await flush();assert.equal(requests.length,count+1);
""")
