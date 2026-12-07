"""Default-off, model-free worker maintenance for the approved $20 total cap."""
from dataclasses import asdict, fields
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import re
from uuid import UUID

from .consumer.budget import BudgetLedger, BudgetLimits, MonthlyAmendmentBaseline, MonthlyLimitAmendment
from .consumer.contracts import ContractError, canonical, digest, iso, strict_json, utc
from .consumer.sql_connect import managed_identity_sql_factory
from .registration import project_endpoint
from .release_identity import require_running_build
from .watch_agent.budget import validate_watch_budget

LOGGER = logging.getLogger(__name__)
APPROVAL_SETTING = "ITOPS_RUNTIME_MONTHLY_AMENDMENT_JSON"
DISABLED_GATES = (
    "ITOPS_WATCH_REACTIVE_ENABLED", "ITOPS_WATCH_REACTIVE_EXECUTION_ENABLED",
    "ITOPS_WATCH_AGENT_ENABLED", "ITOPS_WATCH_COMPRESSOR_AGENT_ENABLED",
    "ITOPS_WATCH_RECIPE_ENABLED",
)
OLD_CAP = 9_900_000_000
NEW_CAP = 20_000_000_000
ORIGINAL_ACCOUNTED = 6_517_622_210
MAX_APPROVAL_BYTES = 131072
MAX_BASELINE_WORKFLOWS = 256


def _require(condition, code):
    if not condition:
        raise ContractError("budget_amendment_" + code)


def _hash(value):
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value) is not None


def _gates(environment):
    _require(environment.get("ITOPS_BUDGET_AMENDMENT_ENABLED") == "true", "gate_changed")
    _require(all(environment.get(key) == "false" for key in DISABLED_GATES), "paid_gate_enabled")
    _require("ITOPS_CHAT_LIMIT_AMENDMENT_JSON" not in environment, "legacy_amendment_present")


def _approval_unchanged(environment, document):
    raw = environment.get(APPROVAL_SETTING)
    _require(isinstance(raw, str) and len(raw.encode("utf-8")) <= MAX_APPROVAL_BYTES
             and canonical(strict_json(raw)) == canonical(document), "approval_changed")


def _now():
    return datetime.now(timezone.utc)


def _window(document, amendment, now):
    issued, expiry = document["issued_at_utc"], amendment.expires_at_utc
    _require(all(isinstance(value, str) and value.endswith(("Z", "+00:00"))
                 for value in (issued, expiry)), "utc_required")
    issued, expiry, now = utc(issued), utc(expiry), utc(now)
    _require(0 < (expiry - issued).total_seconds() <= 600, "expiry_bound")
    _require(issued <= now < expiry, "approval_expired_or_future")
    _require(now.strftime("%Y-%m") == amendment.month_key, "month_mismatch")


def _read_artifact(root, configured_path):
    _require(isinstance(configured_path, str) and 0 < len(configured_path) <= 512,
             "artifact_path")
    path = Path(configured_path)
    path = path if path.is_absolute() else root / path
    _require(not path.is_symlink() and path.resolve().is_relative_to(root / ".runtime"),
             "artifact_path")
    _require(path.stat().st_size <= 2_000_000, "artifact_bound")
    return strict_json(path.read_bytes())


