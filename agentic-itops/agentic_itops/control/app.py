"""Control Center Flask app: Overview, Agents, Conversations (+ Ask), Tickets kanban, Monitor."""
from __future__ import annotations

import hmac
import os
import secrets
import time
from typing import Mapping
from urllib.parse import quote, urlsplit

from flask import Flask, abort, g, jsonify, redirect, render_template, request, session, url_for

from ..review.auth import ROLES, EntraAuthenticator, Principal
from ..review.contracts import ReviewError
from ..tickets.derive import derive_tickets
from ..tickets.store import STATUSES, TicketStore
from . import views
from .qa import QaLedger, QuotaExceeded, ask

WRITERS = {"Analyst", "Reviewer", "Operator"}
COLUMNS = (("new", "To do"), ("in_progress", "In progress"), ("done", "Done"))
CACHE_SECONDS = 60


def create_app(config: dict, *, repository, store: TicketStore, ledger: QaLedger, answerer=None, monitor=None,
               entitlements=None, domain_entitlements=None, authenticator=None, appwatch=None):
    app = Flask(__name__, template_folder="templates", static_folder="static", static_url_path="/static")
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
    cache: dict = {}

    def incidents():
        key = (g.scopes, g.domain_scopes)
        hit = cache.get(key)
        if hit is None or time.monotonic() - hit[0] > CACHE_SECONDS:
            hit = (time.monotonic(), views.watch_items(
                repository.list_incidents(set(g.scopes), g.domain_scopes)
                + (appwatch.items() if appwatch is not None else [])))
            cache[key] = hit
        return hit[1]

    def tickets():
        states = store.states()
        merged = []
        for ticket in derive_tickets(incidents()):
            state = states.get(ticket["id"], {})
            merged.append({**ticket, "status": state.get("status", ticket["default_status"]),
                           "owner": state.get("owner"), "updated_at_utc": state.get("updated_at_utc"),
                           "updated_by": state.get("updated_by")})
        return merged

    def csrf():
        if session.get("oid") != g.principal.oid or not session.get("csrf"):
            session["oid"], session["csrf"] = g.principal.oid, secrets.token_urlsafe(32)
        return session["csrf"]

    @app.context_processor
    def common():
        return {"review_origin": app.config.get("REVIEW_ORIGIN"), "can_write": bool(
            getattr(g, "principal", None) and g.principal.roles & WRITERS), "nav": request.endpoint}

    @app.before_request
    def authenticate():
        g.csp_nonce = secrets.token_urlsafe(18)
        if request.endpoint in ("health", "static"):
            return None
        g.principal = auth.authenticate(request)
        if not isinstance(g.principal, Principal) or not g.principal.roles & ROLES:
            raise ReviewError("role forbidden", 403)
        g.scopes = scopes.get(g.principal.oid, frozenset())
        g.domain_scopes = domains.get(g.principal.oid, frozenset())
        if request.method == "POST":
            if request.headers.get("Origin") != origin:
                raise ReviewError("origin forbidden", 403)
            supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf", "")
            expected = session.get("csrf", "")
            if not expected or not hmac.compare_digest(supplied, expected) or session.get("oid") != g.principal.oid:
                raise ReviewError("CSRF token required", 403)
            if not g.principal.roles & WRITERS:
                raise ReviewError("role forbidden", 403)
        return None

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        return response

    @app.errorhandler(ReviewError)
    def review_error(error):
        if error.status == 401 and request.method == "GET" and not request.path.startswith("/api/"):
            target = request.full_path.rstrip("?")
            return redirect("/.auth/login/aad?post_login_redirect_uri=" + quote(target, safe=""), 302)
        return jsonify({"error": str(error)}), error.status

    @app.errorhandler(Exception)
    def dependency_error(error):
        if isinstance(getattr(error, "code", None), int):
            return jsonify({"error": getattr(error, "name", "error")}), error.code
        app.logger.exception("control center dependency failure")
        return jsonify({"error": "control center dependency unavailable"}), 503

    @app.get("/health")
    def health():
        return jsonify({"status": "ok"})

    @app.get("/")
    def overview():
        items = incidents()
        all_tickets = tickets()
        open_tickets = [t for t in all_tickets if t["status"] in ("new", "in_progress")]
        stats = views.agent_stats(items)
        counts = {s: sum(t["status"] == s for t in all_tickets) for s, _ in COLUMNS}
        urgent = sum(t["severity"] in ("critical", "high") and t["status"] != "done" for t in all_tickets)
        cards = sorted((views.investigation_card(i) for i in items), key=lambda c: c["created"], reverse=True)
        return render_template(
            "overview.html", kpis={"open": len(open_tickets), "urgent": urgent,
                                   "week": sum(p["value"] for p in views.trend(items)),
                                   "live": sum(s["live"] for s in stats), "agents": len(stats),
                                   "qa": ledger.usage()},
            chart=views.svg_line(views.trend(items)), counts=counts, heat=views.heatmap(items),
            latest=cards[:5], columns=COLUMNS)

    @app.get("/agents")
    def agents():
        items = incidents()
        stats = views.agent_stats(items)
        runs = sum(s["runs"] for s in stats)
        done = sum(s["completed"] for s in stats)
        return render_template("agents.html", agents=stats, runs=runs,
                               rate=round(100 * done / runs) if runs else None,
                               busiest=max(stats, key=lambda s: s["runs"]) if runs else None)

    @app.get("/conversations")
    @app.get("/conversations/<incident_id>")
    def conversations(incident_id=None):
        items = sorted(incidents(), key=lambda i: i["result"].get("created_at_utc", ""), reverse=True)
        cards = [views.investigation_card(i) for i in items]
        if not items:
            return render_template("conversations.html", cards=[], current=None)
        item = next((i for i in items if i["result"]["incident_id"] == incident_id), None) if incident_id else items[0]
        if item is None:
            abort(404)
        card = views.investigation_card(item)
        return render_template("conversations.html", cards=cards, current=card, turns=views.conversation(item),
                               story=views.storyline(item), thread=ledger.thread(card["id"]),
                               qa=ledger.usage(), csrf=csrf(), ask_enabled=answerer is not None)

    @app.post("/api/ask/<incident_id>")
    def api_ask(incident_id):
        if answerer is None:
            raise ReviewError("Q&A is not configured", 503)
        item = next((i for i in incidents() if i["result"]["incident_id"] == incident_id), None)
        if item is None:
            abort(404)
        body = request.get_json(silent=True) or {}
        try:
            answer = ask(ledger, answerer, views.investigation_card(item), views.conversation(item),
                         g.principal.oid, body.get("question", ""))
        except QuotaExceeded as exc:
            raise ReviewError(str(exc), 429) from exc
        except ValueError as exc:
            raise ReviewError(str(exc), 400) from exc
        except Exception as exc:
            app.logger.warning("qa_failed type=%s", type(exc).__name__)
            raise ReviewError("the orchestrator could not answer right now", 502) from exc
        return jsonify({**answer, "usage": ledger.usage(), "IsSynthetic": True, "OperationalUse": "prohibited"})

    @app.get("/tickets")
    def board():
        items = tickets()
        return render_template("tickets.html", columns=[(key, label, [t for t in items if t["status"] == key])
                                                        for key, label in COLUMNS],
                               dismissed=sum(t["status"] == "dismissed" for t in items), csrf=csrf())

    def find(ticket_id):
        for ticket in tickets():
            if ticket["id"] == ticket_id:
                return ticket
        abort(404)

    @app.get("/tickets/<ticket_id>")
    def ticket(ticket_id):
        found = find(ticket_id)
        return render_template("ticket.html", t=found, notes=store.notes(ticket_id), statuses=STATUSES, csrf=csrf())

    @app.post("/tickets/<ticket_id>")
    def update(ticket_id):
        current = find(ticket_id)
        status = request.form.get("status", "")
        if status not in STATUSES:
            raise ReviewError("unknown status", 400)
        owner = request.form.get("owner")
        store.update(ticket_id, g.principal.oid, status,
                     current.get("owner") if owner is None else owner.strip()[:120],
                     (request.form.get("note") or "").strip())
        target = request.form.get("next")
        return redirect(url_for("board") if target == "board" else url_for("ticket", ticket_id=ticket_id), 303)

    @app.get("/monitor")
    def monitor_page():
        snap = monitor.snapshot() if monitor else {"watches": [], "budget": None, "source": None}
        return render_template("monitor.html", snap=snap, qa=ledger.usage())

    @app.get("/api/tickets")
    def api_tickets():
        return jsonify({"IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False,
                        "tickets": tickets()})

    @app.get("/api/overview")
    def api_overview():
        items = incidents()
        return jsonify({"IsSynthetic": True, "investigations": [views.investigation_card(i) for i in items],
                        "agents": [{k: s[k] for k in ("key", "runs", "completed", "last", "rate")}
                                   for s in views.agent_stats(items)], "qa": ledger.usage()})

    return app


