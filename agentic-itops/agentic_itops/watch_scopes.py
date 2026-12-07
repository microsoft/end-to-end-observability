"""Closed logical-watch routing over one immutable M1 source authority."""
from datetime import datetime, timezone
import logging
import re

from .consumer.contracts import ContractError, iso, strict_json, utc
from .review.contracts import ReviewError

PUMP = "midstream-observations-v1"
COMPRESSOR = "midstream-compressor-v1"
WATCH_IDS = (PUMP, COMPRESSOR)
LOGGER = logging.getLogger(__name__)
COMPRESSOR_EXPIRY = "ITOPS_WATCH_COMPRESSOR_AGENT_EXPIRES_AT"


def require_compressor_admission(environment, watch_id, *, now=None):
    """Absolute deployment authority, checked without constructing a backend."""
    from .service_watch import flag

    if watch_id != COMPRESSOR or not flag(environment, "ITOPS_WATCH_COMPRESSOR_AGENT_ENABLED"):
        return None
    raw = environment.get(COMPRESSOR_EXPIRY)
    reason = None
    expires = None
    if raw is None or raw == "":
        reason = "watch_compressor_agent_activation_expiry_missing"
    else:
        try:
            if type(raw) is not str or not 20 <= len(raw) <= 27:
                raise ValueError()
            expires = utc(raw)
            if iso(expires) != raw or not raw.endswith("Z"):
                raise ValueError()
        except (ContractError, TypeError, ValueError):
            reason = "watch_compressor_agent_activation_expiry_invalid"
    if reason is None and expires <= utc(now or datetime.now(timezone.utc)):
        reason = "watch_compressor_agent_activation_expired"
    if reason:
        LOGGER.warning("watch_compressor_agent_admission_blocked reason=%s", reason)
        raise ContractError(reason)
    return expires


def parse_watch_id(value=None):
    if value is None:
        return PUMP
    if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", value):
        raise ContractError("invalid_watch_selector")
    if value not in WATCH_IDS:
        raise KeyError("unknown_watch")
    return value


def query_watch_id(arguments, *, url=None):
    if url is not None:
        from urllib.parse import parse_qs, urlsplit
        if len(parse_qs(urlsplit(url).query, keep_blank_values=True).get("watch_id", [])) > 1:
            raise ContractError("duplicate_watch_selector")
    if hasattr(arguments, "getlist") and len(arguments.getlist("watch_id")) > 1:
        raise ContractError("duplicate_watch_selector")
    return parse_watch_id(arguments.get("watch_id"))


def configured_watch_ids(environment):
    raw = environment.get("ITOPS_WATCH_COMPRESSOR_ANALYSIS_CONFIG_JSON")
    if raw is None or raw == "":
        return (PUMP,)
    if type(raw) is not str or len(raw.encode("utf-8")) > 8192:
        raise ContractError("watch_analysis_configuration_too_large")
    value = strict_json(raw)
    if type(value) is not dict:
        raise ContractError("watch_analysis_configuration_fields_invalid")
    return WATCH_IDS if value else (PUMP,)


def select_environment(environment, watch_id=None, *, capability="analysis"):
    selected = parse_watch_id(watch_id)
    if selected not in configured_watch_ids(environment) or capability == "recipe" and selected != PUMP:
        raise KeyError("unconfigured_watch_capability")
    values = dict(environment)
    if selected == COMPRESSOR:
        for suffix in ("ANALYSIS_CONFIG_JSON", "ANALYSIS_ENABLED", "AGENT_CONFIG_JSON",
                       "AGENT_ENABLED", "AGENT_BUILD_SHA256"):
            values.pop("ITOPS_WATCH_" + suffix, None)
            name = "ITOPS_WATCH_COMPRESSOR_" + suffix
            if name in environment:
                values["ITOPS_WATCH_" + suffix] = environment[name]
        agent_raw = values.get("ITOPS_WATCH_AGENT_CONFIG_JSON")
        if agent_raw == "" or agent_raw is not None and (
                type(agent_raw) is str and len(agent_raw.encode("utf-8")) <= 8192
                and strict_json(agent_raw) == {}):
            values.pop("ITOPS_WATCH_AGENT_CONFIG_JSON", None)
    if capability == "agent" and not values.get("ITOPS_WATCH_AGENT_CONFIG_JSON"):
        raise KeyError("unconfigured_watch_agent")
    return selected, values


