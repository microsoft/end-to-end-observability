"""One app-watch tick: collect -> redact -> detect -> persist snapshot and candidates.

Reactive investigation is a later wave; here candidates are only recorded.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from typing import Any, Mapping, Protocol

from . import redact
from .detect import candidates as build_candidates, detect
from .pack import OVERLAY, Pack, canonical, iso, sha256
from .source import Transport, collect


class Store(Protocol):
    def get(self, name: str) -> bytes | None: ...
    def put(self, name: str, content: bytes) -> None: ...


class MemoryStore:
    def __init__(self):
        self.items: dict[str, bytes] = {}

    def get(self, name: str) -> bytes | None:
        return self.items.get(name)

    def put(self, name: str, content: bytes) -> None:
        self.items[name] = content

    def list(self, prefix: str) -> list[str]:
        return sorted(name for name in self.items if name.startswith(prefix))


class BlobStore:
    def __init__(self, container_client):
        self.container = container_client

    def list(self, prefix: str) -> list[str]:
        return sorted(blob.name for blob in self.container.list_blobs(name_starts_with=prefix))

    def get(self, name: str) -> bytes | None:
        from azure.core.exceptions import ResourceNotFoundError
        try:
            return self.container.download_blob(name).readall()
        except ResourceNotFoundError:
            return None

    def put(self, name: str, content: bytes) -> None:
        self.container.upload_blob(name, content, overwrite=True)


def _changes(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for item in items:
        changes = item.get("changes") if isinstance(item.get("changes"), dict) else {}
        out.append({**{k: item.get(k) for k in ("changedAt", "target", "changeType", "changedBy")},
                    "changes": {path: {"before": str(v.get("previousValue"))[:200], "after": str(v.get("newValue"))[:200]}
                                for path, v in list(changes.items())[:20] if isinstance(v, dict)}})
    return out


def tick(pack: Pack, transport: Transport, store: Store, now: datetime | None = None, *,
         reactive_enabled: bool = False) -> dict[str, Any]:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    start, end = pack.window(now)
    raw = collect(pack, transport, start, end)
    signals = redact.scrub(raw["signals"])
    alerts = redact.scrub(raw["context"].get("alerts", []))
    changes = redact.scrub(_changes(raw["context"].get("changes", [])))
    findings = detect(pack, signals, start, end)
    state = json.loads(store.get("state.json") or b"{}")
    found = build_candidates(pack, findings, alerts, state, now)
    snapshot = {
        "schema": "appwatch-snapshot-v1", "pack_id": pack.id, "pack_sha256": pack.sha256,
        "domain": pack.document["domain"], "window": {"start": iso(start), "end": iso(end)},
        "collected_at": iso(now), "signals": signals, "alerts": alerts, "changes": changes,
        "console_samples": signals.pop("console_samples", []), "errors": raw["errors"],
        "findings": findings, **OVERLAY,
    }
    body = canonical(snapshot)
    snapshot_sha = sha256(snapshot)
    snapshot_name = f"snapshots/{end:%Y/%m/%d/%H%M}-{snapshot_sha[:12]}.json"
    store.put(snapshot_name, body)
    for candidate in found:
        candidate.update({"schema": "appwatch-candidate-v1", "pack_id": pack.id, "domain": pack.document["domain"],
                          "created_at": iso(now), "evidence": {"snapshot": snapshot_name, "sha256": snapshot_sha},
                          "changes": changes[:10],
                          "status": "queued" if reactive_enabled else "recorded", **OVERLAY})
        store.put(f"candidates/{candidate['candidate_id']}.json", canonical(candidate))
    summary = {
        "at": iso(now), "window": snapshot["window"], "snapshot": snapshot_name,
        "rows": {k: len(v) for k, v in signals.items()}, "alerts": len(alerts), "changes": len(changes),
        "findings": len(findings), "candidates": [c["candidate_id"] for c in found], "errors": raw["errors"],
    }
    state["last_tick"] = summary
    state.setdefault("recent_candidates", [])
    state["recent_candidates"] = ([{"id": c["candidate_id"], "app": c["app"], "trigger": c["trigger"],
                                    "severity": c["severity"], "at": iso(now), "status": c["status"]}
                                   for c in found] + state["recent_candidates"])[:50]
    store.put("state.json", canonical(state))
    return summary


def flag(environment: Mapping[str, str], name: str) -> bool:
    return environment.get(name, "false").strip().lower() == "true"


def status(store: Store, environment: Mapping[str, str] = os.environ) -> dict[str, Any]:
    state = json.loads(store.get("state.json") or b"{}")
    return {"enabled": flag(environment, "ITOPS_APPWATCH_ENABLED"),
            "reactive_enabled": flag(environment, "ITOPS_APPWATCH_REACTIVE_ENABLED"),
            "pack_id": environment.get("ITOPS_APPWATCH_PACK", ""),
            "monthly_usd_cap": environment.get("ITOPS_APPWATCH_MONTHLY_USD", ""),
            "last_tick": state.get("last_tick"), "recent_candidates": state.get("recent_candidates", [])[:10],
            **OVERLAY}
