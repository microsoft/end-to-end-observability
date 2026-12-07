"""Read-only collection: fixed pack queries against Log Analytics and Azure Resource Graph."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol

import httpx

from .pack import Pack

ROW_LIMIT = 5000
MAX_BYTES = 8_000_000


class SourceError(RuntimeError):
    pass


class Credential(Protocol):
    def get_token(self, *scopes: str) -> Any: ...


class Transport(Protocol):
    def logs(self, workspace_id: str, query: str) -> list[dict[str, Any]]: ...
    def graph(self, subscription_id: str, query: str) -> list[dict[str, Any]]: ...


def rows_from_tables(payload: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or payload.get("error"):
        raise SourceError("Log Analytics returned an error or partial result")
    tables = payload.get("tables") or []
    if len(tables) != 1:
        raise SourceError("expected exactly one result table")
    names = [c["name"] for c in tables[0]["columns"]]
    rows = tables[0]["rows"]
    if len(rows) >= ROW_LIMIT:
        raise SourceError("row limit reached; narrow the window")
    return [dict(zip(names, row)) for row in rows]


class AzureTransport:
    def __init__(self, credential: Credential, client: httpx.Client):
        self.credential, self.client = credential, client

    def _post(self, url: str, scope: str, body: dict[str, Any]) -> dict[str, Any]:
        token = self.credential.get_token(scope).token
        response = self.client.post(url, json=body, timeout=70, follow_redirects=False,
                                    headers={"Authorization": f"Bearer {token}", "Prefer": "wait=60"})
        if response.status_code != 200:
            raise SourceError(f"HTTP {response.status_code} from {url.split('/')[2]}: {response.text[:300]}")
        if len(response.content) > MAX_BYTES:
            raise SourceError("response too large")
        return response.json()

    def logs(self, workspace_id: str, query: str) -> list[dict[str, Any]]:
        return rows_from_tables(self._post(
            f"https://api.loganalytics.azure.com/v1/workspaces/{workspace_id}/query",
            "https://api.loganalytics.io/.default", {"query": query}))

    def graph(self, subscription_id: str, query: str) -> list[dict[str, Any]]:
        payload = self._post(
            "https://management.azure.com/providers/Microsoft.ResourceGraph/resources?api-version=2022-10-01",
            "https://management.azure.com/.default",
            {"subscriptions": [subscription_id], "query": query, "options": {"resultFormat": "objectArray"}})
        data = payload.get("data")
        if not isinstance(data, list):
            raise SourceError("Resource Graph returned no data array")
        return data


def collect(pack: Pack, transport: Transport, start: datetime, end: datetime) -> dict[str, Any]:
    """Run every pack query; a failed query is recorded, never silently dropped."""
    signals: dict[str, list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}
    for name, query in pack.queries(start, end).items():
        try:
            signals[name] = transport.logs(pack.document["workspace_id"], query)
        except (SourceError, httpx.HTTPError) as exc:
            errors[name] = str(exc)[:300]
    context: dict[str, list[dict[str, Any]]] = {}
    for name, query in pack.arg_queries(end).items():
        try:
            context[name] = transport.graph(pack.document["subscription_id"], query)
        except (SourceError, httpx.HTTPError) as exc:
            errors[name] = str(exc)[:300]
    return {"signals": signals, "context": context, "errors": errors}