def create_control_app(environment: Mapping[str, str] | None = None):
    from ..consumer.sql_connect import managed_identity_sql_factory
    from ..hosting import _required, _scope_configuration, domain_scope_configuration, verify_sql_native_runtime
    from ..review import SqlServerReviewRepository
    from .appwatch import AppWatchResults
    from .monitor import Monitor
    from .qa import FoundryAnswerer

    environment = os.environ if environment is None else environment
    values = {name: _required(environment, name) for name in (
        "ITOPS_SQL_SERVER", "ITOPS_SQL_DATABASE", "AZURE_CLIENT_ID", "ENTRA_TENANT_ID", "ENTRA_AUDIENCE",
        "ITOPS_PUBLIC_ORIGIN", "ITOPS_CONTROL_SECRET_KEY", "ITOPS_REVIEW_SCOPES_JSON")}
    _, entitlements = _scope_configuration(values["ITOPS_REVIEW_SCOPES_JSON"])
    _, domain_entitlements = domain_scope_configuration(environment)
    verify_sql_native_runtime()
    repository = SqlServerReviewRepository(managed_identity_sql_factory(
        values["ITOPS_SQL_SERVER"], values["ITOPS_SQL_DATABASE"], values["AZURE_CLIENT_ID"]))
    data = environment.get("ITOPS_CONTROL_DATA_DIR", "/home/data/control")
    store = TicketStore(f"{data}/tickets.db")
    ledger = QaLedger(f"{data}/qa.db", float(environment.get("ITOPS_QA_MONTHLY_USD", "100")),
                      int(environment.get("ITOPS_QA_DAILY_QUESTIONS", "40")))
    answerer = None
    if environment.get("ITOPS_QA_ENDPOINT") and environment.get("ITOPS_QA_CLIENT_ID"):
        answerer = FoundryAnswerer(environment["ITOPS_QA_ENDPOINT"], environment.get("ITOPS_QA_DEPLOYMENT",
                                                                                   "gpt-5-6-luna"),
                                   environment["ITOPS_QA_CLIENT_ID"])
    auth = EntraAuthenticator(values["ENTRA_TENANT_ID"], values["ENTRA_AUDIENCE"], allow_easyauth=True)
    return create_app({"PUBLIC_ORIGIN": values["ITOPS_PUBLIC_ORIGIN"],
                       "SECRET_KEY": values["ITOPS_CONTROL_SECRET_KEY"],
                       "REVIEW_ORIGIN": environment.get("ITOPS_REVIEW_ORIGIN")},
                      repository=repository, store=store, ledger=ledger, answerer=answerer,
                      monitor=Monitor.from_environment(environment), entitlements=entitlements,
                      domain_entitlements=domain_entitlements, authenticator=auth,
                      appwatch=AppWatchResults.from_environment(environment))
