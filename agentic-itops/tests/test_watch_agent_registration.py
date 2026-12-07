from copy import deepcopy

import pytest

from agentic_itops.consumer.contracts import ContractError, digest
from agentic_itops.registration import RegisteredVersion, RegistrationJournal, register_portfolio
from agentic_itops.service_watch_analysis import TOOL_OPERATIONS
from agentic_itops.watch_agent.registration import (
    AGENT_NAME, MODEL_DEPLOYMENT, bind_watch_registration, prepare_watch_registration, verify_remote_watch_profile,
    registered_runtime_agent,
)

ENDPOINT = "https://unit.services.ai.azure.com/api/projects/watch"
EMPTY = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}


def definition():
    return {
        "kind": "prompt", "model": MODEL_DEPLOYMENT, "instructions": "Unit profile, no live execution.",
        "tools": [{"type": "function", "name": name, "description": name,
                   "parameters": deepcopy(EMPTY), "strict": True} for name in sorted(TOOL_OPERATIONS)],
        "text": {"format": {"type": "json_schema", "name": "watch_result", "strict": True, "schema": deepcopy(EMPTY)}},
    }


class Service:
    project_endpoint = ENDPOINT

    def __init__(self):
        self.versions = {}
        self.created = 0

    def create(self, name, definition, metadata):
        self.created += 1
        value = RegisteredVersion(name, str(self.created), deepcopy(definition), deepcopy(metadata))
        self.versions[(name, value.version)] = value
        return value

    def get(self, name, version):
        return self.versions[(name, version)]

    def matching(self, name, metadata):
        return [v for v in self.versions.values() if v.name == name and v.metadata == metadata]


def registered(tmp_path):
    plan = prepare_watch_registration(ENDPOINT, definition(), "a" * 64)
    service = Service()
    journal = RegistrationJournal(tmp_path / "registration.sqlite", plan)
    try:
        receipt = register_portfolio(plan, journal, service, approved_sha256=plan.sha256)
        assert register_portfolio(plan, journal, service, approved_sha256=plan.sha256) == receipt
    finally:
        journal.close()
    assert service.created == 1
    return plan, receipt, service


def test_single_watch_profile_reuses_durable_registration_without_incident_agents(tmp_path):
    plan, receipt, service = registered(tmp_path)
    reference = bind_watch_registration(plan, plan.document, receipt)
    assert (reference.name, reference.version) == (AGENT_NAME, "1")
    verify_remote_watch_profile(service, plan, reference)
    assert {name for name, version in service.versions} == {"midstream-watch"}
    assert receipt["execution_allowed"] is False


@pytest.mark.parametrize("profile_version", ["1", "2", "3"])
def test_registered_runtime_binds_the_exact_known_profile_version(tmp_path, profile_version):
    from agentic_itops.watch_agent.contracts import profile_definition, profile_identity

    identity = profile_identity(profile_version)
    plan = prepare_watch_registration(
        ENDPOINT, profile_definition(MODEL_DEPLOYMENT, profile_version=profile_version), identity["sha256"])
    service = Service()
    journal = RegistrationJournal(tmp_path / "known-profile.sqlite", plan)
    try:
        receipt = register_portfolio(plan, journal, service, approved_sha256=plan.sha256)
    finally:
        journal.close()
    agent, bound = registered_runtime_agent(ENDPOINT, plan.document, receipt)
    assert bound == plan
    assert agent.definition["provenance"]["profile_sha256"] == identity["sha256"]
    assert agent.definition["provenance"]["output_contract_version"] == f"watch-agent-assessment-v{profile_version}"
    assert agent.definition["provenance"]["definition_sha256"] == digest(plan.document["agents"][0]["definition"])
    verify_remote_watch_profile(service, bound, agent.reference)
    wrong = deepcopy(plan.document)
    wrong["portfolio_sha256"] = profile_identity("2" if profile_version == "1" else "1")["sha256"]
    with pytest.raises(ContractError):
        registered_runtime_agent(ENDPOINT, wrong, receipt)


@pytest.mark.parametrize("identity", [None, "", "e" * 64, [], {}, True])
def test_runtime_rejects_unknown_profile_identity_without_guessing_a_version(identity):
    with pytest.raises(ContractError):
        registered_runtime_agent(ENDPOINT, {"portfolio_sha256": identity}, {})


@pytest.mark.parametrize("mutation", [
    lambda d: d.update(temperature=0.7),
    lambda d: d.update(model="unapproved-model"),
    lambda d: d["tools"].append({"type": "web_search"}),
    lambda d: d["tools"][0].update(strict=False),
    lambda d: d["tools"][0].update(name="run_shell"),
    lambda d: d.update(instructions="x" * 32768),
])
def test_registration_rejects_profile_drift_or_unbounded_tools(mutation):
    value = definition()
    mutation(value)
    with pytest.raises(ContractError):
        prepare_watch_registration(ENDPOINT, value, "a" * 64)


@pytest.mark.parametrize("mutation", [
    lambda r: r.update(project_endpoint="https://other.services.ai.azure.com/api/projects/watch"),
    lambda r: r.update(plan_sha256="b" * 64),
    lambda r: r.update(portfolio_sha256="c" * 64),
    lambda r: r.update(versions={"midstream-watch": "latest"}),
    lambda r: r.update(versions={"ops-orchestrator": "7"}),
])
def test_receipt_cannot_switch_source_project_or_version(tmp_path, mutation):
    plan, receipt, service = registered(tmp_path)
    mutation(receipt)
    with pytest.raises(ContractError):
        bind_watch_registration(plan, plan.document, receipt)
