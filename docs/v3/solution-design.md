# Solution design: Azure AI landing zone for end-to-end observability

**Design proposal, not deployment approval.** [Executive brief](executive-brief.md) | Architecture: [preview](architecture-preview.svg), [draw.io](architecture-diagram.drawio), [Excalidraw](architecture.excalidraw) | [Data assessment](data-assessment.md) | [Responsible AI](responsible-ai.md) | [Cost model](cost-estimation.md) | [Delivery and acceptance](delivery-plan.md) | [Index and glossary](README.md)

Status: proposal for review | Revision date: 2026-11-26

## Executive Summary

Use the enterprise **Azure platform landing zone** for management-group and subscription governance, Entra ID, connectivity, shared security, and policy. Build the first use case in an **internal observability AI workload landing zone**, based on the infrastructure-only Microsoft Agent Landing Zone and Foundry Standard Agent Setup with private networking. Keep separate accounts, identities, workspace permissions, and state between real Azure operations and the synthetic Domains V2 environment. Do not copy the accelerator's chat application or recreate platform services.

The first use case is a real Azure Monitor incident: one sanctioned non-production application, one eligible Azure Monitor alert, one Azure SRE Agent Review thread, and verifiable reads of the actual resources. The Monitor specialist from MinderBinder, a private reference project described under [The MinderBinder reference](#the-minderbinder-reference), adds scoped Azure reads and a validated evidence envelope; its private SRE-facing transport is a release gate. Domains V2 continues as a producer and Agentic ITOps continues as its consumer and review plane. Both tracks share governance standards, not raw records, credentials, incident routes, or operational authority.

## Architecture Design

### Architecture views

![Logical flow: platform controls, the real Azure incident route with its gated specialist, and the separate Domains V2 path](architecture-preview.svg)

Logical flow. Blue boxes are Azure services on the real path, amber is the gated specialist facade, green is a human-facing view or record, purple is the synthetic path, and grey is platform or isolated. The editable sources are [draw.io](architecture-diagram.drawio) and [Excalidraw](architecture.excalidraw); the three files carry the same content and change together.

The logical view does not show where components sit or which identity each hop uses. The view below adds subscriptions, subnets and identities. It is a proposal: address ranges, resolver ownership and firewall rules are fixed at G0 and G1. There is deliberately no edge between the two spokes.

```mermaid
flowchart LR
    SRE["Azure SRE Agent<br/>Microsoft-hosted, Review mode"]

    subgraph PLAT["Platform landing zone (inherited)"]
        HUB["Hub: firewall or approved egress,<br/>private DNS, AMPLS"]
        GOV["Management-group policy,<br/>Entra, PIM, central audit"]
    end

    subgraph APP["Application subscription (existing)"]
        RULE["One Azure Monitor alert rule"]
        WL["Pilot application:<br/>one resource group"]
        LAW["Workspace and workspace-based<br/>Application Insights"]
    end

    subgraph REAL["Real-observability AI spoke"]
        SUBA["SRE Agent egress subnet<br/>delegated, dedicated"]
        ACA["Internal Container Apps environment<br/>Monitor facade and tool endpoint"]
        SUBF["Foundry agent subnet<br/>delegated, one account only"]
        FND["Foundry account (real)<br/>private endpoint"]
        STO["Cosmos DB, Storage, Search,<br/>Key Vault, registry<br/>private endpoints"]
    end

    subgraph SYN["Synthetic Domains V2 spoke"]
        PROD["Producer App Service"]
        SLAW["Synthetic workspace<br/>observations and audit tables"]
        WORK["ITOps worker and<br/>review gateway"]
        SFND["Foundry account (synthetic)"]
        SDATA["SQL, Blob evidence,<br/>synthetic Search index"]
    end

    RULE -->|"alert"| SRE
    SRE -->|"agent identity, read only"| WL
    SRE -->|"egress only"| SUBA
    SUBA -.->|"G3a and G3: MCP over VNet"| ACA
    ACA -->|"container identity"| FND
    FND --- SUBF
    SUBF -->|"agent identity token"| ACA
    ACA -->|"container identity, read only"| WL
    ACA -->|"container identity, read only"| LAW
    FND --- STO
    HUB --- REAL
    HUB --- SYN
    PROD -->|"producer identity"| SLAW
    SLAW -->|"table-scoped read"| WORK
    SFND -->|"parent account identity"| WORK
    WORK --- SDATA
```

Both delegated subnets are dedicated to one service. The SRE Agent needs a /27 or larger. Each Foundry account that uses network injection needs its own agent subnet (/27 or larger, /24 as a production starting point), so plan a second one if the synthetic account is ever injected too.

### Topology and resource ownership

| Boundary | Recommended design | Owner and invariant |
| --- | --- | --- |
| Platform landing zone | Reuse existing management-group policies, subscription vending, Azure Firewall or approved egress control, private DNS resolution, central audit, Entra groups and Privileged Identity Management (PIM). If no platform exists, establish the minimum viable foundation with the CAF platform accelerator first. | Platform team owns assignments, networking and exceptions. No new AI management group by default; changes to hierarchy require a policy or isolation requirement. |
| Real Azure estate | Existing application subscriptions, monitored RGs, Azure Monitor alerts, metrics, Activity Log, Log Analytics, workspace-based Application Insights and Azure Resource Graph (ARG). Route only approved data to existing workspaces. Pilot reads one RG and one exact workspace/App Insights boundary. | Application and observability owners. Maintain telemetry and alerts if the AI layer is unavailable. No tenant-wide specialist read grants. |
| Internal real-observability AI spoke | Azure SRE Agent in a controlled environment, internal Azure Container Apps (ACA) Monitor adapter, dedicated Foundry account and project, approved model, private ACR/Key Vault and a restricted evidence container. Standard Foundry backing services are customer-managed Blob, Cosmos DB for NoSQL and Foundry IQ/Azure AI Search. | SRE owns case routing; the AI platform team owns model/agent releases; the specialist owns evidence validation only. The real Foundry account is never allowed to query the synthetic workspace. |
| Synthetic Domains V2 spoke | Separate non-production subscription or otherwise demonstrably isolated existing environment, producer App Service, existing Blob replay state, separate DCR/workspace, Agentic ITOps review/worker/publisher, versioned Foundry agents and approved knowledge, Azure SQL and Blob evidence. Preserve the existing use case and its data roles. | Domains V2 owns source data and demo controls. ITOps owns downstream signal interpretation, approvals and case state. No synthetic data reaches production alert rules, real cases, or production knowledge indexes. |
| Shared AI Gateway | Do not put a new gateway in the first incident's critical path. Reuse the enterprise Azure API Management (APIM) AI gateway if required; otherwise add the AI Gateway Landing Zone as a distinct workstream for governed, supported routes. | AI platform owns policy, token throttles, cost attribution and routing. A route is governed only if the caller actually uses it; no claim that APIM intercepts native SRE Agent platform/model traffic. |
| Operator and release plane | SRE portal remains the real incident entry point. Azure Workbooks are estate visibility; the Agentic ITOps review portal is authoritative for synthetic acceptance, closure and publication. Control Center and ticket views are secondary. Use approved, federated CI/CD identities, a private runner where required, and environment approvals. | No parallel ticket ownership or silent cross-system synchronization. One deployment owner and one IaC state boundary per resource. |

Use sandbox, pre-production, and production rings. Start the Azure SRE Agent and its delegated subnet in the same supported region; Central US is a candidate, not an allocation, and is the currently validated portable Domains V2 region. Check subscription eligibility, exact Foundry model and deployment type, ACA capacity, data residency and private connectivity before selecting the real workload region. The monitored resource and the agent need not be colocated if networking, residency, and read access are approved. Sandbox, pre-production and production get separate release approvals and do not share runtime identities. Use separate Foundry accounts across trust classes, not merely separate projects, because the native ITOps OpenAPI call identifies the parent account.

### Current state and transition

The target is not built on an empty environment. The table records what the repository and its local deployment records show today, and what this design proposes for each asset. Every state is historical; confirm it before G0. Entries marked local-only rely on records that are not committed.

| Existing asset | Recorded state | Proposed disposition |
| --- | --- | --- |
| Domains V2 producer | Portable kit deployed and validated in Central US on 2026-09-14, with nine surfaces and storage behind an enforced network security perimeter ([domainsV2 README](../../domainsV2/README.md)). | Reuse as the synthetic spoke's producer after G4 revalidation. |
| Agentic ITOps environment: worker, review, publisher, SQL, Search, and one Foundry account with nine registered agents | Watch milestones 1-6 and output Phases A and B recorded as accepted. Reactive Phase C and watchlist Phase D are not accepted ([evidence ledger](data-assessment.md#evidence-ledger-for-the-present-checkout)). | Reuse as the synthetic spoke. Its Foundry account becomes the synthetic trust class's account and takes no real data. |
| App Watch prototype | Real non-production application logs investigated by the same nine registered agents. The reactive path is recorded as enabled, with its own spend cap, on 2026-09-28. Ingress is authenticated but public (local-only records). | Not consistent with one Foundry account per trust class. Keep its trigger off for the pilot application, then move real-application investigation to the real spoke or retire it (decision D-2). |
| Autonomous SRE Ops lab, on branch `feature/autonomous-sre-ops` | One SRE Agent in Review mode with VNet egress and a private runtime, recorded as deployed in November 2026 (local-only record). | Candidate for the G3a route spike if it is still deployed. Its Terraform and runner are not adopted as a second management plane (decision D-3). |
| Baselines, AMBA and workbooks | As described in their subproject READMEs. | Reuse unchanged, and extend diagnostic coverage for the AI spoke (see [Observability of the AI layer](#observability-of-the-ai-layer)). |
| MinderBinder test deployment | Runs in its author's test subscription. | Not reused in place. Rebuild the Monitor specialist in the real spoke from a team-owned fork (decision D-4). |

### Alternatives considered

Recorded from the 2026-11-26 design review. Owners confirm or correct the reasons at G0.

| Option for real incident investigation | Benefit | Why it is or is not the default |
| --- | --- | --- |
| Native Azure SRE Agent only | No new components, supported end to end, and already milestone G2. | Kept as the baseline and the fallback. It gives the team no evidence envelope or citation check of its own. |
| Native SRE Agent plus the Monitor specialist over a private MCP route | A separate read-only identity, redaction before any model, findings limited to events the tools recorded, and explicit gaps. | Selected, behind gates G3a and G3. It costs a private path, a Foundry agent and a container, and it depends on a recent single-maintainer reference. |
| Native SRE Agent plus a Python tool that calls a private service | Python tools have documented VNet egress, and a private queue transport is already documented for the `autonomous-sre-ops` lab. | Held as the fallback transport for G3, not a separate design: it still needs the same evidence service behind it. |
| Extend App Watch and the Agentic ITOps portfolio to real incidents | It exists today and produces nine-agent investigations. | Not selected. It adds a second paid consumer and a parallel case store for the same alert, it runs on the synthetic trust class's Foundry account, and its recorded ingress is public. |

### Reuse from `microsoft/end-to-end-observability`

| Component | Use in the target design |
| --- | --- |
| [`sre-agent-pre-req`](../../sre-agent-pre-req/sre-agent-integration-checklist.md) and [`deployment`](../../deployment/README.md) | Reuse onboarding inventory and manual gates. Validate provider registration, permissions, route/DNS prerequisites, workspaces, and remediation identity. The deployment orchestrator uses a vendored telemetry-baseline copy; choose the approved source per environment and do not deploy both against the same assignment. |
| [`monitoring-baselines`](../../monitoring-baselines/README.md) | Own Azure Monitor Agent (AMA), supported diagnostic settings, and monitoring-adjacent private endpoint posture. Verify actual rows and check unsupported resource types separately; never infer telemetry coverage from policy assignment alone. |
| [`amba-enterprise`](../../amba-enterprise/README.md) | Own baseline alert rules, action groups and processing rules. The policy remediation identity shared with monitoring baselines is not an agent identity. Review brownfield duplicates and use one alert owner and route for the pilot. |
| [`sre-agent-observability-workbooks`](../../sre-agent-observability-workbooks/README.md) | Reuse ten tenant workbooks and the `SREAgentRecommendations_CL` contract. Publish optional, de-identified real-case references through a separately scoped writer only after validation. The Monitor specialist does not author workbook JSON, change thresholds, or have ingestion permission. |
| [`auto-generated-workbooks`](../../auto-generated-workbooks/README.md) and [`discovery`](../../discovery/) | Use approved native SRE discovery or validated inventory, then consume `resources[]` for infrastructure, application, network and storage workbooks. Preserve generator determinism and Terraform/Bicep parity. These are Azure resource domains, not Domains V2 energy domains. |
| [`domainsV2`](../../domainsV2/README.md) and [`agentic-itops`](../../agentic-itops/README.md) | Preserve their producer/consumer split, contracts and workflows. Use the existing ITOps compute and portal model; adopting the Agent Landing Zone does not turn its existing Functions into Foundry hosted agents. |
| `autonomous-sre-ops` on branch `feature/autonomous-sre-ops` | Reuse the alert-to-thread verification approach and review/evidence conventions. Its Terraform and runner are not installed as a second management plane. Its native SRE proof is not the MinderBinder proof. Its `docs/runtime-networking.md` on that branch records the agent egress settings and a private queue transport, which gate G3a and the fallback routes reuse. |
| [`utility-iot-observability`](../../utility-iot-observability/README.md) | Keep its separate synthetic utility research/generator available for offline work. Do not add a second producer to the Domains V2 or real ingestion paths. |
| [Permissions guide](../guides/sre-agent-permissions-safe-deployment.md) and [ADR-001](../adr/001-sre-agent-discovery-assessment.md) | Apply the guide for SRE Agent roles, the limits of Review mode and tool access policies. ADR-001 records the move to SRE Agent-native discovery that the workbook inventory depends on. |

### The MinderBinder reference

MinderBinder is a private reference project for Azure diagnostics, and this design borrows one component from it. Each of its *specialists* is one internal Container Apps container, one Foundry prompt agent and one managed identity. The container exposes two endpoints:

- a **facade** (`/mcp`) that offers the coordinator a few coarse tools, such as `investigate`;
- a **tool endpoint** (`/tools/mcp`) that only the specialist's own Foundry agent may call.

The tools read Azure with the container identity, redact personal data before any model sees it, and record events. The facade keeps only the findings that cite those events and reports everything else as a gap.

Only the **Monitor** specialist is in scope. The reference also defines Identity, Networking, RCA and IRE (isolated recovery environment) specialists and a `selftest` canary. They stay disabled, for the reasons at the end of flow A.

Three facts bear on adopting it. They were read at the pinned commit on 2026-11-26:

- **Licence and ownership.** It is MIT-licensed, so reuse with attribution is permitted. It is a personal repository with one maintainer. It was first committed in October 2026, with nearly all commits in one week. Its architecture document is marked draft, and it has a test suite but no CI.
- **Proof.** Its recorded results come from one test deployment and small samples. Treat each one as historical until it is re-proved in the target ring.
- **Deployment.** It has no pipeline. Its admin app opens configuration pull requests, and a person deploys.

#### Reference versus target differences

Each row is build or acceptance work that adopting the reference implies. None of it is scheduled until its gate.

| Topic | Reference today | Target in this design | Gate |
| --- | --- | --- | --- |
| Request contract | `investigate` accepts an incident ID, a title, a UTC window and a 500-character hint. It rejects other fields and generates its own request ID. | An alert or case ID, an ARM resource reference and a caller correlation ID. | G3: extend the contract in the fork, or carry the resource in the hint and correlate on the returned ID. |
| Log queries | The Log Analytics and Data Explorer tools take a model-written query behind a deny list, a row cap, the request window and a fixed data source. Application Insights also offers presets. | No arbitrary query tools. | G3, decision D-5. |
| Foundry setup | A Basic network-injected project. Public network access is Enabled behind a default-deny ACL, because agent creation timed out while it was Disabled. | Standard setup with customer-managed stores, under the landing zone's public-access policy. | G1: create a throwaway agent under policy. Decision D-6. |
| Alerts | The alerts tool has not parsed a real alert instance, and alert queries with only resource-group scope are untested. | One real alert in one resource group is the pilot. | G2 and G3: positive control with the pilot alert. |
| Latency and reliability | Investigations of 1 to 3 minutes were observed and latency was not measured. The deadline is 120 seconds with one retry, and an intermittent Foundry timeout is still open. | A 90-second objective, with an explicit gap on failure. | G3: baseline first, then the asynchronous pattern if the objective is missed. |
| Evidence handling | The Monitor facade returns the whole envelope inline (up to 100 events and 25 findings) and stores nothing. | A bounded summary plus an evidence reference in a restricted container. | G3: build the evidence store, or accept inline envelopes for the sandbox ring. |
| State and scale | Request contexts and redaction token maps live in memory. One replica. No idempotency key. | One active scope and one replica for the pilot, with durable context before scale. | Before any scale-out (G5). |
| Identities | One container and one managed identity serve both the facade and the tool endpoint. | Separate principals by purpose where supported. | G3: split them or accept it. |
| SRE-facing credential and registration | A bearer key per specialist, held as a Container Apps secret. Scripted connector registration uses an ARM call that the reference describes as undocumented. | Workload identity where proven, otherwise a sandbox-only key from Key Vault. Registration as a recorded manual step. | G3a and G3. |
| Stop control | `enabled: false` in the manifest refuses every call, but takes effect only on redeploy. | Stop at the route first (see [stop controls](delivery-plan.md#stop-controls)). | G5 rehearsal. |
| Network | No network security groups, open outbound access, and no Azure Monitor Private Link Scope or diagnostic settings. | Hub egress control, private DNS, AMPLS and diagnostics from the landing zone. | G1. |

### What the landing zones provide, and what must be configured

| Control or capability | Source | Required decision and proof |
| --- | --- | --- |
| Subscription organization, identity, role administration, allowed regions/tags, connectivity, private DNS, and policy reporting | **Inherited**, where already present in the Azure platform landing zone | Record effective assignments and exceptions, subscription pedigree, permitted regions, resolver ownership, approved paths and group owners. Use audit/remediation before deny rollout; justify any exemption with owner, scope, expiry and compensating controls. |
| Foundry Agent Service deployment, data isolation, networking and selected dependencies | **Configured** from the Agent Landing Zone and Foundry reference | Pin the reference revision and configuration. Verify the selected capability host/backing stores, public access settings, DNS and each runtime identity. An existing account that cannot meet network or storage requirements is replaced side by side, not silently widened. |
| Model, deployment and agent allowlists; tool restrictions; budgets; evaluations and fleet monitoring | **Configured** in Foundry and the workload | Record approved agent, model version, mode, region and data processing geography. Configure Azure Policy where supported and separate runtime tool controls. Validate both the policy result and what an actual request can do. Wire redacted App Insights traces, Foundry governance views and offline evaluation gates. |
| Shared inference gateway | **Conditional** AI Gateway Landing Zone/APIM | Validate actual Foundry BYOM/tool compatibility, private network/SKU, identity/auth mode, non-bypass, token/cost attribution and quota/failure behavior for each selected route. If platform policy mandates a gateway, make it a dependency for that route, not a bypass. No reliance on a preview SKU without approval. |
| Entra agent lifecycle, Defender, Purview and Agent 365 | **Inherited where onboarded; otherwise explicit integration** | Entra is the baseline. Verify principal inventory and ownership, Defender coverage and alert routing, Purview data-classification/retention coverage, and Agent 365 registration/sponsorship where supported and licensed. Track uncovered types separately. A portal view is not proof of enforcement. |
| Human approval and durable evidence | **Workload-enforced** | Deterministic authorization in code, not in instructions. Store trustworthy actor/decision receipts and link them to pinned evidence and proposal versions. Azure RBAC, network controls and disabled execution are independent of a review-mode setting. |

## Data Flows and Integrations

### A. Real Azure: Azure SRE Agent to Azure Monitor and the Monitor specialist

Use one **non-production Azure Container Apps or App Service application** with known resource IDs, an approved telemetry baseline, a workspace-based Application Insights component and one eligible existing Azure Monitor rule. A documented test alert or approved controlled application symptom supplies an independent UTC time and expected signal. Do not depend on production faults, simulated Domains V2 readings, or a provider mock for the live acceptance.

1. **Ingest and route.** The app's approved diagnostic settings/instrumentation write to the real workspace. Azure Monitor owns rule evaluation, fired/resolved state, and alert IDs. One filtered Review response plan, matching the pilot scope and test alert, admits the SRE Agent investigation. No second paid consumer of that alert; do not attach Agentic ITOps App Watch to the same trigger.
2. **Native investigation.** SRE Agent reads supported Azure signals with its scoped identity. The on-call gets a bounded resource/time window, an alert link, at least one independently checkable source reading, and a clear statement of missing evidence. Native Azure Monitor, portal/workbooks and operator runbooks remain useful without the specialist.
3. **Specialist enrichment.** In the same thread, deliver only the alert or case ID, normalized ARM resource reference, bounded UTC window and request ID to `Monitor.Investigate`. The historical MinderBinder route used an HTTPS Streamable-HTTP connector to private ACA `/mcp`, with a per-specialist bearer key. Current [SRE Agent networking](https://learn.microsoft.com/en-us/azure/sre-agent/network-integration) documents remote-tool VNet routing and also says connector traffic does not route through the VNet. Prove the exact invocation and route from the actual target SRE Agent; connector registration and an in-VNet curl are not proof. Test the reference route only in sandbox if supported. If it is unsupported or unproven, qualify a pinned [SRE Agent Python tool](https://learn.microsoft.com/en-us/azure/sre-agent/python-code-execution) that calls a narrow private HTTPS facade over VNet egress. It may translate into the same investigation service; it is not a general HTTP tool. Prove workload identity authentication (including audience) with the actual runtime. Where a sandbox-only key is explicitly approved, rotate it from approved secret storage and never embed it in code, a prompt, or an evidence record. If private connectivity and approved authentication cannot be proven, leave the specialist disabled. Do not publish it to the internet or claim full-chain acceptance.
4. **Foundry call and callback.** The ACA facade validates scope, deadline, request identity and caller authorization, then invokes a pinned Monitor prompt agent using its scoped managed identity. Foundry calls private ACA `/tools/mcp` with the authorized agent identity, not with the SRE-facing credential. The server verifies issuer, tenant, audience, app-only identity and exact principal. Use internal ACA ingress reachable from authorized subnets, not an app-to-app-only ingress setting that would block Foundry. Validate each role and route for the selected Foundry setup.
5. **Azure reads and return.** The tool runtime identity reads an approved ARM/ARG, alert, metric, Activity Log, Log Analytics and App Insights set. ARG uses structured filters and returns real IDs; server checks actual resource and workspace on each read. Prefer approved bounded queries or templates; no user/model-selected endpoint, tenant, arbitrary workspace, or unrestricted KQL. ADX is optional if genuinely needed. Filter/redact and normalize measurements before model access. The service validates citation IDs, records gaps and preserves the difference between platform facts and model interpretation. Return a bounded summary and evidence reference to the same SRE case. Scope-not-authorized, missing, partial and dependency-failed are distinct results; none means healthy.

Correlation uses environment and data class plus observed alert instance ID, SRE thread ID, request ID, authoritative resource identifiers, tool/source IDs, time bounds, and serving revision. The reference MinderBinder findings envelope is HMAC-signed; shared keys do not isolate specialist issuers. For multi-specialist scale use a per-issuer signing boundary or signed references that bind issuer, scope, hash and expiry. Do not route large signed envelopes through chat text. Pin a recoverable result or return an explicit failure on an unknown completion; do not blindly retry paid work. Keep execution and evidence local to one request until durable request context and idempotency have been designed and load-tested; scaling the reference's process-local session state alone is not safe.

Leave Identity (Microsoft Graph reads can span the tenant), Networking, IRE (advisory recovery planning) and RCA disabled by default. Direct in-network probes for RCA and IRE are not proof of the SRE relay or long-call timing. Later RCA/IRE use bounded asynchronous jobs if necessary; approvers are authenticated humans, not names relayed by a model. No runbook, agent or signing credential can approve its own proposal.

### B. Domains V2: observations, Watch, and human review

1. **Produce.** Keep the portable App Service producer and controls for five monitoring and four inventory portals. Offline-built fixtures, rich typed contexts and stable `EventId` values survive at-least-once delivery. Preserve the existing observed/simulated time semantics and operator-only injection audit. Do not publish synthetic rows to Azure Monitor alert rules.
2. **Read and evaluate.** The Agentic ITOps worker reads just `EnergyObservations_CL` for the configured producer and surfaces. One collector maintains overlap, checkpoints, accepted evidence and deduplication. Numerical Watch packs for the Midstream pump and standalone gas compressor remain separate analytical scopes on that same stream. A pack, snapshot and revision pin each analytical replay. App and stage health, source freshness and equipment-interpretation states remain separate.
3. **Interpret and project.** The bounded Watch agent, recipe evaluation and promotion review, Watch portal, case and timeline projections, preview/delivery outbox, reactive nine-agent portfolio and human-reviewed knowledge loop remain independent gates. Expose read-only views even if paid admission is off. Reactive cases bind original evidence and material revision; newer arrivals do not renew authorization or original evidence age. Failed or uncertain runs are not silently replaced or retried. Historical backfill may project read-only cases and timelines; it does not make them current or authorize investigation, sending, or dispatch. See the [data assessment](data-assessment.md) for all nine surfaces and the current evidence ledger.
4. **Keep the Q&A path distinct.** Existing native Foundry OpenAPI Q&A reaches the Entra-authenticated review gateway as the **parent Foundry account managed identity** with `Logs.Read`, not the project identity or the Monitor MCP agent identity. The gateway uses `Worker.Invoke` to the private worker; worker uses its own narrow log data grant. Keep catalog/query scoped to an approved run, surface, entity and window; no caller-supplied KQL. Portal viewers do not inherit service or reviewer permissions.
5. **Publish only after review.** Preserve the review portal as the source of truth for accept, close, and publisher/knowledge approval. The post-closure workflow drafts a new version, not an automatic closure or publication. Keep the synthetic index separate, with explicit producer/domain scope. Control Center Q&A and action tickets are optional prototype views; they are not external dispatch, a production ticket system, or operational change authority. Real non-prod App Watch from Story 94 is separate prior art, not a second trigger for the pilot or a shortcut around scope, isolation or entitlement.

## Security and Governance

### Network and identity gates

| Hop or actor | Required control and verification |
| --- | --- |
| Platform to spokes | Hub routing, private DNS zone ownership and delegated subnets for SRE, Foundry agents and ACA as applicable. Avoid overlapping address space and provision against current service sizing guidance. Resolve Foundry, ACA, App Service/Functions, storage, SQL, Search, Key Vault and Monitor from each actual caller. Deny unapproved egress and test it, accounting for managed SRE platform traffic and the lack of private inbound SRE Agent connectivity. |
| Spoke to Azure Monitor | Use AMPLS for supported Log Analytics/App Insights private paths, aligned to DNS topology. A shared DNS boundary normally gets one AMPLS, or use distinct DNS for isolation. Private custom-log ingestion uses a DCE linked to the scope and DCR. Prove query and ingestion separately, including workbook/user access. ARM, ARG, metrics and other APIs may have different routing; validate them instead of equating all Azure Monitor operations with AMPLS. |
| Domain producer | Preserve its existing enforced Network Security Perimeter (NSP) storage route with managed identity if it passes the sandbox policy. The storage HTTPS endpoint is not a private endpoint. If that path is incompatible with policy, isolate it or plan and test a private migration including App Service access, data and ingestion, before a broader rollout. No anonymous exposure by default. |
| Native SRE Agent | Select Reader and Review, but inspect effective assignments. Microsoft documents default subscription-scoped `Monitoring Contributor` as allowing alert lifecycle and monitoring-setting changes. Use supported narrower grants where proven, do not grant Privileged, do not authorize OBO in this pilot, and either explicitly accept necessary alert metadata writes inside a dedicated non-production scope or leave automated routing off. Hard acceptance is **no business resource mutation and no unapproved monitoring changes**, not naming the role "Reader". |
| Facade, tool runtime and data readers | Separate principals by purpose where the implementation supports it, or isolate separate processes before promising separate effective privileges. The facade uses a project-scoped invocation role; Foundry agent identity authenticates to tool ingress; the runtime reads only allowlisted Azure scopes. Negative-test wrong tenant, token audience and principal, out-of-scope resource/workspace, and a missing entitlement. Neither runtime can write application resources. |
| Producer/consumer, deployment and humans | Producer identity can write its approved DCR streams and state, not query arbitrary logs. Give the worker granular observation-table read and separate scoped evidence/SQL writes; do not inherit wider roles that expose the audit table. Use separate identities for review/publisher, pipeline, policy remediation and future evidence signing. Entra groups plus app-specific scopes and PIM separate author, operator, viewer, approver and deployer. |

### Policy, release, and control ownership

- **Platform versus workload IaC:** platform team pins its CAF/AVM implementation; the observability team retains Terraform for baseline policy/AMBA and the existing workbook parity paths; use pinned Agent Landing Zone Bicep modules as real-spoke foundation if the platform permits, then existing native Bicep for the ITOps and producer workload assets. An IaC alternative is valid only if it replaces ownership, not if two tools manage the same resources. Use reviewed plans and desired-state readback for role additions **and revocations**. No merge or label alone confers deployment authority.
- **Runtime safety:** pin model, model-region policy, agent definitions, tool catalog/contract and allowed scope. Deny tools that perform general shell, arbitrary network access, arbitrary KQL, writes, or remediation in the pilot. The one scoped SRE adapter, if needed, is fixed code with one destination. Measure token budgets, deadline consumption, tool failure, coverage gaps, notification dedupe, cost per investigation, and freshness by lane. See [Responsible AI](responsible-ai.md) for model evaluation and human oversight.
- **Audit:** capture correlation IDs, version digests, approved scope, sanitized status/timing, budget admission/settlement, selection of evidence sources, approval and rollback receipts. Never log access tokens or uncontrolled prompt and source payloads. Control who can view traces separately from who can access raw evidence. Refuse approval if evidence, identity or deployment proof has drifted.

## Non-Functional Requirements

| Concern | Pilot target or design rule |
| --- | --- |
| Timeliness | Objective: one eligible fired alert produces a correlated investigation thread in 5 minutes or less; first useful cited Azure evidence within 10 minutes from the alert. Track alert fire, thread creation, data arrival, reads and report separately. Set the specialist sync deadline under the measured client limit; target a p95 of 90 seconds or less **and** under 80% of that limit on at least 20 scoped calls before promotion. Use async status/results if the target cannot be met. |
| Repeatability and correctness | Prove positive and negative live cases with independent reads, deterministic fixture oracles and exact deployed build/agent identities. Reject wrong source IDs, changed hashes, expired approvals, incomplete source queries and model-only claims. For Domains V2 use the approved scope-specific readiness/freshness policies, not the current dashboard refresh time. |
| Capacity and failure | Begin with one active real case scope and one Monitor replica if process-local state is required. Add bounded concurrency, backpressure, idempotency, durable claims/context and recovery proof before scale. Provider timeouts become an explicit gap or uncertain attempt, not a fallback verdict. Observe SQL capacity and run lag before increasing timers or paid limits. |
| Availability and DR | Single-region pilot; no composite end-to-end SLA claimed. Azure Monitor and humans continue during AI outages. Proposed pre-production recovery exercises: restore case/evidence service in 4 hours and lose no more than 1 hour of retained evidence/checkpoints, subject to storage choices and tested replay. Separately test operator access, private network and backup recovery. Approve a production RTO/RPO, supported SLAs, region strategy and cost before promotion. |
| Rollback | Disable response plan or tool first, then schedules, paid admissions and deliveries as appropriate; verify no new work and drain in-flight jobs. Restore prior release/config/roles, preserve evidence and checkpoint history and reconcile unknown writes. Do not shut off AMA, platform logs, or operational alerts to stop an AI workflow. |

## Evidence and references

- [Microsoft CAF: Architecture and governance for AI](https://learn.microsoft.com/en-us/azure/cloud-adoption-framework/ai/ready), [platform IaC options](https://learn.microsoft.com/en-us/azure/cloud-adoption-framework/ready/landing-zone/implementation-options), [Agent Landing Zone](https://azure.github.io/AI-Landing-Zones/agent-landing-zone/), [AI Gateway Landing Zone](https://azure.github.io/AI-Landing-Zones/ai-gateway-landing-zone/), and [design checklist](https://azure.github.io/AI-Landing-Zones/architecture/design-checklist/).
- [Foundry private networking](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/virtual-networks), [private MCP endpoints](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/model-context-protocol), [MCP authentication](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/mcp-authentication), [Foundry BYOM gateway routes](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/ai-gateway), and [Foundry governance](https://learn.microsoft.com/en-us/azure/foundry/control-plane/overview).
- [SRE Agent regions](https://learn.microsoft.com/en-us/azure/sre-agent/supported-regions), [permissions](https://learn.microsoft.com/en-us/azure/sre-agent/permissions), [Review incident response](https://learn.microsoft.com/en-us/azure/sre-agent/automate-incidents), and [Azure Monitor Private Link design](https://learn.microsoft.com/en-us/azure/azure-monitor/fundamentals/private-link-design).
- [MinderBinder's author-reported end-to-end Monitor run](https://github.com/billcurtis/Project_Minderbinder/blob/8939484d0fb83b73c78ebe84bd9609d317f48820/docs/architecture.md#L540-L557) (repository access required) documents the full SRE hop and subsequent ARG/metrics probes with a small sample. It does not establish reliability, every source, or large/slow response behavior. See also the [RCA probe and relay gap](https://github.com/billcurtis/Project_Minderbinder/blob/8939484d0fb83b73c78ebe84bd9609d317f48820/docs/architecture.md#L625-L637), and [reference Foundry configuration](https://github.com/billcurtis/Project_Minderbinder/blob/8939484d0fb83b73c78ebe84bd9609d317f48820/infra/modules/foundry.bicep#L24-L50). It uses public network access set to `Enabled` with a default-deny ACL, an Azure Services bypass and optional allowed IPs; that is not `Disabled`. Do not copy its network settings or assume its egress is filtered. Its admin app opens config PRs, not an approval-enforcing deployment pipeline.
- Local checkout: `feature/agentic-itops-foundry-agents` at `76d956c` plus relevant working-tree files; these include uncommitted changes. Native SRE alert-to-thread evidence is in `autonomous-sre-ops\docs\deployment.md` at `fee726b` on `feature/autonomous-sre-ops`, not in the active branch. Repo and external results are historical; no resources, alerts or current serving endpoints were exercised for this design.
