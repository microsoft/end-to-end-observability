from copy import deepcopy
from dataclasses import asdict, replace
import json

from jsonschema import ValidationError
import pytest
import yaml

from agentic_itops.consumer.contracts import ContractError, canonical, digest
from agentic_itops.portfolio import AGENT_FOLDERS, compile_portfolio
from agentic_itops.portfolio_schemas import (
    CONTRACT_VERSION, LEGACY_CONTRACT_VERSION, PortfolioError, output_schema,
)
from agentic_itops.result_identity import bind_result_identity, validate_result_binding
from agentic_itops.review.contracts import ReviewError, result_header
from agentic_itops.runtime import PortfolioRuntime
from tests.test_portfolio import sources
from tests.test_portfolio_runtime import analyze, setup


@pytest.mark.parametrize("name", ["ops-orchestrator", "triage-dedup"])
def test_v2_removes_identity_from_closed_model_schema_only(name):
    legacy = output_schema(name, contract_version=LEGACY_CONTRACT_VERSION)
    current = output_schema(name)
    expected = deepcopy(legacy)
    del expected["properties"]["incident_fingerprint"]
    expected["required"].remove("incident_fingerprint")
    assert current == expected
    assert current["additionalProperties"] is False
    assert "incident_fingerprint" in output_schema(name, contract_version=LEGACY_CONTRACT_VERSION)["required"]
    with pytest.raises(PortfolioError, match="unsupported"):
        output_schema(name, contract_version="unknown")


def test_legacy_source_manifests_compile_without_relabeling(sources):
    for folder, name in AGENT_FOLDERS.items():
        path = sources / "agents" / folder / "agent.yaml"
        manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
        manifest.pop("output_contract_version")
        manifest["output_schema"] = output_schema(name, contract_version=LEGACY_CONTRACT_VERSION)
        path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    portfolio = compile_portfolio(sources)
    assert portfolio.contract_version == LEGACY_CONTRACT_VERSION
    assert "incident_fingerprint" in portfolio.agent("ops-orchestrator").output_schema["required"]
    path = sources / "agents" / "10-industry-signal-pack" / "agent.yaml"
    manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
    manifest["output_contract_version"] = CONTRACT_VERSION
    path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    with pytest.raises(PortfolioError, match="one supported"):
        compile_portfolio(sources)


@pytest.mark.parametrize("version", [LEGACY_CONTRACT_VERSION, CONTRACT_VERSION])
def test_runtime_and_review_preserve_both_explicit_contracts(tmp_path, version):
    runtime, transport, reference, scope, _ = setup(tmp_path, contract_version=version)
    original = runtime.evidence.read(reference)
    candidate = json.loads(original)
    result = analyze(runtime, reference, scope)
    assert result_header(result) == result
    if version == LEGACY_CONTRACT_VERSION:
        assert result["schema_version"] == "1"
        assert "trusted_identity" not in result
        assert result["stage_results"]["triage-dedup"]["output"]["incident_fingerprint"] == candidate["incident_fingerprint"]
    else:
        assert result["schema_version"] == "2"
        assert result["trusted_identity"]["candidate_evidence"] == asdict(reference)
        assert result["trusted_identity"]["incident_fingerprint"] == candidate["incident_fingerprint"]
        validate_result_binding(result, candidate, reference)
        for stage in result["stage_results"].values():
            if "output" in stage:
                assert "incident_fingerprint" not in stage["output"]
                assert stage["identity_sha256"] == digest(result["trusted_identity"])
        assert all("incident_fingerprint" not in schema["properties"] for schema in transport.request_schemas)
    assert runtime.evidence.read(reference) == original


@pytest.mark.parametrize("name,calls", [("triage-dedup", 2), ("ops-orchestrator", 11)])
def test_v2_identity_echo_is_rejected_not_repaired(tmp_path, name, calls):
    runtime, transport, reference, scope, _ = setup(tmp_path, substituted_fingerprint_agent=name)
    with pytest.raises(ValidationError) as error:
        analyze(runtime, reference, scope)
    assert "another-incident" not in str(error.value)
    assert len(transport.calls) == calls
    with runtime.ledger.factory() as connection:
        assert connection.execute(
            "SELECT state, COUNT(*) FROM itops_runtime_call GROUP BY state").fetchall() == [("settled", calls)]


def test_unversioned_v2_agents_cannot_impersonate_legacy_contract(tmp_path):
    runtime, _, _, _, _ = setup(tmp_path)
    agents = {}
    for name, agent in runtime.agents.items():
        definition = agent.definition
        definition["provenance"].pop("output_contract_version")
        agents[name] = replace(agent, contract=canonical(definition))
    with pytest.raises(ContractError, match="output contract differs"):
        PortfolioRuntime(agents, runtime.transport, runtime.ledger, runtime.evidence, {}, runtime.backend)


@pytest.mark.parametrize("mutation", [
    lambda result: result.pop("trusted_identity"),
    lambda result: result["trusted_identity"].update(workflow_id="substituted-workflow"),
    lambda result: result["trusted_identity"]["candidate_evidence"].update(byte_length=0),
    lambda result: result["stage_results"]["triage-dedup"].pop("identity_sha256"),
    lambda result: result["stage_results"]["triage-dedup"]["output"].update(incident_fingerprint="injected"),
    lambda result: result["versions"].update(output_contract_version=LEGACY_CONTRACT_VERSION),
])
def test_review_rejects_v2_envelope_drift(tmp_path, mutation):
    runtime, _, reference, scope, _ = setup(tmp_path)
    result = analyze(runtime, reference, scope)
    mutation(result)
    with pytest.raises(ReviewError):
        result_header(result)


def test_candidate_binding_rejects_rehashed_fingerprint_substitution(tmp_path):
    runtime, _, reference, scope, _ = setup(tmp_path)
    candidate = json.loads(runtime.evidence.read(reference))
    result = analyze(runtime, reference, scope)
    result["trusted_identity"]["incident_fingerprint"] = "another-valid-looking-fingerprint"
    for stage in result["stage_results"].values():
        if "output" in stage:
            stage["identity_sha256"] = digest(result["trusted_identity"])
    result_header(result)
    with pytest.raises(ContractError, match="SQL-owned immutable candidate"):
        validate_result_binding(result, candidate, reference)
    result["stage_results"]["triage-dedup"]["output"]["incident_fingerprint"] = "injected"
    with pytest.raises(ContractError, match="cannot supply application identity"):
        bind_result_identity(result, candidate, reference)
