"use strict";

(() => {
  const P = window.WatchPortal;
  if (!P.scope.valid || !P.scope.capabilities.analysis_read || !P.byId("analysis-panel")) return;
  const {el, byId, text, label, stamp, badge} = P;
  const panel = byId("analysis-panel"), detail = byId("analysis-detail");
  let status = null, findings = null, lastRead = null, opener = null;

  function close(focus = false) {
    P.cancel("analysis-detail");
    panel.hidden = true;
    detail.replaceChildren();
    if (focus) (opener?.isConnected ? opener : byId("analysis-refresh")).focus();
  }
  function startDetail(title, source) {
    const request = P.begin("analysis-detail");
    opener = source || document.activeElement;
    panel.hidden = false;
    panel.focus();
    byId("analysis-panel-title").textContent = title;
    byId("analysis-detail-status").textContent = "Loading the selected retained revision…";
    byId("analysis-detail-status").classList.remove("error");
    detail.replaceChildren();
    return request;
  }
  function failure(request, error) {
    if (!request.current()) return;
    request.controller.abort();
    byId("analysis-detail-status").classList.add("error");
    byId("analysis-detail-status").textContent = `Evidence unavailable. ${error.message} No healthy state can be inferred.`;
  }

  function comparisons(container, document) {
    container.append(el("h4", "Reference & current values"), el("p",
      "Current means the recent median of three aligned valid samples at this evidence cutoff, not a live reading. Reference thresholds are not engineering limits. Cross-unit signals are never subtracted."));
    const table = P.table(["Signal", "Reference median", "Current median", "Reference change", "Change threshold", "Aligned sample window (UTC)"], "Approved signal comparisons");
    const seen = new Set();
    for (const comparison of document.results || []) {
      for (const side of ["left", "right"]) {
        const key = comparison[`${side}_series_key`];
        const value = comparison[side];
        const signature = `${key || comparison[`${side}_measurement`]}:${value?.start_at}:${value?.end_at}`;
        if (seen.has(signature)) continue;
        seen.add(signature);
        const unit = value?.unit;
        const numeric = v => v === null || v === undefined ? "Not reported" : `${text(v)}${unit ? ` ${unit}` : " (unit not reported)"}`;
        const signal = el("div", label(comparison[`${side}_measurement`]));
        if (!value) signal.append(el("small", label(comparison.reason), "muted block"));
        P.cells(table.body, [signal, numeric(value?.baseline_median), numeric(value?.recent_median),
          numeric(value?.reference_change), numeric(value?.reference_threshold),
          value ? `${stamp(value.start_at)} → ${stamp(value.end_at)}; ${text(value.sample_count)} samples` : label(comparison.condition)]);
      }
    }
    if (!seen.size) P.emptyRow(table.body, 6, "No supported aligned comparisons returned. Current and reference values are not available.");
    container.append(table.wrap);
  }

  async function showProfile(snapshot, revision, source) {
    if (!P.hash(snapshot) || !P.hash(revision)) return;
    const request = startDetail("Signal coverage & reference values", source);
    const parameters = {snapshot_id: snapshot, revision_id: revision};
    try {
      // Two explicit bounded reads; no per-signal fetch fan-out.
      const responses = await Promise.allSettled([
        P.read(P.path("/api/watch/analysis/profile_signals", parameters), request.signal, true),
        P.read(P.path("/api/watch/analysis/run_analytical_check", {...parameters, method: "signal_comparison"}), request.signal, true),
      ]);
      if (!request.ready()) return;
      if (responses[0].status !== "fulfilled") throw responses[0].reason;
      const profile = responses[0].value.data;
      if (!Array.isArray(profile.profiles)) throw new Error("Invalid signal profile.");
      P.revisionContext(detail, profile);
      const context = el("p", `Approved pack: ${text(profile.pack_id)} · version ${text(profile.pack_version)}. Snapshot replay ${profile.replay_verified === true ? "verified" : "not verified"}.`, "context-line");
      detail.append(context);
      P.coverage(detail, profile.profiles);
      if (responses[1].status === "fulfilled") comparisons(detail, responses[1].value.data);
      else detail.append(el("p", `Reference/current comparison unavailable. ${responses[1].reason.message} Signal coverage above is independent.`, "error"));
      detail.append(el("h4", "Inspect a signal"), el("p", "Read a pinned numerical result. These controls never schedule an assessment or change configuration."));
      const actions = el("div", undefined, "signal-actions");
      for (const signal of profile.profiles.filter(p => p.coverage === "covered")) {
        const group = el("div", undefined, "signal-action");
        group.append(el("strong", P.signalName(signal)));
        for (const [method, name] of [["persistent_deviation", "Deviation"], ["trend", "Trend"], ["recovery", "Recovery"]]) {
          group.append(P.button(name, event => showCheck({...parameters, method, signal_key: signal.series_key}, signal, event.currentTarget)));
        }
        actions.append(group);
      }
      detail.append(actions, P.provenance("Profile response & exact values", responses[0].value));
      if (responses[1].status === "fulfilled") detail.append(P.provenance("Comparison response & exact values", responses[1].value));
      byId("analysis-detail-status").textContent = "Retained evidence loaded. Values are bound to the snapshot and revision below; they are not a live equipment-health verdict.";
    } catch (error) { failure(request, error); }
    finally { request.finish(); }
  }

  function numericResult(container, item) {
    const result = item.result || {};
    const card = el("article", undefined, "evidence-card");
    card.append(el("h4", P.signalName(item)), badge(result.condition || result.deviation_condition),
      el("p", label(result.reason || result.semantics)));
    if (result.trend_condition) card.append(el("p", `Trend condition: ${label(result.trend_condition)}`));
    if (result.baseline) {
      const unit = item.unit ? ` ${item.unit}` : " (unit not reported)";
      const dl = el("dl", undefined, "grid compact");
      P.metrics(dl, [["Reference median", `${text(result.baseline.median)}${unit}`],
        ["Change threshold", `${text(result.baseline.change_threshold)}${unit}`],
        ["Reference samples", text(result.baseline.sample_count)],
        ["Current value", "Not included in this method; inspect aligned comparisons"]]);
      card.append(dl);
    }
    if (result.latest_window) {
      const value = result.latest_window, dl = el("dl", undefined, "grid compact");
      P.metrics(dl, [["Movement", value.movement == null ? "Not reported" : `${value.movement} ${item.unit || "(unit not reported)"}`],
        ["Slope per second", value.slope_per_second == null ? "Not reported" : `${value.slope_per_second} ${item.unit || "(unit not reported)"} / s`],
        ["Samples", text(value.sample_count)], ["Window ends (UTC)", stamp(value.end_at)]]);
      card.append(dl);
    }
    const episodes = [...(result.episodes || []).map(v => ({...v, method: result.method})),
      ...(result.deviation_episodes || []).map(v => ({...v, method: "deviation"})),
      ...(result.trend_episodes || []).map(v => ({...v, method: "trend"}))];
    if (episodes.length) {
      const list = el("ol", undefined, "timeline");
      episodes.forEach(value => {
        const row = el("li");
        row.append(el("strong", `${label(value.method)} · ${label(value.observed_state)}`),
          el("p", `Onset ${stamp(value.onset_at)} · Confirmed ${stamp(value.confirmed_at)} · Recovery ${stamp(value.recovered_at)}`));
        list.append(row);
      });
      card.append(list);
    }
    container.append(card);
  }
  async function showCheck(parameters, signal, source) {
    if (!P.hash(parameters.signal_key)) return;
    const request = startDetail(`${label(parameters.method)} · ${label(signal.measurement)}`, source);
    try {
      const response = await P.read(P.path("/api/watch/analysis/run_analytical_check", parameters), request.signal, true);
      if (!request.ready()) return;
      P.revisionContext(detail, response.data);
      detail.append(P.button("Back to signal coverage", event => showProfile(parameters.snapshot_id, parameters.revision_id, event.currentTarget)));
      (response.data.results || []).forEach(item => numericResult(detail, item));
      if (!response.data.results?.length) detail.append(el("p", "No method results returned. Evidence is insufficient."));
      detail.append(el("p", "Observed recovery is not equipment repair. Missing measurements do not establish recovery.", "notice"),
        P.provenance("Numerical check provenance", response));
      byId("analysis-detail-status").textContent = "Pinned numerical result loaded. No model was invoked.";
    } catch (error) { failure(request, error); }
    finally { request.finish(); }
  }
  async function showHistory(run, source) {
    const request = startDetail(`Numerical timeline · ${P.runName(run.run_id)}`, source);
    try {
      const response = await P.read(P.path("/api/watch/analysis/read_finding_history", {run_id: run.run_id, limit: "10"}), request.signal);
      if (!request.ready()) return;
      const history = response.data;
      if (!Array.isArray(history.revisions)) throw new Error("Invalid revision history.");
      const list = el("ol", undefined, "timeline");
      history.revisions.forEach(revision => {
        const item = el("li");
        item.append(el("strong", `Revision ${text(revision.sequence)} · ${label(revision.interpretation)}`),
          el("p", `Evidence cutoff ${stamp(revision.reference_time)} · retained ${stamp(revision.committed_at)}`));
        if (P.hash(revision.snapshot_id) && P.hash(revision.revision_id)) {
          item.append(P.button("Inspect this revision", event => showProfile(revision.snapshot_id, revision.revision_id, event.currentTarget)));
        }
        list.append(item);
      });
      const note = el("p"); P.bounds(note, history.truncated, history.revisions.length, "revisions (maximum 10)");
      detail.append(note, list, P.provenance("Revision timeline provenance", response));
      byId("analysis-detail-status").textContent = "Bounded numerical history loaded. Earlier revisions describe historical evidence only.";
    } catch (error) { failure(request, error); }
    finally { request.finish(); }
  }
  function renderLists() {
    const rows = byId("analysis-findings");
    const runs = byId("analysis-runs");
    rows.replaceChildren(); runs.replaceChildren();
    const selected = findings.findings.filter(P.matches);
    for (const finding of selected) {
      const asset = el("div", finding.entity_id);
      asset.append(el("small", (finding.measurements || []).map(label).join(" · "), "muted block"));
      const state = el("div"); state.append(badge(finding.state));
      if (finding.analysis_error) state.append(el("p", `Evaluation error: ${label(finding.analysis_error)}`, "error"));
      const action = el("div");
      if (P.hash(finding.snapshot_id) && P.hash(finding.revision_id)) action.append(P.button("Inspect finding", event => showProfile(finding.snapshot_id, finding.revision_id, event.currentTarget)));
      P.cells(rows, [asset, P.runName(finding.run_id), state, action]);
    }
    if (!selected.length) P.emptyRow(rows, 4, "No retained numerical findings in this returned scope. This is not proof of normality: inspect reference readiness, coverage and source freshness.");
    P.bounds(byId("analysis-bounds"), findings.truncated || status.runs_truncated, selected.length, "findings in this scope");
    for (const run of status.runs.filter(P.matches)) {
      const card = el("article", undefined, "run-card");
      card.append(el("h4", P.runName(run.run_id)), el("p", `Evaluated through ${stamp(run.reference_time)}`),
        el("p", `Cutoff age at status read: ${P.age(run.reference_time, status.server_time)}. Retained numerical evidence, not live equipment health.`, "footnote"));
      if (run.last_error) card.append(el("p", `Evaluation error: ${label(run.last_error)}`, "error"));
      const actions = el("div", undefined, "actions");
      if (P.hash(run.latest_snapshot_id) && P.hash(run.latest_revision_id)) actions.append(P.button("Signal coverage & values", event => showProfile(run.latest_snapshot_id, run.latest_revision_id, event.currentTarget)));
      else card.append(el("p", "No retained revision yet. Readiness is unknown."));
      actions.append(P.button("Numerical timeline", event => showHistory(run, event.currentTarget)));
      card.append(actions, P.provenance("Run & latest revision identifiers", {run_id: run.run_id, snapshot_id: run.latest_snapshot_id, revision_id: run.latest_revision_id}));
      runs.append(card);
    }
    if (!runs.children.length) runs.append(el("p", "No numerical runs returned for this scope. Collection and assessment history are independent.", "empty"));
  }
  async function refresh() {
    document.dispatchEvent(new Event("watch:invalidate-details"));
    const request = P.begin("analysis");
    const message = byId("analysis-request-status");
    message.textContent = "Retrieving numerical status…";
    byId("analysis-refresh").disabled = true;
    try {
      const [state, result] = await Promise.all([
        P.read("/api/watch/analysis", request.signal),
        P.read("/api/watch/analysis/findings", request.signal),
      ]);
      if (!request.ready()) return;
      if (!Array.isArray(state.data.runs) || !Array.isArray(result.data.findings)) throw new Error("Invalid numerical runs/findings response.");
      status = state.data; findings = result.data;
      byId("analysis-state").replaceChildren(badge(status.status));
      P.metrics(byId("analysis-summary"), [["Evaluation enabled", status.enabled === true ? "Yes" : status.enabled === false ? "No" : "Unknown"],
        ["Last evaluator check (UTC)", stamp(status.last_check)], ["Last successful evaluation (UTC)", stamp(status.last_success)],
        ["Approved pack", `${text(status.pack_id)} · ${text(status.pack_version)}`],
        ["Retained revisions", text(status.revision_count)], ["Last evaluation error", status.last_error ? label(status.last_error) : "None reported"]]);
      P.registerRuns("analysis", status.runs.map(run => run.run_id));
      renderLists();
      byId("analysis-details").textContent = JSON.stringify({status: state, findings: result}, null, 2);
      lastRead = new Date().toISOString();
      message.classList.remove("error");
      message.textContent = `Retrieved ${stamp(lastRead)}. Evaluation cutoff is shown per run; numerical health is independent of collection.`;
    } catch (error) {
      if (!request.current()) return;
      request.controller.abort();
      byId("analysis-state").replaceChildren(badge("unavailable"));
      message.classList.add("error");
      message.textContent = `Numerical monitoring unavailable. ${error.message}${lastRead ? ` Last display ${stamp(lastRead)}; values below are stale.` : ""} Collection is independent.`;
    } finally {
      request.finish();
      if (request.current()) byId("analysis-refresh").disabled = false;
    }
  }
  byId("analysis-close").addEventListener("click", () => close(true));
  byId("analysis-refresh").addEventListener("click", refresh);
  document.addEventListener("watch:refresh", refresh);
  document.addEventListener("watch:invalidate-details", () => close());
  document.addEventListener("watch:scope", () => { close(); if (status) renderLists(); });
  P.openProfile = showProfile;
  P.renderComparisons = comparisons;
  P.renderNumericalResult = numericResult;
  refresh();
})();
