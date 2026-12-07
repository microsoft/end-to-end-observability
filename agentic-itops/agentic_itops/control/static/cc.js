(function () {
  "use strict";
  // Keep the EasyAuth session alive (ID token lasts 1 h).
  setInterval(function () { fetch("/.auth/refresh", { credentials: "same-origin" }).catch(function () {}); }, 30 * 60 * 1000);

  var filter = document.getElementById("filter");
  if (filter) {
    filter.addEventListener("input", function () {
      var q = filter.value.trim().toLowerCase();
      document.querySelectorAll(".thread").forEach(function (el) {
        el.classList.toggle("hide", q && (el.dataset.text || "").indexOf(q) < 0);
      });
    });
  }

  var msgs = document.getElementById("msgs");
  var current = document.querySelector(".thread.on");
  if (current) current.scrollIntoView({ block: "nearest" });

  function bubble(cls, text, who) {
    var wrap = document.createElement("div");
    wrap.className = "msg" + (cls ? " " + cls : "");
    if (!cls) {
      var av = document.createElement("div");
      av.className = "av a-ops-orchestrator";
      av.textContent = "\uD83E\uDDED";
      wrap.appendChild(av);
    }
    var b = document.createElement("div");
    b.className = "bubble";
    if (who) {
      var w = document.createElement("div");
      w.className = "who";
      var n = document.createElement("b");
      n.className = "t-ops-orchestrator";
      n.textContent = who;
      w.appendChild(n);
      b.appendChild(w);
    }
    var p = document.createElement("p");
    p.className = "pre";
    p.textContent = text;
    b.appendChild(p);
    wrap.appendChild(b);
    msgs.appendChild(wrap);
    msgs.scrollTop = msgs.scrollHeight;
    return p;
  }

  var form = document.getElementById("ask");
  if (form && msgs) {
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var input = form.querySelector("input[name=question]");
      var button = form.querySelector("button");
      var question = input.value.trim();
      if (!question) return;
      bubble("me", question);
      var reply = bubble("", "Thinking\u2026", "Ops Orchestrator");
      reply.classList.add("thinking");
      button.disabled = true;
      input.value = "";
      fetch(form.dataset.url, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": form.dataset.csrf },
        body: JSON.stringify({ question: question })
      }).then(function (r) {
        return r.json().then(function (body) { return { ok: r.ok, body: body }; });
      }).then(function (res) {
        reply.classList.remove("thinking");
        reply.textContent = res.ok ? res.body.answer : "\u26A0 " + (res.body.error || "request failed");
        var u = res.body.usage;
        if (u) {
          document.getElementById("quota").textContent = u.today + "/" + u.daily_limit + " today \u00B7 $" +
            u.spent_usd.toFixed(2) + " of $" + u.cap_usd.toFixed(0) + " this month \u00B7 grounded on this record only";
        }
      }).catch(function () {
        reply.classList.remove("thinking");
        reply.textContent = "\u26A0 network error";
      }).finally(function () { button.disabled = false; });
    });
  }
})();
