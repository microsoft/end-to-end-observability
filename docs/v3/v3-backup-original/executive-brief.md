# Executive brief: Azure AI landing zone for observability

## Business challenge

Operations teams already have telemetry, alerts, and dashboards. The gap is getting from a real alert to an evidence-backed explanation quickly, without giving an AI agent broad access or making another system responsible for paging. The team also has a valuable Domains V2 energy demo and Watch workflow. Its fictional equipment data must never be treated as evidence about a real Azure workload or as guidance for operating equipment.

## Recommended solution

1. **Use the enterprise Azure landing zone as the foundation.** Inherit its subscription governance, identity, network, and security services. Adopt the Microsoft Agent Landing Zone infrastructure for an internal workload. Reuse its platform capabilities, not its reference application. Keep the existing workbooks and operator UIs.
2. **Make real Azure incident investigation the first use case.** Start with one monitored non-production application and one Azure Monitor rule. Azure SRE Agent owns the investigation thread in Review mode. Add the MinderBinder Monitor specialist for deeper, citation-backed reads once the private route is proven in the target tenant. The native investigation remains available if the specialist cannot run.
3. **Carry forward the complete Domains V2 experience, with a separate trust boundary.** Preserve all five monitoring and four inventory surfaces, the replay and log contracts, and the Agentic ITOps Watch, evidence, and review workflows. Start automation with the existing Midstream pump and compressor packs. Expand analytics per surface after acceptance; including a portal does not enroll its data in a detector. Keep paid investigation, external notifications, knowledge publication, and any action independently governed.

## Expected business impact

The pilot will measure time to first useful, cited evidence, operator triage time, duplicate investigations, evidence coverage, and cost per case. As an illustration, saving 20 minutes across 100 eligible investigations per month recovers about 33 operator hours. At an illustrative $100/hour loaded rate, that is about $3,333/month of capacity before incremental platform cost. Neither the volume nor the time saving is a forecast. Measure both against the same manual runbook and report unverified or incomplete findings separately.

The first rollout has two non-negotiable outcomes: no real workload changes by agents, and no synthetic observations in the real incident or paging path. The most important technical risk is private reachability from the SRE Agent to the specialist: the original project demonstrated it, but current service documentation distinguishes VNet-routed calls from connector traffic.

## High-level timeline

Plan for **6-8 weeks** with a staffed team and an existing enterprise landing zone: foundation and contract review, monitored Azure sandbox, private specialist proof, Domains V2 parity, then pre-production canary. Pilot use of the native SRE investigation can precede specialist approval. Greenfield platform provisioning, regional capacity, or a required network exception can extend the schedule. Production promotion is a separate decision.

## Why Azure

Azure Monitor remains the telemetry and alert system; Microsoft Entra, Azure Policy, and the existing network enforce access; Azure SRE Agent and Microsoft Foundry add investigation and model governance where needed. The design uses Microsoft services already in the solution and does not introduce another event bus, incident engine, or general-purpose agent UI.

## Next steps

Approve the target design and choose the first Azure application, deployment ring, data boundary, and owners. Link implementation to an approved Azure DevOps work item. The first demonstration should show both an actual Azure investigation with independently verifiable evidence and a separately labelled Domains V2 replay.

See the [solution design](solution-design.md), [delivery plan](delivery-plan.md), and [cost scenarios](cost-estimation.md).
