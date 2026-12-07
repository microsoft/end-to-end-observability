"""Pipeline health for the Monitor page. Every source degrades to 'unavailable', never raises."""
from __future__ import annotations

import logging
import time

import httpx

LOGGER = logging.getLogger(__name__)
CACHE_SECONDS = 60
ERROR_CACHE_SECONDS = 10
# The simulator can take ~30 s to cold-start; gunicorn's worker timeout is 120 s.
SIMULATOR_TIMEOUT = httpx.Timeout(35.0, connect=10.0)


class Monitor:
    def __init__(self, environment, *, reactive=None, agent=None, simulator=None):
        self.environment = environment
        self.reactive = reactive or {}
        self.agent = agent
        self.simulator = simulator
        self.cache = None
        self.errors = {}

    @classmethod
    def from_environment(cls, environment):
        origin, scope = environment.get("ITOPS_WORKER_ORIGIN"), environment.get("ITOPS_WORKER_TOKEN_SCOPE")
        reactive, agent = {}, None
        if origin and scope:
            from ..service_runtime import _identity
            from ..service_watch_agent import RemoteWatchAgent
            from ..service_watch_reactive import RemoteWatchReactive
            from ..watch_scopes import WATCH_IDS

            credential = _identity(environment, read_timeout=30)
            client = httpx.Client(transport=httpx.HTTPTransport(retries=0))
            reactive = {w: RemoteWatchReactive(origin, scope, credential, client, watch_id=w) for w in WATCH_IDS}
            agent = RemoteWatchAgent(origin, scope, credential, client)
        return cls(environment, reactive=reactive, agent=agent,
                   simulator=environment.get("ITOPS_SIMULATOR_ORIGIN"))

    def _safe(self, label, function):
        try:
            return function()
        except Exception as exc:  # noqa: BLE001 - display only
            LOGGER.warning("monitor_source_unavailable source=%s type=%s", label, type(exc).__name__)
            self.errors[label] = type(exc).__name__
            return None

    def snapshot(self):
        if self.cache:
            ttl = ERROR_CACHE_SECONDS if self.cache[1]["errors"] else CACHE_SECONDS
            if time.monotonic() - self.cache[0] < ttl:
                return self.cache[1]
        self.errors = {}
        watches = []
        for watch_id, remote in self.reactive.items():
            status = self._safe("reactive_status", lambda r=remote: r.invoke("status", {}).get("data", {}))
            runs = self._safe("reactive_runs", lambda r=remote: r.invoke(
                "investigations", {"limit": 20}).get("data", {}).get("investigations", []))
            watches.append({"watch_id": watch_id, "status": status, "runs": sorted(
                runs or [], key=lambda r: r.get("created_at") or "", reverse=True)[:6]})
        budget = None
        if self.agent:
            data = self._safe("agent_status", lambda: self.agent.invoke("status", {}).get("data", {}))
            if data and isinstance(data.get("budget"), dict):
                b = data["budget"]
                budget = {"spent_usd": (b.get("accounted_nanodollars") or 0) / 1e9,
                          "cap_usd": (b.get("monthly_nanodollars") or 200e9) / 1e9}
        source = None
        if self.simulator:
            def read():
                demo = httpx.get(self.simulator.rstrip("/") + "/api/v2/demo", timeout=SIMULATOR_TIMEOUT).raise_for_status().json()
                return {k: demo.get(k) for k in ("running", "ready", "phase", "session_id")}
            source = self._safe("simulator", read)
        value = {"watches": watches, "budget": budget, "source": source, "errors": dict(self.errors),
                 "simulator_configured": bool(self.simulator)}
        self.cache = (time.monotonic(), value)
        return value
