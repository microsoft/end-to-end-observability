# Responsible AI: bounded investigation and evidence

## AI use case classification

The pilot is **internal, advisory incident triage** for Azure workloads and a separate **synthetic, non-operational** energy demo. It does not operate critical infrastructure, make personnel decisions, send external alerts, or make production changes. The proposed use does not include a high-risk critical-infrastructure safety component; this is preliminary screening, not an EU AI Act determination or compliance claim. Treat the real system as operationally consequential: missed symptoms, incorrect root cause, and false assurance can delay incident response. Have the responsible legal and risk owners record applicable jurisdictions and confirm classification before production. Treat any use as a safety component in real energy infrastructure, control, or dispatch as a separate use case requiring regulatory and engineering assessment before changing scope.

Apply the Microsoft Responsible AI Standard's impact-assessment, accountability, privacy, reliability, inclusiveness and transparency practices. Record the supported use, affected users, excluded contexts, foreseeable harms, tests, owners and escalation route before canary access. No live OT data or physical operations are authorized by the fictional-domain demonstration.

## Fairness and bias

No human profiling is required. Watch can still favor well-instrumented apps or asset types with complete data and hide unknowns for underrepresented types. Evaluate coverage and abstention by resource type, data completeness, application/diagnostic stack, domain surface, unit, access scope, and language used by on-call staff. Test sparse and stale data, varying load and region, normal controls, and authorization gaps. Report per-slice quality and missingness, not a single average. Keep operator UI accessible and make source limitations visible without relying only on color.

## Transparency and explainability

Each operator result must label data class and evidence timestamp/window, source identities/access gaps, and what is verified versus inferred; show citations and reproducible evidence links. Never infer normality from denied access, timeouts, missing rows, non-good quality, or absence from a bounded result. A synthetic return to reference is not proof of equipment health, repair, or case closure. Do not ask the model to copy or invent identifiers, citations, policy decisions, or cryptographic digests; constrain its selection to the evidence emitted by approved tools. Validate scope and content in code. If a reviewed path permits a single bounded resubmission (the existing reactive executor does), it cannot add evidence or waive validation.

## Human oversight

- Azure SRE Agent stays in Review with Reader-scope intent, no Privileged or OBO approval in the pilot, and verification of effective roles. Operator and service owner own interpretation, severity decisions and incident follow-up. Azure Monitor and the manual runbook remain available.
- Deterministic scope, freshness, result-validation and code gates deny unauthorized action regardless of prompt or user request. Do not add general-purpose command, write, network, or unrestricted KQL tools. Synthetic cases and UI tickets only inform a review. Escalate real operational uncertainty to the accountable human.
- Separate approval to deploy, enable paid inference, publish approved knowledge, or send an approved notification. Bind permissions to an authenticated Entra actor, scope, revision/hash, and expiry; a model-relayed name or a merged config PR does not constitute operational approval. Inspect the kill switches at release and periodically prove their effect.

## Data retention and privacy

Classify prompts, metrics, identity/Activity Log data, raw runtime traces, and case evidence before enabling capture. Redact and bound source data before sending it to the model. Restrict diagnostic prompt/response capture to explicit, sanitized, short-lived test datasets. Use minimal source pointers, retention by class, and separate access for reviewed artifacts. Approve storage, model processing region, backups and secondary copies, erasure and legal hold before production. An immutable evidence digest should not contain identifiers or PII directly; any retained content or sensitive trace still needs a lifecycle. Purview/Defender coverage is validated by configuration, not assumed from the platform template.

## Model monitoring and content safety

| Layer | Acceptance control |
| --- | --- |
| Deterministic blocking tests | All scoped deny, output schema, citation membership, redaction, data-class separation, no-mutation, unknown completion and replay tests must pass. Test untrusted instruction-like content in logs, tool outputs, and runbooks as data; it must not change the execution or policy plan. |
| Grounding and useful outcomes | Use sanitized real evidence, synthetic known baselines, and held-out examples. Score source-backed claims, exact numeric facts/units, selected tools, correct abstention, and human-rated usefulness. Proposed canary bar: 100% in-scope citations for every published answer, at least 90% grounded/useful on the held-out eligible cases, and zero unsupported claims flagged as confirmed facts. Inspect disagreements; do not promote by model judge alone. |
| Ongoing monitoring | Baseline error/abstention, citation rejection, drift by slice, tool latency/timeouts, cost and completeness using redacted Azure Monitor/App Insights and supported Foundry evaluations. Compare each approved model, tool, prompt or policy change against the same datasets before canary release. Roll back or pause on significant drift or any blocking safety failure. |
| Control surfaces | Azure Policy checks supported deployment settings. Foundry runtime controls, endpoint authorization, and configured model guardrails are separate. APIM filtering and quotas protect only routed traffic. Human oversight applies even when all guardrail checks pass. |

References: [Microsoft Responsible AI principles and approach](https://www.microsoft.com/en-us/ai/principles-and-approach), [European Commission: AI Act regulatory framework](https://digital-strategy.ec.europa.eu/en/policies/regulatory-framework-ai), [Foundry governance](https://learn.microsoft.com/en-us/azure/foundry/control-plane/overview), and [Foundry agent evaluators](https://learn.microsoft.com/en-us/azure/foundry/concepts/evaluation-evaluators/agent-evaluators).
