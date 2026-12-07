"""Reactive knowledge loop: pre-review postmortem draft and review registration."""
from dataclasses import asdict
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest
from agentic_itops.consumer.responses import AgentFailure
from agentic_itops.consumer.storage_contract import IntegrityConflict
from agentic_itops.portfolio_schemas import CONTRACT_VERSION
from agentic_itops.result_identity import bind_result_identity
from agentic_itops.review.contracts import OVERLAY, result_header
from agentic_itops.runtime import PortfolioRuntime
from agentic_itops.service_projection import ResultProjectionService
from agentic_itops.watch_reactive.executor import CandidateEvidence, draft_postmortem
from agentic_itops.watch_reactive.runner import WatchReactiveRunner
from tests.test_watch_outputs_store import case_pipeline, collector_setup  # noqa: F401
from tests.test_watch_reactive_backend import reactive  # noqa: F401


def analysed(item):
    claim = item.store.claim(item.config)
    candidate = item.store.candidate(item.config, claim)
    reference = CandidateEvidence(claim, candidate).reference
    refs = [{"evidence_id": ref["event_id"], "sha256": ref["source_sha256"], "verified": True,
             "retained_until_utc": item.config.authority.expires_at} for ref in candidate["evidence_refs"]]
    cited = refs[0]["evidence_id"]
    result = {
        "schema_version": "2", "result_id": claim["investigation_id"],
        "workflow_id": claim["investigation_id"], "incident_id": candidate["incident_id"],
        "analysis_revision": 1, "status": "completed", "observed_lifecycle": "unknown",
        "source": candidate["source"], "evidence_refs": refs,
        "stage_results": {
            "triage-dedup": {"status": "completed", "agent_version": "5", "evidence_refs": [cited], "output": {
                "status": "completed", "citations": [{"source_id": cited, "revision": None, "locator": None}],
                "evidence_gaps": [], "adjusted_severity": "medium",
                "severity_changed_because": "retained", "suppress": False, "reasoning": "synthetic"}},
            "postmortem-drafter": {"status": "not-triggered", "triggered": False},
        },
        "versions": {"output_contract_version": CONTRACT_VERSION}, "created_at_utc": "2026-01-01T00:00:00Z",
        "coverage": {"candidate_evidence": asdict(reference), "provider_receipts": []},
        "knowledge_dependencies": [], **OVERLAY,
    }
    bind_result_identity(result, candidate, reference)
    return claim, candidate, reference, result


def postmortem_output(cited):
    return {"status": "completed", "citations": [{"source_id": cited, "revision": None, "locator": None}],
            "evidence_gaps": [], "summary": "Synthetic vibration episode.", "timeline": [],
            "contributing_factors": [], "what_made_it_slow": "", "actions": [], "lesson": "Check early.",
            "executed_action": "none", "closure_basis": "administrative_closure"}


def fake_runtime(behaviour):
    calls = []

    def run(name, workflow_id, payload, known, **kwargs):
        calls.append(SimpleNamespace(name=name, workflow_id=workflow_id, payload=payload, known=known, **kwargs))
        return behaviour(kwargs)
    return SimpleNamespace(run_lifecycle_stage=run, agents={
        "postmortem-drafter": SimpleNamespace(reference=SimpleNamespace(version="5"))}), calls


def test_postmortem_draft_is_bound_unpublished_and_review_valid(reactive):
    _, candidate, reference, result = analysed(reactive)
    cited = result["evidence_refs"][0]["evidence_id"]

    def behaviour(kwargs):
        kwargs["receipt_sink"]({"provider_receipts": [{"invocation_id": "pm"}], "knowledge": {}})
        return postmortem_output(cited)
    runtime, calls = fake_runtime(behaviour)
    events = []
    draft_postmortem(runtime, result, candidate, reference, lambda: 30, lambda *event: events.append(event))
    call = calls[0]
    assert call.prereview is True and call.payload["review_state"] == "pending_human_review"
    assert call.workflow_id == result["workflow_id"] and "observations" not in call.payload["incident"]
    assert call.payload["incident"]["observation_count"] == len(candidate["observations"])
    stage = result["stage_results"]["postmortem-drafter"]
    assert stage["status"] == "completed" and stage["evidence_refs"] == [cited]
    draft = result["postmortem_draft"]
    assert draft["authorship"] == {"kind": "ai"} and draft["text"] == canonical(stage["output"]).decode()
    assert result["coverage"]["provider_receipts"] == [{"invocation_id": "pm"}]
    header = result_header(result)
    assert header["status"] == "completed" and header["postmortem_draft"]["sha256"] == draft["sha256"]


