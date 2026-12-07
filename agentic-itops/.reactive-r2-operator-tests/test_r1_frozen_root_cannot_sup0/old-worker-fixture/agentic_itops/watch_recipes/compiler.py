"""Deterministic compiler; candidates never enter the frozen profile registry."""
from copy import deepcopy
from dataclasses import dataclass

from ..consumer.contracts import ContractError, canonical, digest, strict_json
from ..consumer.responses import RuntimeAgent
from ..watch_agent.contracts import PROFILE_NAME, profile_contract, profile_definition, profile_identity
from .contracts import HASH, KEY, MODEL, PROPOSAL_SCHEMA, SAFETY, enum, obj, validate, validate_baseline_binding

_CHOICES = {
    "check_order": {
        "deviation_first": "Prefer one targeted persistent_deviation check before another numerical check.",
        "trend_first": "Prefer one targeted trend check before another numerical check.",
        "comparison_first": "Prefer one exact supported signal_comparison pair when comparison is relevant.",
    },
    "signal_selection": {
        "affected_then_ready": "Prioritize covered ready signals named by current findings, then other covered ready signals.",
        "ready_covered": "Prioritize covered baseline-ready signals, excluding unrelated uncovered inventory from substantive scope.",
    },
    "profile_policy": {
        "reuse_initial": "Use supplied profiles for readiness; do not repeat profile_signals unless supplied evidence is inconsistent.",
        "refresh_if_uncertain": "Use profile_signals only to resolve a concrete readiness uncertainty, not as a substitute for a numerical check.",
    },
}


def compile_recipe(raw_proposal, *, baseline_binding=None):
    validate(raw_proposal, PROPOSAL_SCHEMA, "watch_recipe_proposal_invalid", max_bytes=4096)
    if baseline_binding is not None:
        validate_baseline_binding(baseline_binding)
    profile = (profile_contract("3") if baseline_binding is None else profile_contract(
        baseline_binding["profile_version"], profile_name=baseline_binding["profile_name"]))
    strategy = raw_proposal["strategy"]
    recipe = {"schema_version": "watch-strategy-recipe-v1", "strategy": deepcopy(strategy),
              "base_profile_sha256": profile_identity("3")["sha256"]}
    if baseline_binding is not None:
        recipe.update(schema_version="watch-strategy-recipe-v2", baseline_binding=deepcopy(baseline_binding),
                      base_profile_sha256=baseline_binding["profile_sha256"], offline_only=True)
    guidance = "\n".join(_CHOICES[key][strategy[key]] for key in _CHOICES)
    guidance += (
        f"\nIf source rows are necessary, request at most {strategy['source_page_limit']} rows per evidence page."
        "\nUse the explicit recovery method for recovery. Prefer finalizing after one useful numerical check."
        "\nThese choices change selection priority only: all original witnesses and gaps still apply."
        "\nDo not force a sufficient category; insufficient evidence is legitimate when support is absent."
    )
    instructions = profile["instructions"] + "\nBOUNDED OPERATOR-EVALUATED STRATEGY:\n" + guidance + "\n"
    recipe_sha = digest(recipe)
    profile_sha = digest({"name": PROFILE_NAME if baseline_binding is None else baseline_binding["profile_name"],
                          "version": "recipe-v1" if baseline_binding is None else "recipe-v2", "recipe_sha256": recipe_sha,
                          "instructions": instructions, "functions": profile["functions"],
                          "output_schema": profile["output_schema"]})
    result = {"schema_version": "watch-compiled-recipe-v1", "recipe": recipe, "recipe_sha256": recipe_sha,
            "profile_sha256": profile_sha, "base_profile_sha256": profile_identity("3")["sha256"],
            "model": MODEL, "instructions": instructions, "functions": profile["functions"],
            "output_schema": profile["output_schema"], "output_version": profile["output_version"]}
    if baseline_binding is not None:
        result.update(schema_version="watch-compiled-recipe-v2", baseline_binding=deepcopy(baseline_binding),
                      base_profile_sha256=baseline_binding["profile_sha256"], offline_only=True)
    return result


