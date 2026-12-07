"""Signal pack: a versioned, hashed set of fixed KQL/ARG templates for one app domain.

Only these templates ever run against the target workspace; there is no free-form KQL.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any
from uuid import UUID

PACKS = Path(__file__).with_name("packs")
EXCLUDED_TABLES = ("AppGenAIContent",)
OVERLAY = {"IsSynthetic": False, "DataClass": "real-nonprod", "OperationalUse": "advisory",
           "execution_allowed": False}
SIGNALS = ("requests", "dependencies", "exceptions", "containers", "console", "gateway")


class PackError(ValueError):
    pass


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sha256(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _kql_str(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._\-/]+", value):
        raise PackError("pack identifiers must be plain names")
    return "'" + value + "'"


@dataclass(frozen=True)
class Pack:
    document: dict[str, Any]

    @classmethod
    def load(cls, pack_id: str = "zava-learning-v1") -> "Pack":
        if not re.fullmatch(r"[a-z0-9-]+", pack_id):
            raise PackError("invalid pack id")
        pack = cls(json.loads((PACKS / f"{pack_id}.json").read_text(encoding="utf-8")))
        pack.validate()
        return pack

    def validate(self) -> None:
        d = self.document
        UUID(d["workspace_id"])
        UUID(d["subscription_id"])
        _kql_str(d["resource_group"])
        if d.get("data_class") != "real-nonprod":
            raise PackError("app watch packs are real-nonprod only")
        for name in ("bin_minutes", "window_bins", "baseline_bins", "consecutive_bins",
                     "ingestion_lag_minutes", "cooldown_minutes"):
            if type(d[name]) is not int or d[name] < 1:
                raise PackError(f"{name} must be a positive integer")
        if d["consecutive_bins"] > d["window_bins"] or d["baseline_bins"] > 576:
            raise PackError("bin bounds are invalid")
        if set(d["signals"]) != set(SIGNALS) - {"console"}:
            raise PackError("pack must configure exactly the supported signals")

    @property
    def id(self) -> str:
        return self.document["pack_id"]

    @property
    def sha256(self) -> str:
        return sha256(self.document)

    @property
    def bin(self) -> timedelta:
        return timedelta(minutes=self.document["bin_minutes"])

    def resource_id(self, name: str) -> str:
        types = self.document.get("resource_types", {})
        kind = types.get(name, types.get("default", "Microsoft.App/containerApps"))
        return (f"/subscriptions/{self.document['subscription_id']}/resourceGroups/"
                f"{self.document['resource_group']}/providers/{kind}/{name}")

    def settings(self, signal: str) -> dict[str, Any]:
        return self.document["signals"]["containers" if signal == "console" else signal]

    def window(self, now: datetime) -> tuple[datetime, datetime]:
        now = now.astimezone(timezone.utc)
        lagged = now - timedelta(minutes=self.document["ingestion_lag_minutes"])
        seconds = int(self.bin.total_seconds())
        end = datetime.fromtimestamp(int(lagged.timestamp()) // seconds * seconds, timezone.utc)
        return end - self.bin * self.document["baseline_bins"], end

    def queries(self, start: datetime, end: datetime) -> dict[str, str]:
        b = f"{self.document['bin_minutes']}m"
        time = f"| where TimeGenerated >= datetime({iso(start)}) and TimeGenerated < datetime({iso(end)})"
        app = ("| extend app = iff(AppRoleInstance contains '--', "
               "tostring(split(AppRoleInstance, '--')[0]), AppRoleName)")
        queries = {
            "requests": "\n".join((
                "AppRequests", time, app,
                "| summarize n = count(), failed = countif(toint(ResultCode) >= 500 or ResultCode == '0'),",
                f"    p95 = percentile(DurationMs, 95) by app, bin = bin(TimeGenerated, {b})",
            )),
            "dependencies": "\n".join((
                "AppDependencies", time, app,
                "| extend target = tostring(split(Target, ':')[0])",
                "| summarize n = count(), failed = countif(Success == false)",
                f"    by app, category = DependencyType, target, bin = bin(TimeGenerated, {b})",
            )),
            "exceptions": "\n".join((
                "union isfuzzy=true (datatable(TimeGenerated: datetime, AppRoleName: string,",
                "    AppRoleInstance: string, ExceptionType: string)[]), AppExceptions", time, app,
                f"| summarize n = count() by app, category = ExceptionType, bin = bin(TimeGenerated, {b})",
            )),
            "containers": "\n".join((
                "ContainerAppSystemLogs_CL", time, "| where Type_s == 'Warning'",
                f"| summarize n = count() by app = ContainerAppName_s, category = Reason_s, bin = bin(TimeGenerated, {b})",
            )),
            "console": "\n".join((
                "ContainerAppConsoleLogs_CL", time,
                "| where Log_s has_any ('error', 'exception', 'fatal', 'timeout', 'refused')",
                "    or Log_s matches regex @'status=5[0-9][0-9]'",
                f"| summarize n = count() by app = ContainerAppName_s, bin = bin(TimeGenerated, {b})",
            )),
            "console_samples": "\n".join((
                "ContainerAppConsoleLogs_CL",
                f"| where TimeGenerated >= datetime({iso(end - self.bin * self.document['window_bins'])})"
                f" and TimeGenerated < datetime({iso(end)})",
                "| where Log_s has_any ('error', 'exception', 'fatal', 'timeout', 'refused')",
                "    or Log_s matches regex @'status=5[0-9][0-9]'",
                "| extend signature = substring(replace_regex(Log_s, @'[0-9]+', '#'), 0, 160)",
                "| summarize n = count() by app = ContainerAppName_s, signature",
                "| order by n desc | take 30",
            )),
            "gateway": "\n".join((
                "union isfuzzy=true (datatable(TimeGenerated: datetime, Category: string)[]), AzureDiagnostics",
                time, "| where Category == 'ApplicationGatewayAccessLog'",
                "| extend status = toint(column_ifexists('httpStatus_d', real(null))),",
                "    app = tostring(column_ifexists('host_s', ''))",
                f"| summarize n = count(), failed = countif(status >= 500) by app, bin = bin(TimeGenerated, {b})",
            )),
        }
        for query in queries.values():
            if any(table in query for table in EXCLUDED_TABLES):
                raise PackError("excluded table referenced")
        return queries

    def arg_queries(self, end: datetime) -> dict[str, str]:
        sub, rg = _kql_str(self.document["subscription_id"]), _kql_str(self.document["resource_group"])
        return {
            "alerts": "\n".join((
                "alertsmanagementresources",
                "| where type =~ 'microsoft.alertsmanagement/alerts'",
                f"| where subscriptionId == {sub} and tostring(properties.essentials.targetResourceGroup) =~ {rg}",
                "| where tostring(properties.essentials.monitorCondition) == 'Fired'",
                f"| where todatetime(properties.essentials.startDateTime) >= datetime({iso(end - timedelta(hours=2))})",
                "| project alertId = id, alertName = name, severity = tostring(properties.essentials.severity),",
                "    alertRule = tostring(properties.essentials.alertRule),",
                "    startedAt = todatetime(properties.essentials.startDateTime),",
                "    target = tostring(properties.essentials.targetResource),",
                "    alertState = tostring(properties.essentials.alertState)",
                "| order by startedAt desc | take 20",
            )),
            "changes": "\n".join((
                "resourcechanges",
                f"| where subscriptionId == {sub}",
                "| extend target = tostring(properties.targetResourceId),",
                "    changedAt = todatetime(properties.changeAttributes.timestamp)",
                f"| where target has {_kql_str('/resourceGroups/' + self.document['resource_group'] + '/')}",
                f"| where changedAt >= datetime({iso(end - timedelta(hours=6))})",
                "| project changedAt, target, changeType = tostring(properties.changeType),",
                "    changedBy = tostring(properties.changeAttributes.changedBy), changes = properties.changes",
                "| order by changedAt desc | take 30",
            )),
        }
