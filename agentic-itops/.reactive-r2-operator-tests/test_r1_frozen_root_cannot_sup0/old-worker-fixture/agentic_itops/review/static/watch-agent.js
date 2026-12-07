"use strict";

(() => {
  const P = window.WatchPortal;
  if (!P.scope.valid || !P.scope.capabilities.agent_read || !P.byId("agent-panel")) return;
  const {el, byId, text, label, stamp, badge} = P;
  const panel = byId("agent-panel"), detail = byId("agent-detail");
  let status = null, assessments = null, lastRead = null, opener = null, detailSequence = 0;
  // Shared transport enforces cache: "no-store" and redirect: "error".

  function reviewState(review) {
    const wrap = el("div", undefined, "state-line");
    wrap.append(badge(review.state));
    if (review.outdated || review.revision_outdated) wrap.append(badge("outdated"));
    if (review.profile_mismatch) wrap.append(badge("profile_mismatch"));
    return wrap;
  }
  function freshness(review) {
    const threshold = review.policy?.freshness_seconds;
    const seconds = (Date.parse(status?.server_time) - Date.parse(review.observed_at)) / 1000;
    const age = P.age(review.observed_at, status?.server_time);
    if (!Number.isFinite(seconds) || typeof threshold !== "number") return `Evidence age: ${age}; freshness policy not reported.`;
    if (seconds < 0) return "Evidence timestamp is ahead of the status server clock; freshness is uncertain.";
    return seconds > threshold
      ? `Evidence stale against review policy · age ${age} exceeds ${threshold} s.`
      : `Evidence age ${age} at status read · within this review's ${threshold} s freshness policy, not proof of health.`;
  }
  function close(focus = false) {
    P.cancel("agent-detail"); panel.hidden = true; detail.replaceChildren();
    if (focus) (opener?.isConnected ? opener : byId("agent-refresh")).focus();
  }
  function startDetail(title, source) {
    const request = P.begin("agent-detail");
    opener = source || document.activeElement;
    panel.hidden = false; panel.focus();
    byId("agent-panel-title").textContent = title;
    byId("agent-detail-status").classList.remove("error");
    byId("agent-detail-status").textContent = "Reading retained review…";
    detail.replaceChildren();
    return request;
  }
  function failure(request, error) {
    if (!request.current()) return;
    request.controller.abort();
    byId("agent-detail-status").classList.add("error");
    byId("agent-detail-status").textContent = `Review unavailable. ${error.message} Numerical monitoring and earlier retained assessments are independent.`;
  }
  function reviewSummary(container, review, title, role) {
    container.append(el("h4", title));
    if (!review) {
      container.append(el("p", "No available assessment retained for this run. Absence is not a healthy verdict."));
      return;
    }
    container.append(reviewState(review),
      el("p", `Admitted ${stamp(review.admitted_at)} · ${label(review.trigger || "trigger_not_reported")}`),
      el("p", `Evidence cutoff ${stamp(review.observed_at)}`), el("p", freshness(review), "muted"));
    if (review.error) container.append(el("p", `Review error: ${label(review.error)}`, "error"));
    if (P.hash(review.review_id)) container.append(P.button(role === "latest" ? "Inspect latest attempt" : "Read last available assessment",
      event => showReview(review.review_id, role, event.currentTarget)));
  }
  function normalizeAssessments(items) {
    return items.map(item => {
      if (!item || !P.hash(item.review_id) || typeof item.state !== "string") {
        throw new Error("Invalid latest-review record.");
      }
      const available = item.previous_available;
      if (available != null && (!P.hash(available.review_id) || available.state !== "available" ||
          available.run_id !== item.run_id)) {
        throw new Error("Invalid retained available-review binding.");
      }
      // The public API flattens the latest review, unlike the internal store view.
      return {run_id: item.run_id, latest: item, available: available || null};
    });
  }
  function renderLists() {
    const rows = byId("agent-assessments"); rows.replaceChildren();
    const selected = assessments.assessments.filter(P.matches);
    selected.forEach(item => {
      const card = el("article", undefined, "review-card");
      const heading = el("div", undefined, "toolbar");
      heading.append(el("h3", P.runName(item.run_id)), P.button("Review timeline", event => showHistory(item.run_id, event.currentTarget)));
      card.append(heading);
      const columns = el("div", undefined, "review-columns"), latest = el("div"), available = el("div");
      reviewSummary(latest, item.latest, "Latest attempt", "latest");
      reviewSummary(available, item.available, "Last available assessment", "available");
      if (item.available) available.append(el("p",
        item.latest?.review_id === item.available.review_id
          ? "Same review as the latest attempt. Available means retained, not healthy or necessarily current."
          : "Retained separately from the latest attempt. A newer failed, uncertain, pending or running attempt does not replace this assessment.", "footnote"));
      columns.append(latest, available);
      card.append(columns, P.provenance("Run and review identifiers", {
        run_id: item.run_id, latest_review_id: item.latest?.review_id, available_review_id: item.available?.review_id,
      }));
      rows.append(card);
    });
    if (!selected.length) rows.append(el("p", "No retained AI reviews returned for this run scope. Check activation, scheduling and budget; absence is not a healthy-equipment verdict.", "empty"));
    P.bounds(byId("agent-bounds"), assessments.truncated, selected.length, "run review summaries (maximum 10)");
  }

  function pointerContext(document, pointer, identities) {
    let current = document, identity = null;
    const pieces = typeof pointer === "string" && pointer.startsWith("/") ?
      pointer.slice(1).split("/").map(v => v.replaceAll("~1", "/").replaceAll("~0", "~")) : [];
    for (const key of pieces) {
      if (current && typeof current === "object" && current.measurement) identity = current;
      if (!current || typeof current !== "object" || !Object.hasOwn(current, key)) return {identity, value: undefined, field: pieces.at(-1)};
      current = current[key];
    }
    if (current && typeof current === "object" && current.measurement) identity = current;
    const comparison = pieces[0] === "results" ? document?.results?.[pieces[1]] : null;
    if (!identity && comparison) {
      const side = pieces[2] === "left" ? "left" : pieces[2] === "right" ? "right" : null;
      if (side) identity = identities.get(comparison[`${side}_series_key`]);
    }
    return {identity, value: current, field: pieces.at(-1)};
  }
  function citationLink(title, target) {
    const link = el("a", title);
    link.href = `#${target.id}`;
    link.addEventListener("click", event => {
      event.preventDefault();
      let parent = target;
      while (parent) { if (parent.tagName === "DETAILS") parent.open = true; parent = parent.parentElement; }
      target.focus(); target.scrollIntoView({block: "nearest"});
    });
    return link;
  }
  function interpret(container, title, items, facts) {
    container.append(el("h4", title));
    if (!items?.length) { container.append(el("p", "Not reported.")); return; }
    const list = el("ul", undefined, "interpretations");
    items.forEach(item => {
      const row = el("li");
      row.append(el("strong", label(item.code)));
      if (item.status) row.append(el("span", ` · ${label(item.status)}`));
      const refs = el("div", undefined, "citation-links");
      (item.fact_ids || []).forEach(id => {
        const target = facts.get(id);
        refs.append(target ? citationLink(`Fact ${id.replace(/^f/, "")}`, target) : el("span", "Referenced fact unavailable"));
      });
      row.append(refs); list.append(row);
    });
    container.append(list);
  }
  function renderAssessment(review) {
    const engine = review.artifact?.assessment;
    if (!engine || !engine.assessment) {
      detail.append(el("p", `No available assessment artifact for this ${label(review.state).toLowerCase()} attempt. Use the separately retained last available assessment, if present.`, "notice"));
      return;
    }
    if (!["watch-agent-assessment-v1", "watch-agent-assessment-v2", "watch-agent-assessment-v3"].includes(engine.schema_version)) {
      detail.append(el("p", "This assessment version is not supported by this portal; no interpretation is displayed.", "error"));
      return;
    }
    const resolved = engine.assessment;
    detail.append(el("h3", label(resolved.category)), el("p",
      "This interpretation applies only to the cited, pinned evidence. Observed recovery is not equipment repair; insufficient evidence is not proof of normality.", "notice"));
    P.revisionContext(detail, engine);
    detail.append(el("p", `Agent ${text(engine.agent?.name)} · version ${text(engine.agent?.version)} · ${label(engine.trigger)} review`, "context-line"));
    if (P.openProfile && P.hash(engine.snapshot_id) && P.hash(engine.revision_id)) {
      detail.append(P.button("Inspect this assessment's numerical revision", event => {
        P.openProfile(engine.snapshot_id, engine.revision_id, event.currentTarget);
        byId("analysis-panel").scrollIntoView({block: "start"});
      }));
    }

    const manifest = Array.isArray(engine.evidence_manifest) ? engine.evidence_manifest : [];
    const identities = new Map();
    manifest.forEach(entry => {
      [...(entry.document?.profiles || []), ...(entry.document?.results || [])].forEach(item => {
        if (item.series_key) identities.set(item.series_key, item);
      });
    });
    const scopes = (resolved.scope_signal_keys || []).map(key => P.signalName(identities.get(key)));
    detail.append(el("h4", "Assessed signals"), el("p", scopes.length ? scopes.join("; ") : "No signal scope reported."));
    const profiles = manifest.find(entry => Array.isArray(entry.document?.profiles))?.document.profiles;
    if (profiles) {
      const coverage = el("details", undefined, "coverage-detail");
      coverage.append(el("summary", `${profiles.filter(p => p.coverage === "covered").length} covered · ${profiles.filter(p => p.coverage === "uncovered").length} uncovered signals in this assessment`));
      P.coverage(coverage, profiles); detail.append(coverage);
    } else detail.append(el("p", "Signal coverage not present in this retained assessment. Full expected-asset coverage remains unknown.", "notice"));

    const evidenceTargets = new Map(), evidenceNodes = [], prefix = `review-detail-${++detailSequence}`;
    manifest.forEach((entry, index) => {
      const document = entry.document || {};
      const evidence = el("details", undefined, "evidence-card");
      evidence.id = `${prefix}-evidence-${index + 1}`; evidence.tabIndex = -1;
      const selectors = [entry.request?.signal_key, entry.request?.left_signal_key, entry.request?.right_signal_key].filter(Boolean);
      const selected = selectors.map(key => P.signalName(identities.get(key))).join(" / ");
      const methodName = entry.kind === "initial" ? "Initial retained evidence" : label(entry.request?.method || entry.kind);
      evidence.append(el("summary", `Evidence ${index + 1} · ${methodName}${selected ? ` · ${selected}` : ""}`));
      evidence.append(el("p", entry.kind === "initial" ? "Provided to the review before agent-selected checks." : "Check selected during this retained review. Opening it here does not re-run the agent."));
      if (document.reference_time) evidence.append(el("p", `Evidence cutoff ${stamp(document.reference_time)}`));
      if (document.profiles) P.coverage(evidence, document.profiles);
      if (document.results) {
        if (document.method === "signal_comparison" && P.renderComparisons) P.renderComparisons(evidence, document);
        else document.results.forEach(item => {
          if (P.renderNumericalResult) P.renderNumericalResult(evidence, item);
          else evidence.append(el("p", `${P.signalName(item)} · ${label(item.result?.condition || item.result?.deviation_condition)}`));
        });
      }
      if (document.findings?.length) {
        const list = el("ul");
        document.findings.forEach(finding => list.append(el("li", `${text(finding.entity_id)} · ${label(finding.observed_state)}`)));
        evidence.append(list);
      }
      evidence.append(P.provenance("Exact cited evidence document", {
        evidence_id: entry.evidence_id, document_sha256: entry.document_sha256,
        request: entry.request, document,
      }));
      evidenceTargets.set(entry.evidence_id, {target: evidence, entry, number: index + 1});
      evidenceNodes.push(evidence);
    });

    detail.append(el("h4", "Cited facts"));
    const facts = new Map(), factTable = P.table(["Fact / signal", "Supported observation", "Evidence link"], "Facts resolved against retained evidence");
    for (const fact of resolved.facts || []) {
      const source = evidenceTargets.get(fact.evidence_id);
      const context = pointerContext(source?.entry.document, fact.path, identities);
      const title = el("div", `Fact ${text(fact.fact_id).replace(/^f/, "")}`);
      title.append(el("small", context.identity ? P.signalName(context.identity) : "Evidence-level fact", "muted block"));
      const observation = el("div", `${label(context.field)}: ${typeof fact.value === "string" ? label(fact.value) : text(fact.value)}`);
      observation.append(P.provenance("Exact fact value & citation path", {fact_id: fact.fact_id, value: fact.value, path: fact.path, evidence_id: fact.evidence_id}));
      const row = P.cells(factTable.body, [title, observation, source ? citationLink(`Evidence ${source.number} · ${label(source.entry.request?.method || source.entry.kind)}`, source.target) : "Cited evidence not present"]);
      row.id = `${prefix}-fact-${facts.size + 1}`; row.tabIndex = -1; facts.set(fact.fact_id, row);
    }
    if (!facts.size) P.emptyRow(factTable.body, 3, "No resolved facts reported. Do not infer an assessment from missing citations.");
    detail.append(factTable.wrap);
    interpret(detail, "Interpretation", resolved.interpretations, facts);
    interpret(detail, "Alternatives & uncertainty", resolved.alternatives, facts);
    detail.append(el("h4", "Evidence gaps & limits"));
    const gaps = el("ul", undefined, "gap-list");
    (resolved.gaps || []).forEach(gap => gaps.append(el("li", label(gap))));
    if (!gaps.children.length) gaps.append(el("li", "No explicit gaps reported. This does not establish full coverage or physical safety."));
    detail.append(gaps, el("p", `Relation to previous assessment: ${label(resolved.previous_assessment_relation)}. Previous assessments are historical context, not current evidence.`),
      el("h4", "Agent-selected checks & cited evidence"),
      el("p", `${manifest.filter(entry => entry.kind !== "initial").length} retained check documents · ${manifest.length} total evidence documents. No additional requests are made when opening these citations.`));
    evidenceNodes.forEach(node => detail.append(node));

    // Raw model selectors are not operator facts; only the resolved assessment is displayed.
    const {model_assessment: omittedSelectors, ...resolvedEnvelope} = engine;
    detail.append(P.provenance("Resolved assessment provenance (raw selectors excluded)", resolvedEnvelope));
  }
  async function showReview(reviewId, role, source) {
    if (!P.hash(reviewId)) return;
    const title = role === "latest" ? "Latest attempt" : role === "available" ? "Last available assessment" : "Historical review";
    const request = startDetail(title, source);
    try {
      // The artifact is immutable; freshness/profile flags on its envelope are not cached.
      const response = await P.read(P.path("/api/watch/agent/assessment", {review_id: reviewId}), request.signal);
      if (!request.ready()) return;
      const review = response.data;
      if (review.review_id !== reviewId) throw new Error("Returned review does not match the selection.");
      detail.append(reviewState(review), el("p", freshness(review), "notice"));
      detail.append(el("p", `${title} · ${P.runName(review.run_id)}. Retained assessments are never relabelled as live equipment health.`));
      if (review.outdated || review.profile_mismatch) detail.append(el("p",
        "Not current: the source revision or active agent profile differs. This retained explanation is historical evidence, not a current assessment.", "notice"));
      if (role === "historical") detail.append(el("p", "Historical selection from a bounded timeline. It does not replace the latest attempt or the last available assessment.", "notice"));
      if (review.error) detail.append(el("p", `Review error: ${label(review.error)}`, "error"));
      renderAssessment(review);
      const timeline = el("ol", undefined, "timeline");
      (review.events || []).forEach(event => {
        const row = el("li");
        row.append(el("strong", label(event.kind)), el("span", ` · ${stamp(event.recorded_at)}`));
        if (event.error) row.append(el("p", label(event.error), "error"));
        timeline.append(row);
      });
      const audit = el("details");
      audit.append(el("summary", `Compact review timeline · ${review.events?.length || 0} returned events${review.events_truncated ? " · truncated" : ""}`), timeline);
      detail.append(audit, P.provenance("Review identity, state & serving proof", {
        review_id: review.review_id, run_id: review.run_id, state: review.state,
        snapshot_id: review.snapshot_id, revision_id: review.revision_id, latest_revision_id: review.latest_revision_id,
        outdated: review.outdated, revision_outdated: review.revision_outdated, profile_mismatch: review.profile_mismatch,
        pins: review.pins, policy: review.policy, error: review.error,
        admitted_at: review.admitted_at, finished_at: review.finished_at,
        worker_build: response.worker_build, gateway_build: response.gateway_build,
      }));
      byId("agent-detail-status").textContent = "Retained review loaded. Latest-attempt state and earlier available assessments remain separate.";
    } catch (error) { failure(request, error); }
    finally { request.finish(); }
  }
  async function showHistory(runId, source) {
    const request = startDetail(`Review timeline · ${P.runName(runId)}`, source);
    try {
      const response = await P.read(P.path("/api/watch/agent/history", {run_id: runId, limit: "10"}), request.signal);
      if (!request.ready()) return;
      const history = response.data;
      if (!Array.isArray(history.reviews)) throw new Error("Invalid review history.");
      const note = el("p"); P.bounds(note, history.truncated, history.reviews.length, "reviews (maximum 10)");
      detail.append(note, el("p", "Each row is a retained attempt. Failed or uncertain attempts do not remove earlier available assessments."));
      const list = el("ol", undefined, "timeline");
      history.reviews.forEach(review => {
        const row = el("li");
        row.append(reviewState(review), el("p", `Admitted ${stamp(review.admitted_at)} · Evidence ${stamp(review.observed_at)}`),
          el("p", `Agent version ${text(review.pins?.agent_version)} · ${label(review.trigger || "trigger_not_reported")}`));
        if (review.error) row.append(el("p", label(review.error), "error"));
        row.append(P.button("Open historical review", event => showReview(review.review_id, "historical", event.currentTarget)));
        list.append(row);
      });
      if (!history.reviews.length) list.append(el("li", "No retained review history returned."));
      detail.append(list, P.provenance("Review history provenance", response));
      byId("agent-detail-status").textContent = "Bounded review history loaded. No assessment has been generated.";
    } catch (error) { failure(request, error); }
    finally { request.finish(); }
  }
  async function refresh() {
    document.dispatchEvent(new Event("watch:invalidate-details"));
    const request = P.begin("agent"), message = byId("agent-request-status");
    message.textContent = "Retrieving review service status…";
    byId("agent-refresh").disabled = true;
    try {
      const [state, list] = await Promise.all([
        P.read("/api/watch/agent", request.signal),
        P.read("/api/watch/agent/assessments?limit=10", request.signal),
      ]);
      if (!request.ready()) return;
      if (!Array.isArray(list.data.assessments)) throw new Error("Invalid assessment list.");
      status = state.data;
      assessments = {...list.data, assessments: normalizeAssessments(list.data.assessments)};
      byId("agent-state").replaceChildren(badge(status.status));
      P.metrics(byId("agent-summary"), [["Scheduling enabled", status.enabled === true ? "Yes" : status.enabled === false ? "No" : "Unknown"],
        ["Last scheduler check (UTC)", stamp(status.last_check)], ["Last available review (UTC)", stamp(status.last_success)],
        ["Active agent", `${text(status.agent_name)} · version ${text(status.agent_version)}`],
        ["Reviews in last hour / limit", `${text(status.reviews_last_hour)} / ${text(status.max_reviews_per_hour)}`],
        ["Retained available / failed / uncertain", `${text(status.available)} / ${text(status.failed)} / ${text(status.uncertain)}`],
        ["Last service error", status.last_error ? label(status.last_error) : "None reported"]]);
      P.registerRuns("agent", assessments.assessments.map(item => item.run_id));
      renderLists();
      byId("agent-details").textContent = JSON.stringify({status: state, assessments: list}, null, 2);
      lastRead = new Date().toISOString();
      message.classList.remove("error");
      message.textContent = `Retrieved ${stamp(lastRead)}. Evidence age and revision/profile mismatches are shown separately per review.`;
    } catch (error) {
      if (!request.current()) return;
      request.controller.abort();
      byId("agent-state").replaceChildren(badge("unavailable"));
      message.classList.add("error");
      message.textContent = `Agent status unavailable. ${error.message}${lastRead ? ` Last display ${stamp(lastRead)}; values below are stale.` : ""} Collection and numerical monitoring are independent.`;
    } finally {
      request.finish();
      if (request.current()) byId("agent-refresh").disabled = false;
    }
  }
  byId("agent-close").addEventListener("click", () => close(true));
  byId("agent-refresh").addEventListener("click", refresh);
  document.addEventListener("watch:refresh", refresh);
  document.addEventListener("watch:invalidate-details", () => close());
  document.addEventListener("watch:scope", () => { close(); if (assessments) renderLists(); });
  P.openReview = (reviewId, source) => {
    showReview(reviewId, "historical", source);
    panel.scrollIntoView({block: "start"});
  };
  refresh();
})();