@pytest.mark.parametrize("error", ["AgentFailure", "BudgetExceeded"])
def test_failed_postmortem_draft_never_downgrades_investigation(reactive, error):
    from agentic_itops.consumer.budget import BudgetExceeded
    from agentic_itops.stage_journal import _failure
    _, candidate, reference, result = analysed(reactive)
    before = canonical(result)
    raised = {"AgentFailure": AgentFailure, "BudgetExceeded": BudgetExceeded}[error]("postmortem stopped")

    def behaviour(kwargs):
        raise raised
    runtime, _ = fake_runtime(behaviour)
    events = []
    draft_postmortem(runtime, result, candidate, reference, lambda: 30, lambda *event: events.append(event))
    assert canonical(result) == before
    assert events == [("postmortem_failed", {"error": raised})]
    # The reactive store journals the exception itself, never its name.
    assert _failure(events[0][1]["error"], "agent_execution")["exception_class"] == error


def test_lifecycle_prereview_is_explicit_opt_in():
    runtime = Mock()
    runtime.ledger.open_workflow.side_effect = RuntimeError("reached ledger")
    payload = {"source": {"producer_key": "p", "run_id": "r"}, "review_state": "pending_human_review", **OVERLAY}
    with pytest.raises(ContractError, match="closed review"):
        PortfolioRuntime.run_lifecycle_stage(runtime, "postmortem-drafter", "w", payload, {"e"}, guard=lambda: None)
    with pytest.raises(RuntimeError, match="reached ledger"):
        PortfolioRuntime.run_lifecycle_stage(runtime, "postmortem-drafter", "w", payload, {"e"},
                                             guard=lambda: None, prereview=True)
    with pytest.raises(ContractError, match="closed review"):
        PortfolioRuntime.run_lifecycle_stage(runtime, "postmortem-drafter", "w",
                                             {**payload, "review_state": "accepted"}, {"e"},
                                             guard=lambda: None, prereview=True)


class Repository:
    def __init__(self, first=None):
        self.registered = []
        self.first = first

    def register_result(self, result):
        self.registered.append(result)
        return {"etag": '"1:1:x"'}

    def get_revision(self, incident_id, revision):
        assert revision == 1
        return self.first


def postmortem_revision(result, cited, candidate, reference):
    from agentic_itops.review.contracts import digest as review_digest
    value = json.loads(canonical(result))
    value.update(analysis_revision=2, result_id="p" * 64, workflow_id="p" * 64)
    value["stage_results"]["postmortem-drafter"] = {"status": "completed", "triggered": True,
                                                   "output": postmortem_output(cited)}
    value["postmortem_draft"] = {"draft_id": "p" * 64, "text": "t", "sha256": review_digest("t"),
                                 "authorship": {"kind": "ai"}, "applicability": "synthetic"}
    bind_result_identity(value, candidate, reference)
    return value


@pytest.mark.parametrize("state", ["closed", "accepted", "stale"])
def test_reactive_revision_two_requires_the_closed_first_revision(reactive, state):
    _, candidate, reference, result = analysed(reactive)
    source = candidate["source"]
    repository = Repository({"result": result, "current": state != "stale",
                             "review_state": "closed" if state == "stale" else state})
    service = ResultProjectionService(
        SimpleNamespace(authenticate=lambda headers, role: None), None, None, repository,
        {(source["producer_key"], source["run_id"]): source})
    second = postmortem_revision(result, result["evidence_refs"][0]["evidence_id"], candidate, reference)
    if state == "closed":
        value = service.project_reactive({}, {"result": second, "candidate": candidate})
        assert value["analysis_revision"] == 2 and repository.registered == [second]
        without = {key: val for key, val in second.items() if key != "postmortem_draft"}
        with pytest.raises(IntegrityConflict):
            service.project_reactive({}, {"result": without, "candidate": candidate})
    else:
        with pytest.raises(IntegrityConflict):
            service.project_reactive({}, {"result": second, "candidate": candidate})
        assert repository.registered == []


