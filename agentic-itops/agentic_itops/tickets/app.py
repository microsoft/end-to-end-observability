"""Ticket portal: a separate read-mostly Flask app over the review ledger.

Tickets are derived on each request (cached briefly) from review SQL; only
ticket workflow state is written, to a local SQLite file. Nothing is executed.
"""
from __future__ import annotations

import hmac
import os
import secrets
import time
from typing import Mapping
from urllib.parse import urlsplit

from flask import Flask, abort, g, jsonify, redirect, render_template_string, request, session, url_for

from ..review.auth import ROLES, EntraAuthenticator, Principal
from ..review.contracts import ReviewError
from .derive import derive_tickets
from .store import STATUSES, TicketStore

WRITERS = {"Analyst", "Reviewer", "Operator"}
KINDS = ("reactive", "postmortem-action", "knowledge-gap", "repeat-pattern", "alert-hygiene")
CACHE_SECONDS = 60

LAYOUT = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Action tickets</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style nonce="{{ g.csp_nonce }}">
body{font:14px/1.45 "Segoe UI",system-ui,sans-serif;margin:0;background:#f5f6f8;color:#1b1f24}
header{background:#0f3d5e;color:#fff;padding:12px 24px;display:flex;gap:16px;align-items:center}
header a{color:#cfe6ff}.who{margin-left:auto}main{padding:16px 24px;max-width:1300px}
.banner{background:#fff4ce;border:1px solid #e8c95c;padding:6px 10px;margin-bottom:12px;border-radius:4px}
table{border-collapse:collapse;width:100%;background:#fff}th,td{padding:7px 9px;border-bottom:1px solid #e3e6ea;text-align:left;vertical-align:top}
th{background:#eef1f4;font-weight:600}.pill{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;background:#e3e6ea}
.critical,.high{background:#fde2e1;color:#8a1c16}.medium{background:#fff1d6;color:#7a4b00}.low,.info{background:#e3f1e6;color:#1f5d2c}
.new{background:#dbe9ff}.in_progress{background:#fff1d6}.done{background:#e3f1e6}.dismissed{background:#eee;color:#666}
.card{background:#fff;border:1px solid #e3e6ea;border-radius:6px;padding:12px 16px;margin-bottom:12px}
.filters a{margin-right:10px}code,pre{background:#f0f2f5;padding:2px 5px;border-radius:3px;white-space:pre-wrap}
.counts span{margin-right:14px}form label{display:inline-block;margin-right:10px}
</style></head><body><header><strong>Action tickets</strong><a href="{{ url_for('board') }}">Board</a>
{% if review %}<a href="{{ review }}/">Review portal</a>{% endif %}<span class="who">{{ g.principal.oid[:8] }}&hellip;</span></header>
<main><div class="banner">Synthetic data &mdash; operational use prohibited. Commands are <b>suggested, never executed</b>.</div>
{{ body|safe }}</main>
<script nonce="{{ g.csp_nonce }}">setInterval(function(){fetch('/.auth/refresh',{credentials:'same-origin'}).catch(function(){})},1800000);</script>
</body></html>"""

BOARD = """<div class="counts">{% for k in kinds %}<span>{{ k }}: <b>{{ counts.get(k, 0) }}</b></span>{% endfor %}</div>
<p class="filters">Kind: <a href="?status={{ status }}">all</a>{% for k in kinds %}<a href="?kind={{ k }}&status={{ status }}">{{ k }}</a>{% endfor %}
&nbsp;|&nbsp; Status: <a href="?kind={{ kind }}">all</a>{% for s in statuses %}<a href="?kind={{ kind }}&status={{ s }}">{{ s }}</a>{% endfor %}</p>
<table><tr><th>Ticket</th><th>Kind</th><th>Severity</th><th>Status</th><th>Entity</th><th>Title</th><th>Owner</th><th>Created (UTC)</th></tr>
{% for t in tickets %}<tr><td><a href="{{ url_for('detail', ticket_id=t.id) }}">{{ t.id }}</a></td><td>{{ t.kind }}</td>
<td><span class="pill {{ t.severity }}">{{ t.severity }}</span></td><td><span class="pill {{ t.status }}">{{ t.status }}</span></td>
<td>{{ t.entity }}{% if t.ot %} <span class="pill high">OT</span>{% endif %}</td><td>{{ t.title }}</td><td>{{ t.owner or '' }}</td><td>{{ t.created_at_utc[:16] }}</td></tr>
{% else %}<tr><td colspan="8">No tickets.</td></tr>{% endfor %}</table>"""

DETAIL = """<p><a href="{{ url_for('board') }}">&larr; Board</a></p>
<div class="card"><h2>{{ t.id }} &mdash; {{ t.title }}</h2>
<p><span class="pill">{{ t.kind }}</span> <span class="pill {{ t.severity }}">{{ t.severity }}</span>
<span class="pill {{ t.status }}">{{ t.status }}</span>{% if t.ot %} <span class="pill high">OT asset &mdash; escalation only</span>{% endif %}
&nbsp; Entity <b>{{ t.entity }}</b> &nbsp; Created {{ t.created_at_utc }}</p>
<p>Incidents: {% for i in t.incident_ids %}<code>{{ i[:40] }}&hellip;</code> {% endfor %}
{% if t.review_state %}&nbsp; Review state <b>{{ t.review_state }}</b> (rev {{ t.revision }}){% endif %}</p></div>
<div class="card"><h3>Recommendations (from agents)</h3>{% for agent, text in t.recommendations %}
<p><span class="pill">{{ agent }}</span> {{ text }}</p>{% endfor %}</div>
<div class="card"><h3>Suggested commands / checklist</h3><ol>{% for c in t.commands %}<li><code>{{ c }}</code></li>{% endfor %}</ol></div>
<div class="card"><h3>Workflow</h3>{% if t.updated_by %}<p>Last updated {{ t.updated_at_utc }} by {{ t.updated_by[:8] }}&hellip;</p>{% endif %}
{% if can_write %}<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}">
<label>Status <select name="status">{% for s in statuses %}<option value="{{ s }}" {% if s == t.status %}selected{% endif %}>{{ s }}</option>{% endfor %}</select></label>
<label>Owner <input name="owner" value="{{ t.owner or '' }}" maxlength="120"></label><br><br>
<textarea name="note" rows="3" cols="90" maxlength="2000" placeholder="Add a note"></textarea><br><button type="submit">Save</button></form>
{% else %}<p>Viewer role: read-only.</p>{% endif %}
{% for n in notes %}<p><small>{{ n.at_utc }} &middot; {{ n.by[:8] }}&hellip;</small><br>{{ n.text }}</p>{% endfor %}</div>"""


def create_app(config: dict, *, repository, store: TicketStore, entitlements=None, domain_entitlements=None,
               authenticator=None):
    app = Flask(__name__)
    app.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax", MAX_CONTENT_LENGTH=64_000)
    app.config.update(config)
    origin = app.config["PUBLIC_ORIGIN"]
    parsed = urlsplit(origin)
    if parsed.scheme != "https" or origin != f"https://{parsed.netloc}":
        raise ValueError("PUBLIC_ORIGIN must be an explicit HTTPS origin")
    if len(app.config.get("SECRET_KEY") or "") < 32:
        raise ValueError("SECRET_KEY of at least 32 characters is required")
    auth = app.config.get("TEST_AUTHENTICATOR") if app.testing else authenticator
    if not app.testing and not isinstance(auth, EntraAuthenticator):
        raise ValueError("EntraAuthenticator required")
    scopes = {oid: frozenset(tuple(p[:2]) for p in pairs) for oid, pairs in (entitlements or {}).items()}
    domains = {oid: frozenset(tuple(k) for k in keys) for oid, keys in (domain_entitlements or {}).items()}
    review = app.config.get("REVIEW_ORIGIN")
    cache: dict = {}

    def tickets():
        key = (g.scopes, g.domain_scopes)
        hit = cache.get(key)
        if hit is None or time.monotonic() - hit[0] > CACHE_SECONDS:
            hit = (time.monotonic(), derive_tickets(repository.list_incidents(set(g.scopes), g.domain_scopes)))
            cache[key] = hit
        states = store.states()
        merged = []
        for ticket in hit[1]:
            state = states.get(ticket["id"], {})
            merged.append({**ticket, "status": state.get("status", ticket["default_status"]),
                           "owner": state.get("owner"), "updated_at_utc": state.get("updated_at_utc"),
                           "updated_by": state.get("updated_by")})
        return merged

    def page(body, **context):
        return render_template_string(LAYOUT, body=render_template_string(body, **context), review=review)

    @app.before_request
    def authenticate():
        g.csp_nonce = secrets.token_urlsafe(18)
        if request.endpoint == "health":
            return None
        g.principal = auth.authenticate(request)
        if not isinstance(g.principal, Principal) or not g.principal.roles & ROLES:
            raise ReviewError("role forbidden", 403)
        g.scopes = scopes.get(g.principal.oid, frozenset())
        g.domain_scopes = domains.get(g.principal.oid, frozenset())
        if request.method == "POST":
            if request.headers.get("Origin") != origin:
                raise ReviewError("origin forbidden", 403)
            supplied, expected = request.form.get("csrf", ""), session.get("csrf", "")
            if not expected or not hmac.compare_digest(supplied, expected) or session.get("oid") != g.principal.oid:
                raise ReviewError("CSRF token required", 403)
        return None

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        nonce = getattr(g, "csp_nonce", "")
        response.headers["Content-Security-Policy"] = (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        return response

    @app.errorhandler(ReviewError)
    def review_error(error):
        return jsonify({"error": str(error)}), error.status

    @app.errorhandler(Exception)
    def dependency_error(error):
        if hasattr(error, "code") and isinstance(getattr(error, "code"), int):
            return jsonify({"error": getattr(error, "name", "error")}), error.code
        app.logger.exception("ticket portal dependency failure")
        return jsonify({"error": "ticket dependency unavailable"}), 503

    @app.get("/health")
    def health():
        return jsonify({"status": "ok"})

    @app.get("/")
    def board():
        kind, status = request.args.get("kind", ""), request.args.get("status", "")
        items = tickets()
        counts = {}
        for t in items:
            counts[t["kind"]] = counts.get(t["kind"], 0) + 1
        shown = [t for t in items if (not kind or t["kind"] == kind) and (not status or t["status"] == status)]
        return page(BOARD, tickets=shown, counts=counts, kinds=KINDS, statuses=STATUSES, kind=kind, status=status)

    @app.get("/api/tickets")
    def api_tickets():
        return jsonify({"IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False,
                        "tickets": tickets()})

    def find(ticket_id):
        for ticket in tickets():
            if ticket["id"] == ticket_id:
                return ticket
        abort(404)

    @app.get("/tickets/<ticket_id>")
    def detail(ticket_id):
        ticket = find(ticket_id)
        if session.get("oid") != g.principal.oid or not session.get("csrf"):
            session["oid"], session["csrf"] = g.principal.oid, secrets.token_urlsafe(32)
        return page(DETAIL, t=ticket, notes=store.notes(ticket_id), statuses=STATUSES,
                    can_write=bool(g.principal.roles & WRITERS), csrf=session["csrf"])

    @app.post("/tickets/<ticket_id>")
    def update(ticket_id):
        if not g.principal.roles & WRITERS:
            raise ReviewError("role forbidden", 403)
        find(ticket_id)
        status = request.form.get("status", "")
        if status not in STATUSES:
            raise ReviewError("unknown status", 400)
        store.update(ticket_id, g.principal.oid, status, (request.form.get("owner") or "").strip()[:120],
                     (request.form.get("note") or "").strip())
        return redirect(url_for("detail", ticket_id=ticket_id), 303)

    return app


def create_ticket_app(environment: Mapping[str, str] | None = None):
    from ..consumer.sql_connect import managed_identity_sql_factory
    from ..hosting import _required, _scope_configuration, domain_scope_configuration, verify_sql_native_runtime
    from ..review import SqlServerReviewRepository

    environment = os.environ if environment is None else environment
    values = {name: _required(environment, name) for name in (
        "ITOPS_SQL_SERVER", "ITOPS_SQL_DATABASE", "AZURE_CLIENT_ID", "ENTRA_TENANT_ID", "ENTRA_AUDIENCE",
        "ITOPS_PUBLIC_ORIGIN", "ITOPS_TICKETS_SECRET_KEY", "ITOPS_REVIEW_SCOPES_JSON")}
    _, entitlements = _scope_configuration(values["ITOPS_REVIEW_SCOPES_JSON"])
    _, domain_entitlements = domain_scope_configuration(environment)
    verify_sql_native_runtime()
    repository = SqlServerReviewRepository(managed_identity_sql_factory(
        values["ITOPS_SQL_SERVER"], values["ITOPS_SQL_DATABASE"], values["AZURE_CLIENT_ID"]))
    store = TicketStore(environment.get("ITOPS_TICKETS_DB", "/home/data/tickets/tickets.db"))
    auth = EntraAuthenticator(values["ENTRA_TENANT_ID"], values["ENTRA_AUDIENCE"], allow_easyauth=True)
    return create_app({"PUBLIC_ORIGIN": values["ITOPS_PUBLIC_ORIGIN"],
                       "SECRET_KEY": values["ITOPS_TICKETS_SECRET_KEY"],
                       "REVIEW_ORIGIN": environment.get("ITOPS_REVIEW_ORIGIN")},
                      repository=repository, store=store, entitlements=entitlements,
                      domain_entitlements=domain_entitlements, authenticator=auth)
