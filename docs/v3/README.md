# Azure AI landing zone for end-to-end observability: design set v3

Status: proposal for review, not deployment approval | Revision date: 2026-11-26 | Owner and work item: not yet named (decision D-9 in the [delivery plan](delivery-plan.md#open-decisions))

## What this set proposes

Use the enterprise Azure landing zone as the foundation and add two separate workloads on it.

- **Real Azure incidents.** Investigate one real Azure Monitor alert for one non-production application. Azure SRE Agent owns the incident thread in Review mode. A private, read-only Monitor specialist adds cited evidence once its network route is proven.
- **Domains V2.** Keep the fictional energy demo and its Agentic ITOps review workflow running in their own environment.

The two never share data, credentials, Foundry accounts or incident routes, and no agent changes a real workload.

## Reading order

| Reader | Start with | Then |
| --- | --- | --- |
| Sponsor or approver | [Executive brief](executive-brief.md) | [Cost and sizing](cost-estimation.md), then the open decisions in the [delivery plan](delivery-plan.md#open-decisions) |
| Architect, network or security reviewer | [Solution design](solution-design.md) | Acceptance oracles in the [delivery plan](delivery-plan.md#acceptance-oracles) |
| Delivery lead or tester | [Delivery plan](delivery-plan.md) | Reference differences in the [solution design](solution-design.md#reference-versus-target-differences) |
| Data, privacy or risk owner | [Data assessment](data-assessment.md) | [Responsible AI](responsible-ai.md) |

Diagram files: [preview](architecture-preview.svg), [draw.io](architecture-diagram.drawio), [Excalidraw](architecture.excalidraw). They are three renderings of one logical view; change them together. The solution design adds a network and identity view and a sequence view as Mermaid blocks.

## How to read the claims

- **Proposed** marks a target, threshold or disposition this set recommends and no owner has approved yet.
- **Recorded** or **reported** marks a result found in this repository or in the MinderBinder reference. It is historical and has to be re-proved in the target ring.
- **Local-only** marks evidence in an uncommitted or git-ignored file, which other readers cannot open yet.
- Gates are G0 to G5, with the route spike G3a. Acceptance rows are AC-1 to AC-6. Open decisions are D-1 to D-9.

## What changed in this revision

Revision of 2026-11-26, after a review of the set against the repository, the cited Microsoft documentation and the MinderBinder reference:

- Added the current state of what is already deployed, with a proposed disposition for each asset.
- Added the alternatives considered, a description of MinderBinder, and a table of differences between that reference and the target.
- Moved the proof of the private route to weeks 1-2 (gate G3a) and recorded the fallback routes.
- Added acceptance oracles: expected access by identity, a route matrix and the stop controls.
- Restated the latency and quality thresholds so they can be measured, with the reference's baseline beside them.
- Corrected the cost model's framing: spoke per row, break-even at pilot volume, sensitivities, and the assumptions the totals depend on.
- Added monitoring of the AI layer itself, links to the repository's own documents, this index and the glossary.

The three diagram files are unchanged. The nine files as they stood before this revision are kept in [v3-backup-original/](v3-backup-original/), with a checksum list. Read the files in this folder, not those.

"v3" is the folder's name for this revision. Earlier revisions are not kept in this repository. The closest earlier design is the Story 93 outcome design (revision 2, 2026-09-14), which covers only the Domains V2 to Foundry path: [solution-design.md](../../agentic-itops/docs/deployments/us93-domains-v2-foundry/us93-outcome-design/outputs/agentic-itops-outcomes/docs/solution-design.md).

## Glossary

| Term | Meaning in this set |
| --- | --- |
| AAU | Azure Agent Unit, the billing unit of Azure SRE Agent. |
| ACA | Azure Container Apps. |
| AMBA | Azure Monitor Baseline Alerts, the alerting policy set in `amba-enterprise`. |
| AMPLS | Azure Monitor Private Link Scope. |
| App Watch | A prototype in `agentic-itops` (Story 94) that watches a real non-production application and investigates candidates with the Agentic ITOps agents. Outside this design's acceptance. |
| ARG | Azure Resource Graph. |
| BYOM | Bring your own model: a Foundry route to a model behind a customer gateway. |
| Control Center | A prototype Agentic ITOps web view of agent conversations and tickets. Secondary, not authoritative. |
| DCR, DCE | Data collection rule and data collection endpoint, used by the Logs Ingestion API. |
| Domains V2 | The fictional energy demo producer: five monitoring and four inventory portal surfaces that emit synthetic observations. |
| Facade | A specialist's coordinator-facing endpoint (`/mcp`), which offers coarse tools such as `investigate`. |
| IRE | Isolated recovery environment, and the MinderBinder specialist that advises on one. Disabled here. |
| Lane | One independent processing path with its own schedule and admission control, for example Watch analysis, notifications or reactive investigation. In the App Watch record, a fault lane is one injected fault scenario. |
| M1-M6 | The six Watch milestones: observation capture, trusted numerical tools, agent-directed watch, read-only operator portal, controlled recipe improvement, reusable compressor watch. |
| MCP | Model Context Protocol, the tool protocol between agents and tool servers. |
| MI | Managed identity. |
| MinderBinder | A private reference project for Azure diagnostics built from specialists. See the [solution design](solution-design.md#the-minderbinder-reference). |
| NSP | Network security perimeter. |
| OBO | On-behalf-of: the SRE Agent acting with an administrator's permissions for one action. |
| Pack | An approved, hash-pinned definition of the signals and numerical checks a Watch evaluates for one scope, such as the Midstream pump pack. |
| Phases A-D | Watch output phases. A: cases, timelines and notification previews. B: delivery outbox and Teams adapter. C: reactive investigation of active cases. D: proactive watchlists. |
| PIM | Privileged Identity Management. |
| R5, r29, r30 | Release labels of worker and review builds in the Story 93 deployment records. |
| Recipe | The numerical evaluation procedure inside a pack. Candidate changes are proposed, evaluated and promoted only after review. |
| Review mode | The SRE Agent autonomy level in which proposed Azure infrastructure actions wait for human approval. It does not gate other tools. |
| Ring | A deployment stage: sandbox, pre-production or production. |
| Specialist | A MinderBinder unit: one internal container (facade and tool endpoint), one Foundry agent and one managed identity. |
| Standard and Basic agent setup | Foundry Agent Service configurations. Standard keeps agent state in customer-managed Cosmos DB, Storage and Search. Basic uses Microsoft-managed stores. |
| Story 93, Story 94 | Azure DevOps user stories for the Domains V2 to Foundry work and for App Watch. |
| Trust class | Real Azure operations data, or synthetic Domains V2 data. The two never share accounts, identities, workspaces or case routes. |
| Watch | The Agentic ITOps capability that collects Domains V2 observations on a schedule, runs numerical analysis and a bounded agent assessment, and shows the result in a read-only portal. |