def projection(candidate, sources=None):
    source = candidate["source"]
    repository = Repository()
    service = ResultProjectionService(
        SimpleNamespace(authenticate=lambda headers, role: None), None, None, repository,
        {(source["producer_key"], source["run_id"]): source} if sources is None else sources)
    return service, repository


def test_reactive_projection_registers_exact_candidate_bound_revision(reactive):
    _, candidate, _, result = analysed(reactive)
    service, repository = projection(candidate)
    value = service.project_reactive({}, {"result": result, "candidate": candidate})
    assert value == {"result_id": result["result_id"], "analysis_revision": 1, "etag": '"1:1:x"'}
    assert repository.registered[0]["incident_id"] == candidate["incident_id"]


def test_reactive_projection_rejects_substitution_and_foreign_scope(reactive):
    _, candidate, _, result = analysed(reactive)
    service, repository = projection(candidate)
    with pytest.raises(IntegrityConflict):
        service.project_reactive({}, {"result": result, "candidate": {**candidate, "severity_basis": "substituted"}})
    with pytest.raises(IntegrityConflict):
        service.project_reactive({}, {"result": {**result, "status": "incomplete"}, "candidate": candidate})
    with pytest.raises(ContractError):
        service.project_reactive({}, {"result": result})
    foreign, _ = projection(candidate, sources={})
    with pytest.raises(IntegrityConflict):
        foreign.project_reactive({}, {"result": result, "candidate": candidate})
    assert repository.registered == []


OID_A = "caef45e0-0b85-4991-a3df-eaba0359e71f"


def domain_scopes(**changes):
    value = {"domains": [{"producer_key": "p", "domain": "midstream", "surfaces": ["midstream"]}],
             "entitlements": [{"oid": OID_A, "producer_key": "p", "domain": "midstream"}], **changes}
    return {"ITOPS_REACTIVE_REVIEW_SCOPES_JSON": canonical(value).decode()}


def test_reactive_review_domain_scopes_are_explicit_and_optional():
    from agentic_itops.hosting import domain_scope_configuration
    assert domain_scope_configuration({}) == ({}, {})
    domains, entitlements = domain_scope_configuration(domain_scopes())
    assert domains == {("p", "midstream"): {"producer_key": "p", "domain": "midstream", "surfaces": ["midstream"]}}
    assert entitlements == {OID_A: {("p", "midstream")}}
    for bad in (domain_scopes(entitlements=[{"oid": OID_A, "producer_key": "p", "domain": "upstream"}]),
                domain_scopes(domains=[{"producer_key": "p", "domain": "midstream"}]),
                {"ITOPS_REACTIVE_REVIEW_SCOPES_JSON": canonical({"domains": []}).decode()}):
        with pytest.raises(ContractError):
            domain_scope_configuration(bad)


def test_reactive_projection_admits_rotated_run_by_explicit_domain(reactive):
    _, candidate, _, result = analysed(reactive)
    source = candidate["source"]
    repository = Repository()
    service = ResultProjectionService(
        SimpleNamespace(authenticate=lambda headers, role: None), None, None, repository, {},
        {(source["producer_key"], source["domain"]): {**source, "run_id": "ignored"}})
    service.project_reactive({}, {"result": result, "candidate": candidate})
    other = ResultProjectionService(
        SimpleNamespace(authenticate=lambda headers, role: None), None, None, Repository(), {},
        {(source["producer_key"], "upstream"): {**source, "domain": "upstream"}})
    with pytest.raises(IntegrityConflict):
        other.project_reactive({}, {"result": result, "candidate": candidate})
    assert len(repository.registered) == 1


def rotated(value, run_id, incident_id):
    from agentic_itops.review.contracts import digest as review_digest
    value = {**value, "incident_id": incident_id, "result_id": incident_id + "-result-1"}
    value["source"] = {**value["source"], "run_id": run_id}
    value["source_hash"] = review_digest(value["source"])
    return value


