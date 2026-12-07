"""M6 frontend contract fixtures; these tests do not prove backend scope ownership."""
import json
from pathlib import Path
import re
import shutil
import subprocess

from flask import Flask, render_template
import pytest

from tests.test_watch_portal import DOM_HARNESS, fixtures


ROOT = Path(__file__).resolve().parents[1]
REVIEW = ROOT / "agentic_itops" / "review"
PUMP = "midstream-observations-v1"
COMPRESSOR = "midstream-compressor-v1"


def scope_catalog():
    """Fictional binding hashes for isolated frontend contract tests only."""
    return {
        "schema_version": "watch-scope-catalog-v1",
        "default_watch_id": PUMP,
        "scopes": [{
            "watch_id": watch_id, "label": name,
            "pack_id": f"fixture-{name.lower()}-pack", "pack_version": "1",
            "pack_sha256": str(index) * 64, "agent_profile_sha256": str(index + 2) * 64,
            "capabilities": {"analysis_read": True, "agent_read": True, "recipe_read": watch_id == PUMP},
        } for index, (watch_id, name) in enumerate([(PUMP, "Pump"), (COMPRESSOR, "Compressor")], 1)],
    }


def scope_page(watch_id=PUMP, catalog=None, enabled=True, query=None):
    app = Flask("watch-scope-portal-test", template_folder=str(REVIEW / "templates"))
    app.config.update(WATCH_ANALYSIS_UI_ENABLED=enabled, WATCH_AGENT_UI_ENABLED=enabled,
                      WATCH_RECIPE_UI_ENABLED=enabled)
    with app.test_request_context(query or "/watch"):
        return render_template("watch.html", nonce="scope-test-nonce",
                               watch_scope_catalog=scope_catalog() if catalog is None else catalog,
                               selected_watch_id=watch_id)


def scope_bootstrap(html):
    return json.loads(re.search(r'<script id="watch-scope-bootstrap"[^>]*>(.*?)</script>', html, re.S)[1])


def scope_payloads(watch_id):
    values = fixtures()
    if watch_id == COMPRESSOR:
        values = json.loads(json.dumps(values).replace("synthetic-pump-001", "synthetic-compressor-001"))
    for key, value in values.items():
        if key != "collection" and isinstance(value, dict) and value.get("IsSynthetic"):
            value["watch_id"] = watch_id
    return values


@pytest.mark.parametrize("watch_id", [PUMP, COMPRESSOR])
@pytest.mark.parametrize("enabled", [False, True])
def test_scope_template_capabilities_and_read_only_bindings(watch_id, enabled):
    html = scope_page(watch_id, enabled=enabled)
    assert '<label for="watch-scope">Analytical scope</label>' in html
    assert "Shared Midstream collector" in html
    assert ('src="/static/watch-analysis.js"' in html) == enabled
    assert ('src="/static/watch-agent.js"' in html) == enabled
    assert ('src="/static/watch-recipes.js"' in html) == (enabled and watch_id == PUMP)
    assert ('id="recipes"' in html) == (enabled and watch_id == PUMP)
    assert ('id="recipe-not-applicable"' in html) == (enabled and watch_id == COMPRESSOR)
    assert scope_bootstrap(html)["selected_watch_id"] == watch_id
    assert scope_bootstrap(html)["capabilities"]["recipe_read"] == (enabled and watch_id == PUMP)
    assert "Changing analytical scope opens a new page" in html
    assert 'nonce="scope-test-nonce"' in html


def test_catalog_text_is_not_html_or_executable_script():
    catalog = scope_catalog()
    catalog["scopes"][1]["label"] = '</script><img src=x onerror=alert(1)>'
    html = scope_page(COMPRESSOR, catalog)
    assert '<img src=x' not in html
    assert scope_bootstrap(html)["catalog"] == catalog