def _load(environment, root):
    raw = environment.get(APPROVAL_SETTING)
    _require(isinstance(raw, str) and 0 < len(raw.encode("utf-8")) <= MAX_APPROVAL_BYTES,
             "approval_bound")
    document = strict_json(raw)
    expected = {
        "schema_version", "issued_at_utc", "worker_client_id", "worker_site_name",
        "sql_server", "sql_database", "running_build_sha256", "runtime_config_sha256",
        "watch_budget_sha256", "amendment", "baseline",
    }
    _require(type(document) is dict and set(document) == expected
             and type(document["schema_version"]) is int and document["schema_version"] == 1,
             "approval_schema")
    change = document["amendment"]
    _require(type(change) is dict and set(change) == {field.name for field in fields(MonthlyLimitAmendment)},
             "amendment_schema")
    amendment = MonthlyLimitAmendment(**change)
    _require(amendment.expected_limit_nanodollars == OLD_CAP
             and amendment.new_limit_nanodollars == NEW_CAP
             and amendment.expected_accounted_nanodollars == ORIGINAL_ACCOUNTED,
             "approved_amounts")
    _window(document, amendment, _now())
    try:
        identity = UUID(document["worker_client_id"])
    except (ValueError, TypeError, AttributeError):
        raise ContractError("budget_amendment_worker_identity") from None
    _require(identity.int and str(identity) == document["worker_client_id"], "worker_identity")
    _require(isinstance(document["worker_site_name"], str)
             and re.fullmatch(r"func-worker-[a-z0-9]{13}", document["worker_site_name"]),
             "worker_site")
    for field, setting in (
        ("worker_client_id", "AZURE_CLIENT_ID"), ("worker_site_name", "WEBSITE_SITE_NAME"),
        ("sql_server", "ITOPS_SQL_SERVER"), ("sql_database", "ITOPS_SQL_DATABASE"),
    ):
        _require(isinstance(document[field], str) and document[field]
                 and environment.get(setting) == document[field], "target_mismatch")
    _require(all(_hash(document[key]) for key in
                 ("running_build_sha256", "runtime_config_sha256", "watch_budget_sha256")),
             "approval_hash")
    build = require_running_build(document["running_build_sha256"], service="worker", root=root)
    runtime = _read_artifact(root, environment.get("ITOPS_RUNTIME_CONFIG_PATH"))
    watch_document = _read_artifact(root, ".runtime/watch-agent-budget.json")
    _require(type(runtime) is dict and "budget" in runtime
             and digest(runtime) == document["runtime_config_sha256"]
             and digest(watch_document) == document["watch_budget_sha256"], "artifact_mismatch")
    limits = BudgetLimits.parse(runtime["budget"])
    watch = validate_watch_budget(watch_document, limits)
    _require(limits.caps_enforced and limits.monthly_nanodollars == NEW_CAP
             and limits.policy_version == amendment.approval_id
             and limits.sha256 == amendment.policy_hash, "runtime_policy_mismatch")
    endpoint = project_endpoint(environment.get("ITOPS_PROJECT_ENDPOINT", ""))
    _require(digest(endpoint) == amendment.scope_key, "scope_mismatch")
    baseline = document["baseline"]
    _require(type(baseline) is dict and set(baseline) == {"scope", "workflows"}
             and type(baseline["scope"]) is dict and type(baseline["workflows"]) is dict
             and 1 <= len(baseline["workflows"]) <= MAX_BASELINE_WORKFLOWS,
             "baseline_schema")
    _require(all(isinstance(key, str) and re.fullmatch("[A-Za-z0-9_-]{1,128}", key)
                 and type(value) is dict for key, value in baseline["workflows"].items())
             and amendment.workflow_id not in baseline["workflows"], "baseline_workflows")
    return document, amendment, limits, watch, build


def _clock(ledger):
    with ledger._transaction() as cursor:
        return ledger._now(cursor)


def _snapshot(ledger, baseline, *, completed):
    workflows = {key: ledger.inspect_workflow(key, include_dispatches=True)
                 for key in sorted(baseline["workflows"])}
    expected_scope = dict(baseline["scope"])
    _require(type(expected_scope.get("workflow_count")) is int
             and expected_scope["workflow_count"] == len(workflows), "baseline_incomplete")
    if completed:
        expected_scope["workflow_count"] += 1
    scope = ledger.inspect_scope()
    _require(canonical(workflows) == canonical(baseline["workflows"])
             and all(value["status"] == "admitted" for value in workflows.values())
             and canonical(scope) == canonical(expected_scope), "baseline_drift")
    _require(not {"reserved", "overrun"} & set(scope["call_states"]), "unreconciled_attempts")
    return {"scope": scope, "workflows": workflows}