def test_knowledge_dependency_survives_source_run_rotation_within_domain():
    from agentic_itops.review.contracts import ReviewError
    from agentic_itops.review.repository import SQLiteReviewRepository
    from tests.test_publisher import approve
    from tests.test_review import result as review_result
    repo = SQLiteReviewRepository()
    try:
        publication = approve(repo)
        later = rotated(review_result("incident-later"), "run-tomorrow", "incident-later")
        later["knowledge_dependencies"] = [publication["publication_id"]]
        repo.register_result(later)
        foreign = rotated(review_result("incident-foreign"), "run-tomorrow", "incident-foreign")
        foreign["source"] = {**foreign["source"], "domain": "other"}
        from agentic_itops.review.contracts import digest as review_digest
        foreign["source_hash"] = review_digest(foreign["source"])
        foreign["knowledge_dependencies"] = [publication["publication_id"]]
        with pytest.raises(ReviewError, match="knowledge dependency scope mismatch"):
            repo.register_result(foreign)
        assert [item["result"]["incident_id"] for item in repo.list_incidents(set(), {("producer-a", "energy")})] == [
            "incident-a", "incident-later"]
        assert repo.list_incidents(set(), {("producer-a", "other")}) == []
    finally:
        repo.close()


def closure_receipt(result):
    return {"receipt_id": "r-close", "created_at_utc": "2026-01-02T00:00:00Z", "actor_oid": OID_A,
            "incident_id": result["incident_id"], "analysis_revision": 1, "result_hash": "h",
            "action": "close", "reason": "reviewed", "review_state": "closed",
            "observed_lifecycle": "unknown", "execution_status": "not_performed", "etag": '"1:3:h"', **OVERLAY}


def test_postmortem_after_human_closure_carries_the_closure_receipt(reactive):
    _, candidate, reference, result = analysed(reactive)
    cited = result["evidence_refs"][0]["evidence_id"]

    def behaviour(kwargs):
        kwargs["receipt_sink"]({"provider_receipts": [], "knowledge": {}})
        return postmortem_output(cited)
    runtime, calls = fake_runtime(behaviour)
    closure = closure_receipt(result)
    draft_postmortem(runtime, result, candidate, reference, lambda: 30, lambda *event: None, closure=closure)
    call = calls[0]
    assert call.prereview is False and call.payload["review_state"] == "closed"
    assert call.payload["closure_receipt_id"] == "r-close"
    assert call.payload["closure_receipt_sha256"] == digest(closure)
    assert call.payload["human_closure"]["action"] == "close"
    assert OID_A not in canonical(call.payload).decode()
    assert result["postmortem_draft"]["authorship"] == {"kind": "ai"}


class ClosedRepository:
    def __init__(self, result, closure):
        self.revision = {"result": result, "result_hash": "h", "etag": '"1:3:h"', "review_history": [closure]}
        self.registered = []

    def closed_reactive_incidents(self):
        return [self.revision["result"]["incident_id"]]

    def get_revision(self, incident_id, revision):
        assert revision == 1
        return self.revision

    def register_result(self, result):
        self.registered.append(result)
        return {"etag": '"2:1:x"'}


def closed_executor(reactive, *, opened=False, own=True, draft=True):
    from agentic_itops.watch_reactive.executor import FoundryReactiveExecutor, POSTMORTEM
    _, candidate, reference, result = analysed(reactive)
    closure = closure_receipt(result)
    repository = ClosedRepository(result, closure)
    store = SimpleNamespace(
        connection_factory=None,
        investigation_candidate=lambda config, investigation_id: (
            candidate if own and investigation_id == result["workflow_id"] else None),
        workflow_opened=lambda workflow_id: opened)
    executor = FoundryReactiveExecutor({}, None, store)
    runs = []

    def execute(config, claim, bound, guard, journal, work, *, workflow_id=None):
        runs.append(SimpleNamespace(claim=claim, workflow_id=workflow_id))
        value = json.loads(canonical(result))
        value.update(workflow_id=workflow_id, result_id=workflow_id, analysis_revision=2)
        if draft:
            value["postmortem_draft"] = {"sha256": "d"}
            value["stage_results"][POSTMORTEM] = {"status": "completed"}
        return value
    executor._execute = execute
    return executor, repository, runs, result


