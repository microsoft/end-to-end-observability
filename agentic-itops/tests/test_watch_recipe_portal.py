"""Historical recipe portal projections and read-only browser-module contracts."""
from pathlib import Path
from contextlib import ExitStack
import json
import re
import shutil
import subprocess

from flask import Flask, render_template
import pytest

from agentic_itops.watch_recipes.runtime import WatchRecipeBackend
from tests.test_watch_portal import DOM_HARNESS, fixtures as watch_fixtures
from tests.watch_recipe_view_fixtures import recipe_view_fixtures
from tests.test_watch_recipes_runtime import (
    retained_source, integrated_v3, integrated, analysis_setup, collector_setup,
    recipe_store, proposal_setup, evaluation_setup,
)


ROOT = Path(__file__).resolve().parents[1]
REVIEW = ROOT / "agentic_itops" / "review"


def page(enabled=False):
    app = Flask("watch-recipe-portal-test", template_folder=str(REVIEW / "templates"))
    app.config.update(WATCH_RECIPE_UI_ENABLED=enabled)
    with app.test_request_context():
        return render_template("watch.html", nonce="recipe-test-nonce")


@pytest.mark.parametrize("enabled", [False, True])
def test_recipe_feature_flag_and_read_only_accessibility(enabled):
    html = page(enabled)
    assert ('src="/static/watch-recipes.js"' in html) == enabled
    assert ('id="recipes"' in html) == enabled
    assert ('href="#recipes"' in html) == enabled
    assert '<title>Continuous Midstream Watch</title>' in html
    assert 'nonce="recipe-test-nonce"' in html
    if enabled:
        assert 'Historical evaluation only — not live monitoring.' in html
        assert 'Permission to evaluate a candidate is not permission to activate it.' in html
        assert 'id="recipe-request-status" role="status" aria-live="polite"' in html
        assert 'id="recipe-panel" class="detail-panel" hidden tabindex="-1"' in html
        assert 'run filter above does not narrow its historical case suite' in html
        section = html.split('<section id="recipes"', 1)[1].split('</section>', 1)[0]
        buttons = re.findall(r'<button[^>]*>([^<]+)</button>', section)
        assert buttons == ["Refresh historical evaluations", "Close historical detail"]


def test_recipe_javascript_is_bounded_read_only_and_has_no_prompt_rendering():
    script = (REVIEW / "static" / "watch-recipes.js").read_text(encoding="utf-8")
    for unsafe in ("innerHTML", "insertAdjacentHTML", "setInterval", "localStorage", "sessionStorage"):
        assert unsafe not in script
    assert not re.search(r"\bmethod\s*:\s*['\"](?:POST|PUT|PATCH|DELETE)", script)
    assert "watch-recipe-views-v1" in script
    assert "recipe-detail" in script and 'limit: "10"' in script
    assert "No success or qualification is inferred" in script
    assert "instructions: omittedPrompt" in script
    assert "model_assessment: omittedRaw" in script


