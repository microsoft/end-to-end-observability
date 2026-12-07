"""Single watch-profile adapter over the existing durable version-registration journal."""
from __future__ import annotations

import re

from ..consumer.contracts import ContractError, canonical, digest, strict_json
from ..foundry_contracts import AgentVersionReference
from ..registration import RegistrationPlan, _check_version, project_endpoint
from ..service_watch_analysis import TOOL_OPERATIONS
from .contracts import COMPRESSOR_PROFILE_NAME, COMPRESSOR_PROFILE_VERSION

AGENT_NAME = "midstream-watch"
MODEL_DEPLOYMENT = "gpt-5-6-luna"


def prepare_watch_registration(endpoint: str, definition: dict, source_sha256: str, *,
                               profile_name: str = AGENT_NAME) -> RegistrationPlan:
    if profile_name not in (AGENT_NAME, COMPRESSOR_PROFILE_NAME):
        raise ContractError("watch_agent_profile_not_approved")
    if not isinstance(source_sha256, str) or not re.fullmatch("[a-f0-9]{64}", source_sha256):
        raise ContractError("watch profile requires an exact source identity")
    if (type(definition) is not dict or len(canonical(definition)) > 32768
            or set(definition) != {"kind", "model", "instructions", "tools", "text"}
            or definition.get("kind") != "prompt" or definition.get("model") != MODEL_DEPLOYMENT
            or not isinstance(definition.get("instructions"), str) or not definition["instructions"].strip()):
        raise ContractError("watch registration requires the bounded approved prompt profile and model defaults")
    tools = definition["tools"]
    if (type(tools) is not list or len(tools) != len(TOOL_OPERATIONS)
            or any(type(tool) is not dict or tool.get("type") != "function"
                   or tool.get("strict") is not True for tool in tools)
            or {tool.get("name") for tool in tools} != TOOL_OPERATIONS):
        raise ContractError("watch registration allows only the four worker-mediated analytical functions")
    if profile_name == COMPRESSOR_PROFILE_NAME:
        from .contracts import profile_definition, profile_identity
        if (definition != profile_definition(MODEL_DEPLOYMENT, profile_version=COMPRESSOR_PROFILE_VERSION,
                                             profile_name=profile_name)
                or source_sha256 != profile_identity(COMPRESSOR_PROFILE_VERSION, profile_name=profile_name)["sha256"]):
            raise ContractError("watch_agent_profile_not_exactly_bound")
    from azure.ai.projects.models import PromptAgentDefinition

    if PromptAgentDefinition(definition).as_dict() != definition:
        raise ContractError("SDK reconstruction changed the watch profile")
    return RegistrationPlan(canonical({
        "schema_version": 1, "purpose": "continuous-watch-v1",
        "project_endpoint": project_endpoint(endpoint),
        "portfolio_sha256": source_sha256,
        "model_deployment": MODEL_DEPLOYMENT, "sampling": "model_defaults",
        "agents": [{"name": profile_name, "definition": definition,
                    "definition_sha256": digest(definition), "source_content_sha256": source_sha256}],
        "live_acceptance": False, "execution_allowed": False,
    }).decode("utf-8"))


def bind_watch_registration(expected: RegistrationPlan, plan: dict, receipt: dict) -> AgentVersionReference:
    name = _plan_agent_name(expected.document)
    if (type(plan) is not dict or plan != expected.document
            or type(receipt) is not dict or receipt.get("status") != "registered_and_read_back"
            or receipt.get("plan_sha256") != expected.sha256
            or receipt.get("project_endpoint") != expected.document["project_endpoint"]
            or receipt.get("portfolio_sha256") != expected.document["portfolio_sha256"]
            or type(receipt.get("versions")) is not dict
            or set(receipt["versions"]) != {name}):
        raise ContractError("watch registration receipt does not bind the exact reviewed source and project")
    try:
        return AgentVersionReference(name, receipt["versions"][name])
    except ValueError as exc:
        raise ContractError("watch profile requires a pinned numeric version") from exc


def verify_remote_watch_profile(service, plan: RegistrationPlan, reference: AgentVersionReference) -> None:
    if service.project_endpoint != plan.document["project_endpoint"] or reference.name != _plan_agent_name(plan.document):
        raise ContractError("watch remote profile project or name differs")
    entry = strict_json(canonical(plan.document["agents"][0]))
    version = service.get(reference.name, reference.version)
    if version.version != reference.version:
        raise ContractError("watch profile read-back returned a different version")
    _check_version(version, entry, {
        "itops_plan": plan.sha256, "itops_definition": entry["definition_sha256"],
    })


def _plan_agent_name(document):
    agents = document.get("agents")
    if (type(agents) is not list or len(agents) != 1 or type(agents[0]) is not dict
            or agents[0].get("name") not in (AGENT_NAME, COMPRESSOR_PROFILE_NAME)):
        raise ContractError("watch registration plan must be an exact known profile")
    return agents[0]["name"]


def registered_runtime_agent(endpoint: str, plan_document: dict, receipt: dict):
    from .contracts import profile_definition, profile_identity, profile_version_for_sha256, runtime_agent

    if type(plan_document) is not dict:
        raise ContractError("watch registration plan must be an exact known profile")
    name = _plan_agent_name(plan_document)
    profile_version = profile_version_for_sha256(plan_document.get("portfolio_sha256"), profile_name=name)
    plan = prepare_watch_registration(
        endpoint, profile_definition(MODEL_DEPLOYMENT, profile_version=profile_version, profile_name=name),
        profile_identity(profile_version, profile_name=name)["sha256"], profile_name=name)
    reference = bind_watch_registration(plan, plan_document, receipt)
    agent = runtime_agent(reference.version, {
        "registration_plan_sha256": plan.sha256,
        "definition_sha256": plan.document["agents"][0]["definition_sha256"],
        "project_endpoint": plan.document["project_endpoint"],
    }, profile_version=profile_version, profile_name=name)
    return agent, plan
