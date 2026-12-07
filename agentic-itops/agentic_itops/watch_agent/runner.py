"""Model work is callback-owned; admission, immutable pins and recovery are not."""
from datetime import timedelta
import time

from jsonschema import ValidationError

from ..consumer.budget import BudgetExceeded
from ..consumer.contracts import ContractError, canonical, digest, strict_json, utc
from ..consumer.responses import AgentFailure
from ..consumer.storage_contract import IntegrityConflict, LostLease
from ..watch.diagnostics import log_sql_failure
from ..watch.store import stamp
from ..watch_analysis.store import OVERLAY
from .store import ERRORS, WatchAgentIntegrityError, review_identity


class WatchAgentExecutionError(RuntimeError):
    pass


def semantic_fingerprint(result):
    """Exclude counters, numerical drift and accumulating episode evidence IDs."""
    profiles = [{
        **{key: item.get(key) for key in ("series_key", "coverage", "baseline_ready", "readiness", "reason")},
        "quality_states": sorted(key for key, count in item.get("quality_counts", {}).items() if count),
    } for item in result["profiles"]]
    findings = []
    for item in result["findings"]:
        signals = [{
            **{key: signal.get(key) for key in ("series_key", "deviation_condition", "trend_condition")},
            "episodes": sorted(
                ({key: episode.get(key) for key in ("method", "episode_id", "observed_state")}
                 for episode in signal.get("episodes", [])), key=lambda value: canonical(value)),
        } for signal in item.get("signals", [])]
        findings.append({"finding_id": item.get("finding_id"), "observed_state": item.get("observed_state"),
                         "signals": sorted(signals, key=lambda value: canonical(value))})
    return digest({"profiles": sorted(profiles, key=lambda value: canonical(value)),
                   "findings": sorted(findings, key=lambda value: canonical(value))})


def _no_source_controls(value):
    forbidden = {"context", "payload", "rows", "records", "scenario", "scenarioid", "scenarioname",
                 "groundtruth", "faultinjected", "injected", "expectedoutcome", "detectoroutputs"}
    if isinstance(value, dict):
        for key, item in value.items():
            if key.casefold().replace("_", "") in forbidden:
                raise ContractError("watch_agent_source_controls_forbidden")
            _no_source_controls(item)
    elif isinstance(value, list):
        for item in value:
            _no_source_controls(item)


