"use strict";

(() => {
  const P = window.WatchPortal;
  if (!P.scope.valid || !P.scope.capabilities.reactive_read || !P.byId("reactive-panel")) return;
  const {el, byId, label, stamp} = P;
  const base = "/api/watch/reactive", panel = byId("reactive-panel");
  const states = new Set(["claimed", "running", "completed", "incomplete", "failed", "uncertain", "blocked"]);
  let opener = null, selectedCase = null;

  async function sha256(text) {
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
    return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
  }
  async function read(operation, parameters, request) {
    const body = Object.fromEntries(Object.entries(parameters).sort(([left], [right]) => left.localeCompare(right))
      .map(([key, value]) => [key, key === "limit" ? Number(value) : value]));
    const requestHash = await sha256(JSON.stringify(body));
    const response = await P.read(P.path(`${base}/${operation}`, parameters), request.signal);
    const data = response.data;
    if (response.reactive_service_version !== "watch-reactive-views-v1" ||
        response.operation !== operation || response.request_sha256 !== requestHash ||
        response.watch_id !== P.scope.watch_id || !data || typeof data !== "object" || Array.isArray(data) ||
        data.watch_id !== P.scope.watch_id || data.IsSynthetic !== true ||
        data.OperationalUse !== "prohibited" || data.execution_allowed !== false ||
        response.worker_build?.version !== "running-build-v1" ||
        response.worker_build?.state !== "verified" || response.worker_build?.service !== "worker" ||
        !P.hash(response.worker_build?.content_sha256) ||
        response.gateway_build?.version !== "running-build-v1" ||
        response.gateway_build?.state !== "verified" || response.gateway_build?.service !== "review" ||
        !P.hash(response.gateway_build?.content_sha256)) {
      throw new Error("Invalid scoped reactive investigation response.");
    }
    return data;
  }
  function paging(data, name, key, after) {
    if (!Array.isArray(data[name]) || data[name].length > 20 ||
        !(data.next === null || P.hash(data.next)) ||
        typeof data.truncated !== "boolean" || data.truncated !== (data.next !== null) ||
        data[name].some(item => !P.hash(item?.[key])) ||
        new Set(data[name].map(item => item[key])).size !== data[name].length ||
        (data.next !== null && (!data[name].length || data.next === after || data.next !== data[name].at(-1)[key]))) {
      throw new Error("Invalid bounded reactive page or cursor.");
    }
  }
  function caseLink(caseId, section = "outputs") {
    const url = new URL("/watch", location.origin);
    url.searchParams.set("watch_id", P.scope.watch_id);
    url.searchParams.set("case_id", caseId);
    const theme = new URLSearchParams(location.search || "").get("scoutTheme");
    if (theme !== null) url.searchParams.set("scoutTheme", theme);
    return `${url.pathname}${url.search}#${section}`;
  }
  function failure(node, error) {
    node.classList.add("error");
    node.textContent = "Reactive reads unavailable";
    byId(node.id.replace("-status", "-error")).textContent =
      `${error.message} No empty backlog, equipment health, approval or closure is inferred.`;
  }
  function dismiss(focus = false) {
    P.cancel("reactive-detail");
    panel.hidden = true;
    byId("reactive-detail").replaceChildren();
    if (focus) (opener?.isConnected ? opener : byId("reactive-refresh")).focus();
  }
  function safe(value) {
    return value?.IsSynthetic === true && value?.OperationalUse === "prohibited" && value?.execution_allowed === false;
  }
  function validateInvestigation(item) {
    if (!item || item.watch_id !== P.scope.watch_id || !safe(item) ||
        ["investigation_id", "case_id", "case_revision_id", "meaning_sha256", "snapshot_id", "revision_id", "evidence_sha256",
          "candidate_sha256", "authority_sha256", "policy_identity", "activation_id", "build_sha256"].some(key => !P.hash(item[key])) ||
        !states.has(item.state) || !Number.isFinite(Date.parse(item.created_at)) ||
        !Number.isInteger(item.stage_count) || item.stage_count < 0 || item.stage_count > 512 ||
        typeof item.invocation_intent !== "boolean") {
      throw new Error("Invalid scoped investigation or original evidence binding.");
    }
    if (item.freshness) {
      const freshness = item.freshness, viewed = Date.parse(freshness.viewed_at);
      if (!["fresh", "stale", "unknown"].includes(freshness.state) || !Number.isFinite(viewed)) {
        throw new Error("Invalid investigation evidence freshness.");
      }
      const ages = [freshness.reference_time, freshness.latest_observed_at].map(value => (viewed - Date.parse(value)) / 1000);
      const threshold = freshness.freshness_seconds;
      const expected = !Number.isInteger(threshold) || threshold < 1 || threshold > 600 ||
        ages.some(age => !Number.isFinite(age) || age < 0) ? "unknown" :
        ages.some(age => age > threshold) ? "stale" : "fresh";
      if (freshness.state !== expected) throw new Error("Pinned evidence freshness does not match its original timestamps.");
    }
  }
  function stateLabel(state) {
    if (state === "claimed") return "Queued — claimed for bounded investigation";
    return state === "completed" ? "Completed — retained output, not approved or accepted" : label(state);
  }
  function context(item) {
    const content = el("div"), fields = el("dl", undefined, "grid compact");
    P.metrics(fields, [["Investigation progress", stateLabel(item.state)],
      ["Original evidence freshness", item.freshness ? label(item.freshness.state) : "Unknown — no current freshness claim"],
      ["Freshness evaluated at (UTC)", stamp(item.freshness?.viewed_at)],
      ["Original evidence cutoff (UTC)", stamp(item.freshness?.reference_time)],
      ["Original latest observation (UTC)", stamp(item.freshness?.latest_observed_at)],
      ["Created (UTC)", stamp(item.created_at)], ["Retained stage parts", item.stage_count],
      ["Human workflow", "Separate — no acceptance or closure"]]);
    const link = el("a", "Read linked stable case");
    link.href = caseLink(item.case_id);
    content.append(fields, link, P.provenance("Original case, snapshot and revision", {
      watch_id: item.watch_id, case_id: item.case_id, case_revision_id: item.case_revision_id,
      investigation_id: item.investigation_id, snapshot_id: item.snapshot_id, revision_id: item.revision_id,
      evidence_sha256: item.evidence_sha256, candidate_sha256: item.candidate_sha256,
    }));
    return content;
  }
  function findings(container, output) {
    if (!output || typeof output !== "object" || Array.isArray(output)) return;
    if (Array.isArray(output.hypotheses)) {
      container.append(el("h4", "Likely-cause findings — hypotheses, not established causation"));
      output.hypotheses.forEach(item => {
        container.append(el("p", typeof item === "object" ? item.hypothesis : item),
          el("p", `Reported confidence: ${label(item?.confidence)}`, "footnote"));
      });
    }
    if (output.plan || output.proposed_action || output.recommendations || output.actions) {
      container.append(el("h4", "Recommendations — not approved or executable"),
        P.provenance("Retained recommendation content", output.plan || output.recommendations || output.actions || output.proposed_action));
    }
    if (output.summary || output.reasoning) container.append(el("p", output.summary || output.reasoning));
    if (Array.isArray(output.evidence_gaps) && output.evidence_gaps.length) {
      container.append(el("h4", "Evidence gaps"));
      const list = el("ul");
      output.evidence_gaps.forEach(gap => list.append(el("li", gap)));
      container.append(list);
    }
    container.append(P.provenance("Retained stage output and citations", output));
  }
  async function stages(content, rows) {
    let previous = 0;
    for (const row of rows) {
      if (!safe(row) || !Number.isInteger(row.sequence) || row.sequence <= previous ||
          !P.hash(row.event_sha256) || typeof row.kind !== "string" || !row.kind ||
          !(row.agent === null || typeof row.agent === "string") ||
          !Number.isInteger(row.part) || !Number.isInteger(row.parts) || row.part < 1 ||
          row.parts < row.part || row.parts > 96 || typeof row.content_json_chunk !== "string" ||
          row.content_json_chunk.length > 24000 || !Number.isFinite(Date.parse(row.created_at))) {
        throw new Error("Invalid retained stage part or sequence.");
      }
      previous = row.sequence;
    }
    for (let index = 0; index < rows.length;) {
      const first = rows[index], group = [first];
      while (index + group.length < rows.length && group.length < first.parts &&
             rows[index + group.length].event_sha256 === first.event_sha256 &&
             rows[index + group.length].kind === first.kind &&
             rows[index + group.length].part === first.part + group.length) {
        if (rows[index + group.length].agent !== first.agent || rows[index + group.length].parts !== first.parts) {
          throw new Error("Retained stage part metadata differs.");
        }
        group.push(rows[index + group.length]);
      }
      const card = el("article", undefined, "evidence-card");
      card.append(el("h4", `${label(first.kind)} · ${first.agent || "Workflow"} · sequence ${first.sequence}`),
        el("p", `${stamp(first.created_at)} · Part ${first.part}${group.length > 1 ? `–${group.at(-1).part}` : ""} of ${first.parts}`, "bounds"));
      const chunk = group.map(row => row.content_json_chunk).join("");
      if (first.part === 1 && group.length === first.parts) {
        if (await sha256(chunk) !== first.event_sha256) throw new Error(`Retained stage content hash differs at sequence ${first.sequence}.`);
        const event = JSON.parse(chunk);
        if (!event || typeof event !== "object" || Array.isArray(event) ||
            (event.agent ?? null) !== first.agent) throw new Error("Invalid retained stage content binding.");
        if (first.kind === "stage_validated") findings(card, event.output);
        card.append(P.provenance("Retained stage event", event));
      } else {
        card.append(el("p", "Partial stage content on this bounded page. No complete finding or recommendation is inferred. Read adjacent pages manually.", "notice"),
          P.provenance("Retained partial content (plain text)", chunk));
      }
      content.append(card);
      index += group.length;
    }
  }
  async function investigation(investigationId, caseId, source, after = null) {
    const request = P.begin("reactive-detail"), status = byId("reactive-detail-status");
    opener = source || opener;
    panel.hidden = false;
    panel.focus();
    status.classList.remove("error");
    status.textContent = "Reading bounded investigation stages...";
    byId("reactive-detail-error").textContent = "";
    try {
      const parameters = {investigation_id: investigationId, limit: "20"};
      if (after) parameters.after = after;
      const data = await read("read_investigation", parameters, request);
      if (!request.ready()) return;
      paging(data, "stages", "stage_id", after);
      validateInvestigation(data.investigation);
      if (data.investigation.investigation_id !== investigationId || data.investigation.case_id !== caseId) {
        throw new Error("Investigation identity differs from the selected case.");
      }
      if (data.stages.some(stage => stage.sequence > data.investigation.stage_count)) {
        throw new Error("Stage sequence exceeds the retained investigation boundary.");
      }
      const content = context(data.investigation);
      content.append(el("h3", "Retained stages — partial progress is not a completed investigation"));
      await stages(content, data.stages);
      if (!request.ready()) return;
      if (!data.stages.length) content.append(el("p", "No retained stage parts returned on this page. No successful or healthy outcome is inferred.", "empty"));
      content.append(el("p", `${data.stages.length} stage parts returned in sequence order. ${data.next ? "Additional parts require a manual page read." : "No further page reported."} Refresh to read newly retained progress.`, "bounds"));
      if (data.next) content.append(P.button("Read next stage page", () => investigation(investigationId, caseId, opener, data.next)));
      if (after) content.append(P.button("Read first stage page", () => investigation(investigationId, caseId, opener)));
      byId("reactive-detail").replaceChildren(content);
      status.textContent = "Reactive investigation page loaded.";
    } catch (error) {
      if (request.current()) failure(status, error);
    } finally {
      request.finish();
    }
  }
  async function refresh(after = null) {
    const request = P.begin("reactive-list"), status = byId("reactive-request-status"), button = byId("reactive-refresh");
    button.disabled = true;
    status.classList.remove("error");
    status.textContent = "Reading reactive status and investigations...";
    byId("reactive-request-error").textContent = "";
    try {
      const query = new URLSearchParams(location.search || "");
      if (query.getAll("case_id").length > 1 || (query.has("case_id") && !P.hash(query.get("case_id")))) {
        throw new Error("Invalid or ambiguous stable case selector.");
      }
      selectedCase = query.get("case_id");
      const parameters = {limit: "20"};
      if (selectedCase) parameters.case_id = selectedCase;
      if (after) parameters.after = after;
      const [health, data] = await Promise.all([read("status", {}, request), read("investigations", parameters, request)]);
      if (!request.ready()) return;
      paging(data, "investigations", "investigation_id", after);
      data.investigations.forEach(validateInvestigation);
      if (selectedCase && data.investigations.some(item => item.case_id !== selectedCase)) {
        throw new Error("Investigation list does not match the selected stable case.");
      }
      if (!["enabled", "disabled", "disabled_unqueried"].includes(health.status) ||
          ["enabled", "execution_enabled", "persisted_state_loaded", "current_admission_authorized",
            "current_execution_authorized"].some(key => typeof health[key] !== "boolean")) {
        throw new Error("Invalid reactive gate status.");
      }
      const content = el("div");
      if (selectedCase) content.append(el("p", `Stable case filter: ${selectedCase}`, "bounds"));
      data.investigations.forEach(item => {
        const card = el("article", undefined, "evidence-card");
        const link = el("a", "Stable case investigation link");
        link.href = caseLink(item.case_id, "reactive");
        card.append(el("h3", `Investigation ${item.investigation_id.slice(0, 8)}`), context(item),
          P.button("Read investigation stages", event => investigation(item.investigation_id, item.case_id, event.currentTarget)), link);
        content.append(card);
      });
      if (!data.investigations.length) content.append(el("p",
        "No investigations returned on this page. A disabled or unqueried service does not prove there is no retained backlog.", "empty"));
      content.append(el("p", `${data.investigations.length} investigations returned in ID order, not chronological order. ${data.next ? "Additional investigations require a manual page read." : "No further page reported."}`, "bounds"));
      if (data.next) content.append(P.button("Read next investigation page", () => refresh(data.next)));
      if (after) content.append(P.button("Read first investigation page", () => refresh()));
      P.metrics(byId("reactive-summary"), [["Service status", label(health.status)],
        ["Admission configured", health.enabled ? "Enabled" : "Disabled"],
        ["Paid execution configured", health.execution_enabled ? "Enabled" : "Disabled"],
        ["Persisted state read", health.persisted_state_loaded ? "Loaded" : "Not queried — backlog unknown"],
        ["Current admission authority", health.current_admission_authorized ? "Active" : "Inactive"],
        ["Current execution authority", health.current_execution_authorized ? "Active" : "Inactive"],
        ["Human workflow", "Read-only — no approval, acceptance or closure"]]);
      byId("reactive-provenance").textContent = JSON.stringify(health, null, 2);
      byId("reactive-investigations").replaceChildren(content);
      status.textContent = "Reactive investigation page loaded.";
    } catch (error) {
      if (request.current()) failure(status, error);
    } finally {
      request.finish();
      if (request.current()) button.disabled = false;
    }
  }
  byId("reactive-refresh").addEventListener("click", () => refresh());
  byId("reactive-dismiss").addEventListener("click", () => dismiss(true));
  panel.addEventListener("keydown", event => {
    if (event.key === "Escape") { event.preventDefault(); dismiss(true); }
  });
  document.addEventListener("watch:refresh", () => refresh());
  document.addEventListener("watch:invalidate-details", () => dismiss());
  refresh();
})();
