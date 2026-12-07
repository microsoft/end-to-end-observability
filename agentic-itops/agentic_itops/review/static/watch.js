"use strict";

(() => {
  const text = value => value === null || value === undefined ? "Not reported" :
    typeof value === "object" ? JSON.stringify(value) : String(value);
  const labels = {
    normal: "Within selected reference", observed_recovery: "Observed recovery — not repair",
    recovery_observed: "Observed recovery — not repair", insufficient_evidence: "Insufficient evidence",
    complete_as_queried: "Complete as queried", supported_change: "Supported change",
    no_material_change: "No material change in assessed scope", profile_mismatch: "Profile mismatch",
    unsupported_exact_signal_unit_asset_or_profile: "Signal, unit, asset or profile is outside the approved pack",
    coverage_unavailable: "Full expected-asset coverage unavailable",
    causation_not_established: "Physical causation not established",
    no_engineering_limit_assessed: "No engineering or safety limit assessed",
    observed_return_to_reference_not_equipment_repair: "Observed return to reference, not equipment repair",
    current_evidence_cannot_support_an_assessment: "Current evidence cannot support an assessment",
  };
  function label(value) {
    if (value === null || value === undefined || value === "") return "Not reported";
    const raw = text(value);
    return Object.hasOwn(labels, raw) ? labels[raw] : raw.replaceAll("_", " ").replace(/^./, c => c.toUpperCase());
  }
  function el(tag, value, className) {
    const node = document.createElement(tag);
    if (value !== undefined) node.textContent = text(value);
    if (className) node.className = className;
    return node;
  }
  const byId = id => document.getElementById(id);
  function stamp(value) {
    if (!value) return "Not reported";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "Invalid timestamp" : date.toISOString().replace("T", " ").replace("Z", " UTC");
  }
  function age(value, now) {
    const seconds = (Date.parse(now) - Date.parse(value)) / 1000;
    if (!Number.isFinite(seconds)) return "Unknown";
    if (seconds < 0) return "Ahead of server clock";
    if (seconds < 60) return `${Math.floor(seconds)} s`;
    if (seconds < 3600) return `${Math.floor(seconds / 60)} min`;
    return `${Math.floor(seconds / 3600)} h ${Math.floor(seconds % 3600 / 60)} min`;
  }
  const runName = id => id ? `Run · ${String(id).slice(0, 8)}` : "Run not reported";
  const hash = value => typeof value === "string" && /^[a-f0-9]{64}$/.test(value);
  function badge(value) {
    const danger = ["failed", "error", "active"].includes(value);
    const caution = ["uncertain", "outdated", "profile_mismatch", "insufficient_evidence", "uncovered", "paused"].includes(value);
    return el("span", label(value), `badge${danger ? " danger" : caution ? " caution" : ""}`);
  }
  function metrics(container, values) {
    container.replaceChildren();
    for (const [name, value] of values) {
      const pair = el("div");
      pair.append(el("dt", name), el("dd", value));
      container.append(pair);
    }
  }
  function button(name, action, className = "quiet") {
    const node = el("button", name, className);
    node.type = "button";
    node.addEventListener("click", action);
    return node;
  }
  function table(headers, caption) {
    const wrap = el("div", undefined, "scroll");
    wrap.tabIndex = 0;
    wrap.setAttribute("role", "region");
    wrap.setAttribute("aria-label", caption);
    const node = el("table");
    node.append(el("caption", caption));
    const head = el("thead"), row = el("tr"), body = el("tbody");
    headers.forEach(name => { const th = el("th", name); th.scope = "col"; row.append(th); });
    head.append(row); node.append(head, body); wrap.append(node);
    return {wrap, body};
  }
  function cells(parent, values) {
    const row = el("tr");
    values.forEach(value => { const td = el("td"); td.append(value instanceof Node ? value : el("span", value)); row.append(td); });
    parent.append(row);
    return row;
  }
  function emptyRow(parent, count, message) {
    const row = el("tr"), td = el("td", message, "empty");
    td.colSpan = count; row.append(td); parent.append(row);
  }
  function provenance(title, value) {
    const panel = el("details", undefined, "provenance");
    panel.append(el("summary", title), el("pre", JSON.stringify(value, null, 2)));
    return panel;
  }
  function bounds(container, truncated, count, noun) {
    container.textContent = `${count} ${noun} returned. ${truncated ? "Bounded view — additional records omitted." : "No truncation reported for this response."} This is not full expected-asset coverage.`;
    container.classList.toggle("caution", Boolean(truncated));
  }

  const cache = new Map();
  const channels = new Map();
  const defaultWatchId = "midstream-observations-v1";
  const knownWatchIds = new Set([defaultWatchId, "midstream-compressor-v1"]);
  const capabilityNames = ["analysis_read", "agent_read", "recipe_read"];
  let leaving = false;
  function scopeSelection() {
    try {
      const bootstrap = JSON.parse(byId("watch-scope-bootstrap")?.textContent || "{}");
      const query = new URLSearchParams(location.search || "");
      if (query.getAll("watch_id").length > 1) throw new Error("Ambiguous analytical scope.");
      const requested = query.has("watch_id") ? query.get("watch_id") : defaultWatchId;
      const selected = bootstrap.selected_watch_id || requested;
      if (!knownWatchIds.has(selected) || selected !== requested) throw new Error("Unknown or inconsistent analytical scope.");
      const catalog = bootstrap.catalog;
      let entry;
      if (catalog != null) {
        if (catalog.schema_version !== "watch-scope-catalog-v1" || catalog.default_watch_id !== defaultWatchId ||
            !Array.isArray(catalog.scopes) || !catalog.scopes.length || catalog.scopes.length > 2 ||
            new Set(catalog.scopes.map(item => item.watch_id)).size !== catalog.scopes.length ||
            catalog.scopes.some(item => !knownWatchIds.has(item.watch_id) || typeof item.label !== "string" ||
              capabilityNames.some(name => typeof item.capabilities?.[name] !== "boolean"))) {
          throw new Error("Invalid analytical scope catalog.");
        }
        entry = catalog.scopes.find(item => item.watch_id === selected);
        if (!entry) throw new Error("Analytical scope is not in the approved catalog.");
      } else {
        if (selected !== defaultWatchId) throw new Error("Nondefault analytical scope requires an approved catalog.");
        entry = {watch_id: defaultWatchId, label: "Pump", capabilities: {
          analysis_read: true, agent_read: true, recipe_read: true,
        }};
      }
      const capabilities = Object.fromEntries(capabilityNames.map(name => [name,
        entry.capabilities[name] && bootstrap.capabilities?.[name] !== false &&
        (name !== "recipe_read" || selected === defaultWatchId)]));
      capabilities.outputs_read = bootstrap.capabilities?.outputs_read === true &&
        entry.capabilities.outputs_read !== false;
      capabilities.notifications_read = bootstrap.capabilities?.notifications_read === true &&
        entry.capabilities.notifications_read === true;
      capabilities.reactive_read = bootstrap.capabilities?.reactive_read === true &&
        entry.capabilities.reactive_read === true;
      return {valid: true, watch_id: selected, label: entry.label, capabilities,
        catalog: catalog?.scopes || [entry]};
    } catch (error) {
      return {valid: false, watch_id: null, capabilities: {}, catalog: [], error: error.message};
    }
  }
  const scope = scopeSelection();
  const scopeMessage = byId("watch-scope-status");
  if (scopeMessage) scopeMessage.textContent = scope.valid
    ? `${scope.label} analytical scope. Selection does not enable scheduling or change the shared collector.`
    : `Analytical scope unavailable. ${scope.error} No analytical, recipe or case reads are allowed.`;
  function scopedPath(path) {
    if (leaving) throw new Error("Changing analytical scope.");
    const url = new URL(path, location.origin);
    const layer = /^\/api\/watch\/(analysis|agent|recipes|outputs|notifications|reactive)(?:\/|$)/.exec(url.pathname)?.[1];
    if (!layer) return path;
    const capability = layer === "recipes" ? "recipe_read" : `${layer}_read`;
    if (!scope.valid || !scope.capabilities[capability]) throw new Error("Read is not available for this analytical scope.");
    if (url.searchParams.getAll("watch_id").length > 1 ||
        (url.searchParams.has("watch_id") && url.searchParams.get("watch_id") !== scope.watch_id)) {
      throw new Error("Requested analytical scope does not match this page.");
    }
    if (scope.watch_id !== defaultWatchId) url.searchParams.set("watch_id", scope.watch_id);
    return `${url.pathname}${url.search}`;
  }
  function cancel(name) {
    const old = channels.get(name);
    if (old) { old.controller.abort(); clearTimeout(old.timeout); channels.delete(name); }
  }
  function begin(name) {
    cancel(name);
    const controller = new AbortController();
    const token = {controller, signal: controller.signal};
    token.timeout = setTimeout(() => controller.abort(), 65000);
    token.current = () => !leaving && channels.get(name) === token;
    token.active = () => token.current() && !controller.signal.aborted;
    token.ready = () => {
      if (!token.current()) return false;
      if (controller.signal.aborted) throw new Error("Read timed out. Refresh to retry.");
      return true;
    };
    token.finish = () => clearTimeout(token.timeout);
    channels.set(name, token);
    return token;
  }
  async function read(path, signal, immutable = false) {
    path = scopedPath(path);
    if (signal.aborted) throw new DOMException("Cancelled", "AbortError");
    if (immutable && cache.has(path)) return cache.get(path);
    const response = await fetch(path, {
      credentials: "same-origin", cache: "no-store", redirect: "error", signal,
    });
    if (!response.ok) throw new Error(`Read failed (HTTP ${response.status}).`);
    const value = await response.json();
    if (!value || typeof value !== "object" || value.IsSynthetic !== true ||
        value.execution_allowed !== false || value.OperationalUse !== "prohibited") {
      throw new Error("Invalid read-only synthetic response.");
    }
    if (/^\/api\/watch\/(analysis|agent|recipes|outputs|notifications|reactive)(?:\/|\?|$)/.test(path) &&
        (value.watch_id !== undefined || scope.watch_id !== defaultWatchId) &&
        value.watch_id !== scope.watch_id) {
      throw new Error("Returned evidence does not match the selected analytical scope.");
    }
    if (path.startsWith("/api/watch/analysis") &&
        (value.analysis_service_version !== "watch-analytics-tools-v1" || !value.data || Array.isArray(value.data))) {
      throw new Error("Invalid numerical response.");
    }
    if (path.startsWith("/api/watch/agent") &&
        (value.agent_service_version !== "watch-agent-views-v1" || !value.data || Array.isArray(value.data))) {
      throw new Error("Invalid agent response.");
    }
    if (immutable && !signal.aborted) {
      const query = new URL(path, location.origin).searchParams;
      if (value.data?.snapshot_id !== query.get("snapshot_id") || value.data?.revision_id !== query.get("revision_id")) {
        throw new Error("Evidence does not match the selected snapshot and revision.");
      }
      if (cache.size >= 24) cache.delete(cache.keys().next().value);
      cache.set(path, value);
    }
    return value;
  }
  const path = (base, params) => `${base}?${new URLSearchParams(params)}`;
  const runSources = new Map();
  const filter = byId("run-filter");
  function registerRuns(source, runs) {
    runSources.set(source, runs.filter(Boolean));
    const selected = filter.value;
    const ids = [...new Set([...runSources.values()].flat())].sort();
    filter.replaceChildren(el("option", "All retained runs"));
    filter.firstChild.value = "";
    if (selected && !ids.includes(selected)) ids.push(selected);
    ids.forEach(id => { const option = el("option", runName(id)); option.value = id; option.title = id; filter.append(option); });
    filter.value = selected;
  }
  const matches = run => !filter.value || run.run_id === filter.value;
  filter.addEventListener("change", () => document.dispatchEvent(new Event("watch:scope")));
  byId("refresh-all").addEventListener("click", () => document.dispatchEvent(new Event("watch:refresh")));
  byId("watch-scope")?.addEventListener("change", event => {
    const selected = event.currentTarget.value;
    if (!scope.valid || !scope.catalog.some(item => item.watch_id === selected)) {
      if (scopeMessage) scopeMessage.textContent = "Unknown analytical scope. No navigation or reads were started.";
      return;
    }
    if (selected === scope.watch_id) return;
    const next = new URL("/watch", location.origin);
    const theme = new URLSearchParams(location.search || "").get("scoutTheme");
    if (theme !== null) next.searchParams.set("scoutTheme", theme);
    if (selected !== defaultWatchId) next.searchParams.set("watch_id", selected);
    leaving = true;
    [...channels.keys()].forEach(cancel);
    cache.clear();
    document.dispatchEvent(new Event("watch:invalidate-details"));
    for (const id of ["analysis-state", "analysis-summary", "analysis-findings", "analysis-runs", "analysis-details",
      "analysis-bounds", "analysis-request-status", "agent-state", "agent-summary", "agent-assessments", "agent-details",
      "agent-bounds", "agent-request-status", "recipe-summary", "recipe-plans", "recipe-provenance",
      "recipe-bounds", "recipe-request-status", "outputs-summary", "outputs-cases", "outputs-provenance",
      "outputs-bounds", "outputs-request-status", "notifications-summary", "notifications-outbox",
      "notifications-detail", "notifications-request-status", "notifications-provenance",
      "reactive-summary", "reactive-investigations", "reactive-detail",
      "reactive-request-status", "reactive-request-error", "reactive-detail-error", "reactive-provenance"]) {
      byId(id)?.replaceChildren();
    }
    event.currentTarget.disabled = true;
    if (scopeMessage) scopeMessage.textContent = "Changing analytical scope. Previous analytical results have been cleared.";
    location.assign(next.href);
  });
  window.addEventListener("pageshow", event => {
    if (event.persisted) { location.reload(); return; }
    // History navigation can restore a departing document's dropdown value after pageshow.
    setTimeout(() => {
      if (!leaving && scope.valid && byId("watch-scope")) byId("watch-scope").value = scope.watch_id;
    }, 0);
  });

  function signalName(identity) {
    return identity ? `${label(identity.measurement)}${identity.unit ? ` (${identity.unit})` : ""} · ${text(identity.entity_id)}` : "Signal identity not reported";
  }
  function coverage(container, profiles) {
    const covered = profiles.filter(p => p.coverage === "covered").length;
    const uncovered = profiles.filter(p => p.coverage === "uncovered").length;
    const unknown = profiles.length - covered - uncovered;
    const summary = el("p", `${covered} covered · ${uncovered} uncovered${unknown ? ` · ${unknown} other / unknown` : ""} · ${profiles.length} returned signals`, "coverage-summary");
    container.append(summary, el("p", "Coverage describes only these returned signal identities, not every expected asset. Readiness and quality remain independent."));
    const t = table(["Signal / asset", "Coverage", "Reference readiness", "Samples / valid", "Missing estimate / gaps", "Quality / reason"], "Signal coverage at this revision");
    profiles.forEach(p => {
      const quality = p.quality_counts === undefined ? "Not assessed" :
        Object.keys(p.quality_counts).length ? Object.entries(p.quality_counts).map(([k,v]) => `${label(k)}: ${v}`).join("; ") : "No quality problems counted";
      cells(t.body, [signalName(p), badge(p.coverage), label(p.readiness),
        `${text(p.sample_count)} / ${text(p.valid_sample_count)}`,
        `${text(p.missing_samples_estimate)} / ${text(p.gap_count)}`, p.reason ? label(p.reason) : quality]);
    });
    if (!profiles.length) emptyRow(t.body, 6, "No signal profiles returned. Coverage is unknown.");
    container.append(t.wrap);
  }
  function revisionContext(container, data) {
    const dl = el("dl", undefined, "grid compact");
    metrics(dl, [["Run", runName(data.run_id)], ["Evidence cutoff (UTC)", stamp(data.reference_time || data.observed_at)],
      ["Reference starts (UTC)", stamp(data.baseline_start)], ["Revision", data.sequence ? `Revision ${data.sequence}` : "Exact retained revision (IDs below)"]]);
    container.append(dl, provenance("Exact snapshot, revision & run identifiers", {
      run_id: data.run_id, snapshot_id: data.snapshot_id, revision_id: data.revision_id,
      reference_time: data.reference_time || data.observed_at, baseline_start: data.baseline_start,
    }));
  }
  window.WatchPortal = {el, byId, text, label, stamp, age, runName, hash, badge, metrics, button,
    table, cells, emptyRow, provenance, bounds, begin, cancel, read, path, registerRuns, matches,
    signalName, coverage, revisionContext, scope};

  let collection = null, lastRead = null;
  function renderRuns() {
    const rows = byId("runs"); rows.replaceChildren();
    const selected = collection.runs.filter(matches);
    for (const run of selected) {
      const name = el("span", runName(run.run_id)); name.title = run.run_id;
      cells(rows, [name, text(run.event_count), stamp(run.observed_end),
        age(run.observed_end, collection.server_time), label(run.coverage)]);
    }
    if (!selected.length) emptyRow(rows, 5, "No captured runs in this returned scope. This is not an equipment-health assessment.");
    bounds(byId("collection-bounds"), collection.runs_truncated, selected.length, "runs in this scope");
  }
  async function refresh() {
    document.dispatchEvent(new Event("watch:invalidate-details"));
    const request = begin("collection");
    const message = byId("request-status");
    message.textContent = "Retrieving collection status…";
    byId("refresh").disabled = true;
    try {
      const value = await read("/api/watch", request.signal);
      if (!request.ready()) return;
      if (!Array.isArray(value.runs)) throw new Error("Invalid observed-run list.");
      collection = value;
      byId("collection-state").replaceChildren(badge(value.status));
      metrics(byId("summary"), [["Collection enabled", value.enabled === true ? "Yes" : value.enabled === false ? "No" : "Unknown"],
        ["Last collector check (UTC)", stamp(value.last_check)], ["Last successful read (UTC)", stamp(value.last_success)],
        ["Capture checkpoint (UTC)", stamp(value.capture_checkpoint)], ["Collection coverage", label(value.collection_coverage)],
        ["Backlog", value.backlog_seconds == null ? "Not reported" : `${value.backlog_seconds} s`],
        ["Pending intervals", text(value.pending_intervals)], ["Last collector error", value.last_error ? label(value.last_error) : "None reported"]]);
      registerRuns("collection", value.runs.map(run => run.run_id));
      renderRuns();
      byId("details").textContent = JSON.stringify(value, null, 2);
      lastRead = new Date().toISOString();
      message.classList.remove("error");
      message.textContent = `Retrieved ${stamp(lastRead)}. Source age is shown per run below; this is not a live telemetry stream.`;
    } catch (error) {
      if (!request.current()) return;
      request.controller.abort();
      byId("collection-state").replaceChildren(badge("unavailable"));
      message.classList.add("error");
      message.textContent = `Collection status unavailable. ${error.message}${lastRead ? ` Last display ${stamp(lastRead)}; values below are stale.` : ""}`;
    } finally {
      request.finish();
      if (channels.get("collection") === request) byId("refresh").disabled = false;
    }
  }
  byId("refresh").addEventListener("click", refresh);
  document.addEventListener("watch:refresh", refresh);
  document.addEventListener("watch:scope", () => { if (collection) renderRuns(); });
  refresh();
})();