class WatchAgentRunner:
    def __init__(self, config, store, analysis_store, execute, *, admission_guard=None):
        if config.enabled and not callable(execute):
            raise ContractError("watch_agent_executor_required")
        self.config, self.store, self.analysis_store, self.execute = config, store, analysis_store, execute
        self.admission_guard = admission_guard
        self._state_retry_until = 0.0

    def _admission_expiry(self):
        if self.admission_guard is None:
            return None
        expires = self.admission_guard()
        if expires is None:
            raise ContractError("watch_compressor_agent_admission_disabled")
        return utc(expires)

    def _pin(self, candidate):
        config = self.config
        source = candidate["source"]
        run_id, revision_id = source["run_id"], source.get("latest_revision_id")
        if candidate["run_key"] != digest([config.producer.key, run_id, "midstream"]):
            raise ContractError("watch_agent_source_scope_mismatch")
        if not revision_id:
            return None
        revision = self.analysis_store.read_result(config.analysis_config, run_id, revision_id)
        if revision is None:
            raise WatchAgentIntegrityError("watch_agent_source_changed")
        result = revision["result"]
        if (revision.get("schema_version") != "watch-analysis-revision-v1"
                or result.get("schema_version") != "watch-analysis-v1"
                or revision.get("revision_id") != revision_id or revision.get("run_id") != run_id
                or revision.get("watch_id") != config.watch_id
                or revision.get("snapshot_id") != source.get("latest_snapshot_id")
                or revision.get("pack_identity") != config.approved_pack_sha256
                or source.get("pack_identity") != config.approved_pack_sha256
                or result.get("pack", {}).get("sha256") != config.approved_pack_sha256
                or result.get("run_id") != run_id or result.get("watch_id") != config.watch_id
                or result.get("producer_key") != config.producer.key
                or result.get("IsSynthetic") is not True or result.get("OperationalUse") != "prohibited"
                or result.get("execution_allowed") is not False
                or utc(result["baseline_start"]) != utc(revision["baseline_start"])
                or utc(result["reference_time"]) != utc(revision["reference_time"])
                or utc(source["reference_time"]) != utc(revision["reference_time"])
                or result.get("evidence_sha256") != source.get("evidence_sha256")
                or digest(result) != revision.get("result_sha256")
                or digest({key: value for key, value in revision.items() if key != "artifact_sha256"})
                != revision.get("artifact_sha256")
                or digest([revision["snapshot_id"], revision["pack_identity"], revision["reference_time"]])
                != revision_id):
            raise WatchAgentIntegrityError("watch_agent_source_changed")
        return revision

    def _candidate_context(self, candidate, at):
        config = self.config
        reference = candidate["source"].get("reference_time")
        if not reference or not max(config.activated_at, at - timedelta(
                seconds=config.freshness_seconds)) <= utc(reference) <= at:
            return None
        revision = self._pin(candidate)
        if revision is None:
            return None
        reference = utc(revision["reference_time"])
        if (reference < config.activated_at or reference > at
                or at - reference > timedelta(seconds=config.freshness_seconds)):
            return None
        result = revision["result"]
        prior = self.store.run_state(config, candidate["source"]["run_id"])
        if prior and (prior["active_review_id"] or prior["last_evidence_sha256"] == result["evidence_sha256"]):
            return None
        from .binding import scoped_numerical_document
        fingerprint = semantic_fingerprint(
            scoped_numerical_document(result, profile_name=config.agent_name))
        trigger = ("change" if prior and prior["last_admitted_at"] and (
            prior["fingerprint"] != fingerprint or prior["profile_identity"] != config.profile_identity)
            else "periodic")
        if (trigger == "periodic" and prior and prior["last_admitted_at"]
                and at - utc(prior["last_admitted_at"]) < timedelta(seconds=config.interval_seconds)):
            return None
        snapshot = self.analysis_store.read_snapshot(config.analysis_config, revision["snapshot_id"])
        if (snapshot is None or snapshot.get("schema_version") != "watch-analysis-snapshot-v1"
                or not 0 < len(snapshot["rows"]) <= config.analysis_config.max_rows
                or snapshot["watch_id"] != config.watch_id
                or snapshot["run_id"] != revision["run_id"]
                or snapshot["producer_key"] != config.producer.key
                or snapshot["source_policy_identity"] != config.analysis_config.watch_config.identity
                or snapshot["evidence_sha256"] != result["evidence_sha256"]
                or utc(snapshot["baseline_start"]) != utc(revision["baseline_start"])
                or digest({key: value for key, value in snapshot.items() if key != "snapshot_id"})
                != revision["snapshot_id"]):
            raise WatchAgentIntegrityError("watch_agent_source_changed")
        observed = max(utc(row["ObservedAt"]) for row in snapshot["rows"])
        if (observed < config.activated_at or observed > reference
                or at - observed > timedelta(seconds=config.freshness_seconds)):
            return None
        previous = self.store.read_assessment(config, revision["run_id"])
        previous_context = None if previous is None else {
            "watch_id": config.watch_id, "run_id": revision["run_id"],
            "review_id": previous["review_id"], "revision_id": previous["revision_id"],
            "assessment": previous["assessment"]["assessment"],
            "assessment_sha256": digest(previous["assessment"]),
        }
        from ..watch_scopes import COMPRESSOR
        if previous is not None and config.watch_id == COMPRESSOR:
            from .binding import previous_assessment_summary, validate_profile_binding
            envelope = previous["assessment"]
            pins = previous["pins"]
            if (previous["watch_id"] != config.watch_id or previous["run_id"] != revision["run_id"]
                    or envelope.get("watch_id") != config.watch_id
                    or envelope.get("run_id") != revision["run_id"]
                    or envelope.get("review_id") != previous["review_id"]
                    or envelope.get("revision_id") != previous["revision_id"]
                    or envelope.get("pack_sha256") != config.approved_pack_sha256
                    or envelope.get("agent", {}).get("profile_sha256") != config.profile_sha256
                    or pins["profile_sha256"] != config.profile_sha256
                    or utc(envelope["reference_time"]) > reference
                    or utc(envelope["baseline_start"]) != utc(snapshot["baseline_start"])):
                raise WatchAgentIntegrityError("watch_agent_prior_scope_invalid")
            validate_profile_binding(
                profile_name=envelope["agent"]["name"],
                profile_sha256=envelope["agent"]["profile_sha256"],
                watch_id=config.watch_id, pack_sha256=envelope["pack_sha256"])
            previous_context = previous_assessment_summary(
                envelope, expected_watch_id=config.watch_id, expected_run_id=revision["run_id"],
                expected_pack_sha256=config.approved_pack_sha256,
                expected_profile_sha256=config.profile_sha256, reference_time=reference)
        context = {
            "review_id": review_identity(config, revision["run_id"], revision["revision_id"]),
            "watch_id": config.watch_id, "run_id": revision["run_id"],
            "snapshot_id": revision["snapshot_id"], "revision_id": revision["revision_id"],
            "pack_sha256": config.approved_pack_sha256, "baseline_start": snapshot["baseline_start"],
            "reference_time": revision["reference_time"], "trigger": trigger,
            "profiles": result["profiles"], "findings": result["findings"],
            "previous_assessment": previous_context,
            "evidence_sha256": result["evidence_sha256"],
            "source_policy_identity": snapshot["source_policy_identity"],
        }
        _no_source_controls({"profiles": context["profiles"], "findings": context["findings"]})
        if len(canonical(context)) > config.max_context_bytes:
            raise ContractError("watch_agent_context_too_large")
        return context, fingerprint, observed

    def _execute(self, lease, review, deadline, now):
        config, review_id = self.config, review["review_id"]
        context = self.store.start(config, lease, review_id, now)

        def remaining_seconds():
            return max(0.0, deadline - time.monotonic())

        def guard():
            if remaining_seconds() <= 0:
                raise TimeoutError("watch_agent_deadline_exceeded")
            self.store.guard(config, lease, review_id, now)

        guard.remaining_seconds = remaining_seconds

        def event_sink(kind, event=None):
            if isinstance(kind, dict) and event is None:
                event = dict(kind)
                kind = event.pop("kind", event.pop("event", None))
            if kind == "invocation_intent":
                guard()
            self.store.append_event(config, lease, review_id, kind, event, now)

        try:
            guard()
            output = self.execute(strict_json(canonical(context)), guard, event_sink)
            self.store.finalize(config, lease, review_id, output, now)
            return "available"
        except LostLease:
            raise
        except Exception as error:
            code = str(error) if str(error) in ERRORS else (
                "watch_agent_invalid_output" if isinstance(error, (ContractError, IntegrityConflict))
                else "watch_agent_execution_failed")
            outcome = self.store.fail_review(config, lease, review_id, code, now)
            if outcome == "validated":
                self.store.finalize(config, lease, review_id, now=now)
                if (not isinstance(error, (ContractError, IntegrityConflict, ValidationError, AgentFailure,
                                           BudgetExceeded, TimeoutError, ConnectionError))
                        or str(error) == "watch_agent_final_output_mismatch"):
                    raise WatchAgentExecutionError("watch_agent_post_validation_failure") from None
                return "available"
            if not isinstance(error, (ContractError, IntegrityConflict, ValidationError, AgentFailure,
                                      BudgetExceeded, TimeoutError, ConnectionError)):
                raise WatchAgentExecutionError("watch_agent_execution_failed") from None
            return outcome

    def tick(self, now=None):
        config = self.config
        response = {"schema_version": "watch-agent-tick-v1", "completed": 0, "admitted": 0,
                    "recovered": 0, "examined": 0, **OVERLAY}
        if not config.enabled:
            return {**response, "status": "paused"}
        self._admission_expiry()
        if time.monotonic() < self._state_retry_until:
            return {**response, "status": "waiting", "error": "watch_agent_state_unavailable"}
        deadline = time.monotonic() + config.deadline_seconds
        try:
            lease = self.store.acquire(config, now)
        except ContractError:
            raise
        except Exception as error:
            self._state_retry_until = time.monotonic() + config.retry_seconds
            log_sql_failure(error, "runtime")
            raise WatchAgentExecutionError("watch_agent_state_unavailable") from None
        if lease is None:
            return {**response, "status": "waiting"}
        try:
            recovery = self.store.recover(config, lease, now)
            if recovery:
                review = recovery["review"]
                response.update(review_id=review["review_id"], recovered=1)
                if recovery["action"] == "finalize":
                    self.store.finalize(config, lease, review["review_id"], now=now)
                    return {**response, "status": "available", "completed": 1}
                if recovery["action"] == "stop":
                    outcome = self.store.fail_review(
                        config, lease, review["review_id"], "watch_agent_uncertain_invocation", now)
                    return {**response, "status": outcome}
                outcome = self._execute(lease, review, deadline, now)
                return {**response, "status": outcome, "completed": int(outcome == "available")}
            at = self.store.server_time(config, lease, now)
            for candidate in self.store.source_page(config, lease, now):
                if time.monotonic() >= deadline:
                    return {**response, "status": "waiting", "budget_exhausted": True}
                response["examined"] += 1
                self.store.advance(config, lease, candidate["run_key"], now)
                prepared = self._candidate_context(candidate, at)
                if prepared is None:
                    continue
                context, fingerprint, observed = prepared
                expiry = self._admission_expiry()
                arguments = {"expires_at": expiry} if expiry is not None else {}
                review = self.store.admit(config, lease, context, fingerprint, observed, now, **arguments)
                if review is None:
                    continue
                response.update(review_id=review["review_id"], admitted=1)
                outcome = self._execute(lease, review, deadline, now)
                return {**response, "status": outcome, "completed": int(outcome == "available")}
            return {**response, "status": "waiting"}
        except LostLease:
            return {**response, "status": "superseded", "error": "watch_agent_lease_lost"}
        except (ContractError, IntegrityConflict, WatchAgentExecutionError):
            raise
        except Exception as error:
            log_sql_failure(error, "runtime")
            raise WatchAgentExecutionError("watch_agent_state_unavailable") from None
        finally:
            try:
                self.store.release(config, lease, now)
            except LostLease:
                pass
            except Exception as error:
                log_sql_failure(error, "runtime")
                raise WatchAgentExecutionError("watch_agent_state_unavailable") from None
