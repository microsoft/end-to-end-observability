# Delivery plan: design approval to a governed Azure canary

Status: proposal for review | Revision date: 2026-11-26 | Part of [design set v3](README.md)

## Milestones, dependencies and engagement plan

Estimate **6-8 weeks** with a platform landing zone already available, prompt approvals and overlapping Azure and Domains V2 work. These are planning estimates, not authorized dates. Do not treat historical Story 93/94 approvals, budgets or deployments as authority for the new environment.

The private route from the SRE Agent to the specialist is the main technical risk. A short spike in weeks 1-2 (G3a) tests it before the specialist build in weeks 4-5 depends on it.

| Gate and timing | Delivery | Exit evidence and owner engagement |
| --- | --- | --- |
| **G0. Discovery and decision, week 1** | Confirm brownfield/greenfield platform, region/model eligibility, use-case and data boundary, real alert/RG/workspace scope, whether an existing gateway is mandatory, support for private SRE transport/authentication, retention and budget. Inventory reuse versus gaps, decide any exception, and record the architecture decision. | Architecture workshop with platform, SRE, application, privacy/security, AI platform and Domains V2 owners. Approved bounded target, primary on-call, paid and network exception authority, RACI, and linked work item with acceptance gates. If no platform exists, establish vending, connectivity, identity, policy and the audit baseline before G1. |
| **G3a. Private route spike, weeks 1-2, parallel to G0** | Reuse or create one sandbox SRE Agent in Azure VNet mode, with the remote-MCP bypass off and a dedicated delegated subnet. Register an MCP connector to a placeholder internal Container App that exposes only `ping` and `whoami`. Call it from an SRE Agent thread and record the server-side caller address. If the connector route fails, test the fallback routes in the solution design. The spike needs no specialist code, Azure data reads or model calls. | Network and SRE owners retain four items: the caller address inside the agent's delegated subnet, private DNS resolution from the agent, a 401 without the credential, and the bypass setting read back. Record the decision: connector route, Python tool route, or native-only. A failed spike removes G3 from this plan. It does not justify a public endpoint. |
| **G1. Landing-zone foundation and telemetry, weeks 2-3** | Vend or reuse internal sandbox scopes. Validate policy and role diffs and deploy only approved Foundry and private-network dependencies. In the observability repo order: prerequisites, monitoring baselines, AMBA, workbooks, SRE Agent Review, then schedules deployed disabled. Existing resources are adopted or explicitly reused, not re-created. Create one throwaway Foundry agent under the landing-zone public-access policy before anything depends on it: the reference could not create agents while public network access was Disabled. | Platform and app teams sign policy, route/DNS and real source-query receipts; validate provider availability, deny tests, duplicate rule inventory, scoped SRE grants, generated workbook validation/rendering, and disabled activation state. Use hash-pinned IaC plans/builds and read back effective settings. Confirm the response plan reads back as Review; a new plan defaults to Autonomous. |
| **G2. Real native investigation, weeks 3-4** | Select one sanctioned app and one existing eligible test rule. Use a single narrow Review response plan. Obtain a real alert and thread; verify source observations independently before showing the AI result. | SRE/app owner demonstrate three consecutive approved cases with real alert, thread and cited evidence IDs; nonmatching alert is not admitted; verify no business writes, no second paid consumer and no monitoring changes outside approved alert-lifecycle scope. Native-only is a useful outcome, not G3 acceptance. |
| **G3. Private Monitor specialist, weeks 4-5** | Deploy the specialist on the route chosen in G3a and prove SRE runtime to internal ACA and back with it; use the documented/reference connector only if supported and proven, or qualify the pinned private HTTPS tool adapter. Close or explicitly accept each row of the [reference differences](solution-design.md#reference-versus-target-differences). Then prove ACA-to-Foundry invocation, Foundry-to-ACA private MCP callback, actual Azure data reads, evidence validation and explicit error behavior. | Network and security owners review actual route, DNS, authentication and denies, not connector status. Retain exact serving image, agent/model, alert/thread/request correlation, independent source checks and redacted receipt. Exercise latency, timeout and no-data controls in the acceptance matrix. No public exposure fallback. |
| **G4. Domains V2 parity, weeks 3-6, parallel to G2/G3** | Redeploy or validate owned sandbox producer with the accepted portable sequence. Verify all five monitoring and four inventory surfaces and typed contracts. Rebind the existing Midstream packs, replay, review, Q&A and evidence views. Qualify new destination, reactive scope, additional packs or any Phase D scheduling independently. | Domains V2 and ITOps owners demo source/run isolation, historical versus live behavior, exact replay and fresh evidence, audit denial, separate case workflows, and authorization checks. Verify paid/sending gates default off. Retain previous manifests, projections, state and budget history. |
| **G5. Pre-production canary, weeks 6-8** | Run the chosen path with a narrow allowlist, negative tests, resilience and cost exercises. Expand at most one alert/workbook route or one approved synthetic analytical scope at a time. Verify restore and kill switch before scaling. | Go/no-go with platform, security and SRE service owners. Require CI/CD approvals, debt and exception register, review evidence, operating runbook, training and on-call handover. Production is a separate approved release with incident ownership, supported architecture, budgets and recovery signoff. |

## Acceptance matrix

| ID | Check | Observable pass condition |
| --- | --- | --- |
| AC-1 | **Real native incident** | One eligible real Azure Monitor alert ID produces one correlated SRE thread. Inspect actual alert state and citation references against independent ARM/Monitor reads and the exact UTC window. For the agreed test inputs: thread within 5 minutes and useful evidence within 10 minutes from alert fire; no duplicate ticket/pager or production changes. Do not use fixture input as proof. |
| AC-2 | **Real specialist investigation** | A call from the target SRE runtime (not a local test runner) reaches the private facade, invokes the pinned Monitor Foundry agent, receives the distinct authorized private tool callback, and returns validated evidence to the same SRE thread. Record one real resource discovery and at least two available tool sources from the agreed scenario, with independent verification. Exercise other approved tools separately; success in one path does not prove every source. Run at least 20 consecutive scoped calls. At least 19 return validated evidence within the 90-second objective, none ends as an unexplained failure, and the deadline sits below the observed client limit. Report the median and the slowest call; quote a p95 only from 100 or more calls. The reference recorded 1 to 3 minutes per investigation, so if the sandbox baseline misses the objective, adopt the asynchronous pattern instead of relaxing this row. |
| AC-3 | **Security negatives** | Wrong caller/audience/tenant, a different agent in the same Foundry project, out-of-scope Azure resource or workspace, and unentitled operator are denied. Diagnostic data containing planted sensitive test markers does not leak to model, traces or summary. Public route and unapproved egress fail. Exact assignments match the expected access table below, with no unintended grant, including inherited table access. Force a tool/model failure and ensure it yields a visible gap or uncertain state, without unmetered retry or a healthy verdict. |
| AC-4 | **Domains V2 parity and replay** | Validate all nine portals and schema/semantics using the packaged fixtures and owned observed runs. Distinct compressor and pump change/recovery matches exact expected data for each, without cross-activation. Duplicate/late rows and host restarts preserve deterministic evidence counts, correct checkpoints, and exact snapshot + revision + pack replays. Old/partial or denied reads do not trigger inference, declare recovery or masquerade as healthy. Positive observation and nonempty audit-control evidence verifies least privilege. |
| AC-5 | **Lifecycle and spend** | Replay or enablement never sends or starts paid work merely on historical data. Scope/currentness/expiry checks, no duplicate material-revision claim, and the same ledger operate across restarts; preserve unknown reservations. If eligible, prove real authenticated C orchestration at the approved build/window, then the human close/draft/review/publish/search loop, then separately test D quiet-normal/stale behavior. If notifications are in scope, use an approved destination and verify actual visible receipt, not just HTTP acceptance. Otherwise leave off. |
| AC-6 | **Rollback and blast radius** | Pause admissions, stop new cases/sends, drain in-flight requests and prove read-only UI/Monitor still works. Revert one deployment safely; restore approved paths and preserve evidence/ledgers/checkpoints. Verify access revocation and no cross-tenant, cross-ring, or synthetic-to-real case routing. |

Proposed gate coverage: G2 closes AC-1. G3 closes AC-2 and the real-spoke checks in AC-3. G4 closes AC-4, AC-5 and the synthetic checks in AC-3. G5 closes AC-6 and repeats AC-1 to AC-5 on the canary scope.

## Acceptance oracles

AC-3 and AC-6 need something to compare the deployed state against. The three tables below are proposed oracles. Pin the exact scopes and names at G0, then read the deployed state back against them at each gate.

### Expected access

| Principal | Expected grant and scope | Must not hold | Basis |
| --- | --- | --- | --- |
| SRE Agent managed identity | Reader, Log Analytics Reader and Monitoring Reader on the pilot resource group. The service also assigns Monitoring Contributor on the subscription: accept it explicitly in a dedicated non-production subscription, or replace it with a narrower grant that is proven to work. | Contributor-class roles on the application. Any standing write role. | [SRE Agent permissions](https://learn.microsoft.com/en-us/azure/sre-agent/permissions) |
| People using the SRE Agent | SRE Agent Reader or Standard User on the pilot agent. SRE Agent Administrator only through PIM, because only Administrators can approve actions and authorize on-behalf-of requests. | Standing Administrator. | [Permissions guide](../guides/sre-agent-permissions-safe-deployment.md), section 2.1 |
| Monitor container identity | Reader and Monitoring Reader on the pilot resource group. Log Analytics Reader on the one approved workspace. Foundry User on the real project. AcrPull on the registry. Subscription-level Monitoring Reader only if the alerts API proves to need it, with explicit approval. | Any write role, Microsoft Graph permission or role-assignment right. Any grant in the synthetic spoke. | MinderBinder reference, in which one identity serves both endpoints |
| Foundry Monitor agent identity (created per agent) | No Azure role. Its object ID is the only entry on the tool endpoint's caller allow-list. | Any Azure role. The project's shared identity must not be on the allow-list. | MinderBinder reference, findings F15 and F21 |
| Real Foundry project identity | Data-plane roles on its own Cosmos DB, Storage and Search only. | Access to the synthetic workspace or stores. | [Foundry private networking](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/virtual-networks) |
| Domains V2 producer identity | Monitoring Metrics Publisher on its data collection rule. Storage Blob Data Contributor on the replay storage account. | Log query rights. | [domainsV2/infra/main.bicep](../../domainsV2/infra/main.bicep) |
| Agentic ITOps worker identity | Table-scoped read on `EnergyObservations_CL` only. Scoped evidence and SQL writes. | Read on `EnergyInjectionAudit_CL`. Workspace-wide reader roles. | [Signal-processing contract](../../domainsV2/docs/signal-processing-contract.md) |
| Synthetic Foundry account identity (the parent account) | The `Logs.Read` application role on the review gateway. | Any role in the real spoke. | [agentic-itops README](../../agentic-itops/README.md) |
| Review gateway identity | The `Worker.Invoke` application role on the private worker. | Direct SQL or workspace access. | Same README |
| Policy remediation identity | The existing baseline and AMBA remediation roles at management-group scope. | Use as an agent or runtime identity. | [monitoring-baselines](../../monitoring-baselines/README.md) |
| Deployment identities | Federated, one per ring, with the roles in the reviewed IaC plan. | Standing data-plane access. Use across rings. | This design |

### Route matrix

| # | From | To | Path and control | Proof |
| --- | --- | --- | --- | --- |
| R1 | Azure Monitor alert | SRE Agent response plan | Azure platform. One filtered Review plan. | The thread's alert ID matches, and a non-matching alert is not admitted (AC-1). |
| R2 | SRE Agent egress subnet | Monitor facade `/mcp`, port 443, internal Container Apps ingress | VNet egress with the remote-MCP bypass off. Private DNS. Credential in a header. | Server-side caller address inside the agent subnet (G3a, AC-2). |
| R3 | Monitor container | Real Foundry project endpoint | Private endpoint. Container identity. | An agent run succeeds under the landing-zone public-access policy (G1, G3). |
| R4 | Foundry agent subnet | Tool endpoint `/tools/mcp` on the same internal ingress | Network-injected subnet. Agent identity token. Object ID allow-list. | Caller address and token claims logged, and a wrong principal is refused (AC-3). |
| R5 | Monitor container | ARM, Resource Graph, metrics, Activity Log and alert APIs on `management.azure.com` | Approved egress. AMPLS does not necessarily cover these; validate each. | An out-of-scope resource is refused and no other host is reached (AC-3). |
| R6 | Monitor container | Log Analytics and workspace-based Application Insights query APIs | AMPLS where the DNS topology supports it. | The query succeeds on the private path. Ingestion is proved separately. |
| R7 | Monitor container and Foundry agent subnet | `login.microsoftonline.com` and the regional identity hosts Microsoft lists | Firewall allow rule. | Token validation still works with egress filtering on. |
| R8 | SRE Agent platform services (orchestration, models, telemetry) | Microsoft-managed network | Not configurable and not private. | Recorded as accepted platform traffic. |
| R9 | People | SRE Agent portal | Public endpoint with Entra sign-in. Private inbound access is not supported. | Role assignments match the access table. |
| R10 | Domains V2 producer | Data collection endpoint and rule; replay storage | Logs Ingestion API with the producer identity. Storage through the enforced network security perimeter. | Rows are queryable for the owned run, and anonymous access is refused (AC-4). |
| R11 | Agentic ITOps worker | Synthetic workspace query | Worker identity, table-scoped. | Observation rows are readable, and audit rows are refused against a positive control (AC-4). |
| R12 | Synthetic Foundry account | Review gateway, then the private worker | Entra application roles `Logs.Read`, then `Worker.Invoke`. | A wrong caller is refused (AC-3). |

### Stop controls

Stop the route first, then schedules and paid admissions, then compute. Rehearse each control at G5 and record what it left running.

| Control | Stops | Does not stop | Owner |
| --- | --- | --- | --- |
| Disable the Review response plan | New automatic SRE investigations for the pilot alert | Chat use of the agent; the always-on charge | SRE |
| Remove the specialist connector, or deselect its tools | New specialist calls from the SRE Agent | Native investigation | SRE |
| SRE Agent monthly active-flow limit | Chat and actions once the limit is reached; the lowest setting is 500 AAUs | The always-on charge | SRE |
| Stop or delete the SRE Agent | Stop ends all active work. Delete also ends the always-on charge | Stop alone leaves the always-on charge; delete needs separate approval | SRE |
| Specialist `enabled: false` in its manifest | `investigate` and every tool call are refused | Nothing until redeploy: in the reference the manifest is built into the image | AI platform |
| Deactivate the specialist revision, or disable its ingress | All specialist traffic at once | Nothing else. Check the restore path before relying on it | AI platform |
| `ITOPS_WATCH_REACTIVE_ENABLED` and `ITOPS_WATCH_REACTIVE_EXECUTION_ENABLED` | Reactive admission, and paid investigation | Collection and read-only views | ITOps |
| `ITOPS_WATCH_AGENT_ENABLED` | Paid Watch agent admission for the pump scope | Numerical analysis | ITOps |
| `ITOPS_WATCH_NOTIFICATIONS_ENABLED`, `ITOPS_WATCH_NOTIFICATION_SEND_ENABLED` and the `watch_deliver_notifications` timer | Notification admission, and dispatch | Previews | ITOps |
| `ITOPS_LOG_BRIDGE_ENABLED` | Foundry log question answering | Incident workflows | ITOps |
| `ITOPS_APPWATCH_REACTIVE_ENABLED` | App Watch investigations | App Watch detection, which keeps recording candidates | ITOps |
| Domains V2 Stop | New synthetic observations | Queued delivery, which drains; resource charges | Domains V2 |

## Team, risks and fallback

Platform/network own management-group policy, private networking, DNS, and the gateway; SRE/observability own rule routing and evidence readiness; application owners provide a production-safe baseline and an independent truth source. AI platform/ITOps own models, tool authorization, tests, and rollout. Domains V2 owners own fixtures and native semantics. Security/privacy and service owners sign the data boundary, access, safety and go/no-go. Independent QA checks one frozen release batch and its material failure modes; it reuses sound evidence and only reruns unchanged full suites when required.

| Risk | Mitigation or decision |
| --- | --- |
| SRE connector cannot reach private ACA or approved identity is unavailable | Run the supported-path gate early. Use native-only temporarily; do not expose the specialist or call it accepted. |
| Private DNS/AMPLS splits monitoring and portal access | Network owner signs route matrix before switching private-only. Roll back the AI route independently; preserve telemetry. |
| Historical or incoherent scopes cause wrong incident or duplicate spend | Single route owner per alert cohort, typed allowlists, independent namespaces, stable IDs, pinned evidence, read-only replays, and ledger-backed admission. |
| Brownfield IaC imports, identity drift or failed release yields broader access | Single ownership per resource; compare effective roles/additions/removals, protect deploy runners, and reconcile actual serving state instead of blind retry. |
| Slow queries, model timeouts, quota, or capacity delay acceptance | Cap scope, time, concurrency and budgets; count errors explicitly. Validate region/SKU availability, retain no-model mode, prove durable state before scale. |
| Foundry agent creation fails under the landing-zone public-access policy | The reference could create agents only with public network access Enabled behind a default-deny ACL. Test it in G1. If it reproduces, request a scoped, expiring exemption or wait for a fix; do not admit public addresses. |
| The reference specialist is a recent single-maintainer draft without CI | Fork it at the pinned commit under a named owner (D-4), run its tests in CI, and treat every reference result as historical until re-proved. |
| The pilot depends on the reference's least-verified paths: real alert parsing and alert queries with only resource-group scope | Run a positive control with the pilot alert before G3. A subscription-level Monitoring Reader grant needs explicit approval. |
| Intermittent Foundry timeouts end investigations without findings | Count them in AC-2, keep one bounded retry, and report a visible gap. Move to the asynchronous pattern if they persist. |

## Open decisions

The recommendations are proposals from the 2026-11-26 review. Each decision needs a named owner's answer by the gate shown.

| ID | Decision | Recommendation | Owner | Needed by |
| --- | --- | --- | --- | --- |
| D-1 | First Azure application, with its alert rule, resource group, workspace, ring and data boundary | Choose an application whose alerts no other paid consumer handles. | Application and SRE owners | G0 |
| D-2 | What happens to the existing App Watch prototype | Keep its trigger off for the pilot application. Move real-application investigation to the real spoke or retire it; do not leave real data on the synthetic Foundry account. | AI platform and ITOps owners | G0 |
| D-3 | Which SRE Agent the pilot uses | Use the `autonomous-sre-ops` lab agent for the G3a spike only, and only if it is still deployed. Give the pilot ring its own agent. | SRE owner | G0 |
| D-4 | How MinderBinder is consumed and who maintains it | Fork it at the pinned commit into a team-owned repository with CI. Do not deploy from a personal repository. | AI platform owner | G0 |
| D-5 | Query mode for the specialist's log tools | Presets only, if the fork can add them by G3. Otherwise accept the reference's guarded model-written queries for the sandbox ring, in writing. | Security and AI platform owners | G3 |
| D-6 | Foundry agent setup for the real spoke | Standard, as designed, unless the data-isolation requirement allows Basic. Record the reason either way. | AI platform and privacy owners | G1 |
| D-7 | SRE Agent model provider | Set it deliberately and record it. It changes the cost and the path the returned findings take. | SRE and privacy owners | G1 |
| D-8 | Whether this set may be published outside the team | Keep it internal until agreed with the MinderBinder owner: it cites a private repository and internal work items. | Document owner | Before any public commit |
| D-9 | Document owner and work item for this design | Name both and record them in the [README](README.md). | Sponsor | G0 |

Implementation remains out of scope until the architecture and its associated Epic, Story or Task are approved. Acceptance criteria are tracked on that work item, and the change and validation summary is posted there before any commit, as the repository's contribution rules require.