def test_unavailable_scope_views_do_not_claim_workers_are_disabled():
    catalog = scope_catalog()
    catalog["scopes"][1]["capabilities"] = {key: False for key in catalog["scopes"][1]["capabilities"]}
    html = scope_page(COMPRESSOR, catalog)
    assert "Numerical evidence reads are unavailable" in html
    assert "Agent assessment reads are unavailable" in html
    assert "does not establish operational health or scheduling state" in html
    assert 'src="/static/watch-analysis.js"' not in html
    assert 'src="/static/watch-agent.js"' not in html
    assert "No anomaly detection, AI analysis" not in html


def run_dom(watch_id, behavior, *, bootstrap=None, query=None, values=None):
    node = shutil.which("node")
    assert node, "Node is required for scope-isolation behavior tests"
    html = scope_page(watch_id)
    ids = re.findall(r'\bid="([^"]+)"', html)
    # Deliberately leave recipe DOM present to test the module's defensive guard,
    # independently of the template's script/markup suppression.
    ids += ["recipe-panel", "recipe-detail", "recipe-refresh", "recipe-summary",
            "recipe-plans", "recipe-provenance"]
    harness = DOM_HARNESS.split('for (const file of ["watch.js",')[0]
    bootstrap = scope_bootstrap(html) if bootstrap is None else bootstrap
    query = ("?scoutTheme=light" + (f"&watch_id={watch_id}" if watch_id != PUMP else "")) if query is None else query
    initialize = r"""
nodes["watch-scope-bootstrap"].textContent=JSON.stringify(BOOT);
location.search=QUERY; location.href=location.origin+"/watch"+QUERY+"#fact-old";
let navigation=null, reloads=0;
location.assign=url=>{navigation=url;}; location.reload=()=>{reloads++;};
for(const file of ["watch.js","watch-analysis.js","watch-agent.js"]) {
  vm.runInThisContext(fs.readFileSync("agentic_itops/review/static/"+file,"utf8"),{filename:file});
}
if(!WatchPortal.scope.capabilities.recipe_read) {
  vm.runInThisContext(fs.readFileSync("agentic_itops/review/static/watch-recipes.js","utf8"));
}
"""
    script = ("const F=" + json.dumps(values if values is not None else scope_payloads(watch_id))
              + ";\nconst IDS=" + json.dumps(ids) + ";\nconst BOOT=" + json.dumps(bootstrap)
              + ";\nconst QUERY=" + json.dumps(query) + ";\n" + harness + initialize
              + "\n(async()=>{await flush();\n" + behavior
              + '\nconsole.log("Scope behavior passed");})().catch(e=>{console.error(e);process.exitCode=1;});')
    result = subprocess.run([node, "-"], input=script, encoding="utf-8", capture_output=True, cwd=ROOT, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Scope behavior passed" in result.stdout


@pytest.mark.parametrize("explicit", [False, True])
def test_default_scope_preserves_legacy_urls_and_missing_echo(explicit):
    run_dom(PUMP, r"""
assert.equal(requests.length,5);
assert.deepEqual(requests.map(r=>r.path).sort(),[
  "/api/watch","/api/watch/analysis","/api/watch/analysis/findings",
  "/api/watch/agent","/api/watch/agent/assessments?limit=10"].sort());
assert.match(nodes["agent-assessments"].textContent,/Last available assessment/);
""", query=f"?watch_id={PUMP}" if explicit else "", values=fixtures())


def test_compressor_routes_all_details_histories_and_cached_checks_without_recipes():
    run_dom(COMPRESSOR, r"""
assert.equal(requests.length,5);
click(nodes["analysis-runs"],"Signal coverage & values"); await flush();
const count=requests.length;
click(nodes["analysis-runs"],"Signal coverage & values"); await flush();
assert.equal(requests.length,count,"Immutable evidence stays cached within this scope");
click(nodes["analysis-detail"],"Deviation"); await flush();
click(nodes["analysis-runs"],"Numerical timeline"); await flush();
click(nodes["agent-assessments"],"Review timeline"); await flush();
click(nodes["agent-assessments"],"Read last available assessment"); await flush();
click(nodes["agent-detail"],"Inspect this assessment's numerical revision"); await flush();
document.dispatchEvent(new Event("watch:refresh")); await flush();
assert.ok(requests.every(r=>!r.path.includes("/recipes")));
assert.ok(requests.filter(r=>r.path!=="/api/watch").every(r=>
  new URL(r.path,location.origin).searchParams.get("watch_id")==="midstream-compressor-v1"));
for(const suffix of ["profile_signals","run_analytical_check","read_finding_history","history","assessment"]) {
  assert.ok(requests.some(r=>new URL(r.path,location.origin).pathname.endsWith("/"+suffix)),suffix);
}
assert.ok(requests.filter(r=>/history/.test(r.path)).every(r=>
  new URL(r.path,location.origin).searchParams.get("limit")==="10"));
const before=requests.length;
await assert.rejects(WatchPortal.read("/api/watch/recipes",new AbortController().signal),/not available/);
await assert.rejects(WatchPortal.read("/api/watch/agent?watch_id=midstream-observations-v1",
  new AbortController().signal),/does not match/);
assert.equal(requests.length,before);
""")


@pytest.mark.parametrize("watch_id", [PUMP, COMPRESSOR])
def test_wrong_scope_echo_is_rejected_before_render_or_cache(watch_id):
    run_dom(watch_id, r"""
const correct=F.profile.watch_id;
F.profile.watch_id=correct==="midstream-observations-v1"?"midstream-compressor-v1":"midstream-observations-v1";
click(nodes["analysis-runs"],"Signal coverage & values"); await flush();
assert.match(nodes["analysis-detail-status"].textContent,/does not match the selected analytical scope/);
assert.equal(nodes["analysis-detail"].textContent,"");
const before=requests.filter(r=>r.path.includes("profile_signals")).length;
F.profile.watch_id=correct;
click(nodes["analysis-runs"],"Signal coverage & values"); await flush();
assert.equal(requests.filter(r=>r.path.includes("profile_signals")).length,before+1,
  "A mismatched scope response must not enter the immutable cache");
F.assessment.watch_id="wrong-scope";
click(nodes["agent-assessments"],"Read last available assessment"); await flush();
assert.match(nodes["agent-detail-status"].textContent,/does not match the selected analytical scope/);
assert.equal(nodes["agent-detail"].textContent,"");
""")


def test_compressor_missing_echo_or_unavailable_never_falls_back_to_pump():
    values = scope_payloads(COMPRESSOR)
    del values["analysis"]["watch_id"]
    del values["agent"]["watch_id"]
    run_dom(COMPRESSOR, r"""
assert.equal(nodes["analysis-runs"].textContent,"");
assert.equal(nodes["agent-assessments"].textContent,"");
assert.match(nodes["analysis-request-status"].textContent,/does not match/);
assert.match(nodes["agent-request-status"].textContent,/does not match/);
intercept=path=>path!=="/api/watch"?Promise.resolve({ok:false,status:503}):null;
document.dispatchEvent(new Event("watch:refresh")); await flush();
assert.equal(nodes["analysis-runs"].textContent,"");
assert.equal(nodes["agent-assessments"].textContent,"");
assert.ok(requests.filter(r=>r.path!=="/api/watch").every(r=>r.path.includes("watch_id=midstream-compressor-v1")));
assert.ok(!requests.some(r=>r.path.includes("/recipes")));
""", values=values)


@pytest.mark.parametrize("fault", ["missing", "version", "duplicate", "selection", "capability"])
def test_untrusted_catalog_cannot_enable_a_scope(fault):
    bootstrap = scope_bootstrap(scope_page(COMPRESSOR))
    if fault == "missing":
        bootstrap["catalog"] = None
    elif fault == "version":
        bootstrap["catalog"]["schema_version"] = "unexpected"
    elif fault == "duplicate":
        bootstrap["catalog"]["scopes"][0] = bootstrap["catalog"]["scopes"][1]
    elif fault == "selection":
        bootstrap["selected_watch_id"] = PUMP
    else:
        bootstrap["catalog"]["scopes"][1]["capabilities"]["agent_read"] = "true"
    run_dom(COMPRESSOR, """
assert.equal(WatchPortal.scope.valid,false);
assert.deepEqual(requests.map(r=>r.path),["/api/watch"]);
""", bootstrap=bootstrap)


def test_disabled_scope_read_capabilities_never_trigger_modules():
    bootstrap = scope_bootstrap(scope_page(COMPRESSOR))
    bootstrap["capabilities"] = {key: False for key in bootstrap["capabilities"]}
    run_dom(COMPRESSOR, """
assert.equal(WatchPortal.scope.valid,true);
assert.deepEqual(requests.map(r=>r.path),["/api/watch"]);
document.dispatchEvent(new Event("watch:refresh")); await flush();
assert.ok(requests.every(r=>r.path==="/api/watch"));
""", bootstrap=bootstrap)


def test_browser_history_form_restore_cannot_mislabel_current_scope():
    run_dom(COMPRESSOR, """
nodes["watch-scope"].value="midstream-observations-v1";
windowEvents.pageshow.forEach(fn=>fn({persisted:false}));
await new Promise(resolve=>setTimeout(resolve,10));
assert.equal(nodes["watch-scope"].value,"midstream-compressor-v1");
assert.equal(WatchPortal.scope.watch_id,"midstream-compressor-v1");
assert.equal(navigation,null);
assert.equal(requests.length,5);
""")


@pytest.fixture(scope="module")
def actual_two_watch_views():
    from tests.watch_scope_view_fixtures import two_watch_view_fixtures
    return two_watch_view_fixtures()


@pytest.mark.parametrize("watch_id", [PUMP, COMPRESSOR])
def test_actual_worker_projections_render_shared_evidence_with_separate_scope(watch_id, actual_two_watch_views):
    views = actual_two_watch_views
    current = views["scopes"][watch_id]
    other_id = COMPRESSOR if watch_id == PUMP else PUMP
    other = views["scopes"][other_id]
    assert views["ids"][watch_id]["run_id"] == views["ids"][other_id]["run_id"]
    assert views["ids"][watch_id]["snapshot_id"] != views["ids"][other_id]["snapshot_id"]
    assert views["ids"][watch_id]["revision_id"] != views["ids"][other_id]["revision_id"]
    assert current["read_watch_evidence"]["data"]["total_count"] == 14
    assert current["read_watch_evidence"]["data"]["evidence_sha256"] == other["read_watch_evidence"]["data"]["evidence_sha256"]
    values = fixtures()
    values.update({
        "analysis": current["status"], "findings": current["findings"],
        "profile": current["profile_signals"], "comparison": current["run_analytical_check"],
        "numerical_history": current["read_finding_history"],
    })
    bootstrap = scope_bootstrap(scope_page(watch_id))
    # This fixture proves numerical facade bindings only; do not fabricate M3 output.
    bootstrap["capabilities"].update(agent_read=False, recipe_read=False)
    for entry in bootstrap["catalog"]["scopes"]:
        profile = views["scopes"][entry["watch_id"]]["profile_signals"]["data"]
        entry.update(pack_id=profile["pack_id"], pack_version=profile["pack_version"],
                     pack_sha256=profile["pack_sha256"])
    run_dom(watch_id, r"""
assert.equal(requests.length,3,"Collection plus two real numerical facade reads only");
assert.match(nodes["analysis-findings"].textContent,/No retained numerical findings/);
assert.ok(nodes["analysis-summary"].textContent.includes(F.profile.data.pack_id));
click(nodes["analysis-runs"],"Signal coverage & values"); await flush();
assert.match(nodes["analysis-detail-status"].textContent,/Retained evidence loaded/);
assert.ok(nodes["analysis-detail"].textContent.includes(F.profile.data.snapshot_id));
assert.ok(nodes["analysis-detail"].textContent.includes(F.profile.data.revision_id));
assert.ok(nodes["analysis-detail"].textContent.includes(F.profile.data.pack_sha256));
const profiles=F.profile.data.profiles;
const covered=profiles.filter(p=>p.coverage==="covered").length;
const uncovered=profiles.filter(p=>p.coverage==="uncovered").length;
assert.ok(nodes["analysis-detail"].textContent.includes(`${covered} covered · ${uncovered} uncovered`));
assert.ok(profiles.length>0);
assert.ok(nodes["analysis-detail"].textContent.includes(WatchPortal.signalName(profiles[0])));
click(nodes["analysis-runs"],"Numerical timeline"); await flush();
assert.match(nodes["analysis-detail-status"].textContent,/Bounded numerical history loaded/);
click(nodes["analysis-detail"],"Inspect this revision"); await flush();
assert.ok(nodes["analysis-detail"].textContent.includes(F.profile.data.snapshot_id));
assert.ok(requests.every(r=>!r.path.includes("/agent")&&!r.path.includes("/recipes")));
assert.ok(requests.filter(r=>r.path.includes("/analysis")).every(r=>
  (new URL(r.path,location.origin).searchParams.get("watch_id")||"midstream-observations-v1")===BOOT.selected_watch_id));
""", bootstrap=bootstrap, values=values)


@pytest.mark.parametrize("query", ["?watch_id=unknown", "?watch_id=", "?watch_id=midstream-compressor-v1&watch_id=midstream-observations-v1"])
def test_invalid_scope_fails_closed_without_analytical_reads(query):
    run_dom(COMPRESSOR, r"""
assert.equal(WatchPortal.scope.valid,false);
assert.deepEqual(requests.map(r=>r.path),["/api/watch"]);
assert.match(nodes["watch-scope-status"].textContent,/Analytical scope unavailable/);
document.dispatchEvent(new Event("watch:refresh")); await flush();
assert.ok(requests.every(r=>r.path==="/api/watch"));
""", query=query)


@pytest.mark.parametrize("watch_id", [PUMP, COMPRESSOR])
def test_scope_navigation_cancels_late_results_and_preserves_theme_only(watch_id):
    run_dom(watch_id, r"""
let release;
intercept=(path,options)=>path.includes("profile_signals")
  ?new Promise(resolve=>{release=resolve;}):null;
click(nodes["analysis-runs"],"Signal coverage & values"); await flush();
const late=requests.findLast(r=>r.path.includes("profile_signals"));
const old=WatchPortal.scope.watch_id;
const target=old==="midstream-observations-v1"?"midstream-compressor-v1":"midstream-observations-v1";
nodes["watch-scope"].value=target;
nodes["watch-scope"].dispatchEvent(new Event("change"));
assert.equal(late.options.signal.aborted,true);
assert.equal(nodes["analysis-panel"].hidden,true);
const destination=new URL(navigation);
assert.equal(destination.hash,"");
assert.equal(destination.searchParams.get("scoutTheme"),"light");
assert.equal(destination.searchParams.get("run_id"),null);
assert.equal(destination.searchParams.get("watch_id"),target==="midstream-observations-v1"?null:target);
release({ok:true,json:async()=>structuredClone(F.profile)}); await flush();
assert.equal(nodes["analysis-detail"].textContent,"");
assert.equal(nodes["analysis-runs"].textContent,"");
assert.equal(nodes["agent-assessments"].textContent,"");
const count=requests.length;
document.dispatchEvent(new Event("watch:refresh")); await flush();
assert.equal(requests.length,count,"Navigation must not initiate another old-scope read");
windowEvents.pageshow.forEach(fn=>fn({persisted:true}));
assert.equal(reloads,1,"Back-forward restoration must rebuild the selected document scope");
""", query="?scoutTheme=light&run_id=old" + (f"&watch_id={watch_id}" if watch_id != PUMP else ""))