def _month(ledger, amendment, cap):
    month = ledger.inspect_month()
    _require(month["month_key"] == amendment.month_key
             and month["caps_enforced"] is True and month["policy_hash"] == ledger.limits.sha256
             and month["configured_limit_nanodollars"] == NEW_CAP
             and month["stored_limit_nanodollars"] == month["effective_limit_nanodollars"] == cap
             and month["accounted_nanodollars"] == ORIGINAL_ACCOUNTED, "monthly_baseline_drift")
    return month


def _empty_workflow(value, limits):
    _require(value["status"] == "admitted" and value["policy_hash"] == limits.sha256
             and value["api_calls"] == value["tool_calls"] == value["tokens_accounted"] == 0
             and value["accounted_nanodollars"] == 0 and value["call_states"] == {}
             and value["stop_reason"] is None
             and value["dispatch_diagnostic"] == {
                 "provider_calls_by_agent": {}, "recorded_dispatches_by_tool": {},
                 "meaning": "Provider accounting and dispatch attempts, not proof of successful stage outputs.",
             }, "amendment_workflow_not_empty")


def _apply(environment, root):
    _gates(environment)
    document, amendment, limits, watch_limits, build = _load(environment, root)
    factory = managed_identity_sql_factory(
        document["sql_server"], document["sql_database"], document["worker_client_id"])
    ledger = BudgetLedger(
        factory, limits, amendment.scope_key, monthly_limit_amendment=amendment,
        amendment_baseline=MonthlyAmendmentBaseline.parse(document["baseline"]))
    watch = BudgetLedger(factory, watch_limits, amendment.scope_key)
    _window(document, amendment, _clock(ledger))
    existing = ledger.inspect_workflow(amendment.workflow_id, include_dispatches=True)
    completed = existing["status"] == "admitted"
    if completed:
        _empty_workflow(existing, limits)
    _snapshot(ledger, document["baseline"], completed=completed)
    _month(ledger, amendment, NEW_CAP if completed else OLD_CAP)
    _gates(environment)
    _approval_unchanged(environment, document)
    require_running_build(document["running_build_sha256"], service="worker", root=root)
    _window(document, amendment, _clock(ledger))
    if not completed:
        ledger.open_workflow(amendment.workflow_id)
    chat_month, watch_month = (_month(store, amendment, NEW_CAP) for store in (ledger, watch))
    preserved = _snapshot(ledger, document["baseline"], completed=True)
    workflow = ledger.inspect_workflow(amendment.workflow_id, include_dispatches=True)
    _empty_workflow(workflow, limits)
    verified_at = _clock(ledger)
    _window(document, amendment, verified_at)
    _gates(environment)
    _approval_unchanged(environment, document)
    result = {
        "status": "verified", "action": "monthly_budget_amendment", "already_applied": completed,
        "approval_sha256": digest(document), "amendment": asdict(amendment),
        "scope_key": amendment.scope_key, "worker_build": build, "verified_at_utc": iso(verified_at),
        "chat_month": chat_month, "watch_month": watch_month, "scope": preserved["scope"],
        "prior_workflows": preserved["workflows"], "amendment_workflow": workflow,
        "historical_workflows_preserved": True, "original_accounted_nanodollars": ORIGINAL_ACCOUNTED,
        "runtime_config_sha256": document["runtime_config_sha256"],
        "watch_budget_sha256": document["watch_budget_sha256"], "model_calls_issued": 0,
    }
    LOGGER.info("budget_amendment_verified approval_sha256=%s already_applied=%s",
                result["approval_sha256"], completed)
    return result


def apply_pending_budget_amendment(environment=None, root=None):
    """Return None while disabled; enabled failures always propagate to the timer."""
    environment = os.environ if environment is None else environment
    enabled = environment.get("ITOPS_BUDGET_AMENDMENT_ENABLED", "false")
    if enabled == "false":
        return None
    try:
        _require(enabled == "true", "invalid_enable_flag")
        root = (Path(root) if root is not None else Path(__file__).resolve().parents[1]).resolve()
        return _apply(environment, root)
    except Exception as exc:
        reason = str(exc)
        reason = reason if re.fullmatch(r"budget_amendment_[a-z_]+", reason) else "dependency_failure"
        LOGGER.error("budget_amendment_failed reason=%s exception_type=%s", reason, type(exc).__name__)
        raise