def validate_compiled(compiled):
    try:
        expected = compile_recipe({"strategy": compiled["recipe"]["strategy"], "reason_refs": ["d1f1"]},
                                  baseline_binding=compiled.get("baseline_binding"))
    except (KeyError, TypeError):
        raise ContractError("watch_recipe_compilation_invalid") from None
    if canonical(compiled) != canonical(expected):
        raise ContractError("watch_recipe_compilation_invalid")


def candidate_definition(compiled, *, offline=False):
    validate_compiled(compiled)
    if compiled.get("offline_only") and offline is not True:
        raise ContractError("watch_recipe_offline_definition_requires_opt_in")
    binding = compiled.get("baseline_binding")
    definition = (profile_definition(MODEL, profile_version="3") if binding is None else
                  profile_definition(MODEL, profile_version=binding["profile_version"],
                                     profile_name=binding["profile_name"]))
    definition["instructions"] = compiled["instructions"]
    if len(canonical(definition)) > 32768:
        raise ContractError("watch_recipe_definition_too_large")
    return definition


def candidate_runtime_agent(version, provenance, compiled):
    validate_compiled(compiled)
    pins = {"profile_sha256": compiled["profile_sha256"], "output_contract_version": compiled["output_version"],
            "recipe_sha256": compiled["recipe_sha256"], "base_profile_sha256": compiled["base_profile_sha256"],
            "definition_sha256": digest(candidate_definition(compiled, offline=compiled.get("offline_only") is True)),
            "registered_version": version}
    if type(provenance) is not dict or any(key in provenance and provenance[key] != val for key, val in pins.items()):
        raise ContractError("watch_recipe_provenance_differs")
    name = compiled.get("baseline_binding", {}).get("profile_name", PROFILE_NAME)
    return RuntimeAgent.create(name, version, compiled["output_schema"], compiled["functions"],
                               {**provenance, **pins})


APPROVAL_SCHEMA = obj({
    "schema_version": {"const": "watch-recipe-approval-v1"}, "approval_id": KEY,
    "mode": enum("evaluation", "production"), "project_scope_sha256": HASH,
    "pack_sha256": HASH, "candidate_profile_sha256": HASH, "recipe_sha256": HASH,
    "definition_sha256": HASH, "agent_contract_sha256": HASH,
    "agent_version": {"type": "string", "pattern": "^[1-9][0-9]{0,127}$"},
    "model": {"const": MODEL}, "compiled": {"type": "object"},
    "case_sha256s": {"type": "array", "maxItems": 8, "uniqueItems": True, "items": HASH},
    "watch_id": {"type": ["string", "null"], "maxLength": 256},
    "run_id": {"type": ["string", "null"], "maxLength": 256},
    **{key: {"const": value} for key, value in SAFETY.items()},
})
OFFLINE_APPROVAL_SCHEMA = obj({
    **APPROVAL_SCHEMA["properties"], "schema_version": {"const": "watch-recipe-approval-v2"},
    "mode": {"const": "evaluation"}, "baseline_binding": {"type": "object"}, "offline_only": {"const": True},
})


