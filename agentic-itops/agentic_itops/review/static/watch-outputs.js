"use strict";

(() => {
  const P = window.WatchPortal;
  if (!P.scope.valid || !P.scope.capabilities.outputs_read || !P.byId("outputs-panel")) return;
  const {el, byId, text, label, stamp} = P;
  const detail = byId("outputs-detail"), panel = byId("outputs-panel");
  const base = "/api/watch/outputs";
  let opener = null, initialSelection = true;

  async function read(operation, parameters, request) {
    const url = operation === "status" ? base : P.path(`${base}/${operation}`, parameters || {});
    const response = await P.read(url, request.signal);
    if (response.output_service_version !== "watch-output-views-v1" ||
        response.watch_id !== P.scope.watch_id || !response.data ||
        typeof response.data !== "object" || Array.isArray(response.data) ||
        response.data.watch_id !== P.scope.watch_id ||
        (operation === "status" && response.data.schema_version !== "watch-output-status-v1")) {
      throw new Error("Invalid scoped case response.");
    }
    return response;
  }

  function dismiss(focus = false) {
    P.cancel("outputs-assessments");
    P.cancel("outputs-detail");
    panel.hidden = true;
    detail.replaceChildren();
    if (focus) (opener?.isConnected ? opener : byId("outputs-refresh")).focus();
  }
  function start(title, source) {
    P.cancel("outputs-assessments");
    const request = P.begin("outputs-detail");
    opener = source || document.activeElement;
    panel.hidden = false;
    panel.focus();
    detail.replaceChildren();
    byId("outputs-panel-title").textContent = title;
    byId("outputs-detail-status").classList.remove("error");
    byId("outputs-detail-status").textContent = "Reading retained case evidence…";
    return request;
  }
  function detailError(request, error) {
    if (!request.current()) return;
    request.controller.abort();
    byId("outputs-detail-status").classList.add("error");
    byId("outputs-detail-status").textContent = `Case detail unavailable. ${error.message} No condition, delivery or closure is inferred.`;
  }
  function localCaseLink(caseId) {
    const url = new URL("/watch", location.origin);
    url.searchParams.set("watch_id", P.scope.watch_id);
    url.searchParams.set("case_id", caseId);
    const theme = new URLSearchParams(location.search || "").get("scoutTheme");
    if (theme !== null) url.searchParams.set("scoutTheme", theme);
    return `${url.pathname}${url.search}#outputs`;
  }
  function condition(value) {
    if (value === "no_current_concern") return "No current concern at evidence cutoff — not a health verdict";
    if (value === "recovery_observed") return "Observed recovery — not equipment repair or case closure";
    if (value === "active") return "Active numerical concern at evidence cutoff";
    return value === "unknown" ? "Unknown / insufficient numerical evidence" : "Numerical condition not reported";
  }
  function delivery(value) {
    if (value?.state === "preview_only" && value.sent === false) return "Preview only — not sent";
    return "Unknown / unexpected delivery state — no send confirmed";
  }
  function validateCase(value) {
    if (!value || !P.hash(value.case_id) || value.watch_id !== P.scope.watch_id ||
        value.revision_id !== value.latest_revision?.revision_id ||
        value.sequence !== value.latest_revision?.sequence ||
        value.projection?.source?.run_id !== value.run_id ||
        value.projection?.scope?.watch_id !== value.watch_id) {
      throw new Error("Invalid stable case binding.");
    }
    validateRevision(value.latest_revision, value.case_id);
    validateProjection(value.projection, value.case_id);
  }
  function currentStates(container, value) {
    const fields = el("dl", undefined, "grid compact");
    P.metrics(fields, [["Numerical condition (current view)", condition(value.current_condition)],
      ["AI assessment state", label(value.ai?.state)],
      ["Delivery state", delivery(value.delivery)],
      ["Human case state", value.human?.state ? label(value.human.state) : "Not reported — no closure inferred"],
      ["Current source freshness", label(value.freshness?.state)],
      ["Freshness evaluated at (UTC)", stamp(value.freshness?.viewed_at)]]);
    container.append(fields, el("p",
      `Latest observed numerical condition: ${condition(value.observed_condition)}. Receipt cutoff ${stamp(value.freshness?.reference_time)}.`,
      "context-line"));
    if (value.ai?.assessment?.category) container.append(el("p", `Retained AI category: ${label(value.ai.assessment.category)}. Retention is not current freshness.`));
    container.append(el("p", "Human workflow is read-only. Observed recovery never implies repair, notification delivery or automatic closure.", "footnote"));
  }
  function validateRevision(revision, caseId) {
    if (revision?.schema_version !== "watch-output-case-revision-v1" ||
        !P.hash(revision.revision_id) || !P.hash(revision.case_id) ||
        revision.case_id !== caseId) {
      throw new Error("Returned case revision does not match the selected case and analytical scope.");
    }
    validateProjection(revision.projection, caseId);
  }
  function validateProjection(projection, caseId) {
    if (projection?.case_id !== caseId || projection?.schema_version !== "watch-output-projection-v1" ||
        projection.scope?.watch_id !== P.scope.watch_id || projection.source?.watch_id !== P.scope.watch_id ||
        !P.hash(projection.source?.snapshot_id) || !P.hash(projection.source?.revision_id) ||
        projection.current_admission_authorized !== false || projection.historical_as_of_reference !== true) {
      throw new Error("Returned case evidence does not match the selected case and analytical scope.");
    }
  }
  function evidence(container, projection, latestReceipt = false) {
    const source = projection.source;
    P.revisionContext(container, source);
    container.append(el("p", `Historical evidence cutoff ${stamp(source.reference_time)}. This is not a current freshness check.`, "notice"));
    const links = el("div", undefined, "actions");
    if (P.openProfile) links.append(P.button(latestReceipt ? "Inspect latest observed numerical receipt" : "Inspect pinned numerical evidence", event => {
      P.openProfile(source.snapshot_id, source.revision_id, event.currentTarget);
      byId("analysis-panel").scrollIntoView({block: "start"});
    }));
    if (P.openReview && projection.assessment?.status === "validated" && P.hash(projection.assessment.review_id)) {
      links.append(P.button("Inspect linked AI assessment", event => P.openReview(projection.assessment.review_id, event.currentTarget)));
    }
    container.append(links, P.provenance(latestReceipt ? "Exact latest observed receipt identities" : "Exact source, profile & receipt identities", {
      scope: projection.scope, source, evidence_refs: projection.evidence_refs,
      assessment_review_id: projection.assessment?.review_id,
      assessment_sha256: projection.assessment?.assessment_sha256,
    }));
  }
  function revisionContent(container, revision) {
    const projection = revision.projection, observed = projection.observed, assessment = projection.assessment;
    const state = el("dl", undefined, "grid compact");
    P.metrics(state, [["Numerical condition (as of evidence)", condition(observed?.condition)],
      ["AI assessment (as of evidence)", assessment?.status === "validated"
        ? `Validated retained assessment · ${label(assessment.category)}` : "Not available for this material revision"],
      ["Delivery state", delivery(revision.delivery)],
      ["Human case state", "Managed separately — numerical recovery never closes a case"]]);
    container.append(state);
    if (observed?.has_active_concerns === true && observed.condition !== "active") {
      container.append(el("p", "Active numerical concerns are retained even though aggregate evidence is unknown.", "notice"));
    }
    const gaps = [...(observed?.reasons || []), ...(assessment?.gaps || [])];
    container.append(el("h4", "Evidence gaps & uncertainty"));
    const list = el("ul", undefined, "gap-list");
    gaps.forEach(value => list.append(el("li", label(value))));
    if (!gaps.length) list.append(el("li", "No explicit gaps returned; this does not establish equipment health or full coverage."));
    container.append(list);
    evidence(container, projection);
    const signals = P.table(["Signal", "Unit", "Deviation", "Trend"], "Signals supporting this material case revision");
    (observed?.signals || []).forEach(signal =>
      P.cells(signals.body, [label(signal.measurement), text(signal.unit), label(signal.deviation_condition), label(signal.trend_condition)]));
    if (!observed?.signals?.length) P.emptyRow(signals.body, 4, "No signal conditions returned.");
    container.append(signals.wrap, P.provenance("Exact material revision & episode evidence", revision));
  }
  function timeline(container, revisions, truncated) {
    container.append(el("h4", "Material case timeline"));
    if (!Array.isArray(revisions)) {
      container.append(el("p", "Material history was not returned. The current case view does not prove a complete history.", "notice"));
      return;
    }
    const list = el("ol", undefined, "timeline");
    revisions.forEach(revision => {
      const row = el("li"), panel = el("details");
      panel.append(el("summary", `Revision ${text(revision.sequence)} · ${condition(revision.projection.observed?.condition)} · ${stamp(revision.projection.source.reference_time)}`));
      panel.append(el("p", `Change: ${label(revision.changes?.kind)}. Superseding revisions retain the same stable case; earlier evidence is not erased.`));
      revisionContent(panel, revision);
      row.append(panel); list.append(row);
    });
    if (!revisions.length) list.append(el("li", "No material revisions returned. No case outcome is inferred."));
    const bounds = el("p", undefined, "bounds");
    bounds.textContent = `${revisions.length} material revisions returned (maximum 10). ${truncated === true ? "Bounded history — additional revisions omitted." : truncated === false ? "No history truncation reported." : "History completeness not reported."}`;
    container.append(bounds, list);
  }
  function assessmentTimeline(container, data, caseView) {
    const section = el("section"), heading = el("h4", "Historical AI assessment timeline");
    section.id = "outputs-assessments";
    heading.id = "outputs-assessments-heading";
    section.setAttribute("aria-labelledby", heading.id);
    const status = el("p", undefined, "context-line"), content = el("div");
    status.id = "outputs-assessments-status";
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    section.append(heading, el("p",
      "Historical as of each assessment's original evidence cutoff. A delayed assessment is not the current numerical receipt, a material case revision, or authority to send or act. Current AI state remains separate. Observed recovery is not equipment repair or case closure.", "notice"),
    status, content);
    container.append(section);
    let pagingButtons = [];

    function fail(error) {
      status.classList.add("error");
      status.textContent = `Historical assessments unavailable. ${error.message} ${content.children.length ? "Previously displayed assessment page retained." : "No empty or healthy result is inferred."} Numerical and material case history remain separate.`;
    }
    function validate(item) {
      const source = item?.source, assessment = item?.assessment;
      if (item?.schema_version !== "watch-output-assessment-contribution-v1" ||
          !P.hash(item.contribution_id) || !P.hash(item.review_id) ||
          item.case_id !== caseView.case_id || item.watch_id !== P.scope.watch_id ||
          item.run_id !== caseView.run_id || source?.run_id !== caseView.run_id ||
          source?.watch_id !== P.scope.watch_id ||
          !P.hash(source?.snapshot_id) || !P.hash(source?.revision_id) ||
          !Number.isInteger(source?.sequence) || source.sequence < 1 ||
          source.pack_id !== caseView.projection.source.pack_id ||
          source.pack_version !== caseView.projection.source.pack_version ||
          source.pack_sha256 !== caseView.projection.source.pack_sha256 ||
          !P.hash(source.evidence_sha256) ||
          !P.hash(item.assessment_artifact_sha256) || !P.hash(item.expected_context_sha256) ||
          assessment?.status !== "validated" || assessment.review_id !== item.review_id ||
          assessment.agent?.profile_sha256 !== caseView.projection.scope.profile_sha256 ||
          assessment.agent?.contract_sha256 !== caseView.projection.scope.agent_contract_sha256 ||
          item.timeline_role !== "historical_assessment" || item.historical_as_of_reference !== true ||
          item.current_admission_authorized !== false ||
          item.IsSynthetic !== true || item.OperationalUse !== "prohibited" || item.execution_allowed !== false) {
        throw new Error("Assessment contribution does not match the selected case, original source or safety binding.");
      }
    }
    function paint(value, after = null) {
      const fields = ["assessment_history", "assessment_next", "assessments_truncated"];
      if (fields.every(key => !Object.hasOwn(value, key))) {
        if (after) throw new Error("Historical paging fields were not returned.");
        content.replaceChildren();
        status.textContent = "Historical assessment history was not returned by this service. No available assessment or complete history is inferred.";
        return;
      }
      const items = value.assessment_history, next = value.assessment_next;
      if (!Array.isArray(items) || items.length > 4 ||
          !(next === null || P.hash(next)) || typeof value.assessments_truncated !== "boolean" ||
          value.assessments_truncated !== (next !== null) ||
          (next !== null && (!items.length || next === after || next !== items.at(-1).review_id)) ||
          new Set(items.map(item => item?.review_id)).size !== items.length ||
          new Set(items.map(item => item?.contribution_id)).size !== items.length) {
        throw new Error("Invalid bounded historical assessment page or cursor.");
      }
      items.forEach(validate);
      const page = el("div"), list = el("ol", undefined, "timeline");
      items.forEach(item => {
        const row = el("li"), card = el("article", undefined, "evidence-card historical-assessment");
        card.setAttribute("data-review-id", item.review_id);
        card.append(el("h5", `Historical assessment · ${label(item.assessment.category)}`),
          el("p", `Historical as of ${stamp(item.source.reference_time)} · Original numerical revision ${item.source.sequence}. Assessment available ${stamp(item.available_at)}.`, "context-line"));
        P.revisionContext(card, item.source);
        const gaps = el("ul", undefined, "gap-list");
        (item.assessment.gaps || []).forEach(gap => gaps.append(el("li", label(gap))));
        if (!item.assessment.gaps?.length) gaps.append(el("li", "No explicit assessment gaps returned; this does not establish equipment health."));
        card.append(el("h6", "Historical gaps & uncertainty"), gaps);
        const interpretations = el("ul");
        (item.assessment.interpretations || []).forEach(value => interpretations.append(el("li", label(value))));
        if (interpretations.children.length) card.append(el("h6", "Historical interpretation"), interpretations);
        (item.assessment.alternatives || []).forEach(value =>
          card.append(el("p", `${label(value.code)}: ${label(value.status)}`, "footnote")));
        const actions = el("div", undefined, "actions");
        if (P.openProfile) actions.append(P.button("Inspect original assessment evidence", event => {
          P.openProfile(item.source.snapshot_id, item.source.revision_id, event.currentTarget);
          byId("analysis-panel")?.scrollIntoView({block: "start"});
        }));
        if (P.openReview) actions.append(P.button("Inspect historical AI assessment", event =>
          P.openReview(item.review_id, event.currentTarget)));
        card.append(actions, P.provenance("Exact historical assessment contribution & original source", item));
        row.append(card); list.append(row);
      });
      if (!items.length) page.append(el("p", "No retained historical assessments returned on this page. This does not establish equipment health or change the current AI state.", "empty"));
      page.append(list, el("p", `${items.length} historical assessments returned (maximum 4 per page). ${next ? "Additional historical assessments omitted; read the next page manually." : "No additional assessment page reported."}`, "bounds"));
      const controls = el("div", undefined, "actions");
      pagingButtons = [];
      if (next) pagingButtons.push(P.button("Read older historical assessments", () => load(next)));
      if (after) pagingButtons.push(P.button("Read newest historical assessments", () => load(null)));
      controls.append(...pagingButtons); page.append(controls);
      content.replaceChildren(page);
      status.classList.remove("error");
      status.textContent = "Historical assessment page loaded. Original evidence bindings retained; current AI and numerical history unchanged.";
    }
    async function load(after) {
      const request = P.begin("outputs-assessments");
      pagingButtons.forEach(button => { button.disabled = true; });
      status.classList.remove("error");
      status.textContent = "Reading a bounded historical assessment page…";
      try {
        const parameters = {case_id: caseView.case_id, limit: "4"};
        if (after) parameters.assessment_after = after;
        const response = await read("read_case", parameters, request);
        if (!request.ready()) return;
        validateCase(response.data.case);
        if (response.data.case.case_id !== caseView.case_id || response.data.case.run_id !== caseView.run_id) {
          throw new Error("Historical assessment page does not match the selected case.");
        }
        paint(response.data, after);
        status.setAttribute("tabindex", "-1");
        status.focus();
      } catch (error) {
        if (request.current()) fail(error);
      } finally {
        request.finish();
        if (request.current()) pagingButtons.forEach(button => { button.disabled = false; });
      }
    }
    try { paint(data); }
    catch (error) { fail(error); }
  }
  async function showCase(caseId, source) {
    if (!P.hash(caseId)) return;
    const request = start("Stable case & material timeline", source);
    try {
      const response = await read("read_case", {case_id: caseId, limit: "10"}, request);
      if (!request.ready()) return;
      const value = response.data.case;
      validateCase(value);
      if (value.case_id !== caseId) throw new Error("Returned case does not match the selection.");
      if (Array.isArray(response.data.revisions)) {
        if (response.data.revisions.length > 10) throw new Error("Case timeline exceeds the requested bound.");
        if (new Set(response.data.revisions.map(item => item.revision_id)).size !== response.data.revisions.length) {
          throw new Error("Duplicate material revision identity in timeline.");
        }
        response.data.revisions.forEach(revision => validateRevision(revision, caseId));
      }
      detail.append(el("h4", `${text(value.entity_id)} · ${text(value.location_id)}`));
      currentStates(detail, value);
      detail.append(el("h4", "Latest observed receipt — separate from material history"),
        el("p", "A newer source snapshot may leave case meaning unchanged. The receipt below is the latest observed binding; the material revision below retains its original evidence.", "notice"));
      evidence(detail, value.projection, true);
      detail.append(el("h4", `Latest retained material revision · ${text(value.sequence)}`));
      revisionContent(detail, value.latest_revision);
      detail.append(P.button("Read notification previews", event => showPreviews(caseId, event.currentTarget)));
      timeline(detail, response.data.revisions, response.data.truncated);
      assessmentTimeline(detail, response.data, value);
      detail.append(P.provenance("Exact case view & current freshness", response));
      byId("outputs-detail-status").textContent = "Retained case loaded. Historical facts, current freshness and human workflow remain separate.";
    } catch (error) { detailError(request, error); }
    finally { request.finish(); }
  }
  async function showPreviews(caseId, source) {
    const request = start("Notification previews — not sent", source);
    try {
      const response = await read("notification_previews", {case_id: caseId, limit: "10"}, request);
      if (!request.ready()) return;
      const previews = response.data.previews;
      if (!Array.isArray(previews) || previews.length > 10) throw new Error("Invalid bounded preview list.");
      if (new Set(previews.map(item => item.preview_id)).size !== previews.length) throw new Error("Duplicate notification preview identity.");
      previews.forEach(preview => {
        if (preview.schema_version !== "watch-output-notification-preview-v1" || preview.case_id !== caseId ||
            preview.source?.watch_id !== P.scope.watch_id || !P.hash(preview.case_revision_id) ||
            !P.hash(preview.preview_id) || preview.delivery?.state !== "preview_only" ||
            preview.delivery.sent !== false || preview.current_admission_authorized !== false) {
          throw new Error("Preview binding or preview-only safety does not match the selected case.");
        }
      });
      detail.append(el("p", "Deterministic historical previews only — not sent. No Teams destination or provider delivery is demonstrated by this view. Historical replay does not authorize a current alert.", "notice"));
      previews.forEach(preview => {
        const card = el("article", undefined, "evidence-card");
        card.append(el("h4", text(preview.subject)), el("p", text(preview.body)), el("p", delivery(preview.delivery)),
          el("p", `Historical source cutoff ${stamp(preview.source.reference_time)}. This preview does not assert current freshness.`));
        const link = el("a", "Open exact stable case");
        link.href = localCaseLink(caseId);
        card.append(link, P.provenance("Exact preview, material revision & source evidence", preview));
        detail.append(card);
      });
      if (!previews.length) detail.append(el("p", "No retained notification previews returned. Routine normal observations stay quiet; this is not proof of equipment health.", "empty"));
      detail.append(el("p", `${previews.length} previews returned (maximum 10). ${response.data.next ? "Additional previews omitted." : response.data.next === null ? "No additional page reported." : "Preview completeness not reported."}`, "bounds"),
        P.button("Back to case timeline", event => showCase(caseId, event.currentTarget)));
      byId("outputs-detail-status").textContent = "Historical notification previews loaded. Nothing was sent, scheduled or acknowledged.";
    } catch (error) { detailError(request, error); }
    finally { request.finish(); }
  }
  function renderCases(listing) {
    const values = listing.cases;
    if (!Array.isArray(values) || values.length > 10) throw new Error("Invalid bounded case list.");
    const identities = new Set();
    values.forEach(value => {
      validateCase(value);
      if (identities.has(value.case_id)) throw new Error("Duplicate stable case identity in response.");
      identities.add(value.case_id);
    });
    P.registerRuns("outputs", values.map(value => value.run_id));
    const selected = values.filter(P.matches), container = byId("outputs-cases");
    container.replaceChildren();
    selected.forEach(value => {
      const card = el("article", undefined, "output-case evidence-card");
      card.setAttribute("data-case-id", value.case_id);
      card.append(el("h3", `${text(value.entity_id)} · ${text(value.location_id)}`),
        el("p", `${P.runName(value.run_id)} · Case ${value.case_id.slice(0, 8)} · Revision ${text(value.sequence)}`));
      currentStates(card, value);
      const actions = el("div", undefined, "actions");
      const link = el("a", "Link to this stable case");
      link.href = localCaseLink(value.case_id);
      actions.append(P.button("Read case timeline", event => showCase(value.case_id, event.currentTarget)), link);
      if (P.scope.capabilities.reactive_read) {
        const investigations = el("a", "Read reactive investigations");
        investigations.href = localCaseLink(value.case_id).replace("#outputs", "#reactive");
        actions.append(investigations);
      }
      card.append(actions); container.append(card);
    });
    if (!selected.length) container.append(el("p", "No retained cases in this returned scope. Routine normal observations stay quiet. No case is not a healthy verdict, and unavailable or stale sources are not normal.", "empty"));
    byId("outputs-bounds").textContent = `${selected.length} cases in selected run scope · ${values.length} returned (maximum 10). ${listing.next ? "Bounded view — more cases omitted." : listing.next === null ? "No additional page reported." : "Case completeness not reported."} Stable case identities are replaced on refresh, not appended.`;
  }
  async function refresh() {
    dismiss();
    const request = P.begin("outputs"), message = byId("outputs-request-status");
    message.classList.remove("error");
    message.textContent = "Reading retained case status and cases…";
    byId("outputs-refresh").disabled = true;
    byId("outputs-summary").replaceChildren();
    byId("outputs-cases").replaceChildren();
    byId("outputs-bounds").textContent = "";
    byId("outputs-provenance").textContent = "";
    try {
      const results = await Promise.allSettled([
        read("status", {}, request), read("cases", {limit: "10"}, request),
      ]);
      if (!request.ready()) return;
      const errors = [];
      if (results[0].status === "fulfilled") {
        const status = results[0].value.data;
        P.metrics(byId("outputs-summary"), [["Case projector", label(status.status)],
          ["Projector enabled", status.enabled === true ? "Yes" : status.enabled === false ? "No" : "Not reported"],
          ["Last projector check (UTC)", stamp(status.state?.last_check)],
          ["Last successful projection (UTC)", stamp(status.state?.last_success)],
          ["Retained material revisions", text(status.state?.revision_count)],
          ["Projector error", status.state?.last_error ? label(status.state.last_error) : "None reported"],
          ["Delivery mode", status.delivery === "preview_only" ? "Preview only — not sent" : "Unknown / unexpected — no delivery confirmed"]]);
      } else errors.push(`Projector status unavailable: ${results[0].reason.message}`);
      if (results[1].status === "fulfilled") {
        try { renderCases(results[1].value.data); }
        catch (error) { errors.push(error.message); }
      } else errors.push(`Cases unavailable: ${results[1].reason.message}`);
      byId("outputs-provenance").textContent = JSON.stringify(results.filter(item => item.status === "fulfilled").map(item => item.value), null, 2);
      message.classList.toggle("error", errors.length > 0);
      message.textContent = errors.length
        ? `Partial or unavailable case view. ${errors.join(" ")} Missing data does not establish normality, closure or delivery.`
        : "Retained case view refreshed. No model, notification send or human-state action was started.";
      if (initialSelection) {
        initialSelection = false;
        const query = new URLSearchParams(location.search || "");
        if (query.has("case_id")) {
          if (query.getAll("case_id").length !== 1 || !P.hash(query.get("case_id"))) {
            message.classList.add("error");
            message.textContent += " Invalid case deep link; no detail request was started.";
          } else showCase(query.get("case_id"), byId("outputs-refresh"));
        }
      }
    } catch (error) {
      if (!request.current()) return;
      message.classList.add("error");
      message.textContent = `Case view unavailable. ${error.message} No equipment-health or delivery claim is inferred.`;
    } finally {
      request.finish();
      if (request.current()) byId("outputs-refresh").disabled = false;
    }
  }
  byId("outputs-refresh").addEventListener("click", refresh);
  byId("outputs-dismiss").addEventListener("click", () => dismiss(true));
  document.addEventListener("watch:refresh", refresh);
  document.addEventListener("watch:scope", refresh);
  document.addEventListener("watch:invalidate-details", () => dismiss());
  refresh();
})();