def test_closed_incident_drafts_once_into_revision_two(reactive):
    executor, repository, runs, result = closed_executor(reactive)
    projected = []

    def projector(value, candidate):
        projected.append((value, candidate))
        return {"etag": '"2:1:x"'}
    outcome = executor.postmortems(reactive.config, lambda: 30, repository=repository, projector=projector)
    assert outcome["status"] == "postmortem_drafted" and outcome["analysis_revision"] == 2
    expected = digest(["watch-reactive-postmortem-v2", result["workflow_id"]])
    assert runs[0].workflow_id == expected and runs[0].claim["candidate_sha256"] == result["coverage"][
        "candidate_evidence"]["sha256"]
    assert projected[0][0]["analysis_revision"] == 2 and projected[0][0]["result_id"] == expected
    assert digest(projected[0][1]) == result["coverage"]["candidate_evidence"]["sha256"]
    assert repository.registered == []


@pytest.mark.parametrize("case", ["opened", "foreign", "incomplete"])
def test_closed_incident_postmortem_skips_or_leaves_revision_one(reactive, case):
    executor, repository, runs, _ = closed_executor(
        reactive, opened=case == "opened", own=case != "foreign", draft=case != "incomplete")
    projected = []
    outcome = executor.postmortems(reactive.config, lambda: 30, repository=repository,
                                   projector=lambda *args: projected.append(args))
    assert projected == []
    if case == "incomplete":
        assert outcome["status"] == "postmortem_incomplete" and len(runs) == 1
    else:
        assert outcome is None and runs == []


def test_idle_tick_drafts_closed_postmortems_best_effort(reactive):
    seen = []

    def postmortems(active, guard):
        seen.append(guard())
        return {"status": "postmortem_drafted", "incident_id": "watch-investigation-x"}
    runner = WatchReactiveRunner(
        reactive.config, SimpleNamespace(claim=lambda config: None), None,
        build_guard=lambda active: None, postmortems=postmortems, clock=lambda: reactive.clock[0])
    outcome = runner.tick()
    assert outcome["status"] == "idle" and outcome["postmortem"]["status"] == "postmortem_drafted"
    assert 0 < seen[0] <= runner.POSTMORTEM_SECONDS

    def failing(active, guard):
        raise RuntimeError("provider down")
    runner.postmortems = failing
    assert runner.tick()["postmortem"] == {"status": "failed", "error": "RuntimeError"}


def test_closed_reactive_incident_and_store_lookups_are_exact(reactive):
    from agentic_itops.review.repository import SQLiteReviewRepository
    from tests.test_review import result as review_result
    repo = SQLiteReviewRepository()
    try:
        for incident_id in ("watch-investigation-a", "watch-investigation-b", "incident-c"):
            repo.register_result(review_result(incident_id))
        for incident_id, actions in (("watch-investigation-a", ("accept", "close")),
                                     ("watch-investigation-b", ("accept",)), ("incident-c", ("accept", "close"))):
            for number, action in enumerate(actions):
                etag = repo.get_revision(incident_id, 1)["etag"]
                repo.review(OID_A, incident_id, etag, f"k-{incident_id}-{number}", {"action": action, "reason": "r"})
        assert repo.closed_reactive_incidents() == ["watch-investigation-a"]
    finally:
        repo.close()
    claim = reactive.store.claim(reactive.config)
    candidate = reactive.store.candidate(reactive.config, claim)
    assert reactive.store.investigation_candidate(reactive.config, claim["investigation_id"]) == candidate
    assert reactive.store.investigation_candidate(reactive.config, "0" * 64) is None
    assert reactive.store.workflow_opened("0" * 64) is False


@pytest.mark.parametrize("fails", [False, True])
def test_runner_projects_completed_investigation_best_effort(reactive, fails):
    item = reactive
    projected = []

    def projector(result, candidate):
        projected.append((result, candidate))
        if fails:
            raise ConnectionError("review unavailable")
    runner = WatchReactiveRunner(
        item.config, item.store, lambda config, claim, candidate, guard: {"status": "completed", "result_id": "x"},
        build_guard=lambda active: None, projector=projector)
    outcome = runner.tick()
    assert outcome["status"] == "completed" and outcome["completed"] == 1
    assert projected[0][0]["result_id"] == "x" and projected[0][1]["incident_id"]
