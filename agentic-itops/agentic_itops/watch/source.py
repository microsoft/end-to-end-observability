"""One fixed ingestion-time query across all runs; no interactive catalog."""
from dataclasses import dataclass
from datetime import datetime
import unicodedata
from uuid import UUID

from ..consumer.contracts import (
    COLUMNS, ContractError, Observation, ProducerScope, canonical, iso,
    source_validator, strict_json, utc,
)
from ..consumer.logs import IncompleteQuery, QueryRecord, WindowTooLarge


@dataclass(frozen=True)
class WatchBatch:
    start: datetime
    end: datetime
    records: tuple[QueryRecord, ...]
    received_rows: int


class WatchSource:
    def __init__(self, producer: ProducerScope, workspace_id: str, transport):
        if not isinstance(producer, ProducerScope) or not callable(getattr(transport, "query", None)):
            raise ContractError("watch_source_dependency_invalid")
        try:
            workspace = UUID(workspace_id)
            if not workspace.int:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise ContractError("watch_workspace_invalid") from None
        self.producer, self.workspace_id, self.transport = producer, str(workspace), transport

    def read(self, start, end, *, max_rows=2000, max_response_bytes=4_000_000):
        start, end = utc(start), utc(end)
        if not 0 < (end - start).total_seconds() <= 1200:
            raise ContractError("watch_source_interval_invalid")
        if type(max_rows) is not int or not 1 <= max_rows <= 5000:
            raise ContractError("watch_source_limit_invalid")
        if type(max_response_bytes) is not int or not 1024 <= max_response_bytes <= 8_000_000:
            raise ContractError("watch_source_limit_invalid")
        query = "\n".join((
            "EnergyObservations_CL",
            '| where Surface == "midstream"',
            "| extend _IngestedAt = ingestion_time()",
            f"| where isnull(_IngestedAt) or (_IngestedAt >= datetime({iso(start)})",
            f"    and _IngestedAt < datetime({iso(end)}))",
            "| project " + ", ".join(COLUMNS) + ", _IngestedAt",
            "| order by _IngestedAt asc, RunId asc, EventId asc",
            f"| take {max_rows + 1}",
        ))
        try:
            payload = self.transport.query(self.workspace_id, query)
        except WindowTooLarge:
            raise WindowTooLarge("watch_source_oversized") from None
        except Exception:
            raise IncompleteQuery("watch_source_unavailable") from None
        try:
            return self._decode(payload, start, end, max_rows, max_response_bytes)
        except (IncompleteQuery, WindowTooLarge):
            raise
        except (ContractError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
            raise IncompleteQuery("watch_source_invalid") from None

    def _decode(self, payload, start, end, max_rows, byte_limit):
        if (type(payload) is not dict or set(payload) - {"tables", "error"}
                or payload.get("error") is not None):
            raise IncompleteQuery("watch_source_incomplete")
        if len(canonical(payload)) > byte_limit:
            raise WindowTooLarge("watch_source_oversized")
        tables = payload.get("tables")
        if type(tables) is not list or len(tables) != 1 or type(tables[0]) is not dict:
            raise IncompleteQuery("watch_source_table_invalid")
        table = tables[0]
        if (set(table) - {"name", "columns", "rows"}
                or table.get("name", "PrimaryResult") != "PrimaryResult"):
            raise IncompleteQuery("watch_source_table_invalid")
        columns, rows = table.get("columns"), table.get("rows")
        if type(columns) is not list or type(rows) is not list:
            raise IncompleteQuery("watch_source_table_invalid")
        if len(rows) > max_rows:
            raise WindowTooLarge("watch_source_oversized")
        expected = {name: source_validator().schema["properties"][name]["x-log-analytics-type"]
                    for name in COLUMNS}
        expected["_IngestedAt"] = "datetime"
        names = []
        for column in columns:
            if type(column) is not dict or set(column) != {"name", "type"}:
                raise IncompleteQuery("watch_source_schema_invalid")
            name, kind = column["name"], column["type"]
            if (type(name) is not str or name not in expected or name in names
                    or (kind != expected[name] and not (kind == "bool" and expected[name] == "boolean"))):
                raise IncompleteQuery("watch_source_schema_invalid")
            names.append(name)
        if set(names) != set(expected):
            raise IncompleteQuery("watch_source_schema_invalid")
        records = []
        for row in rows:
            if type(row) is not list or len(row) != len(names):
                raise IncompleteQuery("watch_source_row_invalid")
            value = dict(zip(names, row))
            ingested_at = utc(value.pop("_IngestedAt"))
            for field in ("Payload", "Context"):
                if type(value[field]) is str:
                    value[field] = strict_json(value[field])
            observation = Observation.parse(self.producer, value)
            if (value["Surface"] != "midstream" or value["Domain"] != "midstream"
                    or not start <= ingested_at < end):
                raise IncompleteQuery("watch_source_scope_invalid")
            if (len(value["RunId"]) > 256 or any(
                    unicodedata.category(char).startswith("C") for char in value["RunId"])):
                raise IncompleteQuery("watch_source_identity_invalid")
            # Keep conflicting EventId deliveries intact; the transactional ledger
            # records both hashes before reporting a conflict.
            records.append(QueryRecord(observation, ingested_at))
        records.sort(key=lambda item: (
            item.ingested_at, item.observation.event_key, item.observation.sha256))
        return WatchBatch(start, end, tuple(records), len(rows))
