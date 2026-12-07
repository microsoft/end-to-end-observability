"""Callable offline fixtures from one real local collector and two persisted analyses."""
from unittest.mock import Mock

from agentic_itops.service_watch_analysis import WorkerAnalysisService
from tests.test_watch_analysis_gateway import BUILD
from tests.test_watch_core import setup
from tests.test_watch_scoped_store import build_two_watch_backend, neutral_frame, run_both


def two_watch_view_fixtures():
    source = setup.__wrapped__()
    original = next(source)
    try:
        run_id = "00000000-0000-0000-0000-000000000093"
        rows = [{**item, "RunId": run_id} for item in neutral_frame()]
        backends, _, _ = build_two_watch_backend(original, rows=rows)
        revisions = run_both(backends, original[-1], run_id)
        views, identities = {}, {}
        for watch_id, backend in backends.items():
            service = WorkerAnalysisService(
                Mock(), backend, watch_id=watch_id, build_probe=lambda: BUILD)
            revision = revisions[watch_id]
            pins = {"snapshot_id": revision["snapshot_id"], "revision_id": revision["revision_id"]}
            requests = {
                "status": {},
                "findings": {"run_id": run_id},
                "read_watch_evidence": {"snapshot_id": pins["snapshot_id"], "limit": 100},
                "read_finding_history": {"run_id": run_id, "limit": 20},
                "profile_signals": pins,
                "run_analytical_check": {**pins, "method": "persistent_deviation"},
            }
            views[watch_id] = {
                operation: service.invoke({}, operation, body)
                for operation, body in requests.items()
            }
            identities[watch_id] = {**pins, "run_id": run_id}
        return {
            "scopes": views, "ids": identities,
            "fixture_source": {
                "kind": "offline_neutral_rows_real_M1_M2_and_worker_facades",
                "source_watch_count": 1, "rows_per_snapshot": 14,
                "same_run_and_complete_eventset": True,
                "source_query_count": len(original[3].calls),
                "azure_operations": 0, "model_calls": 0,
                "quality_note": "one frame intentionally exercises insufficient baseline honestly",
            },
        }
    finally:
        source.close()
