"""Deterministic detectors over binned signal rows. Pure functions; no I/O."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from statistics import median
from typing import Any

from .pack import Pack, iso, sha256

KEYS = {"requests": ("app",), "dependencies": ("app", "category", "target"), "exceptions": ("app", "category"),
        "containers": ("app", "category"), "console": ("app",), "gateway": ("app",)}
SEVERITY = {"requests": "high", "gateway": "high", "dependencies": "high", "containers": "medium",
            "exceptions": "medium", "console": "medium"}


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def _series(rows: list[dict[str, Any]], keys: tuple[str, ...]) -> dict[tuple, dict[str, dict]]:
    grouped: dict[tuple, dict[str, dict]] = defaultdict(dict)
    for row in rows:
        entity = tuple(str(row.get(k) or "") for k in keys)
        if entity[0]:
            grouped[entity][str(row["bin"])[:19]] = row
    return grouped


def _breach(signal: str, row: dict[str, Any], baseline: list[dict[str, Any]], cfg: dict[str, Any]):
    n = float(row.get("n") or 0)
    if signal in ("requests", "gateway"):
        if n < cfg["min_requests"]:
            return None
        rate = float(row.get("failed") or 0) / n
        rates = [float(b.get("failed") or 0) / float(b["n"]) for b in baseline if float(b.get("n") or 0) >= cfg["min_requests"]]
        limit = max(cfg["failure_rate_floor"], _pct(rates, 0.95) * cfg.get("failure_rate_multiplier", 1.0))
        if rate > limit:
            return {"metric": "failure_rate", "value": round(rate, 4), "limit": round(limit, 4), "n": int(n)}
        if signal == "requests" and row.get("p95") is not None:
            p95s = [float(b["p95"]) for b in baseline if b.get("p95") is not None]
            limit = max(cfg["p95_floor_ms"], (median(p95s) if p95s else 0.0) * cfg["p95_multiplier"])
            if float(row["p95"]) > limit:
                return {"metric": "p95_ms", "value": round(float(row["p95"]), 1), "limit": round(limit, 1), "n": int(n)}
        return None
    if signal == "dependencies":
        failed = float(row.get("failed") or 0)
        rate = failed / n if n else 0.0
        if failed >= cfg["min_failures"] and rate > cfg["failure_rate_floor"]:
            return {"metric": "failure_rate", "value": round(rate, 4), "limit": cfg["failure_rate_floor"], "n": int(n)}
        return None
    minimum, multiplier = {
        "exceptions": (cfg.get("min_count"), cfg.get("multiplier")),
        "containers": (cfg.get("min_warning_events"), cfg.get("warning_multiplier")),
        "console": (cfg.get("console_error_min"), cfg.get("console_error_multiplier")),
    }[signal]
    mean = sum(float(b.get("n") or 0) for b in baseline) / len(baseline) if baseline else 0.0
    limit = max(float(minimum), mean * multiplier)
    if n >= limit:
        return {"metric": "count", "value": int(n), "limit": round(limit, 2), "n": int(n)}
    return None


def detect(pack: Pack, signals: dict[str, list[dict[str, Any]]], start: datetime, end: datetime) -> list[dict]:
    """Findings for entities that breach in every one of the last `consecutive_bins` closed bins."""
    step, need = pack.bin, pack.document["consecutive_bins"]
    all_bins = []
    at = start
    while at < end:
        all_bins.append(iso(at)[:19])
        at += step
    current, history = all_bins[-need:], all_bins[:-need]
    findings = []
    for signal, keys in KEYS.items():
        cfg = pack.settings(signal)
        for entity, by_bin in sorted(_series(signals.get(signal, []), keys).items()):
            zero = {"n": 0, "failed": 0}
            baseline = [by_bin.get(b, zero) for b in history]
            if signal in ("requests", "gateway", "dependencies"):
                baseline = [b for b in baseline if b.get("n")]
            hits = [_breach(signal, by_bin.get(b, zero), baseline, cfg) for b in current]
            if all(hits):
                findings.append({
                    "signal": signal, "entity": dict(zip(keys, entity)), "app": entity[0],
                    "severity": SEVERITY[signal], "bins": current, "evidence": hits,
                    "baseline_bins": len(baseline),
                })
    return findings


def candidates(pack: Pack, findings: list[dict], alerts: list[dict], state: dict[str, Any],
               now: datetime) -> list[dict]:
    """Turn findings and fired alerts into deduplicated candidates; updates `state` in place."""
    cooldown = timedelta(minutes=pack.document["cooldown_minutes"])
    last: dict[str, str] = state.setdefault("last_candidate", {})
    seen_alerts: list[str] = state.setdefault("seen_alerts", [])
    out = []
    by_app: dict[str, list[dict]] = defaultdict(list)
    for finding in findings:
        by_app[finding["app"]].append(finding)
    for alert in alerts:
        if alert.get("alertId") in seen_alerts:
            continue
        seen_alerts.append(alert["alertId"])
        out.append({"trigger": "alert", "app": _alert_app(alert, pack), "severity": _alert_severity(alert),
                    "alert": alert, "findings": findings})
    for app, items in sorted(by_app.items()):
        previous = last.get(app)
        if previous and now - datetime.fromisoformat(previous.replace("Z", "+00:00")) < cooldown:
            continue
        if out and out[0]["trigger"] == "alert":
            last[app] = iso(now)  # already attached to this tick's alert candidate
            continue
        rank = {"high": 0, "medium": 1, "low": 2}
        out.append({"trigger": "detector", "app": app,
                    "severity": min((f["severity"] for f in items), key=rank.get), "findings": items})
    for c in out:
        last[c["app"]] = iso(now)
        c["candidate_id"] = sha256([pack.id, c["trigger"], c["app"], c.get("alert", {}).get("alertId"),
                                    [f["signal"] for f in c["findings"]], iso(now)])[:24]
    state["seen_alerts"] = seen_alerts[-200:]
    return out


def _alert_app(alert: dict[str, Any], pack: Pack) -> str:
    rule = str(alert.get("alertRule") or "").rstrip("/").split("/")[-1] or str(alert.get("alertName") or "unknown")
    return pack.document.get("alert_apps", {}).get(rule, rule)


def _alert_severity(alert: dict[str, Any]) -> str:
    return {"Sev0": "high", "Sev1": "high", "Sev2": "medium"}.get(str(alert.get("severity")), "low")