def public_payloads(source):
    """Generate the actual public facade outputs using the existing local scripted providers."""
    config, _, provider, runner, _ = proposal_setup(source)
    backend = WatchRecipeBackend(config, source.store, runner, source.h.ledger)
    pending_status = backend.invoke("status", {})
    outcome = runner.tick()
    assert outcome["status"] == "available"
    proposal = backend.invoke("job", {"job_id": outcome["job_id"]})
    proposal_plan = backend.invoke("plan", {"plan_id": config.plan_id})
    proposal_status = backend.invoke("status", {})
    proposal_plans = backend.invoke("plans", {"limit": 10})
    proposal_comparison = backend.invoke("comparison", {"plan_id": config.plan_id})
    config, _, _, runner, *_ = evaluation_setup(source)
    backend = WatchRecipeBackend(config, source.store, runner, source.h.ledger)
    evaluation = runner.tick()
    assert evaluation["status"] == "available", [
        source.store.read_artifact(config, event["artifact"]).get("failure_diagnostic")
        for event in source.store.events(config, evaluation["job_id"]) if event["kind"] == "stage_failed"
    ]
    before_comparison = backend.invoke("comparison", {"plan_id": config.plan_id})
    assert before_comparison["available"] is False
    assert runner.tick()["comparison_created"]
    candidate = backend.invoke("job", {"job_id": evaluation["job_id"]})
    plan = backend.invoke("plan", {"plan_id": config.plan_id})
    comparison = backend.invoke("comparison", {"plan_id": config.plan_id})
    status = backend.invoke("status", {})
    plans = backend.invoke("plans", {"limit": 10})
    safety = {"IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False}

    def response(data):
        return {**safety, "recipe_service_version": "watch-recipe-views-v1", "data": data}

    return {
        "status": response(status), "plans": response(plans),
        "plan": response(plan), "proposal_plan": response(proposal_plan),
        "candidate": response(candidate), "proposal": response(proposal),
        "comparison": response(comparison), "before_comparison": response(before_comparison),
        "pending_status": response(pending_status), "proposal_status": response(proposal_status),
        "proposal_plans": response(proposal_plans), "proposal_comparison": response(proposal_comparison),
    }


def positive_recipe_view_fixtures(*, kind="evaluation"):
    """Standalone real-facade .data projections from full OFFLINE scripted-provider execution.

    No Azure or model network calls. Both generation and cleanup stay beneath cwd.
    Unlike minimal storage fixtures, selected proposal reasons and candidate facts
    come through the real proposal/evaluation validators and numerical tool facade.
    The result's fixture_source is harness metadata, never part of an API response.
    """
    if kind not in ("proposal", "evaluation"):
        raise ValueError("unsupported positive recipe fixture kind")
    with ExitStack() as stack:
        collector = collector_setup.__wrapped__()
        collected = next(collector)
        stack.callback(lambda: next(collector, None))
        recipes = recipe_store.__wrapped__()
        stored = next(recipes)
        stack.callback(lambda: next(recipes, None))
        analyzed = analysis_setup.__wrapped__(collected)
        harness = integrated_v3.__wrapped__(integrated.__wrapped__(analyzed))
        source = retained_source.__wrapped__(harness, stored)
        values = public_payloads(source)
        prefix = "proposal_" if kind == "proposal" else ""
        job = values["proposal" if kind == "proposal" else "candidate"]["data"]
        result = {
            "fixture_source": "offline_synthetic_collection_and_scripted_provider_core_integration",
            "ids": {"plan_id": job["plan_id"], "job_id": job["job_id"]},
            "status": values[f"{prefix}status"]["data"],
            "plans": values[f"{prefix}plans"]["data"],
            "plan": values[f"{prefix}plan"]["data"],
            "job": job,
            "comparison": values[f"{prefix}comparison"]["data"],
        }
    return result


@pytest.mark.parametrize("kind", ["proposal", "evaluation"])
def test_positive_recipe_fixture_has_actual_validated_sources_and_citations(kind):
    result = positive_recipe_view_fixtures(kind=kind)
    assert result["status"]["kind"] == kind
    assert result["job"]["plan_id"] == result["plan"]["plan_id"]
    assert result["plan"]["authority"]["baseline_profile_sha256"]
    assert isinstance(result["plan"]["authority"]["candidate_profile_sha256s"], list)
    artifact = result["job"]["artifact"]
    if kind == "proposal":
        assert result["job"]["historical_context"] is None
        assert result["job"]["development_contexts"]
        options = {fact["reason_ref"] for entry in artifact["catalogue"] for fact in entry["fact_options"]}
        assert set(artifact["model_proposal"]["reason_refs"]) <= options
        assert artifact["compiled"]["base_profile_sha256"]
        assert artifact["compiled"]["profile_sha256"]
        assert all(entry["snapshot_id"] and entry["revision_id"] and entry["pack_sha256"] for entry in artifact["catalogue"])
    else:
        assert result["job"]["historical_context"]["snapshot_id"] == artifact["snapshot_id"]
        assert artifact["run_id"] and artifact["reference_time"] and artifact["snapshot_id"]
        assert artifact["revision_id"] and artifact["pack_sha256"]
        evidence = {entry["evidence_id"] for entry in artifact["evidence_manifest"]}
        assert artifact["assessment"]["facts"]
        assert all(fact["evidence_id"] in evidence for fact in artifact["assessment"]["facts"])
        assert result["comparison"]["available"] is True


RECIPE_BEHAVIOR = r"""
const recipeRoutes = {
  "/api/watch/recipes": R.status, "/api/watch/recipes/plans": R.plans,
  "/api/watch/recipes/comparison": R.comparison,
};
let delayed = null, failRecipes = false, wrongVersion = false;
intercept = (path, options) => {
  if (!path.startsWith("/api/watch/recipes")) return null;
  if (failRecipes) return Promise.resolve({ok: false, status: 503});
  const url = new URL(path, location.origin);
  if (delayed && url.pathname === "/api/watch/recipes/job") return delayed(path, options);
  let body = recipeRoutes[url.pathname];
  if (url.pathname === "/api/watch/recipes/plan") body =
    url.searchParams.get("plan_id") === R.proposal_plan.data.plan_id ? R.proposal_plan : R.plan;
  if (url.pathname === "/api/watch/recipes/job") body =
    url.searchParams.get("job_id") === R.proposal.data.job_id ? R.proposal : R.candidate;
  assert.ok(body, `Unexpected recipe endpoint ${path}`);
  const value = structuredClone(body);
  if (wrongVersion) value.recipe_service_version = "unknown";
  return Promise.resolve({ok:true, status:200, json:async()=>value});
};
vm.runInThisContext(fs.readFileSync("agentic_itops/review/static/watch-recipes.js", "utf8"), {filename:"watch-recipes.js"});
function planCard(plan) { return find(nodes["recipe-plans"], n => n.tagName === "ARTICLE" && n.textContent.includes(plan.plan_id.slice(0,8))); }
async function testRecipes() {
  await flush();
  assert.equal(requests.filter(r=>r.path.startsWith("/api/watch/recipes")).length,2);
  assert.match(nodes["recipe-request-status"].textContent,/Historical evaluation records retrieved/);
  assert.match(nodes["recipe-summary"].textContent,/Not authorized/);
  assert.equal(nodes["recipe-plans"].children.length,R.plans.data.plans.length);
  assert.ok(requests.filter(r=>r.path.includes("/recipes/plans")).every(r=>r.path.includes("limit=10")));
  const hashCase = R.proposal_plan.data.jobs.find(job => /^[a-f0-9]{64}$/.test(job.case_id));
  assert.ok(hashCase, "The actual positive proposal fixture must exercise a full hash case identity");
  const caseBadge = find(planCard(R.proposal_plan.data), n => n.attributes?.["aria-label"]?.includes(hashCase.case_id));
  assert.ok(caseBadge, "Full exact case ID remains available to assistive technology");
  assert.equal(caseBadge.attributes.role, "group");
  assert.ok(caseBadge.attributes.title.includes(hashCase.case_id));
  assert.ok(caseBadge.textContent.includes(hashCase.case_id.slice(0, 8) + "…"));
  assert.ok(!caseBadge.textContent.includes(hashCase.case_id), "Visible badge must not expand to a 64-character hash");
  assert.match(fs.readFileSync("agentic_itops/review/static/watch.css", "utf8"),
    /\.recipe-plan \.badge\s*\{[^}]*max-width:\s*100%;[^}]*overflow-wrap:\s*anywhere;/);

  click(planCard(R.proposal_plan.data),"Read historical plan"); await flush();
  assert.match(nodes["recipe-detail-status"].textContent,/Historical plan loaded/);
  assert.match(nodes["recipe-detail"].textContent,/Evaluation permission is NOT production activation/);
  assert.match(nodes["recipe-detail"].textContent,/Approved historical evaluation scope/);
  assert.ok(nodes["recipe-detail"].textContent.includes(R.proposal_plan.data.authority.baseline_profile_sha256));
  assert.ok(nodes["recipe-detail"].textContent.includes(R.proposal_plan.data.authority.approved_model));
  click(nodes["recipe-detail"],"Read historical job"); await flush();
  assert.match(nodes["recipe-detail-status"].textContent,/Historical job loaded/);
  assert.match(nodes["recipe-detail"].textContent,/Proposed strategy/);
  assert.ok(nodes["recipe-detail"].textContent.includes(R.proposal.data.development_contexts[0].snapshot_id));
  assert.match(nodes["recipe-detail"].textContent,/Evidence rationale selected for this proposal/);
  assert.ok(nodes["recipe-detail"].textContent.includes(R.proposal.data.artifact.model_proposal.reason_refs[0]));
  assert.ok(!nodes["recipe-detail"].textContent.includes('"instructions"'));
  assert.ok(!nodes["recipe-detail"].textContent.includes('"output_schema"'));
  assert.match(nodes["recipe-detail"].textContent,/Accounted cost \(nanodollars\)/);

  click(planCard(R.plan.data),"Read historical plan"); await flush();
  click(nodes["recipe-detail"],"Read historical job"); await flush();
  assert.match(nodes["recipe-detail-status"].textContent,/Historical job loaded/);
  assert.match(nodes["recipe-detail"].textContent,/Candidate assessment on historical evidence/);
  assert.match(nodes["recipe-detail"].textContent,/Pinned historical source context/);
  assert.ok(nodes["recipe-detail"].textContent.includes(R.candidate.data.historical_context.pack_sha256));
  assert.match(nodes["recipe-detail"].textContent,/Quality gaps/);
  assert.ok(nodes["recipe-detail"].textContent.includes(R.candidate.data.artifact.snapshot_id));
  assert.ok(nodes["recipe-detail"].textContent.includes(R.candidate.data.artifact.revision_id));
  assert.ok(!nodes["recipe-detail"].textContent.includes('"model_assessment"'));

  click(planCard(R.plan.data),"Read casewise comparison"); await flush();
  assert.match(nodes["recipe-detail"].textContent,/Rejected or incomplete historical comparison/);
  assert.match(nodes["recipe-detail"].textContent,/Historical qualification is NOT production activation/);
  assert.match(nodes["recipe-detail"].textContent,/Candidate on the same case/);
  assert.match(nodes["recipe-detail"].textContent,/Meets declared case checks/);
  assert.match(nodes["recipe-detail"].textContent,/Pinned case source context/);
  const originalComparison = structuredClone(R.comparison);
  R.comparison.data.comparison.batch.qualified = true;
  R.comparison.data.comparison.batch.decision = "eligible_for_separate_approval";
  click(planCard(R.plan.data),"Read casewise comparison"); await flush();
  assert.match(nodes["recipe-detail"].textContent,/Qualified historical comparison — separate approval still required/);
  assert.match(nodes["recipe-detail"].textContent,/Production authorizationNot authorized/);
  R.comparison.data.comparison.batch.production_authorized = true;
  click(planCard(R.plan.data),"Read casewise comparison"); await flush();
  assert.match(nodes["recipe-detail"].textContent,/Unknown or inconsistent qualification — not accepted/);
  R.comparison.data.comparison.batch.qualified = false;
  R.comparison.data.comparison.batch.production_authorized = false;
  const caseResult = R.comparison.data.comparison.cases[0].comparison;
  caseResult.regression = true;
  caseResult.candidate.passed = false;
  caseResult.candidate.checks.scope = false;
  click(planCard(R.plan.data),"Read casewise comparison"); await flush();
  assert.match(nodes["recipe-detail"].textContent,/Regression against baseline/);
  assert.match(nodes["recipe-detail"].textContent,/Candidate checks not met: Scope/);
  R.comparison.data = originalComparison.data;
  recipeRoutes["/api/watch/recipes/comparison"] = R.before_comparison;
  click(planCard(R.plan.data),"Read casewise comparison"); await flush();
  assert.match(nodes["recipe-detail"].textContent,/Not evaluated/);
  recipeRoutes["/api/watch/recipes/comparison"] = R.comparison;

  const originalCandidate = structuredClone(R.candidate);
  for (const state of ["pending","running","failed","uncertain","rejected","unexpected"]) {
    R.candidate.data.state = state;
    click(planCard(R.plan.data),"Read historical plan"); await flush();
    click(nodes["recipe-detail"],"Read historical job"); await flush();
    assert.match(nodes["recipe-detail"].textContent,/No available validated artifact/);
    assert.ok(!nodes["recipe-detail"].textContent.includes("Candidate assessment on historical evidence"));
    assert.ok(nodes["recipe-detail"].textContent.includes(R.candidate.data.historical_context.revision_id),
      "Unsuccessful status must not erase the exact pinned historical input");
  }
  R.candidate = originalCandidate;
  R.candidate.data.artifact.assessment.gaps.push("<img src=x onerror=alert(1)>");
  click(planCard(R.plan.data),"Read historical plan"); await flush();
  click(nodes["recipe-detail"],"Read historical job"); await flush();
  assert.ok(nodes["recipe-detail"].textContent.includes("<img src=x onerror=alert(1)>"));
  assert.ok(!find(nodes["recipe-detail"],n=>n.tagName==="IMG"));

  click(planCard(R.plan.data),"Read historical plan"); await flush();
  let complete;
  delayed = () => new Promise(resolve=>{complete=resolve;});
  click(nodes["recipe-detail"],"Read historical job"); await flush();
  const pending = requests.at(-1);
  nodes["recipe-refresh"].dispatchEvent(new Event("click")); await flush();
  assert.equal(pending.options.signal.aborted,true);
  complete({ok:true,json:async()=>R.candidate}); await flush();
  assert.equal(nodes["recipe-panel"].hidden,true);
  assert.equal(nodes["recipe-detail"].textContent,"");
  delayed = null;

  wrongVersion = true;
  nodes["recipe-refresh"].dispatchEvent(new Event("click")); await flush();
  assert.match(nodes["recipe-request-status"].textContent,/Invalid historical recipe response/);
  assert.match(nodes["recipe-request-status"].textContent,/values below are stale/);
  wrongVersion = false; failRecipes = true;
  nodes["recipe-refresh"].dispatchEvent(new Event("click")); await flush();
  assert.match(nodes["recipe-request-status"].textContent,/Historical evaluation status unavailable/);
  assert.match(nodes["recipe-request-status"].textContent,/Live watch layers remain independent/);
  assert.match(nodes["collection-state"].textContent,/Observing/);
  assert.ok(requests.every(r=>r.options.method===undefined));
  console.log("Recipe DOM behavior passed with actual public runtime projections");
}
testRecipes().catch(error=>{console.error(error);process.exitCode=1;});
"""


def test_recipe_dom_binds_actual_public_projections(retained_source):
    node = shutil.which("node")
    assert node, "Node is required for recipe portal behavior validation"
    payloads = public_payloads(retained_source)
    ids = re.findall(r'\bid="([^"]+)"', page(True))
    # Reuse the M4 DOM implementation, but execute only shared collection and M5 scripts.
    harness = DOM_HARNESS.split('for (const file of ["watch.js",')[0]
    launch_shared = 'vm.runInThisContext(fs.readFileSync("agentic_itops/review/static/watch.js","utf8"), {filename:"watch.js"});\n'
    script = ("const F=" + json.dumps(watch_fixtures()) + ";\nconst R=" + json.dumps(payloads)
              + ";\nconst IDS=" + json.dumps(ids) + ";\n" + harness + launch_shared + RECIPE_BEHAVIOR)
    result = subprocess.run([node, "-"], input=script, encoding="utf-8", capture_output=True, cwd=ROOT, timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Recipe DOM behavior passed" in result.stdout


def test_recipe_actual_facade_empty_and_unsuccessful_states():
    node = shutil.which("node")
    assert node
    scenarios = [recipe_view_fixtures(kind="evaluation", seeded=False)]
    scenarios += [recipe_view_fixtures(kind="evaluation", state=state) for state in ("pending", "failed", "uncertain")]
    ids = re.findall(r'\bid="([^"]+)"', page(True))
    harness = DOM_HARNESS.split('for (const file of ["watch.js",')[0]
    behavior = r"""
let selected = scenarios[0];
intercept = path => {
  if (!path.startsWith("/api/watch/recipes")) return null;
  const operation = new URL(path,location.origin).pathname.split("/").at(-1);
  const data = selected[operation === "recipes" ? "status" : operation];
  assert.ok(data, "Unexpected unseeded detail read");
  return Promise.resolve({ok:true,json:async()=>({
    recipe_service_version:"watch-recipe-views-v1", IsSynthetic:true, OperationalUse:"prohibited",
    execution_allowed:false, data:structuredClone(data),
  })});
};
vm.runInThisContext(fs.readFileSync("agentic_itops/review/static/watch.js","utf8"));
vm.runInThisContext(fs.readFileSync("agentic_itops/review/static/watch-recipes.js","utf8"));
(async()=>{
  await flush();
  assert.match(nodes["recipe-plans"].textContent,/No retained recipe plans returned/);
  assert.equal(requests.filter(r=>r.path.startsWith("/api/watch/recipes")).length,2);
  for (const scenario of scenarios.slice(1)) {
    selected=scenario;
    nodes["recipe-refresh"].dispatchEvent(new Event("click")); await flush();
    click(nodes["recipe-plans"],"Read historical plan"); await flush();
    click(nodes["recipe-detail"],"Read historical job"); await flush();
    assert.match(nodes["recipe-detail"].textContent,/No available validated artifact/);
    assert.ok(nodes["recipe-detail"].textContent.includes(WatchPortal.label(scenario.job.state)));
    assert.ok(!nodes["recipe-detail"].textContent.includes("Candidate assessment on historical evidence"));
    if (scenario.job.historical_context) {
      assert.ok(nodes["recipe-detail"].textContent.includes(scenario.job.historical_context.snapshot_id));
      assert.ok(nodes["recipe-detail"].textContent.includes(scenario.job.historical_context.revision_id));
      assert.ok(!nodes["recipe-detail"].textContent.includes("No durable input context is returned"));
    } else {
      assert.match(nodes["recipe-detail"].textContent,/No durable input context is returned/);
    }
    click(nodes["recipe-plans"],"Read casewise comparison"); await flush();
    if (!scenario.comparison.available) assert.match(nodes["recipe-detail"].textContent,/No retained comparison is available/);
    else {
      assert.match(nodes["recipe-detail"].textContent,/Rejected or incomplete historical comparison/);
      assert.match(nodes["recipe-detail"].textContent,/Not evaluated/);
    }
  }
  console.log("Actual empty and unsuccessful facade states passed");
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
    script = ("const F=" + json.dumps(watch_fixtures()) + ";\nconst scenarios=" + json.dumps(scenarios)
              + ";\nconst IDS=" + json.dumps(ids) + ";\n" + harness + behavior)
    result = subprocess.run([node, "-"], input=script, encoding="utf-8", capture_output=True, cwd=ROOT, timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Actual empty and unsuccessful facade states passed" in result.stdout
