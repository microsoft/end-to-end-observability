"use strict";

(() => {
  const P = window.WatchPortal;
  if (!P.scope.valid || !P.scope.capabilities.notifications_read || !P.byId("notifications-panel")) return;
  const {el, byId, label} = P;
  const base = "/api/watch/notifications", panel = byId("notifications-panel");
  const states = new Set(["queued", "claimed", "dispatching", "retry", "accepted", "posted", "uncertain", "cancelled", "exhausted"]);
  let opener = null;

  async function read(operation, parameters, request) {
    const response = await P.read(operation === "status" ? base : P.path(`${base}/${operation}`, parameters), request.signal);
    const data = response.data;
    if (response.notification_service_version !== "watch-notification-views-v1" ||
        response.watch_id !== P.scope.watch_id || !data || Array.isArray(data) ||
        data.watch_id !== P.scope.watch_id || data.IsSynthetic !== true ||
        data.OperationalUse !== "prohibited" || data.execution_allowed !== false) {
      throw new Error("Invalid scoped notification receipt response.");
    }
    return data;
  }
  function paging(data, name, after) {
    const key = name === "outbox" ? "delivery_id" : "receipt_id";
    if (!Array.isArray(data[name]) || data[name].length > 20 ||
        !(data.next === null || P.hash(data.next)) ||
        typeof data.truncated !== "boolean" || data.truncated !== (data.next !== null) ||
        data[name].some(item => !P.hash(item?.[key])) ||
        new Set(data[name].map(item => item[key])).size !== data[name].length ||
        (data.next !== null && (!data[name].length || data.next === after || data.next !== data[name].at(-1)[key]))) {
      throw new Error("Invalid bounded notification page or cursor.");
    }
  }
  function validateDelivery(item) {
    if (!item || item.watch_id !== P.scope.watch_id || item.human_state_managed_separately !== true ||
        ["delivery_id", "case_id", "material_revision_id", "destination_id", "card_sha256"].some(key => !P.hash(item[key])) ||
        !states.has(item.delivery?.status) || typeof item.delivery.http_accepted !== "boolean" ||
        typeof item.delivery.posted !== "boolean" ||
        (item.delivery.status === "posted") !== item.delivery.posted) {
      throw new Error("Invalid scoped delivery record.");
    }
  }
  function dismiss(focus = false) {
    P.cancel("notifications-detail");
    panel.hidden = true;
    byId("notifications-detail").replaceChildren();
    if (focus) (opener?.isConnected ? opener : byId("notifications-refresh")).focus();
  }
  function failure(node, error) {
    node.classList.add("error");
    node.textContent = `Notification reads unavailable. ${error.message} No delivery, absence of backlog or equipment health is inferred.`;
  }
  async function delivery(deliveryId, source, after = null) {
    const request = P.begin("notifications-detail"), status = byId("notifications-detail-status");
    opener = source || opener;
    panel.hidden = false;
    panel.focus();
    status.classList.remove("error");
    status.textContent = "Reading bounded delivery receipts...";
    try {
      const parameters = {delivery_id: deliveryId, limit: "20"};
      if (after) parameters.after = after;
      const data = await read("read_delivery", parameters, request);
      if (!request.ready()) return;
      paging(data, "receipts", after);
      validateDelivery(data.delivery);
      if (data.delivery?.delivery_id !== deliveryId) throw new Error("Delivery identity differs from the selected record.");
      if (data.receipts.some(receipt => receipt.delivery_id !== deliveryId || !P.hash(receipt.attempt_id) ||
          typeof receipt.kind !== "string" || !Number.isFinite(Date.parse(receipt.at)))) {
        throw new Error("Receipt does not bind the selected delivery and attempt.");
      }
      const content = el("div");
      content.append(el("p", `Recorded delivery state: ${label(data.delivery.delivery.status)}. Workflow acceptance alone does not confirm a posted message.`, "notice"),
        P.provenance("Exact delivery record", data.delivery));
      data.receipts.forEach(receipt => content.append(P.provenance("Immutable delivery receipt", receipt)));
      if (!data.receipts.length) content.append(el("p", "No receipts returned on this page. No delivery outcome is inferred.", "empty"));
      content.append(el("p", `${data.receipts.length} receipts returned in receipt-ID order, not chronological order. ${data.next ? "Additional receipts require a manual page read." : "No further page reported."} Refresh from the first page for new records.`, "bounds"));
      if (data.next) content.append(P.button("Read next receipt page", () => delivery(deliveryId, opener, data.next)));
      if (after) content.append(P.button("Read first receipt page", () => delivery(deliveryId, opener)));
      byId("notifications-detail").replaceChildren(content);
      status.textContent = "Delivery receipt page loaded. Human case state and historical previews are unchanged.";
    } catch (error) {
      if (request.current()) failure(status, error);
    } finally {
      request.finish();
    }
  }
  async function refresh(after = null) {
    const request = P.begin("notifications-list"), status = byId("notifications-request-status");
    const button = byId("notifications-refresh");
    button.disabled = true;
    status.classList.remove("error");
    status.textContent = "Reading notification status and outbox...";
    try {
      const parameters = {limit: "20"};
      if (after) parameters.after = after;
      const [health, data] = await Promise.all([
        read("status", {}, request), read("outbox", parameters, request),
      ]);
      if (!request.ready()) return;
      paging(data, "outbox", after);
      data.outbox.forEach(validateDelivery);
      if (!["disabled", "ready", "authority_inactive", "not_enrolled"].includes(health.status) ||
          ["admission_enabled", "sender_enabled", "destination_available"].some(key => typeof health[key] !== "boolean") ||
          health.human_actions_enabled !== false || health.external_delivery_accepted !== false) {
        throw new Error("Invalid notification gate status.");
      }
      const content = el("div");
      data.outbox.forEach(item => {
        const card = el("article", undefined, "evidence-card");
        card.append(el("h3", `Delivery ${item.delivery_id.slice(0, 8)}`),
          el("p", `Recorded state: ${label(item.delivery.status)}`),
          P.button("Inspect delivery receipts", event => delivery(item.delivery_id, event.currentTarget)),
          P.provenance("Exact outbox record", item));
        content.append(card);
      });
      if (!data.outbox.length) content.append(el("p",
        "No delivery records returned on this page. An unconfigured or disabled service does not prove there is no retained backlog.", "empty"));
      content.append(el("p", `${data.outbox.length} delivery records returned. ${data.next ? "Additional records require a manual page read." : "No further page reported."}`, "bounds"));
      if (data.next) content.append(P.button("Read next outbox page", () => refresh(data.next)));
      if (after) content.append(P.button("Read first outbox page", () => refresh()));
      P.metrics(byId("notifications-summary"), [["Service status", label(health.status)],
        ["Admission configured", health.admission_enabled ? "Enabled" : "Disabled"],
        ["Sender configured", health.sender_enabled ? "Enabled" : "Disabled"],
        ["Destination configuration", health.destination_available ? "Configured - live delivery not verified" : "Unavailable"],
        ["Human workflow", "Read-only - no case actions"]]);
      byId("notifications-provenance").textContent = JSON.stringify(health, null, 2);
      byId("notifications-outbox").replaceChildren(content);
      status.textContent = "Notification status and receipt page loaded. Reads do not authorize admission or dispatch.";
    } catch (error) {
      if (request.current()) failure(status, error);
    } finally {
      request.finish();
      if (request.current()) button.disabled = false;
    }
  }
  byId("notifications-refresh").addEventListener("click", () => refresh());
  byId("notifications-dismiss").addEventListener("click", () => dismiss(true));
  panel.addEventListener("keydown", event => {
    if (event.key === "Escape") { event.preventDefault(); dismiss(true); }
  });
  document.addEventListener("watch:refresh", () => refresh());
  document.addEventListener("watch:invalidate-details", () => dismiss());
  refresh();
})();