def enabled_watch(environment, stage, *, now=None, previous=None, previous_slot=None):
    """Coordinate minute slots when supplied; still rotate after a long missed tick."""
    from .service_watch import flag

    active = []
    for watch_id in configured_watch_ids(environment):
        prefix = "ITOPS_WATCH_" if watch_id == PUMP else "ITOPS_WATCH_COMPRESSOR_"
        setting = ("ITOPS_WATCH_" + stage.upper() + "_ENABLED"
                   if stage in ("outputs", "notifications", "reactive") else prefix + stage.upper() + "_ENABLED")
        if flag(environment, setting):
            active.append(watch_id)
    if not active:
        return None
    instant = now or datetime.now(timezone.utc)
    slot = int(instant.timestamp() // 60)
    if previous in active:
        if previous_slot == slot:
            return previous
        if previous_slot is None or slot - previous_slot > 1:
            return active[(active.index(previous) + 1) % len(active)]
    return active[slot % len(active)]


def validate_response_scope(document, watch_id):
    selected = parse_watch_id(watch_id)
    echoed = document.get("watch_id")
    if echoed != selected and not (selected == PUMP and "watch_id" not in document):
        raise ContractError("watch_response_scope_differs")
    data = document.get("data")
    if ("watch_id" in document and isinstance(data, dict)
            and "watch_id" in data and data["watch_id"] != selected):
        raise ContractError("watch_response_data_scope_differs")


def scope_catalog(environment, *, root=None):
    from pathlib import Path
    from .service_watch import flag
    from .watch_analysis.runtime import load_configuration
    from .watch_agent.runtime import load_configuration as load_agent_configuration

    scopes = []
    root = Path(root) if root is not None else Path(__file__).resolve().parents[1]
    for watch_id in configured_watch_ids(environment):
        _, selected = select_environment(environment, watch_id)
        analysis = load_configuration(environment, root=root, watch_id=watch_id)
        agent = (load_agent_configuration(selected, analysis)
                 if selected.get("ITOPS_WATCH_AGENT_CONFIG_JSON") else None)
        if agent is None:
            from .watch_agent.contracts import (
                COMPRESSOR_PROFILE_NAME, COMPRESSOR_PROFILE_VERSION,
                PROFILE_NAME, PROFILE_VERSION, profile_identity,
            )
            profile_sha256 = profile_identity(
                COMPRESSOR_PROFILE_VERSION if watch_id == COMPRESSOR else PROFILE_VERSION,
                profile_name=COMPRESSOR_PROFILE_NAME if watch_id == COMPRESSOR else PROFILE_NAME,
            )["sha256"]
        else:
            profile_sha256 = agent.profile_sha256
        prefix = "watch-agent" if watch_id == PUMP else "watch-compressor-agent"
        registered = all((root / ".runtime" / (prefix + suffix)).is_file()
                         for suffix in ("-registration-plan.json", "-registration-receipt.json"))
        scopes.append({
            "watch_id": watch_id,
            "label": "Midstream pump" if watch_id == PUMP else "Midstream compressor",
            "pack_id": analysis.pack.pack_id, "pack_version": analysis.pack.version,
            "pack_sha256": analysis.pack_identity, "agent_profile_sha256": profile_sha256,
            "capabilities": {
                "analysis_read": flag(environment, "ITOPS_WATCH_ANALYSIS_UI_ENABLED"),
                "agent_read": agent is not None and registered and flag(environment, "ITOPS_WATCH_AGENT_UI_ENABLED"),
                "outputs_read": agent is not None and flag(environment, "ITOPS_WATCH_OUTPUTS_UI_ENABLED"),
                "notifications_read": agent is not None and flag(environment, "ITOPS_WATCH_NOTIFICATIONS_UI_ENABLED"),
                "reactive_read": agent is not None and flag(environment, "ITOPS_WATCH_REACTIVE_UI_ENABLED"),
                "recipe_read": watch_id == PUMP and flag(environment, "ITOPS_WATCH_RECIPE_UI_ENABLED")},
        })
    return {"schema_version": "watch-scope-catalog-v1", "default_watch_id": PUMP, "scopes": scopes}


def configure_watch_catalog(app, environment):
    """Keep legacy template calls untouched when no complete catalog is configured."""
    from flask import g, request

    if "watch_page" not in app.view_functions:
        return
    catalog = None
    if environment.get("ITOPS_WATCH_ANALYSIS_CONFIG_JSON"):
        catalog = scope_catalog(environment)
    extension = "watch_scope_catalog"
    if extension in app.extensions:
        if app.extensions[extension] != catalog:
            raise ContractError("watch_catalog_reconfiguration_requires_new_app")
        return
    app.config["WATCH_SCOPE_CATALOG"] = catalog

    @app.before_request
    def select_page_watch():
        if request.endpoint != "watch_page":
            return
        try:
            selected = query_watch_id(request.args)
        except ContractError as exc:
            raise ReviewError(str(exc), 422) from exc
        except KeyError as exc:
            raise ReviewError("unknown_watch", 404) from exc
        allowed = {item["watch_id"] for item in catalog["scopes"]} if catalog else {PUMP}
        if selected not in allowed:
            raise ReviewError("unknown_watch", 404)
        g.selected_watch_id = selected

    @app.context_processor
    def watch_template_scope():
        if request.endpoint != "watch_page" or catalog is None:
            return {}
        return {"watch_scope_catalog": catalog, "selected_watch_id": g.selected_watch_id}

    app.extensions[extension] = catalog
