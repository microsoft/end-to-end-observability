"""Read-only projection of authorized stage metadata; never exposes Blob bodies."""
from ..consumer.contracts import digest, strict_json
from ..consumer.storage_contract import EvidenceRef, IntegrityConflict
from ..result_identity import candidate_identity
from ..stage_journal import ACCOUNTING_STATUSES, BOUNDARIES, ERROR_CLASSES, BoundStageJournal, _hex
from .contracts import OVERLAY


class StageDiagnostics:
    """Inject ``read`` into create_app; its route authenticates and checks lineage."""

    def __init__(self, journal):
        self.journal = journal

    def read(self, workflow_id, authorized_source):
        _hex(workflow_id)
        store = self.journal.store
        with store._transaction() as cursor:
            job = store._one(cursor, f"SELECT * FROM {store._table('jobs')} WHERE job_id=?", (workflow_id,))
            run = store._one(cursor, f"SELECT * FROM {store._table('application_runs')} WHERE workflow_id=?",
                             (workflow_id,))
            if job is None or job["kind"] not in {"reasoning", "postmortem", "hygiene"}:
                raise IntegrityConflict("stage diagnostics require an authoritative model workflow")
            pair = store._payload_scope(strict_json(job["payload_json"]))
            expected = (authorized_source.get("producer_key"), authorized_source.get("run_id"))
            if pair is not None and pair != expected:
                raise IntegrityConflict("stage diagnostics source differs from authorized job")
            if run is None:
                return self._empty(workflow_id, job["status"])
            if (run["producer_key"], run["run_id"]) != expected:
                raise IntegrityConflict("stage diagnostics source differs from application attempt")
            rows = self.journal._events(cursor, workflow_id)
        reference = EvidenceRef(**strict_json(run["candidate_json"]))
        candidate = strict_json(self.journal.evidence.read(reference))
        if candidate.get("source") != authorized_source or candidate.get("incident_id") != run["incident_id"]:
            raise IntegrityConflict("stage diagnostics candidate differs from authorized source")
        if not rows:
            return self._empty(workflow_id, job["status"])
        stages = {}
        terminal_failure = None
        for event in rows:
            metadata, kind = event["metadata"], event["event_kind"]
            expected_identity = candidate_identity(workflow_id, candidate, reference)
            expected_identity["contract_version"] = metadata.get("contract_version")
            if (metadata.get("trusted_identity") != expected_identity
                    or metadata.get("identity_sha256") != digest(expected_identity)
                    or metadata.get("candidate_sha256") != reference.sha256
                    or metadata.get("portfolio_sha256") != run["portfolio_hash"]):
                raise IntegrityConflict("journal diagnostic identity differs from authoritative candidate")
            if kind == "workflow_failed":
                terminal_failure = self._failure(metadata)
                continue
            attempt = event["stage_attempt_id"]
            if kind == "stage_started":
                # Validate identifiers before displaying them; never return arbitrary metadata.
                identity = BoundStageJournal._identity(metadata)
                if metadata["contract_version"] != identity["output_contract_version"]:
                    raise IntegrityConflict("journal diagnostic contract differs from stage")
                stages[attempt] = {
                    **identity, "status": "incomplete", "provider_invocations": 0,
                    "validated_output_retained": False,
                    "contract_version": metadata["contract_version"],
                    "identity_sha256": metadata["identity_sha256"],
                    "candidate_sha256": metadata["candidate_sha256"],
                    "accounting_status": "not_reserved",
                }
            if attempt not in stages:
                raise IntegrityConflict("stage journal has no start event")
            stage = stages[attempt]
            if kind == "invocation_intent":
                stage["provider_invocations"] += 1
            if kind in {"invocation_intent", "provider_returned", "stage_validated", "stage_failed"}:
                status = metadata.get("accounting_status")
                stage["accounting_status"] = status if status in ACCOUNTING_STATUSES else "not_observed"
            if kind == "stage_validated":
                stage.update(
                    status="validated", validated_output_retained=True,
                    output_sha256=_hex(metadata["output_sha256"]),
                    analytical_status=metadata["analytical_status"]
                    if metadata["analytical_status"] in {"completed", "insufficient_evidence", "incomplete"}
                    else "incomplete",
                )
            elif kind == "stage_failed":
                stage.update(status="failed", failure=self._failure(metadata))
        failed = job["status"] == "failed" or terminal_failure is not None
        return {
            "job_id": workflow_id, "journal_status": "available",
            "workflow_status": "failed" if failed else "incomplete",
            "final_result_available": run["result_json"] is not None,
            "notice": ("Failed workflow. Validated stages are partial outcomes, not an accepted analysis."
                       if failed else "Incomplete diagnostic view. A validated stage is not overall success."),
            "stages": list(stages.values()), "workflow_failure": terminal_failure,
            "accounting_basis": "journal_receipts_not_budget_ledger",
            "unknown_usage_policy": "retain_full_reservation",
            "acceptance_allowed": False, "automatic_retry_allowed": False, **OVERLAY,
        }

    @staticmethod
    def _failure(metadata):
        failure = metadata.get("failure", {})
        return {
            "exception_class": failure.get("exception_class")
            if failure.get("exception_class") in ERROR_CLASSES else "unclassified",
            "boundary": failure.get("boundary") if failure.get("boundary") in BOUNDARIES else "unclassified",
        }

    @staticmethod
    def _empty(workflow_id, status):
        return {
            "job_id": workflow_id, "journal_status": "unavailable",
            "workflow_status": "failed" if status == "failed" else "incomplete",
            "notice": "No retained stage journal; legacy or unstarted work cannot establish stage outcomes.",
            "stages": [], "acceptance_allowed": False, "automatic_retry_allowed": False, **OVERLAY,
        }
