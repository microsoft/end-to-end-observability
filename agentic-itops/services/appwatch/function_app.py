"""App watch host (Story 94): collect-only timer plus an authenticated status route.

Package with scripts/package_appwatch.py. EasyAuth guards every route at the platform.
"""
from functools import lru_cache
import json
import logging
import os

import azure.functions as func

from agentic_itops.app_watch import Pack, status, tick
from agentic_itops.app_watch.runner import BlobStore, flag

app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)
LOGGER = logging.getLogger(__name__)
for _noisy in ("azure", "httpx"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)


@lru_cache(maxsize=1)
def credential():
    from azure.identity import ManagedIdentityCredential
    return ManagedIdentityCredential(client_id=os.environ["AZURE_CLIENT_ID"])


@lru_cache(maxsize=1)
def store():
    from azure.storage.blob import ContainerClient
    return BlobStore(ContainerClient(os.environ["ITOPS_APPWATCH_BLOB_ENDPOINT"],
                                     os.environ["ITOPS_APPWATCH_CONTAINER"], credential=credential()))


def pack():
    loaded = Pack.load(os.environ.get("ITOPS_APPWATCH_PACK", "zava-learning-v1"))
    expected = os.environ.get("ITOPS_APPWATCH_PACK_SHA256", "")
    if loaded.sha256 != expected:
        raise RuntimeError(f"pack hash {loaded.sha256[:12]} does not match the approved {expected[:12]}")
    return loaded


@app.timer_trigger(schedule="0 */5 * * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
def appwatch_tick(timer: func.TimerRequest) -> None:
    if not flag(os.environ, "ITOPS_APPWATCH_ENABLED"):
        return
    import httpx
    from agentic_itops.app_watch.source import AzureTransport
    with httpx.Client() as client:
        summary = tick(pack(), AzureTransport(credential(), client), store(),
                       reactive_enabled=flag(os.environ, "ITOPS_APPWATCH_REACTIVE_ENABLED"))
    LOGGER.info("appwatch tick %s", json.dumps(summary, sort_keys=True))


@app.route(route="appwatch/status", methods=["GET"])
def appwatch_status(req: func.HttpRequest) -> func.HttpResponse:
    try:
        body = status(store())
        body["pack_sha256"] = pack().sha256
        body["investigations"] = json.loads(store().get("investigations.json") or b"{}")
    except Exception as exc:  # status must explain, not crash
        body = {"error": type(exc).__name__, "detail": str(exc)[:300]}
    return func.HttpResponse(json.dumps(body, sort_keys=True), mimetype="application/json")


@app.timer_trigger(schedule="30 * * * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
def appwatch_investigate(timer: func.TimerRequest) -> None:
    """Same 9 registered Foundry agents over queued candidates; read-only, budget-capped."""
    if not (flag(os.environ, "ITOPS_APPWATCH_ENABLED") and flag(os.environ, "ITOPS_APPWATCH_REACTIVE_ENABLED")):
        return
    from pathlib import Path
    from agentic_itops.app_watch.investigate import investigate_pending, live_run
    root, watched = Path(__file__).parent, pack()
    outcomes = investigate_pending(
        store(), lambda: live_run(root, store(), watched, credential(), os.environ, LOGGER.info)[0],
        daily_max=int(os.environ.get("ITOPS_APPWATCH_DAILY_MAX", "100")),
        dedupe_minutes=int(os.environ.get("ITOPS_APPWATCH_DEDUPE_MINUTES", "60")), time_budget_seconds=600)
    if outcomes:
        LOGGER.info("appwatch investigate %s", json.dumps(outcomes, sort_keys=True))


class _ReplayStore:
    """Replay keeps its own detector state so it never suppresses or is suppressed by live ticks."""

    def __init__(self, inner):
        self.inner = inner

    def _name(self, name):
        return "replay/state.json" if name == "state.json" else name

    def get(self, name):
        return self.inner.get(self._name(name))

    def put(self, name, content):
        self.inner.put(self._name(name), content)

    def list(self, prefix):
        return self.inner.list(prefix)


@app.timer_trigger(schedule="0 0 0 1 1 *", arg_name="timer", run_on_startup=False, use_monitor=False)
def appwatch_replay(timer: func.TimerRequest) -> None:
    """Operator test aid, run via the admin API: one tick at ITOPS_APPWATCH_REPLAY_AT over real history."""
    at = os.environ.get("ITOPS_APPWATCH_REPLAY_AT", "").strip()
    if not at or not flag(os.environ, "ITOPS_APPWATCH_ENABLED"):
        LOGGER.info("appwatch replay skipped (no ITOPS_APPWATCH_REPLAY_AT or watch disabled)")
        return
    from datetime import datetime
    import httpx
    from agentic_itops.app_watch.pack import canonical
    from agentic_itops.app_watch.source import AzureTransport
    apps = {a.strip() for a in os.environ.get("ITOPS_APPWATCH_REPLAY_APPS", "").split(",") if a.strip()}
    replay = _ReplayStore(store())
    replay.put("state.json", b"{}")
    with httpx.Client() as client:
        summary = tick(pack(), AzureTransport(credential(), client), replay,
                       now=datetime.fromisoformat(at.replace("Z", "+00:00")),
                       reactive_enabled=flag(os.environ, "ITOPS_APPWATCH_REACTIVE_ENABLED"))
    for candidate_id in summary["candidates"]:
        name = f"candidates/{candidate_id}.json"
        candidate = json.loads(store().get(name))
        candidate["replay_of"] = at
        if apps and candidate["app"] not in apps:
            candidate["status"] = "recorded"
        store().put(name, canonical(candidate))
    LOGGER.info("appwatch replay %s", json.dumps(summary, sort_keys=True))


@app.route(route="health", methods=["GET"])
def health(req: func.HttpRequest) -> func.HttpResponse:
    return func.HttpResponse('{"status":"ok"}', mimetype="application/json")
