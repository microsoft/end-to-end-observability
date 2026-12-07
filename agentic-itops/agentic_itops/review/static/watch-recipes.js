"use strict";

(() => {
  const P = window.WatchPortal;
  if (!P.scope.valid || !P.scope.capabilities.recipe_read) return;
  const {el, byId, text, label, stamp} = P;
  const panel = byId("recipe-panel"), detail = byId("recipe-detail");
  if (!panel) return;
  const base = "/api/watch/recipes";
  let lastRead = null, opener = null;
  const states = new Set(["pending", "running", "available", "failed", "uncertain", "rejected", "not_evaluated", "qualified"]);
  const schemas = {
    status: "watch-recipe-status-v1", plans: "watch-recipe-plans-v1",
    plan: "watch-recipe-plan-v1", job: "watch-recipe-job-v1", comparison: "watch-recipe-comparison-view-v1",
  };
  function state(value) {
    const known = states.has(value);
    const node = el("span", known ? label(value) : `Unknown state${value ? `: ${text(value)}` : ""}`, "badge");
    if (["failed", "rejected"].includes(value)) node.classList.add("danger");
    else if (!known || ["uncertain", "not_evaluated"].includes(value)) node.classList.add("caution");
    return node;
  }
  async function read(operation, parameters, request) {
    const url = operation === "status" ? base : P.path(`${base}/${operation}`, parameters || {});
    const response = await P.read(url, request.signal);
    if (response.recipe_service_version !== "watch-recipe-views-v1" ||
        !response.data || typeof response.data !== "object" || Array.isArray(response.data) ||
        response.data.schema_version !== schemas[operation]) {
      throw new Error("Invalid historical recipe response.");
    }
    if (parameters?.plan_id && response.data.plan_id !== parameters.plan_id) throw new Error("Returned plan does not match the selection.");
    if (parameters?.job_id && response.data.job_id !== parameters.job_id) throw new Error("Returned job does not match the selection.");
    return response;
  }
  function close(focus = false) {
    P.cancel("recipe-detail");
    panel.hidden = true; detail.replaceChildren();
    if (focus) (opener?.isConnected ? opener : byId("recipe-refresh")).focus();
  }
  function start(title, source) {
    const request = P.begin("recipe-detail");
    opener = source || document.activeElement;
    panel.hidden = false; panel.focus();
    detail.replaceChildren();
    byId("recipe-panel-title").textContent = title;
    byId("recipe-detail-status").classList.remove("error");
    byId("recipe-detail-status").textContent = "Reading retained historical evaluation…";
    return request;
  }
  function error(request, value) {
    if (!request.current()) return;
    request.controller.abort();
    byId("recipe-detail-status").classList.add("error");
    byId("recipe-detail-status").textContent = `Historical detail unavailable. ${value.message} No success or qualification is inferred.`;
  }
  const summaryId = (name, id) => id ? `${name} · ${String(id).slice(0, 8)}` : `${name} not reported`;
  function identity(container, values) {
    const dl = el("dl", undefined, "grid compact");
    P.metrics(dl, Object.entries(values).map(([key, value]) => [label(key), value ? summaryId("Identity", value) : "Not reported"]));
    container.append(dl, P.provenance("Exact historical evaluation identities", values));
  }
  function usage(container, budget, elapsed) {
    container.append(el("h4", "Recorded usage & cost"));
    const dl = el("dl", undefined, "grid compact");
    P.metrics(dl, [["Accounting admission", label(budget?.status)],
      ["Model calls", text(budget?.api_calls)], ["Tool calls", text(budget?.tool_calls)],
      ["Accounted tokens", text(budget?.tokens_accounted)],
      ["Accounted cost (nanodollars)", text(budget?.accounted_nanodollars)],
      ["Elapsed seconds", text(elapsed)],
      ["Accounting stop reason", budget?.stop_reason ? label(budget.stop_reason) : "None reported"]]);
    container.append(dl, el("p", "Accounting can include conservative reservations or unknown usage; it is not a billing invoice. Missing values are not zero cost.", "footnote"));
    const dispatch = budget?.dispatch_diagnostic?.recorded_dispatches_by_tool;
    if (dispatch) {
      const list = el("ul");
      Object.entries(dispatch).forEach(([name, count]) => list.append(el("li", `${label(name)}: ${text(count)} dispatch attempts`)));
      container.append(list);
    }
    if (budget) container.append(P.provenance("Exact recorded accounting", budget));
  }
  function sourceContext(container, source) {
    if (!source) {
      container.append(el("p", "Exact source context is not present in this projection. No snapshot, revision or coverage is inferred.", "notice"));
      return;
    }
    P.revisionContext(container, source);
    if (source.source_kind || source.split) container.append(el("p",
      `Source: ${label(source.source_kind)} · Split: ${label(source.split)}`));
    container.append(P.provenance("Source pack & historical context", {
      snapshot_id: source.snapshot_id, revision_id: source.revision_id, pack_sha256: source.pack_sha256,
      reference_time: source.reference_time, run_id: source.run_id, source_kind: source.source_kind, split: source.split,
    }));
  }
  function pinnedContexts(container, record) {
    container.append(el("h4", "Pinned historical source context"));
    const contexts = [record.historical_context, ...(record.development_contexts || [])].filter(Boolean);
    if (!contexts.length) {
      container.append(el("p", "No durable input context is returned. No source is inferred for pending or pre-pin jobs.", "notice"));
      return;
    }
    contexts.forEach(context => sourceContext(container, context));
    container.append(el("p", "A pinned source identifies historical input, not a successful evaluation or current operational health.", "footnote"));
  }
  function authority(container, value) {
    container.append(el("h4", "Approved historical evaluation scope"));
    if (!value) {
      container.append(el("p", "Approved manifest identities are not returned for this plan. No current or candidate profile is inferred.", "notice"));
      return;
    }
    const fields = el("dl", undefined, "grid compact");
    P.metrics(fields, [["Plan label", text(value.plan_label)], ["Approved phase", label(value.mode)],
      ["Approved model", text(value.approved_model)]]);
    container.append(fields);
    identity(container, {baseline_profile_sha256: value.baseline_profile_sha256,
      pack_sha256: value.pack_sha256, project_scope_sha256: value.project_scope_sha256,
      ...Object.fromEntries((value.candidate_profile_sha256s || []).map((id, index) =>
        [`candidate_${index + 1}_profile_sha256`, id]))});
    if (!value.candidate_profile_sha256s?.length) container.append(el("p", "No candidate profiles are declared in this plan projection."));
    container.append(el("p", "These are approved historical evaluation pins, not a lookup of the current watch profile. Approval to evaluate does not activate a candidate.", "footnote"));
  }
  function safeEnvelope(artifact) {
    if (!artifact || typeof artifact !== "object") return artifact;
    const {model_assessment: omittedRaw, ...clean} = artifact;
    if (clean.compiled) {
      const {instructions: omittedPrompt, functions: omittedFunctions, output_schema: omittedSchema, ...compiled} = clean.compiled;
      clean.compiled = compiled;
    }
    return clean;
  }
  function proposal(container, artifact) {
    container.append(el("h4", "Proposed strategy — not activated"),
      el("p", "These selection priorities are a candidate overlay on the pinned base profile, not changes to numerical thresholds or permission to activate a production profile. The base profile's structured selection choices are not included here; no fieldwise baseline choices are inferred."));
    const strategy = artifact.model_proposal?.strategy;
    if (!strategy) {
      container.append(el("p", "No validated strategy is present. No candidate is inferred.", "notice"));
      return;
    }
    const table = P.table(["Strategy dimension", "Proposed selection"], "Bounded candidate strategy");
    for (const key of ["check_order", "signal_selection", "source_page_limit", "profile_policy", "recovery_policy"]) {
      P.cells(table.body, [label(key), strategy[key] === undefined ? "Not reported" : label(strategy[key])]);
    }
    container.append(table.wrap);
    identity(container, {proposal_profile_sha256: artifact.agent?.profile_sha256,
      base_profile_sha256: artifact.compiled?.base_profile_sha256,
      candidate_profile_sha256: artifact.compiled?.profile_sha256, recipe_sha256: artifact.compiled?.recipe_sha256});
    const tableReasons = P.table(["Selected reason", "Exact supported value", "Historical source"], "Evidence rationale selected for this proposal");
    for (const ref of artifact.model_proposal.reason_refs || []) {
      const sources = (artifact.catalogue || []).flatMap(entry =>
        (entry.fact_options || []).filter(fact => fact.reason_ref === ref).map(fact => ({entry, fact})));
      if (sources.length !== 1) {
        P.cells(tableReasons.body, [text(ref), "Selected reason unavailable or ambiguous", "No supporting source inferred"]);
        continue;
      }
      const {entry, fact} = sources[0];
      const source = el("div", `Evidence ${text(entry.evidence_ref)} · cutoff ${stamp(entry.reference_time)}`);
      source.append(P.provenance("Exact selected evidence citation", {
        assessment_sha256: entry.assessment_sha256, snapshot_id: entry.snapshot_id,
        revision_id: entry.revision_id, pack_sha256: entry.pack_sha256, path: fact.path,
        value: fact.value, reason_ref: fact.reason_ref,
      }));
      P.cells(tableReasons.body, [text(ref), text(fact.value), source]);
    }
    if (!artifact.model_proposal.reason_refs?.length) P.emptyRow(tableReasons.body, 3, "No validated rationale selections returned.");
    container.append(tableReasons.wrap);
  }
  function assessment(container, artifact) {
    const resolved = artifact.assessment;
    if (!resolved) {
      container.append(el("p", "No resolved candidate assessment is present.", "notice"));
      return;
    }
    container.append(el("h4", "Candidate assessment on historical evidence"), P.badge(resolved.category));
    sourceContext(container, artifact);
    identity(container, {candidate_profile_sha256: artifact.agent?.profile_sha256,
      evaluation_approval_sha256: artifact.candidate_binding?.approval_sha256,
      recipe_sha256: artifact.candidate_binding?.recipe_sha256});
    const manifest = artifact.evidence_manifest || [];
    const identities = new Map();
    manifest.forEach(entry => [...(entry.document?.profiles || []), ...(entry.document?.results || [])].forEach(item => {
      if (item.series_key) identities.set(item.series_key, item);
    }));
    container.append(el("h4", "Selected signals & checks"),
      el("p", (resolved.scope_signal_keys || []).map(key => P.signalName(identities.get(key))).join("; ") || "No scope reported."));
    const checks = el("ul");
    manifest.forEach(entry => {
      const name = entry.kind === "initial" ? "Initial evidence" : label(entry.request?.method || entry.kind);
      const node = el("li", `${name}${entry.request?.signal_key ? ` · ${P.signalName(identities.get(entry.request.signal_key))}` : ""}`);
      node.append(P.provenance("Retained selected-check evidence", entry));
      checks.append(node);
    });
    container.append(checks, el("h4", "Resolved facts & evidence links"));
    const facts = P.table(["Fact", "Exact value", "Citation"], "Candidate facts on pinned historical evidence");
    for (const fact of resolved.facts || []) {
      const source = manifest.find(entry => entry.evidence_id === fact.evidence_id);
      const citation = el("div", source ? label(source.request?.method || source.kind) : "Cited source not returned");
      citation.append(P.provenance("Exact fact citation", {path: fact.path, evidence_id: fact.evidence_id,
        source_document: source?.document}));
      P.cells(facts.body, [text(fact.fact_id), text(fact.value), citation]);
    }
    if (!resolved.facts?.length) P.emptyRow(facts.body, 3, "No resolved facts returned. Absence does not establish sufficiency.");
    container.append(facts.wrap, el("h4", "Quality gaps & uncertainty"));
    const gaps = el("ul", undefined, "gap-list");
    (resolved.gaps || []).forEach(gap => gaps.append(el("li", label(gap))));
    if (!resolved.gaps?.length) gaps.append(el("li", "No explicit gaps returned; this does not establish full coverage."));
    container.append(gaps, el("p", "Observed recovery is not equipment repair. Candidate interpretations are historical evaluation output, not current anomaly findings.", "notice"));
  }
  function jobs(container, entries, planId) {
    const table = P.table(["Case / job", "Evaluation state", "Reported error", "Read-only detail"], "Historical jobs in this plan");
    entries.forEach(job => {
      const action = P.hash(job.job_id)
        ? P.button("Read historical job", event => showJob(job.job_id, planId, event.currentTarget))
        : el("span", "Job identity unavailable");
      P.cells(table.body, [text(job.case_id), state(job.state), job.error ? label(job.error) : "None reported", action]);
    });
    if (!entries.length) P.emptyRow(table.body, 4, "No jobs returned. Evaluation has not been demonstrated.");
    container.append(table.wrap);
  }
  async function showPlan(planId, source) {
    if (!P.hash(planId)) return;
    const request = start("Historical plan & evaluation permission", source);
    try {
      const response = await read("plan", {plan_id: planId}, request);
      if (!request.ready()) return;
      const plan = response.data;
      if (!Array.isArray(plan.jobs)) throw new Error("Invalid historical job list.");
      detail.append(el("h4", `${label(plan.kind)} plan`), el("p",
        "Evaluation permission is NOT production activation. This read does not approve, run, retry or deploy anything.", "notice"));
      authority(detail, plan.authority);
      identity(detail, {plan_id: plan.plan_id, evaluation_approval_sha256: plan.approval_sha256, case_set_sha256: plan.case_set_sha256});
      detail.append(el("p", `Created ${stamp(plan.created_at)} · ${text(plan.case_count)} declared cases`));
      jobs(detail, plan.jobs, planId);
      if (plan.kind === "evaluation") detail.append(P.button("Read casewise comparison", event => showComparison(planId, event.currentTarget)));
      detail.append(P.provenance("Plan & explicit permission provenance", response));
      byId("recipe-detail-status").textContent = "Historical plan loaded. No production activation is authorized by this view.";
    } catch (value) { error(request, value); }
    finally { request.finish(); }
  }
  async function showJob(jobId, planId, source) {
    const request = start("Historical job detail", source);
    try {
      const response = await read("job", {job_id: jobId}, request);
      if (!request.ready()) return;
      const job = response.data;
      if (job.plan_id !== planId) throw new Error("Job does not belong to the selected plan.");
      detail.append(state(job.state), el("p", `Case ${text(job.case_id)} · started ${stamp(job.started_at)} · finished ${stamp(job.finished_at)}`));
      if (job.error) detail.append(el("p", `Historical job error: ${label(job.error)}`, "error"));
      pinnedContexts(detail, job);
      const artifact = job.artifact;
      if (job.state !== "available" || !artifact) {
        detail.append(el("p", "No available validated artifact for this job. Failed, uncertain, pending, running, rejected or unknown results are not successful evaluations.", "notice"));
      } else if (artifact.schema_version === "watch-recipe-proposal-result-v1") proposal(detail, artifact);
      else if (["watch-agent-assessment-v1", "watch-agent-assessment-v2", "watch-agent-assessment-v3"].includes(artifact.schema_version)) assessment(detail, artifact);
      else detail.append(el("p", "Unrecognized historical artifact version; no interpretation inferred.", "notice"));
      const elapsed = job.started_at && job.finished_at ? (Date.parse(job.finished_at) - Date.parse(job.started_at)) / 1000 : null;
      usage(detail, job.budget, Number.isFinite(elapsed) && elapsed >= 0 ? elapsed : null);
      const timeline = el("details");
      timeline.append(el("summary", "Historical job journal"));
      const list = el("ol", undefined, "timeline");
      (job.events || []).forEach(event => {
        const item = el("li", `${label(event.kind)} · ${stamp(event.recorded_at)}`);
        if (event.tool_audit) {
          const audit = event.tool_audit;
          item.append(el("p", `${label(audit.operation)} · ${label(audit.method)} · ${label(audit.status)}`),
            el("p", `${label(audit.reason)} · ${text(audit.projection_bytes)} projected bytes`),
            P.provenance("Exact bounded tool outcome identities", {
              request_sha256: audit.request_sha256, evidence_id: audit.evidence_id,
            }));
        }
        if (event.failure_diagnostic) item.append(el("p",
          `Recorded failure: ${label(event.failure_diagnostic.code)} · ${text(event.failure_diagnostic.error_type)}`, "error"));
        list.append(item);
      });
      timeline.append(list); detail.append(timeline);
      detail.append(P.button("Back to historical plan", event => showPlan(planId, event.currentTarget)),
        P.provenance("Historical job provenance (prompt and raw selectors excluded)", {
          ...response, data: {...job, artifact: safeEnvelope(artifact)},
        }));
      byId("recipe-detail-status").textContent = "Historical job loaded. The current watch profile and monitoring results are unchanged.";
    } catch (value) { error(request, value); }
    finally { request.finish(); }
  }
  function score(value) {
    const container = el("div");
    container.append(el("strong", value?.passed === true ? "Meets declared case checks" :
      value?.passed === false ? "Does not meet declared case checks" : "Not evaluated"));
    if (value) {
      container.append(el("p", label(value.category)));
      const list = el("ul");
      for (const [name, result] of Object.entries(value.checks || {})) {
        list.append(el("li", `${label(name)}: ${result === true ? "met" : result === false ? "not met" : "unknown"}`));
      }
      container.append(list, el("p", `Checks: ${(value.methods || []).map(label).join(", ") || "Not reported"} · ${text(value.fact_count)} facts`));
    }
    return container;
  }
  async function showComparison(planId, source) {
    const request = start("Historical casewise comparison", source);
    try {
      const response = await read("comparison", {plan_id: planId}, request);
      if (!request.ready()) return;
      const view = response.data, comparison = view.comparison;
      if (view.available !== true || !comparison) {
        detail.append(state("not_evaluated"), el("p", "No retained comparison is available. Pending, failed or incomplete work is not a qualified result.", "notice"));
      } else {
        if (comparison.plan_id !== planId || !Array.isArray(comparison.cases)) throw new Error("Invalid comparison binding.");
        const batch = comparison.batch;
        const qualified = batch?.qualified === true && batch?.decision === "eligible_for_separate_approval" &&
          batch?.production_authorized === false && comparison.production_authorized === false;
        detail.append(el("div", qualified ? "Qualified historical comparison — separate approval still required" :
          batch?.qualified === false ? "Rejected or incomplete historical comparison" : "Unknown or inconsistent qualification — not accepted", "recipe-outcome"),
          el("p", "Historical qualification is NOT production activation. Current monitoring and live anomaly findings remain unchanged.", "notice"));
        const dl = el("dl", undefined, "grid compact");
        P.metrics(dl, [["Declared cases", text(batch?.case_count)], ["Returned case outcomes", comparison.cases.length],
          ["Holdout change and recovery witnessed", batch?.holdout_change_and_recovery_witnessed === true ? "Yes" :
            batch?.holdout_change_and_recovery_witnessed === false ? "No" : "Not reported"],
          ["Production authorization", batch?.production_authorized === false ? "Not authorized" : "Unknown / unexpected — no activation"]]);
        detail.append(dl);
        detail.append(el("p", "Expand Pinned case source context for retained input identities, including unsuccessful jobs when input was pinned. Use Read historical job for candidate facts and gaps. Missing source detail is not inferred."));
        const table = P.table(["Case / split", "Baseline on historical evidence", "Candidate on the same case", "Outcome / regression reasons", "Inspect"], "Historical baseline versus candidate outcomes");
        comparison.cases.forEach(row => {
          const result = row.comparison, outcome = el("div");
          outcome.append(state(row.state));
          if (!result) outcome.append(el("p", "Not evaluated — no case comparison retained."));
          else {
            outcome.append(el("p", result.regression === true ? "Regression against baseline" :
              result.improved === true ? "Improvement on this declared case" : "No improvement demonstrated"));
            const failedChecks = Object.entries(result.candidate?.checks || {}).filter(([, value]) => value === false).map(([name]) => label(name));
            if (failedChecks.length) outcome.append(el("p", `Candidate checks not met: ${failedChecks.join(", ")}`));
          }
          if (row.error) outcome.append(el("p", label(row.error), "error"));
          const action = el("div");
          if (P.hash(row.job_id)) action.append(P.button("Read historical job", event => showJob(row.job_id, planId, event.currentTarget)));
          action.append(P.provenance("Exact case, profile & approval identifiers", {
            case_id: row.case_id, case_sha256: row.case_sha256, context_sha256: result?.context_sha256,
            candidate_profile_sha256: result?.candidate_profile_sha256, approval_sha256: result?.approval_sha256,
            baseline_assessment_sha256: result?.baseline?.assessment_sha256,
            candidate_assessment_sha256: result?.candidate?.assessment_sha256,
          }));
          const caseCell = el("div", `${text(row.case_id)} · ${label(row.historical_context?.split || result?.split)} · ${label(row.historical_context?.source_kind || result?.source_kind)}`);
          const context = el("details"); context.append(el("summary", "Pinned case source context"));
          pinnedContexts(context, row); caseCell.append(context);
          P.cells(table.body, [caseCell,
            score(result?.baseline), score(result?.candidate), outcome, action]);
        });
        detail.append(table.wrap);
        comparison.cases.forEach(row => {
          const accounting = el("details"); accounting.append(el("summary", `Usage · ${text(row.case_id)}`));
          usage(accounting, row.budget, row.elapsed_seconds); detail.append(accounting);
        });
      }
      detail.append(P.button("Back to historical plan", event => showPlan(planId, event.currentTarget)),
        P.provenance("Exact casewise comparison provenance", response));
      byId("recipe-detail-status").textContent = "Historical comparison read complete. No candidate was activated.";
    } catch (value) { error(request, value); }
    finally { request.finish(); }
  }
  function render(status, listing) {
    const summary = byId("recipe-summary");
    P.metrics(summary, [["Evaluation worker", label(status.status)],
      ["Evaluation enabled", status.enabled === true ? "Yes" : status.enabled === false ? "No" : "Unknown"],
      ["Configured phase", label(status.kind)], ["Plan seeded", status.seeded === true ? "Yes" : status.seeded === false ? "No" : "Unknown"],
      ["Configured plan", summaryId("Plan", status.plan_id)], ["Production activation", status.production_activation === false ? "Not authorized" : "Unknown / unexpected — not authorized"]]);
    const counts = el("p");
    counts.textContent = Object.entries(status.counts || {}).map(([name, count]) => `${label(name)}: ${text(count)}`).join(" · ") || "No persisted job counts reported.";
    summary.append(counts);
    const plans = byId("recipe-plans"); plans.replaceChildren();
    listing.plans.forEach(plan => {
      const card = el("article", undefined, "recipe-plan");
      card.append(el("h3", `${label(plan.kind)} · ${summaryId("Plan", plan.plan_id)}`),
        el("p", `Created ${stamp(plan.created_at)} · ${text(plan.case_count)} declared cases`));
      if (plan.authority?.plan_label) card.append(el("p", text(plan.authority.plan_label)));
      const statesRow = el("div", undefined, "state-line");
      (plan.jobs || []).forEach(job => {
        const item = state(job.state);
        const exact = `${item.textContent} · Case ${text(job.case_id)}`;
        item.setAttribute("role", "group");
        item.setAttribute("aria-label", exact);
        item.setAttribute("title", exact);
        item.append(el("span", ` · ${P.hash(job.case_id) ? `${summaryId("Case", job.case_id)}…` : text(job.case_id)}`));
        statesRow.append(item);
      });
      card.append(statesRow);
      const actions = el("div", undefined, "actions");
      if (P.hash(plan.plan_id)) {
        actions.append(P.button("Read historical plan", event => showPlan(plan.plan_id, event.currentTarget)));
        if (plan.kind === "evaluation") actions.append(P.button("Read casewise comparison", event => showComparison(plan.plan_id, event.currentTarget)));
      }
      card.append(actions); plans.append(card);
    });
    if (!listing.plans.length) plans.append(el("p", "No retained recipe plans returned. No historical evaluation or candidate qualification is implied.", "empty"));
    byId("recipe-bounds").textContent = `${listing.plans.length} plans returned (maximum 10). ${listing.truncated ? "Bounded view — additional plans omitted." : "No plan truncation reported."} Historical case suites are not live asset coverage.`;
  }
  async function refresh() {
    close();
    const request = P.begin("recipes");
    const message = byId("recipe-request-status");
    message.classList.remove("error"); message.textContent = "Retrieving historical evaluation status…";
    byId("recipe-refresh").disabled = true;
    try {
      const [status, plans] = await Promise.all([read("status", {}, request), read("plans", {limit: "10"}, request)]);
      if (!request.ready()) return;
      if (!Array.isArray(plans.data.plans)) throw new Error("Invalid historical plan list.");
      render(status.data, plans.data);
      byId("recipe-provenance").textContent = JSON.stringify({status, plans}, null, 2);
      lastRead = new Date().toISOString();
      message.textContent = `Historical evaluation records retrieved ${stamp(lastRead)}. Reading this panel does not schedule work or activate a candidate.`;
    } catch (value) {
      if (!request.current()) return;
      request.controller.abort(); message.classList.add("error");
      message.textContent = `Historical evaluation status unavailable. ${value.message}${lastRead ? ` Last display ${stamp(lastRead)}; values below are stale.` : ""} Live watch layers remain independent.`;
    } finally {
      request.finish();
      if (request.current()) byId("recipe-refresh").disabled = false;
    }
  }
  byId("recipe-refresh").addEventListener("click", refresh);
  byId("recipe-close").addEventListener("click", () => close(true));
  document.addEventListener("watch:refresh", refresh);
  document.addEventListener("watch:invalidate-details", () => close());
  document.addEventListener("watch:scope", () => close());
  refresh();
})();