@dataclass(frozen=True)
class CandidateApproval:
    """Trusted host capability: expected SHA must come from operator configuration."""
    document_bytes: bytes
    expected_sha256: str
    mode: str

    def __post_init__(self):
        doc = strict_json(self.document_bytes)
        offline = doc.get("schema_version") == "watch-recipe-approval-v2" if type(doc) is dict else False
        validate(doc, OFFLINE_APPROVAL_SCHEMA if offline else APPROVAL_SCHEMA, "watch_recipe_approval_invalid")
        validate_compiled(doc["compiled"])
        if offline:
            validate_baseline_binding(doc["baseline_binding"])
            if (doc["compiled"].get("baseline_binding") != doc["baseline_binding"]
                    or doc["pack_sha256"] != doc["baseline_binding"]["pack_sha256"]
                    or self.mode != "evaluation" or not doc["compiled"].get("offline_only")):
                raise ContractError("watch_recipe_approval_invalid")
        elif doc["compiled"].get("offline_only"):
            raise ContractError("watch_recipe_offline_approval_required")
        if (digest(doc) != self.expected_sha256 or doc["mode"] != self.mode
                or doc["candidate_profile_sha256"] != doc["compiled"]["profile_sha256"]
                or doc["recipe_sha256"] != doc["compiled"]["recipe_sha256"]
                or doc["definition_sha256"] != digest(candidate_definition(doc["compiled"], offline=offline))
                or (self.mode == "evaluation" and (not doc["case_sha256s"] or doc["watch_id"] is not None
                                                   or doc["run_id"] is not None))
                or (self.mode == "production" and (doc["case_sha256s"] or not doc["watch_id"] or not doc["run_id"]))):
            raise ContractError("watch_recipe_approval_invalid")

    @classmethod
    def from_document(cls, document, expected_sha256, *, mode):
        return cls(canonical(document), expected_sha256, mode)

    @property
    def document(self):
        return strict_json(self.document_bytes)

    @property
    def compiled(self):
        return self.document["compiled"]

    @property
    def baseline_binding(self):
        return self.compiled.get("baseline_binding")

    @property
    def offline_only(self):
        return self.document.get("offline_only") is True

    def validate_agent(self, agent):
        doc, compiled = self.document, self.compiled
        provenance = agent.definition["provenance"]
        if (digest(agent.definition) != doc["agent_contract_sha256"]
                or agent.reference.version != doc["agent_version"]
                or provenance.get("profile_sha256") != compiled["profile_sha256"]
                or provenance.get("recipe_sha256") != compiled["recipe_sha256"]
                or provenance.get("base_profile_sha256") != compiled["base_profile_sha256"]
                or provenance.get("definition_sha256") != doc["definition_sha256"]
                or provenance.get("registered_version") != agent.reference.version
                or agent.reference.name != (self.baseline_binding or {}).get("profile_name", PROFILE_NAME)
                or agent.definition["functions"] != compiled["functions"]
                or agent.definition["output_schema"] != compiled["output_schema"]):
            raise ContractError("watch_recipe_agent_not_approved")

    def binding(self, context, case_sha256=None):
        doc = self.document
        if context.get("pack_sha256") != doc["pack_sha256"]:
            raise ContractError("watch_recipe_pack_not_approved")
        if self.offline_only and context.get("watch_id") != self.baseline_binding["watch_id"]:
            raise ContractError("watch_recipe_offline_scope_not_approved")
        if self.mode == "evaluation":
            if case_sha256 not in doc["case_sha256s"]:
                raise ContractError("watch_recipe_case_not_approved")
        elif (case_sha256 is not None or context.get("watch_id") != doc["watch_id"]
              or context.get("run_id") != doc["run_id"]):
            raise ContractError("watch_recipe_production_scope_not_approved")
        result = {"schema_version": "watch-recipe-assessment-binding-v1",
                "approval_sha256": self.expected_sha256, "mode": self.mode,
                "case_sha256": case_sha256, "recipe_sha256": doc["recipe_sha256"],
                "profile_sha256": doc["candidate_profile_sha256"],
                "definition_sha256": doc["definition_sha256"]}
        if self.offline_only:
            result.update(schema_version="watch-recipe-assessment-binding-v2",
                          baseline_binding=self.baseline_binding, offline_only=True)
        return result


def registered_candidate_runtime_agent(endpoint, compiled, plan_document, receipt):
    validate_compiled(compiled)
    if compiled.get("offline_only"):
        raise ContractError("watch_recipe_offline_registration_forbidden")
    from ..watch_agent.registration import bind_watch_registration, prepare_watch_registration
    plan = prepare_watch_registration(endpoint, candidate_definition(compiled), compiled["profile_sha256"])
    reference = bind_watch_registration(plan, plan_document, receipt)
    agent = candidate_runtime_agent(reference.version, {
        "registration_plan_sha256": plan.sha256, "project_endpoint": plan.document["project_endpoint"],
        "definition_sha256": plan.document["agents"][0]["definition_sha256"],
    }, compiled)
    return agent, plan
