# Executive brief: Azure AI landing zone for observability

Status: proposal for review | Revision date: 2026-11-26 | Part of [design set v3](README.md)

## Business challenge

Operations teams already have telemetry, alerts, and dashboards. The gap is getting from a real alert to an evidence-backed explanation quickly, without giving an AI agent broad access or making another system responsible for paging. The team also has a valuable Domains V2 energy demo and its Watch workflow, which analyses that demo's synthetic data on a schedule. Its fictional equipment data must never be treated as evidence about a real Azure workload or as guidance for operating equipment.

## Recommended solution

1. **Use the enterprise Azure landing zone as the foundation.** Inherit its subscription governance, identity, network, and security services. Adopt the Microsoft Agent Landing Zone infrastructure for an internal workload. Reuse its platform capabilities, not its reference application. Keep the existing workbooks and operator UIs.
2. **Make real Azure incident investigation the first use case.** Start with one monitored non-production application and one Azure Monitor rule. Azure SRE Agent owns the investigation thread in Review mode, where proposed Azure changes wait for human approval. Add the Monitor specialist from MinderBinder, a private reference project that pairs a Foundry agent with a private, read-only tool server, for deeper, citation-backed reads once the private route is proven in the target tenant. The native investigation remains available if the specialist cannot run.
3. **Carry forward the complete Domains V2 experience, with a separate trust boundary.** Preserve all five monitoring and four inventory surfaces, the replay and log contracts, and the Agentic ITOps Watch, evidence, and review workflows. Start automation with the existing Midstream pump and compressor packs. Expand analytics per surface after acceptance; including a portal does not enroll its data in a detector. Keep paid investigation, external notifications, knowledge publication, and any action independently governed.

## Expected business impact

The pilot will measure time to first useful, cited evidence, operator triage time, duplicate investigations, evidence coverage, and cost per case. As an illustration, saving 20 minutes across 100 eligible investigations per month recovers about 33 operator hours. At an illustrative $100/hour loaded rate, that is about $3,333/month of capacity. Neither the volume nor the time saving is a forecast. Measure both against the same manual runbook and report unverified or incomplete findings separately.

The cost model puts one ring at about $780/month for a 20-investigation pilot and about $1,180/month at 100 investigations. These are illustrative estimates, not quotes. At 100 investigations the illustration breaks even at about 7 saved minutes per case. At the pilot's 20 it needs about 23.5, more than the 20 illustrated, because most of the cost is fixed. Judge the pilot on what it measures, not on savings.

The first rollout has two non-negotiable outcomes: no real workload changes by agents, and no synthetic observations in the real incident or paging path. The most important technical risk is private reachability from the SRE Agent to the specialist. The reference project recorded it working through the agent's VNet egress in one test tenant, and current service documentation routes remote MCP servers through the VNet but generic connector traffic over the public internet. The plan therefore re-proves that route in the first two weeks, before any specialist build depends on it.

## High-level timeline

Plan for **6-8 weeks** with a staffed team and an existing enterprise landing zone: foundation and contract review with an early proof of the private route, monitored Azure sandbox, private specialist build, Domains V2 parity, then pre-production canary. Pilot use of the native SRE investigation can precede specialist approval. Greenfield platform provisioning, regional capacity, or a required network exception can extend the schedule. Production promotion is a separate decision.

## Why Azure

Azure Monitor remains the telemetry and alert system; Microsoft Entra, Azure Policy, and the existing network enforce access; Azure SRE Agent and Microsoft Foundry add investigation and model governance where needed. The design uses Microsoft services already in the solution and does not introduce another event bus, incident engine, or general-purpose agent UI.

## Next steps

Approve the target design and settle the open decisions in the [delivery plan](delivery-plan.md#open-decisions). Four of them shape the scope:

- **The first Azure application**, with its deployment ring, data boundary, and owners.
- **The existing App Watch prototype.** It already runs real non-production logs through the synthetic environment's agents, which this design does not allow.
- **Ownership of MinderBinder.** It is a recent single-maintainer reference project; the team needs its own maintained fork.
- **Publication.** The set cites a private repository and internal work items, so it stays internal until that is cleared.

Link implementation to an approved Azure DevOps work item. The first demonstration should show both an actual Azure investigation with independently verifiable evidence and a separately labelled Domains V2 replay.

See the [solution design](solution-design.md), [delivery plan](delivery-plan.md), [cost scenarios](cost-estimation.md), [data assessment](data-assessment.md), and [responsible AI](responsible-ai.md).
