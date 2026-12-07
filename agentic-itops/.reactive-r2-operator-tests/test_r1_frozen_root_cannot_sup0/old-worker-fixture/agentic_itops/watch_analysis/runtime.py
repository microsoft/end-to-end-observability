"""Read-only analytical facade and an independent, source-bound worker factory."""
from dataclasses import fields

from ..consumer.contracts import ContractError, Observation, digest, strict_json, utc
from ..consumer.storage_contract import IntegrityConflict
from ..hosting import _required, verify_sql_native_runtime
from ..service_watch import flag, load_watch_configuration
from .analytics import analyze_snapshot
from .config import WatchAnalysisConfig
from .pack import WatchPack
from .runner import WatchAnalysisRunner
from .store import SqlServerWatchAnalysisStore

SAFETY = {"IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False}


class WatchAnalysisBackend:
    def __init__(self, config, store, runner):
        self.config, self.store, self.runner = config, store, runner

    def tick(self):
        return self.runner.tick()

    def _snapshot(self, snapshot_id):
        value = self.store.read_snapshot(self.config, snapshot_id)
        if value is None:
            raise KeyError("unknown_snapshot")
        if (value["watch_id"] != self.config.watch_id or value["producer_key"] != self.config.producer.key
                or value["source_policy_identity"] != self.config.watch_config.identity
                or value["schema_version"] != "watch-analysis-snapshot-v1"
                or any(value.get(key) != expected for key, expected in SAFETY.items())):
            raise IntegrityConflict("watch_analysis_snapshot_scope_differs")
        return value

    def _replay(self, body):
        snapshot = self._snapshot(body["snapshot_id"])
        revision = self.store.read_result(self.config, snapshot["run_id"], body["revision_id"])
        if revision is None:
            raise KeyError("unknown_revision")
        if (revision["snapshot_id"] != body["snapshot_id"]
                or revision["pack_identity"] != self.config.pack_identity):
            raise IntegrityConflict("watch_analysis_revision_or_pack_differs")
        result = analyze_snapshot(
            self.config.producer, snapshot["rows"], watch_id=self.config.watch_id,
            run_id=snapshot["run_id"], baseline_start=utc(snapshot["baseline_start"]),
            reference_time=utc(revision["reference_time"]), pack=self.config.pack)
        if result != revision["result"] or result["evidence_sha256"] != snapshot["evidence_sha256"]:
            raise IntegrityConflict("watch_analysis_replay_differs")
        return snapshot, revision, result

    def invoke(self, operation, body):
        from ..service_watch_analysis import validate_request

        validate_request(operation, body)
        config = self.config
        if operation == "status":
            return {**self.store.status(config), "pack_id": config.pack.pack_id,
                    "pack_version": config.pack.version, "approved_pack_sha256": config.pack_identity}
        if operation == "findings":
            value = self.store.list_findings(config, body.get("run_id"))
            summaries = []
            for item in value["findings"]:
                summaries.append({
                    "finding_id": item["finding_id"], "entity_id": item["entity_id"],
                    "location_id": item["location_id"], "run_id": item["run_id"],
                    "state": item["observed_state"], "revision": item["revision_id"],
                    "revision_id": item["revision_id"], "snapshot_id": item["snapshot_id"],
                    "analysis_error": item["analysis_error"],
                    "classification": item["classification"],
                    "measurements": [signal["measurement"] for signal in item["signals"]],
                })
            return {**value, "findings": summaries}
        if operation == "read_finding_history":
            return self.store.read_history(config, body["run_id"], body.get("limit", 20))
        if operation == "read_watch_evidence":
            snapshot = self._snapshot(body["snapshot_id"])
            offset, limit = body.get("offset", 0), body.get("limit", 25)
            if offset > len(snapshot["rows"]):
                raise ContractError("watch_evidence_offset_outside_snapshot")
            rows = []
            for row in snapshot["rows"][offset:offset + limit]:
                observation = Observation.parse(config.producer, row)
                rows.append({
                    "event_key": observation.event_key, "source_sha256": observation.source_sha256,
                    "event_id": row["EventId"], "observed_at": row["ObservedAt"],
                    "simulated_at": row["SimulatedAt"], "ingested_at": row["TimeGenerated"],
                    "entity_id": row["EntityId"], "location_id": row["LocationId"],
                    "measurement": {name: row["Payload"].get(name) for name in (
                        "measurement", "unit", "value", "quality", "source_time_utc", "tag_id", "phase")},
                })
            next_offset = offset + len(rows)
            return {
                "schema_version": "watch-analytical-evidence-page-v1", "snapshot_id": body["snapshot_id"],
                "watch_id": config.watch_id, "run_id": snapshot["run_id"],
                "evidence_sha256": snapshot["evidence_sha256"],
                "total_count": len(snapshot["rows"]), "offset": offset,
                "next_offset": next_offset if next_offset < len(snapshot["rows"]) else None,
                "rows": rows, "projection": "neutral_measurements_only_no_source_context", **SAFETY,
            }
        snapshot, revision, result = self._replay(body)
        metadata = {
            "schema_version": "watch-analytical-tool-result-v1",
            "snapshot_id": body["snapshot_id"], "revision_id": revision["revision_id"],
            "watch_id": config.watch_id, "run_id": snapshot["run_id"],
            "baseline_start": result["baseline_start"], "reference_time": result["reference_time"],
            "pack_id": config.pack.pack_id, "pack_version": config.pack.version,
            "pack_sha256": config.pack_identity, "evidence_sha256": result["evidence_sha256"],
            "replayed_result_sha256": digest(result), "replay_verified": True,
            "late_before_baseline_count": result["late_before_baseline_count"], **SAFETY,
        }
        if operation == "profile_signals":
            return {**metadata, "profiles": result["profiles"],
                    "evidence_reference": "full_immutable_snapshot_readable_in_evidence_pages"}
        method = body["method"]
        if method == "signal_comparison":
            results = result["comparisons"]
            if "left_signal_key" in body:
                results = [item for item in results if
                           item.get("left_series_key") == body["left_signal_key"]
                           and item.get("right_series_key") == body["right_signal_key"]]
                if not results:
                    raise ContractError("watch_comparison_selector_not_supported")
        else:
            selected = result["analyses"]
            if "signal_key" in body:
                selected = [item for item in selected if item["series_key"] == body["signal_key"]]
                if not selected:
                    raise ContractError("watch_signal_selector_not_present")
            results = []
            for item in selected:
                identity = {key: item[key] for key in (
                    "series_key", "entity_id", "location_id", "measurement", "unit", "coverage")}
                if method == "recovery":
                    value = {
                        "deviation_condition": item["deviation"]["condition"],
                        "trend_condition": item["trend"]["condition"],
                        "deviation_episodes": item["deviation"]["episodes"],
                        "deviation_transitions": item["deviation"].get("transitions", []),
                        "trend_episodes": item["trend"]["episodes"],
                        "semantics": "observed_return_to_reference_not_verified_equipment_repair",
                    }
                else:
                    value = item["trend" if method == "trend" else "deviation"]
                results.append({**identity, "result": value})
        event_ids = set()
        def references(value):
            if isinstance(value, dict):
                for key, child in value.items():
                    if key.endswith("event_ids") and isinstance(child, list):
                        event_ids.update(item for item in child if isinstance(item, str))
                    else:
                        references(child)
            elif isinstance(value, list):
                for child in value:
                    references(child)
        references(results)
        evidence_refs = [item for item in result["evidence_refs"] if item["event_id"] in event_ids]
        return {
            **metadata, "method": method, "results": results, "evidence_refs": evidence_refs,
            "selection_sha256": digest(body), "result_sha256": digest(results),
            "evidence_reference": "listed_cited_events_and_full_immutable_snapshot",
        }


def load_configuration(environment, *, root=None, watch_id=None):
    from ..watch_scopes import COMPRESSOR, PUMP, select_environment
    from . import resolve_pack

    selected, values_environment = select_environment(environment, watch_id)
    raw = _required(values_environment, "ITOPS_WATCH_ANALYSIS_CONFIG_JSON")
    if len(raw.encode("utf-8")) > 8192:
        raise ContractError("watch_analysis_configuration_too_large")
    values = strict_json(raw)
    bounds = {item.name for item in fields(WatchAnalysisConfig)} - {
        "watch_config", "enabled", "pack", "analysis_watch_id"}
    if (type(values) is not dict or "approved_pack_sha256" not in values
            or values.keys() - bounds - {"approved_pack_sha256"}):
        raise ContractError("watch_analysis_configuration_fields_invalid")
    pack = WatchPack()
    if selected == COMPRESSOR:
        from . import CompressorPack
        pack = CompressorPack()
    pack = resolve_pack(pack.pack_id, pack.version, values["approved_pack_sha256"])
    source = load_watch_configuration(environment, root=root)
    if watch_id is not None and source.watch_id != PUMP:
        raise ContractError("watch_runtime_source_not_approved")
    return WatchAnalysisConfig(
        watch_config=source, analysis_watch_id=selected if selected == COMPRESSOR else None,
        enabled=flag(values_environment, "ITOPS_WATCH_ANALYSIS_ENABLED"), pack=pack,
        **{key: value for key, value in values.items() if key != "approved_pack_sha256"})


def create_backend(environment, *, root=None, watch_id=None):
    from ..consumer.sql_connect import managed_identity_sql_factory
    from ..service_runtime import _evidence, _identity

    configuration = load_configuration(environment, root=root, watch_id=watch_id)
    verify_sql_native_runtime()
    store = SqlServerWatchAnalysisStore(managed_identity_sql_factory(
        _required(environment, "ITOPS_SQL_SERVER"), _required(environment, "ITOPS_SQL_DATABASE"),
        _required(environment, "AZURE_CLIENT_ID")))
    evidence = _evidence(environment, _identity(environment, read_timeout=30))
    return WatchAnalysisBackend(configuration, store, WatchAnalysisRunner(configuration, store, evidence))
